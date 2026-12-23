import glob
import logging
import os
import random
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

import psutil
import pyautogui
import pytest
import win32clipboard
import win32con

from AppInstaller import AppInstaller
from DatabaseReporter import DatabaseReporter
from DownloaderInstl import DownloaderInstl
from FileVersionManager import FileVersionManager
from Messages import Messages
from ReportFolder import ReportFolder
from StartApp import StartApp


# ===================== НАСТРОЙКИ =====================

DB_HOST = os.getenv("DB_HOST", "192.168.6.152")
DB_PORT = os.getenv("DB_PORT", "5432")
DB_USER = os.getenv("DB_USER", "test")
DB_PASS = os.getenv("DB_PASS", "123")
DB_NAME = os.getenv("DB_NAME", "test_qa")

DB_CHECK_TIMEOUT = 10
DB_CHECK_INTERVAL = 2

url = 'https://statics.teams.cdn.office.net/production-windows-x86/lkg/MSTeamsSetup.exe'
TEAMS_INSTALLER_PATH = r"C:\Teams.exe"
TEAMS_VERSION_FILE = r'C:\teams_version.txt'
# Сюда пишется причина, если установка не удалась (Jenkins читает файл и подсвечивает в письме)
TEAMS_INSTALL_ERROR_FILE = r'C:\teams_install_error.txt'
TEAMS_PROCESS = "ms-teams.exe"
CONTACT_NAME = "Капитон могучий"
name_mess = 'Teams_desk'
install_args = ["/-s"]

# Картинки кнопок: пути строятся от самого файла, а не от текущей папки запуска
# (под Jenkins текущая папка - workspace, и относительный путь 'screens/...' не находился)
_SCREENS = Path(__file__).resolve().parent / "screens"
ATTACH_BUTTON_IMAGE = str(_SCREENS / "teams3.png")
UPLOAD_MENU_IMAGE = str(_SCREENS / "teams4.png")
SEND_FILE_BUTTON = str(_SCREENS / "teams5.png")

# Уникальный текст на каждый прогон, чтобы не найти в БД запись от прошлого запуска
message = f"This is test {name_mess} {datetime.now():%Y%m%d_%H%M%S}"

# Скриншоты кладём в workspace Jenkins (если задан), чтобы их можно было заархивировать
_workspace = os.getenv("WORKSPACE")
SCREENSHOT_DIR = (
    os.path.join(_workspace, "reports", "screens")
    if _workspace
    else r"C:\Reports\Desktop_mess\screens"
)


# ===================== ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ =====================

def save_screenshot(label):
    try:
        os.makedirs(SCREENSHOT_DIR, exist_ok=True)
        path = os.path.join(SCREENSHOT_DIR, f"{label}_{datetime.now():%H%M%S}.png")
        pyautogui.screenshot(path)
        logging.info("Скриншот сохранён: %s", path)
    except Exception:
        logging.exception("Не удалось сохранить скриншот")


@contextmanager
def screenshot_on_failure(label):
    """Делает скриншот при любом падении внутри блока (в т.ч. pytest.fail)."""
    try:
        yield
    except BaseException:
        save_screenshot(label)
        raise


def create_test_file(folder, prefix="TestFile", extension=".txt", size_bytes=1024):
    Path(folder).mkdir(parents=True, exist_ok=True)

    filename = (
        f"{prefix}_"
        f"{datetime.now():%Y%m%d_%H%M%S}_"
        f"{random.randint(1000, 9999)}"
        f"{extension}"
    )

    with (Path(folder) / filename).open("wb") as f:
        f.write(os.urandom(size_bytes))

    return filename


def check_installer_exists(installer_path):
    if not os.path.exists(installer_path):
        logging.error("Файл установщика не найден: %s", installer_path)
        return False
    return True


def find_teams_exe_windowsapps():
    """
    Путь к ms-teams.exe в WindowsApps. Вычисляется после установки
    (на момент импорта модуля Teams может быть ещё не установлен).
    """
    base_path = r"C:\Program Files\WindowsApps"
    pattern = os.path.join(base_path, "MSTeams_*", "ms-teams.exe")
    matches = glob.glob(pattern)
    if matches:
        logging.info("ms-teams.exe найден: %s", matches[0])
        return matches[0]
    return None


def wait_until(func, timeout=60, interval=5):
    """Повторяет func() до первого истинного значения; возвращает его или None по таймауту."""
    deadline = time.monotonic() + timeout
    while True:
        result = func()
        if result:
            return result
        if time.monotonic() >= deadline:
            return None
        time.sleep(interval)


def paste_text(text):
    """Вставляет текст через системный буфер обмена (без Qt; не зависит от раскладки клавиатуры)."""
    for _ in range(10):
        try:
            win32clipboard.OpenClipboard()
            break
        except Exception:
            time.sleep(0.2)   # буфер может быть занят другим процессом
    else:
        raise RuntimeError("Не удалось открыть буфер обмена")

    try:
        win32clipboard.EmptyClipboard()
        win32clipboard.SetClipboardData(win32con.CF_UNICODETEXT, text)
    finally:
        win32clipboard.CloseClipboard()

    time.sleep(0.5)
    pyautogui.hotkey('ctrl', 'v')


