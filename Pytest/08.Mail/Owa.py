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
OWA_URL = "https://192.168.1.230/owa"
RECIPIENT = "moguchy001@gmail.com"                        # адрес получателя
SUBJECT = "Тестовое письмо"
name_mess = "Owa_mail"

# Учётные данные OWA: впишите свой пароль вместо заглушки
OWA_USER = r"pg\n.korolko"
OWA_PASSWORD = "30524184Cc0bd269f28"

LOGIN_USER_LOCATOR = (By.ID, "username")
LOGIN_PASSWORD_LOCATOR = (By.ID, "password")
LOGIN_BUTTON_LOCATOR = (By.CSS_SELECTOR, "span.signinTxt")

COMPOSE_XPATH = "//span[normalize-space()='Создать сообщение']"
RECIPIENT_XPATH = (
    "//input[@role='combobox' and "
    "@aria-label='Получатели. Введите адрес электронной почты или имя из списка контактов.']"
)
SUBJECT_XPATH = "//input[@aria-labelledby='MailCompose.SubjectWellLabel']"
# Тело письма в OWA — iframe-редактор: кликаем по нему и вводим текст (как в исходном скрипте)
BODY_XPATH = "//iframe[@id='EditorBody']"
ATTACH_MENU_XPATH = "//button[@aria-label='Вставить']"
ATTACH_ITEM_XPATH = "//div[@role='menuitem' and @aria-label='Вставить вложение']"
SEND_XPATH = "//span[normalize-space()='ОТПРАВИТЬ']"

# Уникальный текст на каждый прогон, чтобы не найти в БД запись от прошлого запуска
message = f"Test message {name_mess} {datetime.now():%Y%m%d_%H%M%S}"

FILES_DIR = r"C:\files\Mail"

