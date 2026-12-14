import logging
import os
import random
import ssl
import subprocess
import sys
import threading
import time
import urllib.request
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

import psutil
import pyautogui
import pytest
import requests
import win32clipboard
import win32con
import yaml
from PyQt5.QtCore import QMimeData, QUrl
from PyQt5.QtWidgets import QApplication

from AppInstaller import AppInstaller
from DatabaseReporter import DatabaseReporter
from FileVersionManager import FileVersionManager
from Messages import Messages
from ReportFolder import ReportFolder
from StartApp import StartApp


# ===================== НАСТРОЙКИ =====================

# Как в исходном скрипте: отключает проверку SSL-сертификатов для urllib в этом процессе
ssl._create_default_https_context = ssl._create_unverified_context

DB_HOST = os.getenv("DB_HOST", "192.168.6.152")
DB_PORT = os.getenv("DB_PORT", "5432")
DB_USER = os.getenv("DB_USER", "test")
DB_PASS = os.getenv("DB_PASS", "123")
DB_NAME = os.getenv("DB_NAME", "test_qa")

DB_CHECK_TIMEOUT = 10
DB_CHECK_INTERVAL = 2

SIGNAL_YAML_URL = "https://updates.signal.org/desktop/latest.yml"
SIGNAL_INSTALLER_PATH = r"C:\Signal.exe"
SIGNAL_EXE_PATH = r'C:\Users\user01\AppData\Local\Programs\signal-desktop\Signal.exe'
SIGNAL_PROCESS = "Signal.exe"
SIGNAL_VERSION_FILE = r'C:\signal_version.txt'
# Сюда пишется причина, если установка не удалась (Jenkins читает файл и подсвечивает в письме)
SIGNAL_INSTALL_ERROR_FILE = r'C:\signal_install_error.txt'
CONTACT_NAME = "Виктор Калдырь"
destination = SIGNAL_INSTALLER_PATH
name_mess = 'Signal_desk'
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


def download_signal_from_yaml(yaml_url, path, arch="x64", max_attempts=5, initial_timeout=30):
    """Берёт ссылку на установщик из latest.yml и скачивает его с повторами."""
    try:
        logging.info("Получаем YAML с %s", yaml_url)
        response = requests.get(yaml_url, timeout=30)
        response.raise_for_status()
        doc = yaml.safe_load(response.text)

        signal_url = None
        for f in doc.get("files", []):
            url_file = f.get("url", "")
            if arch in url_file:
                signal_url = f"https://updates.signal.org/desktop/{url_file}"
                logging.info("Найден файл для %s: %s", arch, signal_url)
                logging.info("SHA512: %s", f.get("sha512", ""))
                break

        if not signal_url:
            logging.error("Файл для архитектуры %s не найден в YAML", arch)
            return False

    except Exception as e:
        logging.critical("Не удалось получить ссылку на Signal: %s", e)
        return False

    waiting_time = initial_timeout

    def download_file():
        opener = urllib.request.build_opener()
        opener.addheaders = [('User-agent', 'Mozilla/5.0')]
        urllib.request.install_opener(opener)
        urllib.request.urlretrieve(signal_url, path)

    for attempt in range(1, max_attempts + 1):
        if os.path.exists(path):
            try:
                os.remove(path)
                logging.info("Удалён предыдущий файл %s", path)
            except Exception as e:
                logging.warning("Не удалось удалить старый файл: %s", e)

        t = threading.Thread(target=download_file, daemon=True)
        t.start()
        t.join(waiting_time)

        if t.is_alive():
            logging.warning("Попытка %d: не удалось скачать за %d секунд", attempt, waiting_time)
            waiting_time += 10
        elif os.path.exists(path) and os.path.getsize(path) > 0:
            logging.info("Попытка %d: файл успешно скачан в %s", attempt, path)
            return True
        else:
            logging.warning("Попытка %d: файл скачан, но он пустой", attempt)
            time.sleep(2)

    logging.critical("Не удалось скачать %s после нескольких попыток", name_mess)
    return False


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
    pyautogui.hotkey('ctrl', 'f')
    time.sleep(0.5)
    paste_text(contact_name)
    time.sleep(1.5)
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
        Path(SIGNAL_INSTALL_ERROR_FILE).write_text(str(reason), encoding="utf-8")
    except Exception:
        logging.exception("Не удалось записать файл с ошибкой установки")


