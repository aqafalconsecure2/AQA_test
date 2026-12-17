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
from PyQt5.QtCore import QMimeData, QUrl
from PyQt5.QtWidgets import QApplication

from DatabaseReporter import DatabaseReporter
from FileVersionManager import FileVersionManager
from Messages import Messages
from ReportFolder import ReportFolder
from StartApp import StartApp
from WhatsAppUpdater import WhatsAppUpdater


# ===================== НАСТРОЙКИ =====================

DB_HOST = os.getenv("DB_HOST", "192.168.6.152")
DB_PORT = os.getenv("DB_PORT", "5432")
DB_USER = os.getenv("DB_USER", "test")
DB_PASS = os.getenv("DB_PASS", "123")
DB_NAME = os.getenv("DB_NAME", "test_qa")

DB_CHECK_TIMEOUT = 10
DB_CHECK_INTERVAL = 2

WHATSAPP_VERSION_FILE = r'C:\whatsapp_version.txt'
# Сюда пишется причина, если установка не удалась (Jenkins читает файл и подсвечивает в письме)
WHATSAPP_INSTALL_ERROR_FILE = r'C:\whatsapp_install_error.txt'
WHATSAPP_PROCESS = "WhatsApp.Root.exe"
CONTACT = "Олег Оболдуев"
name_mess = 'Whatsapp_desk'

# Идентификатор Store-приложения. Определяется на лету через Get-StartApps,
# это значение - запасное (стандартное для WhatsApp из Microsoft Store)
WHATSAPP_AUMID_FALLBACK = r"5319275A.WhatsAppDesktop_cv1g1gvanyjgm!App"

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


def find_whatsapp_exe_windowsapps():
    """Путь к WhatsApp.Root.exe в WindowsApps (меняется с версией, может быть недоступен)."""
    base_path = r"C:\Program Files\WindowsApps"
    pattern = os.path.join(base_path, "*WhatsAppDesktop_*", "WhatsApp.Root.exe")

    try:
        matches = glob.glob(pattern)
    except OSError:
        logging.warning("Нет доступа к %s", base_path, exc_info=True)
        return None

    if matches:
        logging.info("WhatsApp.Root.exe найден: %s", matches[0])
        return matches[0]

    logging.warning("WhatsApp.Root.exe в WindowsApps не найден")
    return None


def find_whatsapp_aumid():
    """AppUserModelID Store-приложения WhatsApp (нужен для запуска через shell:AppsFolder)."""
    try:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "Get-StartApps | Where-Object { $_.Name -like '*WhatsApp*' } "
             "| Select-Object -ExpandProperty AppID"],
            capture_output=True, text=True, timeout=60,
        )
        for line in result.stdout.splitlines():
            if line.strip():
                logging.info("AUMID WhatsApp: %s", line.strip())
                return line.strip()
    except Exception:
        logging.exception("Не удалось определить AUMID через Get-StartApps")

    logging.warning("Используем запасной AUMID: %s", WHATSAPP_AUMID_FALLBACK)
    return WHATSAPP_AUMID_FALLBACK


def whatsapp_in_start_menu():
    """True, если Store-приложение WhatsApp зарегистрировано в системе (есть в Get-StartApps).

    В отличие от find_whatsapp_aumid() не подставляет запасное значение, поэтому
    годится для проверки «приложение действительно установлено».
    """
    try:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "Get-StartApps | Where-Object { $_.Name -like '*WhatsApp*' } "
             "| Select-Object -ExpandProperty AppID"],
            capture_output=True, text=True, timeout=60,
        )
        return any(line.strip() for line in result.stdout.splitlines())
    except Exception:
        logging.exception("Не удалось проверить наличие WhatsApp через Get-StartApps")
        return False


def write_install_error(reason):
    """Фиксирует ошибку установки в файле, чтобы Jenkins показал её в письме."""
    try:
        Path(WHATSAPP_INSTALL_ERROR_FILE).write_text(str(reason), encoding="utf-8")
    except Exception:
        logging.exception("Не удалось записать файл с ошибкой установки")


def clear_install_error():
    """Убирает файл с ошибкой от прошлого прогона."""
    try:
        Path(WHATSAPP_INSTALL_ERROR_FILE).unlink(missing_ok=True)
    except Exception:
        logging.exception("Не удалось удалить файл с ошибкой установки")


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


def open_chat(contact):
    logging.info("Открываем чат: %s", contact)
    time.sleep(2)
    pyautogui.hotkey('ctrl', 'f')
    time.sleep(1)
    paste_text(contact)
    time.sleep(1)
    pyautogui.press('enter')
    time.sleep(0.5)


def copy_file_to_clipboard(file_path):
    if not os.path.isfile(file_path):
        raise ValueError(f"Файл не найден: {file_path}")

    app = QApplication.instance()
    if not app:
        app = QApplication(sys.argv)

    mime_data = QMimeData()
    mime_data.setUrls([QUrl.fromLocalFile(file_path)])
    app.clipboard().setMimeData(mime_data)

    logging.info("Файл '%s' скопирован в буфер обмена.", file_path)


