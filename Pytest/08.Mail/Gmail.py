import logging
import os
import random
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

import pyautogui
import pytest
from selenium import webdriver
from selenium.common.exceptions import (
    StaleElementReferenceException,
    TimeoutException,
)
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

from DatabaseReporter import DatabaseReporter
from ReportFolder import ReportFolder


# ===================== НАСТРОЙКИ =====================

DB_HOST = os.getenv("DB_HOST", "192.168.6.152")
DB_PORT = os.getenv("DB_PORT", "5432")
DB_USER = os.getenv("DB_USER", "test")
DB_PASS = os.getenv("DB_PASS", "123")
DB_NAME = os.getenv("DB_NAME", "test_qa")

DB_CHECK_TIMEOUT = 10
DB_CHECK_INTERVAL = 2

profile_path = r"C:\ChromeSeleniumProfile"
GMAIL_URL = "https://mail.google.com/mail"
RECIPIENT = "murat.kozirev@mail.ru"                 # адрес получателя
name_mess = "Gmail_mail"

# Интерфейс Gmail русский — ищем по тексту и aria-label, а не по хешированным классам.
COMPOSE_XPATH = "//div[@role='button' and normalize-space()='Написать']"
RECIPIENT_XPATH = '//input[@aria-label=\'Получатели в поле "Кому"\']'
SUGGESTIONS_XPATH = "//div[@role='option' and @peoplekit-id]"
SUBJECT_SELECTOR ='input[name="subjectbox"]'
BODY_XPATH = "//div[@contenteditable='true' and @aria-label='Текст письма']"
FILE_INPUT_SELECTOR = 'input[type="file"]'
ATTACH_BUTTON_XPATH = "//div[@role='button' and starts-with(@aria-label, 'Прикрепить')]"
SEND_XPATH = "//div[@role='button' and starts-with(@aria-label, 'Отправить')]"
SENT_TOAST_XPATH = "//*[contains(normalize-space(), 'Письмо отправлено')]"

# Уникальный текст на каждый прогон, чтобы не найти в БД запись от прошлого запуска
message = f"Test message {name_mess} {datetime.now():%Y%m%d_%H%M%S}"

FILES_DIR = r"C:\files\Mail"

