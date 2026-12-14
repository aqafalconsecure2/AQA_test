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
from PyQt5.QtCore import QMimeData, QUrl
from PyQt5.QtWidgets import QApplication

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

url = 'https://download.cdn.viber.com/desktop/windows/ViberSetup.exe'
VIBER_INSTALLER_PATH = r"C:\Viber.exe"
VIBER_EXE_PATH = r'C:\Users\user01\AppData\Local\Viber\Viber.exe'
VIBER_PROCESS = "Viber.exe"
VIBER_VERSION_FILE = r'C:\viber_version.txt'
# Сюда пишется причина, если установка не удалась (Jenkins читает файл и подсвечивает в письме)
VIBER_INSTALL_ERROR_FILE = r'C:\viber_install_error.txt'
VIBER_CHAT_URL = "viber://chat?number=%2B375298278341"
destination = VIBER_INSTALLER_PATH
name_mess = 'Viber'
install_args = ["/S"]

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


def wait_for_file(path, timeout=60, interval=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if os.path.exists(path):
            return True
        time.sleep(interval)
    return os.path.exists(path)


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


def write_install_error(reason):
    """Фиксирует ошибку установки в файле, чтобы Jenkins показал её в письме."""
    try:
        Path(VIBER_INSTALL_ERROR_FILE).write_text(str(reason), encoding="utf-8")
    except Exception:
        logging.exception("Не удалось записать файл с ошибкой установки")


def clear_install_error():
    """Убирает файл с ошибкой от прошлого прогона."""
    try:
        Path(VIBER_INSTALL_ERROR_FILE).unlink(missing_ok=True)
    except Exception:
        logging.exception("Не удалось удалить файл с ошибкой установки")


# ===================== FIXTURES =====================

def install_viber():
    """Скачивание, установка, проверка exe, сохранение версии (при ошибке бросает исключение)."""
    with screenshot_on_failure("viber_install"):
        if not DownloaderInstl(url, destination).attempt_download():
            pytest.fail("Загрузка не удалась")

        time.sleep(5)

        if not check_installer_exists(VIBER_INSTALLER_PATH):
            pytest.fail(f"Установочный файл не найден: {VIBER_INSTALLER_PATH}")

        installer = AppInstaller(
            installer_path=VIBER_INSTALLER_PATH,
            install_args=install_args,
            success_codes=(0, 3010, 100),
            wait_idle=True,
        )
        if not installer.install(timeout=300):
            pytest.fail(f"Установка {name_mess} завершилась с ошибкой")

        logging.info("Ожидание появления %s.exe после установки...", name_mess)
        if not wait_for_file(VIBER_EXE_PATH, timeout=60):
            pytest.fail(
                f"После установки {name_mess}.exe не найден: {VIBER_EXE_PATH}"
            )

        time.sleep(5)

        FileVersionManager(VIBER_EXE_PATH, VIBER_VERSION_FILE).process_version()


@pytest.fixture(scope="module")
def viber_installed():
    """Установка Viber.

    Если установка не удалась, но Viber уже стоит на машине, тесты идут дальше на нём,
    а причина ошибки записывается в файл (Jenkins покажет её в письме).
    Если приложения нет вообще, тестировать нечего: падаем с понятной причиной.
    """
    ReportFolder("C:/Reports/Desktop_mess/Viber").create_folder()
    clear_install_error()

    try:
        install_viber()
    except (Exception, pytest.fail.Exception) as e:
        reason = f"{type(e).__name__}: {e}"
        logging.error("Установка %s не удалась: %s", name_mess, reason)
        write_install_error(reason)

        if not os.path.exists(VIBER_EXE_PATH):
            pytest.fail(
                f"Установка {name_mess} не удалась, и установленного приложения нет: {reason}"
            )

        logging.warning("Продолжаем тесты на ранее установленном %s", name_mess)
        try:
            FileVersionManager(VIBER_EXE_PATH, VIBER_VERSION_FILE).process_version()
        except Exception:
            logging.exception("Не удалось обновить файл версии")

    return VIBER_EXE_PATH


@pytest.fixture(scope="module")
def viber_app(viber_installed):
    """Запуск Viber; закрытие после всех тестов модуля."""
    app = StartApp(viber_installed, process_name=VIBER_PROCESS)
    try:
        with screenshot_on_failure("viber_start"):
            app.run()
            time.sleep(15)
        yield app
    finally:
        try:
            close_app_until_gone(VIBER_PROCESS)
        except Exception:
            logging.exception("Не удалось корректно закрыть %s", VIBER_PROCESS)


@pytest.fixture(scope="module")
def viber_chat(viber_app):
    """Открывает нужный чат по ссылке viber:// один раз для всех тестов модуля."""
    with screenshot_on_failure("viber_open_chat"):
        logging.info("Открываем чат: %s", VIBER_CHAT_URL)
        time.sleep(1)
        os.startfile(VIBER_CHAT_URL)
        time.sleep(10)

        # Окно могло обновиться после открытия ссылки: находим заново и выводим на передний план
        viber_app.wait_ready(timeout=30)
        viber_app.focus()
    return viber_app


# ===================== ТЕСТЫ =====================

def test_send_message(viber_chat):
    with screenshot_on_failure("viber_message"):
        viber_chat.focus()
        Messages(message).run(3)
        time.sleep(3)
        wait_for_db_record(lambda: check_database(message=message), "сообщение")


def test_send_file(viber_chat):
    file_name = create_test_file(
        folder=r"C:\files\Desktop_mess",
        prefix="Viber_desk",
        extension=".pdf",
        size_bytes=1 * 160 * 126,
    )
    file_path = fr"C:\files\Desktop_mess\{file_name}"

    with screenshot_on_failure("viber_file"):
        viber_chat.focus()
        send_file(file_path)
        time.sleep(3)
        wait_for_db_record(lambda: check_database(file_name=file_name), "файл")


if __name__ == "__main__":
    pytest.main([__file__, "-v"])