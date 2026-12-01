import logging
import os
import time
import sys
import pyautogui
import requests
import urllib.request
import yaml
import ssl
import threading
import psutil
import random

from pathlib import Path
from datetime import datetime

from PyQt5.QtWidgets import QApplication
from PyQt5.QtCore import QMimeData, QUrl

from DownloaderInstl import DownloaderInstl
from AppInstaller import AppInstaller
from FileVersionManager import FileVersionManager
from StartApp import StartApp
from Messages import Messages
from DatabaseReporter import DatabaseReporter
from ReportFolder import ReportFolder


# ===================== НАСТРОЙКИ =====================

ssl._create_default_https_context = ssl._create_unverified_context

# Переменные БД (через ENV безопаснее)
DB_HOST = os.getenv("DB_HOST", "192.168.6.152")
DB_PORT = os.getenv("DB_PORT", "5432")
DB_USER = os.getenv("DB_USER", "test")
DB_PASS = os.getenv("DB_PASS", "123")
DB_NAME = os.getenv("DB_NAME", "test_qa")

DB_CHECK_TIMEOUT = 30 
DB_CHECK_INTERVAL = 2 

SIGNAL_YAML_URL = "https://updates.signal.org/desktop/latest.yml"

def get_signal_download_url(arch="x64"):
    try:
        logging.info(f"Скачиваем latest.yml с {SIGNAL_YAML_URL}")
        with urllib.request.urlopen(SIGNAL_YAML_URL) as response:
            yaml_content = response.read().decode("utf-8")

        data = yaml.safe_load(yaml_content)

        # Ищем нужный файл по архитектуре
        for f in data.get("files", []):
            url = f.get("url")
            if arch in url:
                full_url = f"https://updates.signal.org/desktop/{url}"
                logging.info(f"Найден файл для {arch}: {full_url}")
                return full_url

        logging.error(f"Файл для архитектуры {arch} не найден")
        return None

    except Exception as e:
        logging.error(f"Ошибка при получении ссылки на Signal: {e}")
        return None

SIGNAL_YAML_URL = "https://updates.signal.org/desktop/latest.yml"
SIGNAL_INSTALLER_PATH = r"C:\Signal.exe"
SIGNAL_EXE_PATH = r'C:\Users\user01\AppData\Local\Programs\signal-desktop\Signal.exe'
SIGNAL_VERSION_FILE = r'C:\signal_version.txt'
destination = SIGNAL_INSTALLER_PATH
name_mess = 'Signal_desk'
install_args = ["/S"]
message = (f"This is test {name_mess}")

# ===================== ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ =====================
def create_test_file(
    folder: str,
    prefix: str = "TestFile",
    extension: str = ".txt",
    size_bytes: int = 1024
):
    Path(folder).mkdir(parents=True, exist_ok=True)

    filename = (
        f"{prefix}_"
        f"{datetime.now():%Y%m%d_%H%M%S}_"
        f"{random.randint(1000, 9999)}"
        f"{extension}"
    )

    file_path = Path(folder) / filename

    with file_path.open("wb") as f:
        f.write(os.urandom(size_bytes))

    return filename

def download_signal_from_yaml(yaml_url: str, path: str, arch: str = "x64", max_attempts: int = 5, initial_timeout: int = 30) -> bool:
    
    try:
        logging.info(f"Получаем YAML с {yaml_url}")
        yaml_text = requests.get(yaml_url).text
        doc = yaml.safe_load(yaml_text)

        # ищем файл под нужную архитектуру
        signal_url = None
        for f in doc.get("files", []):
            url_file = f.get("url")
            if arch in url_file:
                signal_url = f"https://updates.signal.org/desktop/{url_file}"
                sha512 = f.get("sha512", "")
                logging.info(f"Найден файл для {arch}: {signal_url}")
                logging.info(f"SHA512: {sha512}")
                break

        if not signal_url:
            logging.error(f"Файл для архитектуры {arch} не найден в YAML")
            return False

    except Exception as e:
        logging.critical(f"Не удалось получить ссылку на Signal: {e}")
        return False

    waiting_time = initial_timeout

    # функция скачивания с user-agent
    def download_file():
        opener = urllib.request.build_opener()
        opener.addheaders = [('User-agent', 'Mozilla/5.0')]
        urllib.request.install_opener(opener)
        urllib.request.urlretrieve(signal_url, path)

    for attempt in range(1, max_attempts + 1):
        # удаляем старый файл
        if os.path.exists(path):
            try:
                os.remove(path)
                logging.info(f"Удалён предыдущий файл {path}")
            except Exception as e:
                logging.warning(f"Не удалось удалить старый файл: {e}")

        t = threading.Thread(target=download_file)
        t.start()
        t.join(waiting_time)

        if t.is_alive():
            logging.warning(f"Попытка {attempt}: не удалось скачать за {waiting_time} секунд")
            waiting_time += 10
        elif os.path.exists(path) and os.path.getsize(path) > 0:
            logging.info(f"Попытка {attempt}: файл успешно скачан в {path}")
            return True
        else:
            logging.warning(f"Попытка {attempt}: файл скачан, но он пустой")
            time.sleep(2)

    logging.critical(f"Не удалось скачать {name_mess} после нескольких попыток")
    return False

def check_installer_exists(installer_path):
    if not os.path.exists(installer_path):
        logging.error(f"Файл установщика не найден: {installer_path}")
        return False
    return True