# Скриншоты кладём в workspace Jenkins (если задан), чтобы их можно было заархивировать
_workspace = os.getenv("WORKSPACE")
SCREENSHOT_DIR = (
    os.path.join(_workspace, "reports", "screens")
    if _workspace
    else r"C:\Reports\Mail\Gmail\screens"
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


def sql_literal(value) -> str:
    """Строковый литерал для SQL: fetch_messages принимает только готовый текст запроса."""
    return "'" + str(value).replace("'", "''") + "'"


def check_database(message=None, file_name=None) -> bool:
    if message is None and file_name is None:
        raise ValueError("Необходимо передать message или file_name")

    db = DatabaseReporter(DB_HOST, DB_PORT, DB_USER, DB_PASS, DB_NAME)
    try:
        db.connect()

        if message is not None:
            rows = db.fetch_messages(
                "SELECT web_mail_body FROM web_mails "
                f"WHERE web_mail_body LIKE {sql_literal(f'%{message}%')} LIMIT 300;"
            )
            # В web_mail_body текст лежит в HTML-обёртке, например:
            #   <div dir="ltr">Test message Gmail_mail 20261216_162227</div><br/>
            # поэтому ищем подстроку, а не точное совпадение (message_exists не используем).
            if not any(message in str(row) for row in rows):
                logging.info("Письма ещё нет в БД: %s", message)
                return False

        if file_name is not None:
            rows = db.fetch_messages(
                "SELECT web_file_fname FROM web_files "
                f"WHERE web_file_fname = {sql_literal(file_name)} LIMIT 300;"
            )
            if not db.message_exists(rows, file_name):
                logging.info("Файла ещё нет в БД: %s", file_name)
                return False

        return True
    finally:
        db.close()


# ---------- работа с браузером ----------

def start_browser(profile_path, profile_name="Default"):
    logging.info("Запуск браузера")

    options = Options()
    options.add_argument(f"user-data-dir={profile_path}")
    options.add_argument(f"--profile-directory={profile_name}")
    options.add_argument("--start-maximized")
    options.add_argument("--disable-blink-features=AutomationControlled")

    return webdriver.Chrome(options=options)


def click_with_retry(driver, locator, attempts=5, timeout=15):
    """Кликает по элементу; если страница перерисовалась (stale), находит его заново."""
    for attempt in range(1, attempts + 1):
        try:
            element = WebDriverWait(driver, timeout).until(
                EC.element_to_be_clickable(locator)
            )
            element.click()
            return element
        except StaleElementReferenceException:
            logging.warning("Элемент обновился в DOM, попытка %d/%d", attempt, attempts)

    raise RuntimeError(f"Не удалось кликнуть по элементу {locator} за {attempts} попыток")


def type_with_retry(driver, locator, text, attempts=5, timeout=15):
    """Кликает по полю и вводит текст; при stale находит поле заново."""
    for attempt in range(1, attempts + 1):
        try:
            place = WebDriverWait(driver, timeout).until(
                EC.element_to_be_clickable(locator)
            )
            place.click()
            place.send_keys(text)
            return place
        except StaleElementReferenceException:
            logging.warning("Поле обновилось в DOM, попытка %d/%d", attempt, attempts)

    raise RuntimeError(f"Не удалось ввести текст в {locator} за {attempts} попыток")


def open_mailbox(driver, url=GMAIL_URL):
    logging.info("Открываем %s Web", name_mess)
    driver.get(url)
    driver.implicitly_wait(5)

    WebDriverWait(driver, 30).until(
        EC.element_to_be_clickable((By.XPATH, COMPOSE_XPATH))
    )
    logging.info("Почта открыта")


def compose_mail(driver, recipient, subject, text):
    click_with_retry(driver, (By.XPATH, COMPOSE_XPATH))
    logging.info("Окно нового письма открыто")

    place = type_with_retry(driver, (By.XPATH, RECIPIENT_XPATH), recipient)
    # Enter превращает адрес в «чип» и закрывает выпадающую подсказку,
    # которая иначе перекрывает поле «Тема» (ElementClickIntercepted)
    place.send_keys(Keys.ENTER)
    try:
        WebDriverWait(driver, 10).until(
            EC.invisibility_of_element_located((By.XPATH, SUGGESTIONS_XPATH))
        )
    except TimeoutException:
        logging.warning("Подсказки адресов не закрылись, пробуем продолжить")
    logging.info("Получатель указан")

    # Тема нужна, чтобы Gmail не показывал диалог «Отправить без темы?»
    type_with_retry(driver, (By.CSS_SELECTOR, SUBJECT_SELECTOR), subject)
    logging.info("Тема указана")

    type_with_retry(driver, (By.XPATH, BODY_XPATH), text)
    logging.info("Текст письма введён")


def attach_file(driver, file_path):
    """Прикрепляет файл к письму.

    Основной способ: путь отправляется прямо в скрытый <input type="file"> Gmail.
    Запасной: клик по скрепке и ввод пути в нативный диалог через pyautogui.
    """
    file_path = os.path.abspath(file_path)

    inputs = driver.find_elements(By.CSS_SELECTOR, FILE_INPUT_SELECTOR)
    if inputs:
        inputs[-1].send_keys(file_path)
        logging.info("Файл передан в input[type=file]: %s", file_path)
        return

    logging.info("input[type=file] не найден, используем скрепку и диалог ОС")
    click_with_retry(driver, (By.XPATH, ATTACH_BUTTON_XPATH))
    logging.info("Скрепка открыта")

    time.sleep(4)                       # ждём нативный диалог выбора файла
    pyautogui.write(file_path)
    time.sleep(1)
    pyautogui.press("enter")
    logging.info("Файл выбран в диалоге: %s", file_path)


def send_mail_with_file(driver, file_path):
    if not os.path.isfile(file_path):
        raise FileNotFoundError(f"Файл для отправки не найден: {file_path}")

    attach_file(driver, file_path)
    time.sleep(3)
    # Ждём, пока вложение появится в письме
    file_name = os.path.basename(file_path)
    try:
        WebDriverWait(driver, 30).until(
            EC.presence_of_element_located(
                (By.XPATH, f"//*[contains(normalize-space(), '{file_name}')]")
            )
        )
    except TimeoutException:
        logging.warning("Вложение не появилось в письме, продолжаем с паузой")
        time.sleep(3)

    click_with_retry(driver, (By.XPATH, SEND_XPATH))
    logging.info("Письмо отправлено")

    try:
        WebDriverWait(driver, 10).until(
            EC.presence_of_element_located((By.XPATH, SENT_TOAST_XPATH))
        )
    except TimeoutException:
        logging.warning("Уведомление «Письмо отправлено» не найдено")


# ===================== FIXTURES =====================

@pytest.fixture(scope="module")
def gmail_web():
    """Запускает Chrome с сохранённым профилем и открывает Gmail; закрывает браузер после тестов модуля."""
    ReportFolder("C:/Reports/Mail/Gmail").create_folder()

    driver = None
    try:
        with screenshot_on_failure("gmail_start"):
            driver = start_browser(profile_path)
            open_mailbox(driver)
        yield driver
    finally:
        if driver is not None:
            try:
                driver.quit()
            except Exception:
                logging.exception("Не удалось корректно закрыть браузер")


@pytest.fixture(scope="module")
def sent_mail(gmail_web):
    """Отправляет одно письмо с текстом и вложением; возвращает имя файла."""
    file_name = create_test_file(
        folder=FILES_DIR,
        prefix="Gmail",
        extension=".pdf",
        size_bytes=1 * 640 * 199,
    )
    file_path = os.path.join(FILES_DIR, file_name)

    with screenshot_on_failure("gmail_send"):
        compose_mail(gmail_web, RECIPIENT, message, message)
        send_mail_with_file(gmail_web, file_path)
        time.sleep(3)

    return file_name


# ===================== ТЕСТЫ =====================

def test_mail_message_in_db(sent_mail):
    with screenshot_on_failure("gmail_message"):
        wait_for_db_record(lambda: check_database(message=message), "письмо")


def test_mail_file_in_db(sent_mail):
    with screenshot_on_failure("gmail_file"):
        wait_for_db_record(lambda: check_database(file_name=sent_mail), "файл")


if __name__ == "__main__":
    pytest.main([__file__, "-v"])