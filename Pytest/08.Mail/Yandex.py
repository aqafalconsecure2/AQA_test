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
from selenium.webdriver.common.action_chains import ActionChains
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
YANDEX_URL = "https://mail.yandex.by/"
RECIPIENT = "moguchy001@gmail.com"                           # адрес получателя
name_mess = "Yandex_mail"

COMPOSE_XPATH = "//button[@aria-label='Написать']"
RECIPIENT_XPATH = "//div[@contenteditable='true' and @aria-label='Кому']"
BODY_XPATH = "//div[@contenteditable='true' and @aria-label='Напишите что-нибудь']"
# Скрытый input для файлов (в исходном скрипте — CSS input.qa-Compose-FileInput2[type='file']):
# путь отправляется прямо в него, диалог ОС не нужен
FILE_INPUT_XPATH = (
    "//input[@type='file' and "
    "contains(concat(' ', normalize-space(@class), ' '), ' qa-Compose-FileInput2 ')]"
)
SEND_XPATH = "//button[@type='button' and .//span[normalize-space()='Отправить']]"
# Кнопка закрытия рекламных всплывашек (если у крестика другой aria-label — поправьте по HTML)
POPUP_CLOSE_XPATH = "//button[@aria-label='Закрыть' or @title='Закрыть']"

# Уникальный текст на каждый прогон, чтобы не найти в БД запись от прошлого запуска
message = f"Test message {name_mess} {datetime.now():%Y%m%d_%H%M%S}"

FILES_DIR = r"C:\files\Mail"

# Скриншоты кладём в workspace Jenkins (если задан), чтобы их можно было заархивировать
_workspace = os.getenv("WORKSPACE")
SCREENSHOT_DIR = (
    os.path.join(_workspace, "reports", "screens")
    if _workspace
    else r"C:\Reports\Mail\Yandex\screens"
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


def dismiss_popups(driver):
    """Закрывает рекламные всплывашки Яндекса: сначала Esc, затем кнопка «Закрыть», если она видна."""
    try:
        driver.switch_to.default_content()
        ActionChains(driver).send_keys(Keys.ESCAPE).perform()
        time.sleep(1)

        for el in driver.find_elements(By.XPATH, POPUP_CLOSE_XPATH):
            try:
                if el.is_displayed():
                    el.click()
                    logging.info("Всплывающее окно закрыто кнопкой «Закрыть»")
                    time.sleep(1)
            except Exception:
                continue
    except Exception:
        logging.exception("Не удалось закрыть всплывающее окно")


def safe_click(driver, element, locator, timeout=15):
    """Клик с защитой от всплывашек: закрыть окно и повторить, а в крайнем случае кликнуть через JS."""
    try:
        element.click()
        return element
    except ElementClickInterceptedException:
        logging.warning("Клик перехвачен всплывающим окном, закрываем его и повторяем")

    dismiss_popups(driver)
    element = wait_clickable(driver, locator, timeout)
    try:
        element.click()
    except ElementClickInterceptedException:
        logging.warning("Всплывающее окно не закрылось, кликаем через JS в обход перекрытия")
        driver.execute_script("arguments[0].click();", element)
    return element


def click_with_retry(driver, locator, attempts=5, timeout=15):
    """Кликает по элементу; если страница перерисовалась (stale), находит его заново."""
    for attempt in range(1, attempts + 1):
        try:
            element = wait_clickable(driver, locator, timeout)
            return safe_click(driver, element, locator, timeout)
        except StaleElementReferenceException:
            logging.warning("Элемент обновился в DOM, попытка %d/%d", attempt, attempts)

    raise RuntimeError(f"Не удалось кликнуть по элементу {locator} за {attempts} попыток")


def type_with_retry(driver, locator, text, attempts=5, timeout=15, visible=True):
    """Кликает по полю и вводит текст; при stale находит поле заново."""
    for attempt in range(1, attempts + 1):
        try:
            place = wait_clickable(driver, locator, timeout, visible=visible)
            place = safe_click(driver, place, locator, timeout)
            place.send_keys(text)
            return place
        except StaleElementReferenceException:
            logging.warning("Поле обновилось в DOM, попытка %d/%d", attempt, attempts)

    raise RuntimeError(f"Не удалось ввести текст в {locator} за {attempts} попыток")


def open_mailbox(driver, url=YANDEX_URL):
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
    dismiss_popups(driver)
    logging.info("Почта открыта")


def compose_mail(driver, recipient, text):
    click_with_retry(driver, (By.XPATH, COMPOSE_XPATH))
    logging.info("Окно нового письма открыто")

    place = type_with_retry(driver, (By.XPATH, RECIPIENT_XPATH), recipient)
    # Enter превращает адрес в «чип»: пока получатель не подтверждён, кнопка «Отправить» заблокирована
    place.send_keys(Keys.ENTER)
    logging.info("Получатель указан")

    type_with_retry(driver, (By.XPATH, BODY_XPATH), text)
    logging.info("Текст письма введён")


def attach_file(driver, file_path):
    """Прикрепляет файл, отправляя путь прямо в скрытый input[type=file]."""
    file_path = os.path.abspath(file_path)

    file_input = wait_clickable(driver, (By.XPATH, FILE_INPUT_XPATH), visible=False)
    file_input.send_keys(file_path)
    logging.info("Файл передан в input[type=file]: %s", file_path)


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

    # Кнопка disabled, пока не подтверждён получатель и не догрузились вложения
    click_with_retry(driver, (By.XPATH, SEND_XPATH), timeout=30)
    logging.info("Письмо отправлено")


def attachment_visible(driver, file_name):
    """True, если на странице есть элемент с именем файла."""
    driver.switch_to.default_content()
    return bool(driver.find_elements(By.XPATH, f"//*[contains(normalize-space(), '{file_name}')]"))


# ===================== FIXTURES =====================

@pytest.fixture(scope="module")
def yandex_web():
    """Запускает Chrome с сохранённым профилем и открывает Яндекс.Почту; закрывает браузер после тестов модуля."""
    ReportFolder("C:/Reports/Mail/Yandex").create_folder()

    driver = None
    try:
        with screenshot_on_failure("yandex_start"):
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
def sent_mail(yandex_web):
    """Отправляет одно письмо с текстом и вложением; возвращает имя файла."""
    file_name = create_test_file(
        folder=FILES_DIR,
        prefix="Yandex",
        extension=".pdf",
        size_bytes=1 * 640 * 199,
    )
    file_path = os.path.join(FILES_DIR, file_name)

    with screenshot_on_failure("yandex_send"):
        compose_mail(yandex_web, RECIPIENT, message)
        send_mail_with_file(yandex_web, file_path)
        time.sleep(3)

    return file_name


# ===================== ТЕСТЫ =====================

def test_mail_message_in_db(sent_mail):
    with screenshot_on_failure("yandex_message"):
        wait_for_db_record(lambda: check_database(message=message), "письмо")


def test_mail_file_in_db(sent_mail):
    with screenshot_on_failure("yandex_file"):
        wait_for_db_record(lambda: check_database(file_name=sent_mail), "файл")


if __name__ == "__main__":
    pytest.main([__file__, "-v"])