def clear_install_error():
    """Убирает файл с ошибкой от прошлого прогона."""
    try:
        Path(SIGNAL_INSTALL_ERROR_FILE).unlink(missing_ok=True)
    except Exception:
        logging.exception("Не удалось удалить файл с ошибкой установки")


# ===================== FIXTURES =====================

def install_signal():
    """Скачивание, установка, проверка exe, сохранение версии (при ошибке бросает исключение)."""
    with screenshot_on_failure("signal_install"):
        if not download_signal_from_yaml(SIGNAL_YAML_URL, SIGNAL_INSTALLER_PATH):
            pytest.fail(f"Не удалось скачать {name_mess}")

        if not check_installer_exists(SIGNAL_INSTALLER_PATH):
            pytest.fail(f"Установочный файл не найден: {SIGNAL_INSTALLER_PATH}")

        installer = AppInstaller(
            installer_path=SIGNAL_INSTALLER_PATH,
            install_args=install_args,
        )
        if not installer.install(timeout=300):
            pytest.fail(f"Установка {name_mess} завершилась с ошибкой")

        logging.info("Ожидание появления %s.exe после установки...", name_mess)
        if not wait_for_file(SIGNAL_EXE_PATH, timeout=60):
            pytest.fail(
                f"После установки {name_mess}.exe не найден: {SIGNAL_EXE_PATH}"
            )

        time.sleep(3)

        FileVersionManager(SIGNAL_EXE_PATH, SIGNAL_VERSION_FILE).process_version()


@pytest.fixture(scope="module")
def signal_installed():
    """Установка Signal.

    Если установка не удалась, но приложение уже стоит на машине, тесты идут дальше на нём,
    а причина ошибки записывается в файл (Jenkins покажет её в письме).
    Если приложения нет вообще, тестировать нечего: падаем с понятной причиной.
    """
    ReportFolder("C:/Reports/Desktop_mess/Signal").create_folder()
    clear_install_error()

    try:
        install_signal()
    except (Exception, pytest.fail.Exception) as e:
        reason = f"{type(e).__name__}: {e}"
        logging.error("Установка %s не удалась: %s", name_mess, reason)
        write_install_error(reason)

        if not os.path.exists(SIGNAL_EXE_PATH):
            pytest.fail(
                f"Установка {name_mess} не удалась, и установленного приложения нет: {reason}"
            )

        logging.warning("Продолжаем тесты на ранее установленном %s", name_mess)
        try:
            FileVersionManager(SIGNAL_EXE_PATH, SIGNAL_VERSION_FILE).process_version()
        except Exception:
            logging.exception("Не удалось обновить файл версии")

    return SIGNAL_EXE_PATH


@pytest.fixture(scope="module")
def signal_app(signal_installed):
    """Запуск Signal; закрытие после всех тестов модуля."""
    app = StartApp(signal_installed, process_name=SIGNAL_PROCESS)
    try:
        with screenshot_on_failure("signal_start"):
            app.run()
            time.sleep(3)
        yield app
    finally:
        try:
            close_app_until_gone(SIGNAL_PROCESS)
        except Exception:
            logging.exception("Не удалось корректно закрыть %s", SIGNAL_PROCESS)


@pytest.fixture(scope="module")
def signal_chat(signal_app):
    """Открывает нужный чат один раз для всех тестов модуля."""
    with screenshot_on_failure("signal_open_chat"):
        signal_app.focus()
        open_chat(CONTACT_NAME)
        time.sleep(3)
    return signal_app


# ===================== ТЕСТЫ =====================

def test_send_message(signal_chat):
    with screenshot_on_failure("signal_message"):
        signal_chat.focus()
        Messages(message).run(3)
        time.sleep(3)
        wait_for_db_record(lambda: check_database(message=message), "сообщение")


def test_send_file(signal_chat):
    file_name = create_test_file(
        folder=r"C:\files\Desktop_mess",
        prefix="Signal_desk",
        extension=".pdf",
        size_bytes=1 * 16 * 16,
    )
    file_path = fr"C:\files\Desktop_mess\{file_name}"

    with screenshot_on_failure("signal_file"):
        signal_chat.focus()
        send_file(file_path)
        time.sleep(3)
        wait_for_db_record(lambda: check_database(file_name=file_name), "файл")


if __name__ == "__main__":
    pytest.main([__file__, "-v"])