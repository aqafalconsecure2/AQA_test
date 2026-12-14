import logging
import os
import random
import sys
import time
import subprocess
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
from MtsLinkClient import MtsLinkClient
from ReportFolder import ReportFolder


# ===================== НАСТРОЙКИ =====================

DB_HOST = os.getenv("DB_HOST", "192.168.6.152")
DB_PORT = os.getenv("DB_PORT", "5432")
DB_USER = os.getenv("DB_USER", "test")
DB_PASS = os.getenv("DB_PASS", "123")
DB_NAME = os.getenv("DB_NAME", "test_qa")

DB_CHECK_TIMEOUT = 10
DB_CHECK_INTERVAL = 2

url = 'https://apps.webinar.ru/weteams/linkchats-desktop.exe?ubtcuid=37682741-c357-427a-a579-ef6c00b6986a&currentURL=https%3A%2F%2Fmts-link.ru%2Fapplication%2F&referrerURL='
MTS_INSTALLER_PATH = r"C:\Mts.exe"
MTS_EXE_PATH = r"C:\Users\user01\AppData\Local\Programs\desktop\МТС Линк.exe"
MTS_PROCESS = "МТС Линк.exe"
DIALOG_URL = "https://my.mts-link.ru/chats/dialog/1f138b6a-339f-64a9-af90-346a718c81d5"
MTS_VERSION_FILE = r'C:\mts_version.txt'
# Сюда пишется причина, если установка не удалась (Jenkins читает файл и подсвечивает в письме)
MTS_INSTALL_ERROR_FILE = r'C:\mts_install_error.txt'
destination = MTS_INSTALLER_PATH
name_mess = 'Mts_desk'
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
            # Ждём и проверяем, что приложение не поднялось заново
            time.sleep(settle)
            if not find():
                logging.info("Процессы %s закрыты и не перезапускаются", process_name)
                return
            logging.warning("Приложение %s перезапустилось, повторяем", process_name)
            continue

        pids = {p.pid for p in procs}
        roots = [p for p in procs if p.info['ppid'] not in pids]  # у корня родитель не из этого набора

        logging.info("Попытка %d: корневых процессов %d, всего %d",
                     attempt, len(roots), len(procs))

        for p in roots:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(p.pid)],
                capture_output=True,
            )

        time.sleep(2)

    left = [(p.pid, p.info['name']) for p in find()]
    logging.error("Не удалось закрыть окончательно: %s", left)
    subprocess.run(["taskkill", "/F", "/T", "/IM", process_name], capture_output=True)


def write_install_error(reason):
    """Фиксирует ошибку установки в файле, чтобы Jenkins показал её в письме."""
    try:
        Path(MTS_INSTALL_ERROR_FILE).write_text(str(reason), encoding="utf-8")
    except Exception:
        logging.exception("Не удалось записать файл с ошибкой установки")


def clear_install_error():
    """Убирает файл с ошибкой от прошлого прогона."""
    try:
        Path(MTS_INSTALL_ERROR_FILE).unlink(missing_ok=True)
    except Exception:
        logging.exception("Не удалось удалить файл с ошибкой установки")


# ===================== FIXTURES =====================

def install_mts():
    """Скачивание, установка, проверка exe, сохранение версии (при ошибке бросает исключение)."""
    with screenshot_on_failure("mts_install"):
        if not DownloaderInstl(url, destination).attempt_download():
            pytest.fail("Загрузка не удалась")

        time.sleep(5)

        if not check_installer_exists(MTS_INSTALLER_PATH):
            pytest.fail(f"Установочный файл не найден: {MTS_INSTALLER_PATH}")

        installer = AppInstaller(
            installer_path=MTS_INSTALLER_PATH,
            install_args=install_args,
        )
        if not installer.install(timeout=300):
            pytest.fail(f"Установка {name_mess} завершилась с ошибкой")

        logging.info("Ожидание появления %s.exe после установки...", name_mess)
        if not wait_for_file(MTS_EXE_PATH, timeout=60):
            pytest.fail(
                f"После установки {name_mess}.exe не найден: {MTS_EXE_PATH}"
            )

        time.sleep(3)

        FileVersionManager(MTS_EXE_PATH, MTS_VERSION_FILE).process_version()


@pytest.fixture(scope="module")
def mts_installed():
    """Установка МТС Линк.

    Если установка не удалась, но приложение уже стоит на машине, тесты идут дальше на нём,
    а причина ошибки записывается в файл (Jenkins покажет её в письме).
    Если приложения нет вообще, тестировать нечего: падаем с понятной причиной.
    """
    ReportFolder("C:/Reports/Desktop_mess/Mts").create_folder()
    clear_install_error()

    try:
        install_mts()
    except (Exception, pytest.fail.Exception) as e:
        reason = f"{type(e).__name__}: {e}"
        logging.error("Установка %s не удалась: %s", name_mess, reason)
        write_install_error(reason)

        if not os.path.exists(MTS_EXE_PATH):
            pytest.fail(
                f"Установка {name_mess} не удалась, и установленного приложения нет: {reason}"
            )

        logging.warning("Продолжаем тесты на ранее установленном %s", name_mess)
        try:
            FileVersionManager(MTS_EXE_PATH, MTS_VERSION_FILE).process_version()
        except Exception:
            logging.exception("Не удалось обновить файл версии")

    return MTS_EXE_PATH


@pytest.fixture(scope="module")
def mts_dialog(mts_installed):
    """Запуск клиента, вход и открытие диалога; закрытие приложения после тестов модуля."""
    client = MtsLinkClient(mts_installed)
    try:
        with screenshot_on_failure("mts_start"):
            client.start()
            time.sleep(10)
            client.connect()
            client.open_dialog(DIALOG_URL)
            client.stop()
            time.sleep(10)
        yield client
    finally:
        try:
            close_app_until_gone(MTS_PROCESS)
        except Exception:
            logging.exception("Не удалось корректно закрыть %s", MTS_PROCESS)


# ===================== ТЕСТЫ =====================

def test_send_message(mts_dialog):
    with screenshot_on_failure("mts_message"):
        Messages(message).run(5)
        time.sleep(3)
        wait_for_db_record(lambda: check_database(message=message), "сообщение")


def test_send_file(mts_dialog):
    file_name = create_test_file(
        folder=r"C:\files\Desktop_mess",
        prefix="Mts_desk",
        extension=".pdf",
        size_bytes=1 * 416 * 816,
    )
    file_path = fr"C:\files\Desktop_mess\{file_name}"

    with screenshot_on_failure("mts_file"):
        send_file(file_path)
        time.sleep(3)
        wait_for_db_record(lambda: check_database(file_name=file_name), "файл")


if __name__ == "__main__":
    pytest.main([__file__, "-v"])