# Скриншоты кладём в workspace Jenkins (если задан), чтобы их можно было заархивировать
_workspace = os.getenv("WORKSPACE")
SCREENSHOT_DIR = (
    os.path.join(_workspace, "reports", "screens")
    if _workspace
    else r"C:\Reports\Mail\Owa\screens"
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
    # OWA на 192.168.1.230 использует самоподписанный сертификат: без этого Chrome
    # останавливается на странице «Подключение не защищено», и скрипт не видит интерфейс
    options.accept_insecure_certs = True

    return webdriver.Chrome(options=options)


def wait_clickable(driver, locator, timeout=15):
    """Ждёт первый ВИДИМЫЙ и доступный элемент среди всех совпадений локатора.

    EC.element_to_be_clickable берёт только первое совпадение; если первым попадётся
    скрытый дубль, ожидание зависает. Заодно ищем и во вложенных iframe.
    """
    def _visible_in_current_frame(d):
        for el in d.find_elements(*locator):
            try:
                if el.is_displayed() and el.is_enabled():
                    return el
            except StaleElementReferenceException:
                continue
        return None

    def _search_frames(d, depth=0):
        el = _visible_in_current_frame(d)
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


def type_with_retry(driver, locator, text, attempts=5, timeout=15):
    """Кликает по полю и вводит текст; при stale находит поле заново."""
    for attempt in range(1, attempts + 1):
        try:
            place = wait_clickable(driver, locator, timeout)
            place.click()
            place.send_keys(text)
            return place
        except StaleElementReferenceException:
            logging.warning("Поле обновилось в DOM, попытка %d/%d", attempt, attempts)

    raise RuntimeError(f"Не удалось ввести текст в {locator} за {attempts} попыток")


def is_login_page(driver):
    driver.switch_to.default_content()
    return any(el.is_displayed() for el in driver.find_elements(*LOGIN_USER_LOCATOR))


def login(driver):
    if not OWA_PASSWORD or OWA_PASSWORD == "ВАШ_ПАРОЛЬ":
        raise RuntimeError("Открылась страница входа, но пароль в OWA_PASSWORD не вписан")

    logging.info("Выполняем вход под %s", OWA_USER)
    user_field = wait_clickable(driver, LOGIN_USER_LOCATOR)
    user_field.clear()
    user_field.send_keys(OWA_USER)

    password_field = wait_clickable(driver, LOGIN_PASSWORD_LOCATOR)
    password_field.clear()
    password_field.send_keys(OWA_PASSWORD)

    click_with_retry(driver, LOGIN_BUTTON_LOCATOR)

    # Форма входа должна исчезнуть, иначе пароль не принят
    try:
        # stale во время перерисовки страницы не ошибка: проверяем ещё раз
        WebDriverWait(driver, 30, ignored_exceptions=[StaleElementReferenceException]).until(
            lambda d: not is_login_page(d)
        )
    except TimeoutException:
        raise RuntimeError("Вход не выполнен: проверьте логин и пароль") from None
    logging.info("Вход выполнен")


def open_mailbox(driver, url=OWA_URL):
    logging.info("Открываем %s Web", name_mess)
    driver.get(url)

    try:
        # Ждём одно из двух: форму входа или уже открытый ящик
        state = WebDriverWait(driver, 30, ignored_exceptions=[StaleElementReferenceException]).until(
            lambda d: "login" if is_login_page(d)
            else ("mail" if d.find_elements(By.XPATH, COMPOSE_XPATH) else False)
        )
        if state == "login":
            login(driver)
        driver.implicitly_wait(5)
        # «Открытие почтового ящика...» после входа может длиться долго
        wait_clickable(driver, (By.XPATH, COMPOSE_XPATH), timeout=90)
    except TimeoutException:
        # Диагностика: страница входа, предупреждение о сертификате и т.п.
        driver.switch_to.default_content()
        logging.error("Кнопка «Создать сообщение» не найдена. URL: %s | title: %s",
                      driver.current_url, driver.title)
        raise
    logging.info("Почта открыта")


def compose_mail(driver, recipient, subject, text):
    click_with_retry(driver, (By.XPATH, COMPOSE_XPATH))
    logging.info("Окно нового письма открыто")

    type_with_retry(driver, (By.XPATH, RECIPIENT_XPATH), recipient)
    logging.info("Получатель указан")

    type_with_retry(driver, (By.XPATH, SUBJECT_XPATH), subject)
    logging.info("Тема указана")

    type_with_retry(driver, (By.XPATH, BODY_XPATH), text, timeout=30)
    logging.info("Текст письма введён")


def attach_file(driver, file_path):
    """Прикрепляет файл: меню «Вставить» → «Вставить вложение», путь вводится в диалог ОС через pyautogui."""
    file_path = os.path.abspath(file_path)

    click_with_retry(driver, (By.XPATH, ATTACH_MENU_XPATH))
    click_with_retry(driver, (By.XPATH, ATTACH_ITEM_XPATH))
    logging.info("Диалог выбора файла открыт")

    time.sleep(1)                       # ждём нативный диалог выбора файла
    pyautogui.write(file_path)
    time.sleep(1)
    pyautogui.press("enter")
    #time.sleep(1)
    logging.info("Файл выбран в диалоге: %s", file_path)


def send_mail_with_file(driver, file_path):
    if not os.path.isfile(file_path):
        raise FileNotFoundError(f"Файл для отправки не найден: {file_path}")

    attach_file(driver, file_path)
    time.sleep(3)
    # Ждём, пока вложение появится в письме
    file_name = os.path.basename(file_path)
    try:
        driver.switch_to.default_content()
        WebDriverWait(driver, 30).until(
            lambda d: wait_clickable_or_present(d, file_name)
        )
    except TimeoutException:
        logging.warning("Вложение не появилось в письме, продолжаем с паузой")
        time.sleep(3)

    click_with_retry(driver, (By.XPATH, SEND_XPATH))
    logging.info("Письмо отправлено")


def wait_clickable_or_present(driver, text):
    """True, если на странице (в корне) есть элемент с указанным текстом."""
    driver.switch_to.default_content()
    return bool(driver.find_elements(By.XPATH, f"//*[contains(normalize-space(), '{text}')]"))


# ===================== FIXTURES =====================

@pytest.fixture(scope="module")
def owa_web():
    """Запускает Chrome с сохранённым профилем и открывает OWA; закрывает браузер после тестов модуля."""
    ReportFolder("C:/Reports/Mail/Owa").create_folder()

    driver = None
    try:
        with screenshot_on_failure("owa_start"):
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
def sent_mail(owa_web):
    """Отправляет одно письмо с текстом и вложением; возвращает имя файла."""
    file_name = create_test_file(
        folder=FILES_DIR,
        prefix="Owa",
        extension=".pdf",
        size_bytes=1 * 640 * 199,
    )
    file_path = os.path.join(FILES_DIR, file_name)

    with screenshot_on_failure("owa_send"):
        compose_mail(owa_web, RECIPIENT, SUBJECT, message)
        send_mail_with_file(owa_web, file_path)
        time.sleep(3)

    return file_name


# ===================== ТЕСТЫ =====================

def test_mail_message_in_db(sent_mail):
    with screenshot_on_failure("owa_message"):
        wait_for_db_record(lambda: check_database(message=message), "письмо")


def test_mail_file_in_db(sent_mail):
    with screenshot_on_failure("owa_file"):
        wait_for_db_record(lambda: check_database(file_name=sent_mail), "файл")


if __name__ == "__main__":
    pytest.main([__file__, "-v"])