def paste_text(text: str):
    app = QApplication.instance() or QApplication(sys.argv)
    app.clipboard().setText(text)
    time.sleep(0.3)
    pyautogui.hotkey('ctrl', 'v')

def messages_signal():
    logging.info(f"Начало автоматизации {name_mess}")

    time.sleep(2)
    pyautogui.hotkey('ctrl', 'f')
    time.sleep(0.5)
    paste_text("Виктор Калдырь")
    time.sleep(1.5)
    pyautogui.press('enter')
    time.sleep(0.5)
    message_sender = Messages(message)
    message_sender.run(3)

    logging.info("Сообщения отправлены")
    
def copy_file_to_clipboard(file_path):
    if not os.path.isfile(file_path):
        raise ValueError(f"Файл не найден: {file_path}")

    app = QApplication.instance()
    if not app:
        app = QApplication(sys.argv)

    mime_data = QMimeData()
    file_url = QUrl.fromLocalFile(file_path)
    mime_data.setUrls([file_url])

    clipboard = app.clipboard()
    clipboard.setMimeData(mime_data)

    logging.info(f"Файл '{file_path}' скопирован в буфер обмена.")

def send_file(file_path):
    if not os.path.exists(file_path):
        logging.error(f"Файл для отправки не найден: {file_path}")
        return
    try:
        copy_file_to_clipboard(file_path)
        time.sleep(1)
        pyautogui.hotkey('ctrl', 'v')
        time.sleep(1)
        pyautogui.press('enter')
        logging.info(f"Файл '{file_path}' отправлен")
    except Exception:
        logging.exception(f"Ошибка при отправке файла '{file_path}'")


def wait_for_db_record(check, what, timeout=DB_CHECK_TIMEOUT, interval=DB_CHECK_INTERVAL):
    """
    Повторяет check() до первого True или до истечения timeout.
    По таймауту бросает AssertionError.
    """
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
 
        logging.info(
            "%s ещё не в БД, повтор через %d с (попытка %d)",
            what, interval, attempt
        )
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
                logging.info(f"Завершаем процесс {process_name} (PID {proc.pid})")
                proc.terminate()
                proc.wait(timeout=10)
                found = True
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue

    if not found:
        logging.info(f"Процесс {process_name} не найден.")


def main():
    logging.info("=== Запуск автоматизации ===")

    ok = False

    try:
         #0. Логирование
        report = ReportFolder("C:/Reports/Desktop_mess/Signal")
        folder_path = report.create_folder()
        
        # 1. Скачивание
        if download_signal_from_yaml(SIGNAL_YAML_URL, SIGNAL_INSTALLER_PATH):
            logging.info(f"{name_mess} готов к установке")
        else:
            logging.error(f"Не удалось скачать {name_mess}, остановка процесса")
            
        # 2. Установка
        if check_installer_exists(SIGNAL_INSTALLER_PATH):

            installer = AppInstaller(
                installer_path=SIGNAL_INSTALLER_PATH,
                install_args=install_args
            )

            success = installer.install(timeout=300)

            if not success:
                logging.critical(f"Установка {name_mess} завершилась с ошибкой. Остановка процесса.")
                return

            # -------- Проверка появления exe --------
            timeout = 60
            interval = 5
            elapsed = 0

            logging.info(f"Ожидание появления {name_mess}.exe после установки...")

            start_time = time.time()

            while not os.path.exists(SIGNAL_EXE_PATH):
                elapsed = time.time() - start_time

                if elapsed >= timeout:
                    break

                time.sleep(interval)

            if os.path.exists(SIGNAL_EXE_PATH):
                logging.info(f"{name_mess} успешно установлен: {SIGNAL_EXE_PATH}")
            else:
                logging.error(f"После установки {name_mess}.exe не найден! Проверьте установщик или права доступа.")
                
                return

        else:
            logging.error(f"Установочный файл не найден: {SIGNAL_INSTALLER_PATH}")
            return

        time.sleep(3)

        # 3. Версия
        if os.path.exists(SIGNAL_EXE_PATH):
            version_manager = FileVersionManager(
                SIGNAL_EXE_PATH,
                SIGNAL_VERSION_FILE
            )
            version_manager.process_version()
        else:
            logging.error(f"{name_mess}.exe не найден после установки")
            return

        # 4. Запуск
        signal = StartApp(SIGNAL_EXE_PATH, process_name="Signal.exe")
        signal.run()

        time.sleep(3)

        # 5. Отправка сообщений
        messages_signal()

        # 6. Отправка файла
        file_name = create_test_file(
                            folder=r"C:\files\Desktop_mess",
                            prefix="Signal_desk",
                            extension=".pdf",
                            size_bytes= 1 * 16 * 16
                        )
                
        FILE_TO_SEND = fr"C:\files\Desktop_mess\{file_name}"

        send_file(FILE_TO_SEND)            
        time.sleep(3)
        
        # 7. Проверка БД
        wait_for_db_record(lambda: check_database(message, file_name), "сообщение и файл")
        
        ok = True

    except Exception:
        logging.exception("Критическая ошибка в процессе выполнения")
        raise

    finally:
        try:
            close_app_by_name("Signal.exe")
        except Exception:
            logging.exception("Не удалось корректно закрыть Signal.exe")
 
        if ok:
            logging.info("=== Автоматизация завершена успешно ===")
        else:
            logging.error("=== Автоматизация завершена с ошибкой ===")


if __name__ == "__main__":
    main()
