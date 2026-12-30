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
    ElementClickInterceptedException,
    StaleElementReferenceException,
    TimeoutException,
)
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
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
YAHOO_URL = "https://mail.yahoo.com/"
RECIPIENT = "murat.kozirev@mail.ru"                           # адрес получателя
name_mess = "Yahoo_mail"

COMPOSE_XPATH = "//button[@data-test-id='left-rail-Compose-icon']"
RECIPIENT_XPATH = "//input[@id='message-to-field']"
SUBJECT_XPATH = "//input[@id='compose-subject-input']"
BODY_XPATH = "//div[@data-test-id='rte']"
ATTACH_BUTTON_XPATH = "//button[@aria-label='Прикрепить файлы']"   # открывает диалог выбора файла ОС
# Заголовки нативного окна выбора файла (английская и русская Windows)
FILE_DIALOG_TITLES = ("Open", "Открыть", "Открытие")
SEND_XPATH = "//button[@data-test-id='compose-send-button']"

# Уникальный текст на каждый прогон, чтобы не найти в БД запись от прошлого запуска
message = f"Test message {name_mess} {datetime.now():%Y%m%d_%H%M%S}"

FILES_DIR = r"C:\files\Mail"

# Скриншоты кладём в workspace Jenkins (если задан), чтобы их можно было заархивировать
_workspace = os.getenv("WORKSPACE")
SCREENSHOT_DIR = (
    os.path.join(_workspace, "reports", "screens")
    if _workspace
    else r"C:\Reports\Mail\Yahoo\screens"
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
            # В web_mail_body текст может лежать в HTML-обёртке, поэтому ищем подстроку,
            # а не точное совпадение (message_exists не используем).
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


def wait_clickable(driver, locator, timeout=15, visible=True):
    """Ждёт первый подходящий элемент среди всех совпадений локатора.

    visible=True  — первый видимый и доступный (EC.element_to_be_clickable берёт только
                    первое совпадение, и скрытый дубль мог бы заблокировать ожидание);
    visible=False — достаточно присутствия в DOM (скрытый input[type=file], iframe-редактор).
    Заодно ищем и во вложенных iframe.
    """
    def _match_in_current_frame(d):
        for el in d.find_elements(*locator):
            try:
                if not visible or (el.is_displayed() and el.is_enabled()):
                    return el
            except StaleElementReferenceException:
                continue
        return None

    def _search_frames(d, depth=0):
        el = _match_in_current_frame(d)
        if el is not None:
            return el
        if depth >= 3:
            return None
        for index in range(len(d.find_elements(By.CSS_SELECTOR, "iframe, frame"))):
            try:
                d.switch_to.frame(index)
            except Exception:
                continue
            el = _search_frames(d, depth + 1)
            if el is not None:
                return el
            d.switch_to.parent_frame()
        return None

    def _find(d):
        try:
            d.switch_to.default_content()
            return _search_frames(d) or False
        except StaleElementReferenceException:
            return False

    return WebDriverWait(driver, timeout).until(_find)


def click_with_retry(driver, locator, attempts=5, timeout=15):
    """Кликает по элементу; если страница перерисовалась (stale), находит его заново."""
    for attempt in range(1, attempts + 1):
        try:
            element = wait_clickable(driver, locator, timeout)
            element.click()
            return element
        except StaleElementReferenceException:
            logging.warning("Элемент обновился в DOM, попытка %d/%d", attempt, attempts)

    raise RuntimeError(f"Не удалось кликнуть по элементу {locator} за {attempts} попыток")


def type_with_retry(driver, locator, text, attempts=5, timeout=15, visible=True):
    """Кликает по полю и вводит текст; при stale находит поле заново."""
    for attempt in range(1, attempts + 1):
        try:
            place = wait_clickable(driver, locator, timeout, visible=visible)
            try:
                place.click()
            except ElementClickInterceptedException:
                # Поле перекрыто всплывающим списком (например, подсказкой контактов):
                # ставим фокус напрямую, список при этом обычно закрывается
                logging.warning("Поле %s перекрыто, ставим фокус через JavaScript", locator)
                driver.execute_script("arguments[0].focus();", place)
            place.send_keys(text)
            return place
        except StaleElementReferenceException:
            logging.warning("Поле обновилось в DOM, попытка %d/%d", attempt, attempts)

    raise RuntimeError(f"Не удалось ввести текст в {locator} за {attempts} попыток")


def open_mailbox(driver, url=YAHOO_URL):
    logging.info("Открываем %s Web", name_mess)
    driver.get(url)
    driver.implicitly_wait(5)

    try:
        wait_clickable(driver, (By.XPATH, COMPOSE_XPATH), timeout=30)
    except TimeoutException:
        # Диагностика: страница входа, капча, всплывающее окно и т.п.
        driver.switch_to.default_content()
        logging.error("Кнопка «Написать» не найдена. URL: %s | title: %s",
                      driver.current_url, driver.title)
        raise
    logging.info("Почта открыта")


def compose_mail(driver, recipient, subject, text):
    click_with_retry(driver, (By.XPATH, COMPOSE_XPATH))
    logging.info("Окно нового письма открыто")

    place = type_with_retry(driver, (By.XPATH, RECIPIENT_XPATH), recipient)
    # Enter превращает адрес в «чип» и закрывает подсказку контактов, чтобы она не перекрывала поля ниже
    place.send_keys(Keys.ENTER)
    logging.info("Получатель указан")

    # Тема нужна, чтобы Yahoo не спрашивал «Отправить без темы?»;
    # если поле не нашлось — не падаем, письмо уйдёт как раньше.
    try:
        type_with_retry(driver, (By.XPATH, SUBJECT_XPATH), subject, timeout=5)
        logging.info("Тема указана")
    except (TimeoutException, RuntimeError):
        logging.warning("Поле темы не найдено, письмо без темы")

    type_with_retry(driver, (By.XPATH, BODY_XPATH), text)
    logging.info("Текст письма введён")


def wait_file_dialog(timeout=15):
    """Ждёт появления нативного окна выбора файла и делает его активным.

    Печатать путь, пока диалог не открылся, нельзя: часть символов уйдёт в браузер.
    Возвращает True, если окно найдено; иначе False (тогда вызывающий ждёт по таймеру).
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            for window in pyautogui.getWindowsWithTitle(""):
                if window.title.strip() in FILE_DIALOG_TITLES:
                    try:
                        window.activate()
                    except Exception:
                        pass            # окно и так на переднем плане
                    time.sleep(1)       # даём диалогу прорисовать поле «Имя файла»
                    return True
        except Exception:
            logging.warning("Не удалось получить список окон, ждём по таймеру")
            return False
        time.sleep(0.5)
    return False


def attach_file(driver, file_path):
    """Прикрепляет файл: клик по скрепке и ввод пути в нативный диалог ОС через pyautogui."""
    file_path = os.path.abspath(file_path)

    click_with_retry(driver, (By.XPATH, ATTACH_BUTTON_XPATH))
    logging.info("Скрепка открыта")

    if wait_file_dialog():
        logging.info("Диалог выбора файла открыт")
    else:
        logging.warning("Диалог выбора файла не найден по заголовку, ждём 5 с")
        time.sleep(5)

    # interval: у поля «Имя файла» есть автодополнение, при мгновенном наборе оно «съедает» символы
    pyautogui.write(file_path, interval=0.03)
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
        WebDriverWait(driver, 30).until(lambda d: attachment_visible(d, file_name))
    except TimeoutException:
        logging.warning("Вложение не появилось в письме, продолжаем с паузой")
        time.sleep(3)

    click_with_retry(driver, (By.XPATH, SEND_XPATH))
    logging.info("Письмо отправлено")


def attachment_visible(driver, file_name):
    """True, если на странице есть элемент с именем файла."""
    driver.switch_to.default_content()
    return bool(driver.find_elements(By.XPATH, f"//*[contains(normalize-space(), '{file_name}')]"))


# ===================== FIXTURES =====================

@pytest.fixture(scope="module")
def yahoo_web():
    """Запускает Chrome с сохранённым профилем и открывает Yahoo; закрывает браузер после тестов модуля."""
    ReportFolder("C:/Reports/Mail/Yahoo").create_folder()

    driver = None
    try:
        with screenshot_on_failure("yahoo_start"):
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
def sent_mail(yahoo_web):
    """Отправляет одно письмо с текстом и вложением; возвращает имя файла."""
    file_name = create_test_file(
        folder=FILES_DIR,
        prefix="Yahoo",
        extension=".pdf",
        size_bytes=1 * 640 * 199,
    )
    file_path = os.path.join(FILES_DIR, file_name)

    with screenshot_on_failure("yahoo_send"):
        compose_mail(yahoo_web, RECIPIENT, message, message)
        send_mail_with_file(yahoo_web, file_path)
        time.sleep(3)

    return file_name


# ===================== ТЕСТЫ =====================

def test_mail_message_in_db(sent_mail):
    with screenshot_on_failure("yahoo_message"):
        wait_for_db_record(lambda: check_database(message=message), "письмо")


def test_mail_file_in_db(sent_mail):
    with screenshot_on_failure("yahoo_file"):
        wait_for_db_record(lambda: check_database(file_name=sent_mail), "файл")


if __name__ == "__main__":
    pytest.main([__file__, "-v"])