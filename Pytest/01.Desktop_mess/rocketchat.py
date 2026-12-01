import logging
import os
import time
import sys
import pyautogui
import psutil
import random
import pygetwindow as gw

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


# Переменные БД (через ENV безопаснее)
DB_HOST = os.getenv("DB_HOST", "192.168.6.152")
DB_PORT = os.getenv("DB_PORT", "5432")
DB_USER = os.getenv("DB_USER", "test")
DB_PASS = os.getenv("DB_PASS", "123")
DB_NAME = os.getenv("DB_NAME", "test_qa")

DB_CHECK_TIMEOUT = 30 
DB_CHECK_INTERVAL = 2

url = 'https://releases.rocket.chat/desktop/latest/download'
ROCKETCHAT_INSTALLER_PATH = r"C:\Rocketchat.exe"
ROCKETCHAT_EXE_PATH = r'C:\Users\user01\AppData\Local\Programs\Rocket.Chat\Rocket.Chat.exe'
ROCKETCAHT_CHAT_URL = "rocketchat://room?host=open.rocket.chat&path=direct/aby.cho"
ROCKETCHAT_VERSION_FILE = r'C:\rocketchat_version.txt'
destination = ROCKETCHAT_INSTALLER_PATH
name_mess = 'Rocketchat_desk'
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

def check_installer_exists(installer_path):
    if not os.path.exists(installer_path):
        logging.error(f"Файл установщика не найден: {installer_path}")
        return False
    return True

def activate_mes_window(timeout=20):
    deadline = time.time() + timeout
    while time.time() < deadline:
        wins = [w for w in gw.getWindowsWithTitle("ROCKET") if w.visible]
        if wins:
            w = wins[0]
            try:
                if w.isMinimized:
                    w.restore()
                w.activate()
                return True
            except Exception:
                logging.debug("Не удалось активировать окно, повтор", exc_info=True)
        time.sleep(0.5)
    return False

def messages_rocketchat():
    logging.info(f"Начало автоматизации {name_mess}")

    time.sleep(1) 
    os.startfile(ROCKETCAHT_CHAT_URL)   
    time.sleep(10)
       
    if not activate_mes_window():
        raise RuntimeError("Окно мессенджера не найдено после открытия ссылки")
    
    message_sender = Messages(message)
    message_sender.run(3)

    logging.info("Сообщения отправлены")
    
def wait_and_click(image_path, timeout=15, confidence=0.8):
    start_time = time.time()

    while time.time() - start_time < timeout:
        location = pyautogui.locateCenterOnScreen(image_path, confidence=confidence)
        if location:
            pyautogui.click(location)
            logging.info(f"Элемент найден и нажат: {image_path}")
            return True

        time.sleep(0.5)

    logging.error(f"Элемент не найден за {timeout} секунд: {image_path}")
    return False  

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
        # 0. настройка логирования
        report = ReportFolder("C:/Reports/Desktop_mess/Rocketchat")
        folder_path = report.create_folder()

        # 1. Скачивание
        downloader = DownloaderInstl(url, destination)

        if not downloader.attempt_download():
            logging.critical("Загрузка не удалась. Остановка процесса.")
            return

        time.sleep(5)
        
        # 2. Установка      
        if check_installer_exists(ROCKETCHAT_INSTALLER_PATH):

            installer = AppInstaller(
                installer_path=ROCKETCHAT_INSTALLER_PATH,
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

            while not os.path.exists(ROCKETCHAT_EXE_PATH):
                elapsed = time.time() - start_time

                if elapsed >= timeout:
                    break

                time.sleep(interval)

            if os.path.exists(ROCKETCHAT_EXE_PATH):
                logging.info(f"{name_mess} успешно установлен: {ROCKETCHAT_EXE_PATH}")
            else:
                logging.error(f"После установки {name_mess}.exe не найден! Проверьте установщик или права доступа.")
                
                return

        else:
            logging.error(f"Установочный файл не найден: {ROCKETCHAT_INSTALLER_PATH}")
            return

        time.sleep(5)

        # 3. Версия
        if os.path.exists(ROCKETCHAT_EXE_PATH):
            version_manager = FileVersionManager(
                ROCKETCHAT_EXE_PATH,
                ROCKETCHAT_VERSION_FILE
            )
            version_manager.process_version()
        else:
            logging.error(f"{name_mess}.exe не найден после установки")
            return

        # 4. Запуск
        #rocketchat = StartApp(ROCKETCHAT_EXE_PATH, process_name="Rocket.Chat.exe")
        #rocketchat.run()

        #time.sleep(8)

        # 5. Отправка сообщений
        messages_rocketchat()

        # 6. Отправка файла
        if not wait_and_click('screens/rocketchat.png', timeout=15):
            return
        time.sleep(1)
        file_name = create_test_file(
                            folder=r"C:\files\Desktop_mess",
                            prefix="Telegram_desk",
                            extension=".pdf",
                            size_bytes= 1 * 416 * 716
                        )

        time.sleep(1)
        pyautogui.typewrite(fr'C:\files\Desktop_mess\{file_name}')
        time.sleep(1)
        pyautogui.press('enter')
        time.sleep(2)
        pyautogui.press('enter')
        time.sleep(2)   

        # 7. Проверка БД 
        wait_for_db_record(lambda: check_database(message, file_name), "сообщение и файл")
        
        ok = True

    except Exception:
        logging.exception("Критическая ошибка в процессе выполнения")
        raise

    finally:
        try:
            close_app_by_name("Rocket.Chat.exe")
        except Exception:
            logging.exception("Не удалось корректно закрыть Rocket.Chat.exe")
 
        if ok:
            logging.info("=== Автоматизация завершена успешно ===")
        else:
            logging.error("=== Автоматизация завершена с ошибкой ===")

if __name__ == "__main__":
    main()