def open_chat(contact_name):
    logging.info("Открываем чат: %s", contact_name)
    time.sleep(2)
    pyautogui.hotkey('ctrl', 'g')
    time.sleep(0.5)
    paste_text(contact_name)
    time.sleep(1)
    pyautogui.press('enter')
    time.sleep(0.5)


def wait_and_click(image_path, timeout=15, confidence=0.8):
    """Ищет картинку на экране и кликает по центру. Возвращает True/False."""
    if not os.path.isfile(image_path):
        logging.error("Файл-образец не найден: %s", image_path)
        return False

    deadline = time.monotonic() + timeout

    while time.monotonic() < deadline:
        try:
            location = pyautogui.locateCenterOnScreen(image_path, confidence=confidence)
        except Exception:
            # В новых версиях pyautogui/pyscreeze "не найдено" - это исключение
            location = None

        if location:
            pyautogui.click(location)
            logging.info("Элемент найден и нажат: %s", image_path)
            return True

        time.sleep(0.5)

    logging.error("Элемент не найден за %s секунд: %s", timeout, image_path)
    return False


def wait_for_db_record(check, what, timeout=DB_CHECK_TIMEOUT, interval=DB_CHECK_INTERVAL):
    """Повторяет check() до первого True; по таймауту бросает AssertionError."""
    deadline = time.monotonic() + timeout
    attempt = 0

    while True:
        attempt += 1

        if check():
            logging.info("%s найдено в БД (попытка %d)", what, attempt)
            return

        if time.monotonic() >= deadline:
            raise AssertionError(
                f"{what} не найдено в БД за {timeout} с ({attempt} попыток)"
            )

        logging.info("%s ещё не в БД, повтор через %d с (попытка %d)", what, interval, attempt)
        time.sleep(interval)


def check_database(message=None, file_name=None) -> bool:
    if message is None and file_name is None:
        raise ValueError("Необходимо передать message или file_name")

    db = DatabaseReporter(DB_HOST, DB_PORT, DB_USER, DB_PASS, DB_NAME)
    try:
        db.connect()

        if message is not None:
            rows = db.fetch_messages(
                "SELECT conv_message_body FROM conv_messages "
                "WHERE conv_message_body LIKE %s LIMIT 300;",
                (f"%{message}%",),
            )
            if not db.message_exists(rows, message):
                logging.info("Сообщения ещё нет в БД: %s", message)
                return False

        if file_name is not None:
            rows = db.fetch_messages(
                "SELECT conv_file_fname FROM conv_files "
                "WHERE conv_file_fname = %s LIMIT 300;",
                (file_name,),
            )
            if not db.message_exists(rows, file_name):
                logging.info("Файла ещё нет в БД: %s", file_name)
                return False

        return True
    finally:
        db.close()


def close_app_until_gone(process_name, attempts=5, settle=5):
    """Убивает дерево процессов с корня; повторяет, пока приложение не перестанет возрождаться."""
    def find():
        return [
            p for p in psutil.process_iter(['pid', 'ppid', 'name'])
            if (p.info['name'] or '').lower() == process_name.lower()
        ]

    for attempt in range(1, attempts + 1):
        procs = find()

        if not procs:
            time.sleep(settle)
            if not find():
                logging.info("Процессы %s закрыты и не перезапускаются", process_name)
                return
            logging.warning("Приложение %s перезапустилось, повторяем", process_name)
            continue

        pids = {p.pid for p in procs}
        roots = [p for p in procs if p.info['ppid'] not in pids]

        logging.info("Попытка %d: корневых процессов %d, всего %d",
                     attempt, len(roots), len(procs))

        for p in roots:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)

        time.sleep(2)

    left = [(p.pid, p.info['name']) for p in find()]
    logging.error("Не удалось закрыть окончательно: %s", left)
    subprocess.run(["taskkill", "/F", "/T", "/IM", process_name], capture_output=True)


def write_install_error(reason):
    """Фиксирует ошибку установки в файле, чтобы Jenkins показал её в письме."""
    try:
        Path(TEAMS_INSTALL_ERROR_FILE).write_text(str(reason), encoding="utf-8")
    except Exception:
        logging.exception("Не удалось записать файл с ошибкой установки")


def clear_install_error():
    """Убирает файл с ошибкой от прошлого прогона."""
    try:
        Path(TEAMS_INSTALL_ERROR_FILE).unlink(missing_ok=True)
    except Exception:
        logging.exception("Не удалось удалить файл с ошибкой установки")


# ===================== FIXTURES =====================

