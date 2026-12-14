import logging
import os
import random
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
from TelemostClient import TelemostClient


# ===================== НАСТРОЙКИ =====================

DB_HOST = os.getenv("DB_HOST", "192.168.6.152")
DB_PORT = os.getenv("DB_PORT", "5432")
DB_USER = os.getenv("DB_USER", "test")
DB_PASS = os.getenv("DB_PASS", "123")
DB_NAME = os.getenv("DB_NAME", "test_qa")

DB_CHECK_TIMEOUT = 10
DB_CHECK_INTERVAL = 2

url = 'https://webdav.yandex.ru/share/dist/YTelemostSetup.msi'
YAMESS_INSTALLER_PATH = r"C:\YaTelemost.msi"
YAMESS_EXE_PATH = r'C:\Program Files\Yandex\YandexTelemost\YandexTelemost.exe'
YAMESS_VERSION_FILE = r'C:\yatelemost_version.txt'
# Сюда пишется причина, если установка не удалась (Jenkins читает файл и подсвечивает в письме)
YAMESS_INSTALL_ERROR_FILE = r'C:\yatelemost_install_error.txt'
YAMESS_PROCESS = "YandexTelemost.exe"
destination = YAMESS_INSTALLER_PATH
name_mess = 'YandexTelemost'
install_args = ""
CHAT_NAME = "Miyamoto Musashi"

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


def close_app_by_name(process_name):
    found = False

    for proc in psutil.process_iter(['pid', 'name']):
        try:
            if proc.info['name'] and proc.info['name'].lower() == process_name.lower():
                logging.info("Завершаем процесс %s (PID %s)", process_name, proc.pid)
                proc.terminate()
                proc.wait(timeout=10)
                found = True
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue

    if not found:
        logging.info("Процесс %s не найден.", process_name)


def write_install_error(reason):
    """Фиксирует ошибку установки в файле, чтобы Jenkins показал её в письме."""
    try:
        Path(YAMESS_INSTALL_ERROR_FILE).write_text(str(reason), encoding="utf-8")
    except Exception:
        logging.exception("Не удалось записать файл с ошибкой установки")


def clear_install_error():
    """Убирает файл с ошибкой от прошлого прогона."""
    try:
        Path(YAMESS_INSTALL_ERROR_FILE).unlink(missing_ok=True)
    except Exception:
        logging.exception("Не удалось удалить файл с ошибкой установки")


# ===================== FIXTURES =====================

def install_yamess():
    """Скачивание, установка, проверка exe, сохранение версии (при ошибке бросает исключение)."""
    with screenshot_on_failure("yamess_install"):
        if not DownloaderInstl(url, destination).attempt_download():
            pytest.fail("Загрузка не удалась")

        time.sleep(5)

        if not check_installer_exists(YAMESS_INSTALLER_PATH):
            pytest.fail(f"Установочный файл не найден: {YAMESS_INSTALLER_PATH}")


        time.sleep(3)

        FileVersionManager(YAMESS_EXE_PATH, YAMESS_VERSION_FILE).process_version()


@pytest.fixture(scope="module")
def yamess_installed():
    """Установка Яндекс Телемоста.

    Если установка не удалась, но приложение уже стоит на машине, тесты идут дальше на нём,
    а причина ошибки записывается в файл (Jenkins покажет её в письме).
    Если приложения нет вообще, тестировать нечего: падаем с понятной причиной.
    """
    ReportFolder("C:/Reports/Desktop_mess/YandexTelemost").create_folder()
    clear_install_error()

    try:
        install_yamess()
    except (Exception, pytest.fail.Exception) as e:
        reason = f"{type(e).__name__}: {e}"
        logging.error("Установка %s не удалась: %s", name_mess, reason)
        write_install_error(reason)

        if not os.path.exists(YAMESS_EXE_PATH):
            pytest.fail(
                f"Установка {name_mess} не удалась, и установленного приложения нет: {reason}"
            )

        logging.warning("Продолжаем тесты на ранее установленном %s", name_mess)
        try:
            FileVersionManager(YAMESS_EXE_PATH, YAMESS_VERSION_FILE).process_version()
        except Exception:
            logging.exception("Не удалось обновить файл версии")

    return YAMESS_EXE_PATH


@pytest.fixture(scope="module")
def yamess_chat(yamess_installed):
    """Запуск клиента, вход и открытие чата; закрытие приложения после тестов модуля."""
    client = TelemostClient()
    try:
        with screenshot_on_failure("yamess_start"):
            client.start()
            time.sleep(10)
            client.connect()
            client.open_chat(CHAT_NAME)
            client.close()
            time.sleep(3)
        yield client
    finally:
        try:
            close_app_by_name(YAMESS_PROCESS)
        except Exception:
            logging.exception("Не удалось корректно закрыть %s", YAMESS_PROCESS)


# ===================== ТЕСТЫ =====================

def test_send_message(yamess_chat):
    with screenshot_on_failure("yamess_message"):
        Messages(message).run(5)
        time.sleep(3)
        wait_for_db_record(lambda: check_database(message=message), "сообщение")


def test_send_file(yamess_chat):
    file_name = create_test_file(
        folder=r"C:\files\Desktop_mess",
        prefix="YaTelemost_desk",
        extension=".txt",
        size_bytes=1 * 616 * 816,
    )
    file_path = fr"C:\files\Desktop_mess\{file_name}"

    with screenshot_on_failure("yamess_file"):
        send_file(file_path)
        time.sleep(3)
        wait_for_db_record(lambda: check_database(file_name=file_name), "файл")


if __name__ == "__main__":
    pytest.main([__file__, "-v"])