def send_file(file_path):
    if not os.path.isfile(file_path):
        raise FileNotFoundError(f"Файл для отправки не найден: {file_path}")

    copy_file_to_clipboard(file_path)

    time.sleep(1)
    pyautogui.hotkey('ctrl', 'v')
    time.sleep(5)
    pyautogui.press('enter')

    logging.info("Файл отправлен: %s", file_path)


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
    """Возвращает True/False (в исходнике функция бросала исключение, поэтому ожидания не было)."""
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


# ===================== FIXTURES =====================

def install_whatsapp():
    """Установка/обновление через winget (WhatsAppUpdater), сохранение версии, если доступен exe.

    При ошибке бросает исключение.
    """
    with screenshot_on_failure("whatsapp_install"):
        logging.info("=== Установка/обновление %s через winget ===", name_mess)
        try:
            result = WhatsAppUpdater().update()
        except Exception as exc:
            logging.exception("Ошибка установки/обновления")
            pytest.fail(f"Установка/обновление {name_mess} не удалось: {exc}")

        if result.updated:
            logging.info("%s обновлён: %s -> %s",
                         name_mess, result.version_before, result.version_after)
        else:
            logging.info("%s без изменений, версия %s", name_mess, result.version_after)

        exe_path = find_whatsapp_exe_windowsapps()
        if exe_path:
            FileVersionManager(exe_path, WHATSAPP_VERSION_FILE).process_version()
        else:
            logging.warning(
                "FileVersionManager пропущен: exe недоступен. Версия пакета: %s",
                result.version_after,
            )

    return exe_path


@pytest.fixture(scope="module")
def whatsapp_installed():
    """Установка/обновление WhatsApp.

    Если установка не удалась, но WhatsApp уже есть в системе, тесты идут дальше на нём,
    а причина ошибки записывается в файл (Jenkins покажет её в письме).
    Если приложения нет вообще, тестировать нечего: падаем с понятной причиной.
    """
    ReportFolder("C:/Reports/Desktop_mess/WhatsApp").create_folder()
    clear_install_error()

    try:
        return install_whatsapp()
    except (Exception, pytest.fail.Exception) as e:
        reason = f"{type(e).__name__}: {e}"
        logging.error("Установка %s не удалась: %s", name_mess, reason)
        write_install_error(reason)

        exe_path = find_whatsapp_exe_windowsapps()
        if not exe_path and not whatsapp_in_start_menu():
            pytest.fail(
                f"Установка {name_mess} не удалась, и установленного приложения нет: {reason}"
            )

        logging.warning("Продолжаем тесты на ранее установленном %s", name_mess)
        if exe_path:
            try:
                FileVersionManager(exe_path, WHATSAPP_VERSION_FILE).process_version()
            except Exception:
                logging.exception("Не удалось обновить файл версии")
        # exe может быть None: приложение всё равно запустится через shell:AppsFolder
        return exe_path


@pytest.fixture(scope="module")
def whatsapp_app(whatsapp_installed):
    """
    Запуск WhatsApp через shell:AppsFolder (Store-приложение нельзя надёжно запустить
    прямо из WindowsApps), ожидание окна и фокус; закрытие после всех тестов модуля.
    """
    aumid = find_whatsapp_aumid()
    app = StartApp(
        whatsapp_installed,                      # может быть None - запуск идёт через launch
        process_name=WHATSAPP_PROCESS,
        launch=f"shell:AppsFolder\\{aumid}",
    )
    try:
        with screenshot_on_failure("whatsapp_start"):
            app.run(timeout=90, process_timeout=60)
            time.sleep(5)
        yield app
    finally:
        try:
            close_app_until_gone(WHATSAPP_PROCESS)
        except Exception:
            logging.exception("Не удалось корректно закрыть %s", WHATSAPP_PROCESS)


@pytest.fixture(scope="module")
def whatsapp_chat(whatsapp_app):
    """Открывает нужный чат один раз для всех тестов модуля."""
    with screenshot_on_failure("whatsapp_open_chat"):
        whatsapp_app.focus()
        time.sleep(5)
        whatsapp_app.click_inside(0.65, 0.5)   # передаём клавиатурный фокус внутрь страницы
        open_chat(CONTACT)
        time.sleep(3)
    return whatsapp_app

# ===================== ТЕСТЫ =====================

def test_send_message(whatsapp_chat):
    with screenshot_on_failure("whatsapp_message"):
        whatsapp_chat.focus()
        #time.sleep(10)
        Messages(message).run(3)
        time.sleep(3)
        wait_for_db_record(lambda: check_database(message=message), "сообщение")


def test_send_file(whatsapp_chat):
    file_name = create_test_file(
        folder=r"C:\files\Desktop_mess",
        prefix="Whatsapp_desk",
        extension=".pdf",
        size_bytes=1 * 160 * 126,
    )
    file_path = fr"C:\files\Desktop_mess\{file_name}"

    with screenshot_on_failure("whatsapp_file"):
        whatsapp_chat.focus()
        send_file(file_path)
        time.sleep(3)
        wait_for_db_record(lambda: check_database(file_name=file_name), "файл")


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