def install_teams():
    """Скачивание, установка, поиск exe, сохранение версии (при ошибке бросает исключение)."""
    with screenshot_on_failure("teams_install"):
        if not DownloaderInstl(url, TEAMS_INSTALLER_PATH).attempt_download():
            pytest.fail("Загрузка не удалась")

        time.sleep(5)

        if not check_installer_exists(TEAMS_INSTALLER_PATH):
            pytest.fail(f"Установочный файл не найден: {TEAMS_INSTALLER_PATH}")

        installer = AppInstaller(
            installer_path=TEAMS_INSTALLER_PATH,
            install_args=install_args,
        )
        if not installer.install(timeout=300):
            pytest.fail(f"Установка {name_mess} завершилась с ошибкой")

        logging.info("Ожидание появления ms-teams.exe после установки...")
        exe_path = wait_until(find_teams_exe_windowsapps, timeout=60, interval=5)
        if not exe_path:
            pytest.fail("После установки ms-teams.exe не найден в WindowsApps")

        logging.info("%s успешно установлен: %s", name_mess, exe_path)

        FileVersionManager(exe_path, TEAMS_VERSION_FILE).process_version()

        time.sleep(15)   # Teams после установки запускается сам и инициализируется

    return exe_path


@pytest.fixture(scope="module")
def teams_installed():
    """Установка Teams.

    Если установка не удалась, но Teams уже стоит на машине, тесты идут дальше на нём,
    а причина ошибки записывается в файл (Jenkins покажет её в письме).
    Если приложения нет вообще, тестировать нечего: падаем с понятной причиной.
    """
    ReportFolder("C:/Reports/Desktop_mess/Teams").create_folder()
    clear_install_error()

    try:
        return install_teams()
    except (Exception, pytest.fail.Exception) as e:
        reason = f"{type(e).__name__}: {e}"
        logging.error("Установка %s не удалась: %s", name_mess, reason)
        write_install_error(reason)

        exe_path = find_teams_exe_windowsapps()
        if not exe_path:
            pytest.fail(
                f"Установка {name_mess} не удалась, и установленного приложения нет: {reason}"
            )

        logging.warning("Продолжаем тесты на ранее установленном %s: %s", name_mess, exe_path)
        try:
            FileVersionManager(exe_path, TEAMS_VERSION_FILE).process_version()
        except Exception:
            logging.exception("Не удалось обновить файл версии")
        return exe_path


@pytest.fixture(scope="module")
def teams_app(teams_installed):
    """Ожидание (или запуск) Teams и вывод окна на передний план; закрытие после тестов."""
    app = StartApp(teams_installed, process_name=TEAMS_PROCESS)
    try:
        with screenshot_on_failure("teams_start"):
            try:
                app.wait_process(timeout=30)
            except TimeoutError:
                logging.warning("Teams не запустился сам, запускаем вручную")
                app.start_chat()
                app.wait_process(timeout=30)

            app.wait_ready(timeout=90)
            app.focus()
        yield app
    finally:
        try:
            close_app_until_gone(TEAMS_PROCESS)
        except Exception:
            logging.exception("Не удалось корректно закрыть %s", TEAMS_PROCESS)


@pytest.fixture(scope="module")
def teams_chat(teams_app):
    """Открывает нужный чат один раз для всех тестов модуля."""
    with screenshot_on_failure("teams_open_chat"):
        teams_app.focus()
        time.sleep(1)
        open_chat(CONTACT_NAME)
        time.sleep(3)
    return teams_app


# ===================== ТЕСТЫ =====================

def test_send_message(teams_chat):
    with screenshot_on_failure("teams_message"):
        teams_chat.focus()
        Messages(message).run(3)
        time.sleep(3)
        wait_for_db_record(lambda: check_database(message=message), "сообщение")


def test_send_file(teams_chat):
    file_name = create_test_file(
        folder=r"C:\files\Desktop_mess",
        prefix="Teams_desk",
        extension=".pdf",
        size_bytes=1 * 616 * 716,
    )
    file_path = fr"C:\files\Desktop_mess\{file_name}"

    with screenshot_on_failure("teams_file"):
        teams_chat.focus()

        if not wait_and_click(ATTACH_BUTTON_IMAGE, timeout=15):
            pytest.fail(f"Кнопка вложения не найдена на экране ({ATTACH_BUTTON_IMAGE})")
        time.sleep(1)

        if not wait_and_click(UPLOAD_MENU_IMAGE, timeout=15):
            pytest.fail(f"Пункт загрузки файла не найден на экране ({UPLOAD_MENU_IMAGE})")
        time.sleep(1)

        # Диалог выбора файла: вставляем полный путь и подтверждаем
        paste_text(file_path)
        time.sleep(1.5)
        pyautogui.press('enter')   # закрывает диалог выбора файла
        time.sleep(5)
        if not wait_and_click(SEND_FILE_BUTTON, timeout=15):
            pytest.fail(f"Пункт загрузки файла не найден на экране ({SEND_FILE_BUTTON})")
        time.sleep(1)
        #teams_chat.focus()
        #time.sleep(0.5)
        #open_chat(CONTACT_NAME)
        #pyautogui.press('enter')   # подтверждение отправки в Teams
        #time.sleep(3)

        wait_for_db_record(lambda: check_database(file_name=file_name), "файл")


if __name__ == "__main__":
    pytest.main([__file__, "-v"])