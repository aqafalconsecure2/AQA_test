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
COMPOSE_URL = "https://e.mail.ru/compose/"          # сразу открываем окно нового письма
RECIPIENT = "moguchy001@gmail.com"                  # адрес получателя
name_mess = "Mailru_mail"

# Класс у полей «Кому» и «Тема» одинаковый и хешированный (container--H9L5q),
# поэтому «Кому» отличаем по tabindex=100 (у «Темы» tabindex=400)
RECIPIENT_XPATH = "//input[@type='text' and @tabindex='100' and contains(@class,'container--')]"
SUBJECT_XPATH = "//input[@name='Subject']"
BODY_XPATH = "//div[@data-signature-widget='content' and @contenteditable='true']"
# Эта кнопка открывает нативный диалог выбора файла (как и в исходном скрипте)
ATTACH_BUTTON_XPATH = "//button[@title='Вставить картинку']"
SEND_XPATH = "//button[@data-test-id='send']"
SENT_TOAST_XPATH = "//*[contains(normalize-space(), 'Письмо отправлено')]"

# Уникальный текст на каждый прогон, чтобы не найти в БД запись от прошлого запуска
message = f"Test message {name_mess} {datetime.now():%Y%m%d_%H%M%S}"

FILES_DIR = r"C:\files\Mail"

# Скриншоты кладём в workspace Jenkins (если задан), чтобы их можно было заархивировать
_workspace = os.getenv("WORKSPACE")
SCREENSHOT_DIR = (
    os.path.join(_workspace, "reports", "screens")
    if _workspace
    else r"C:\Reports\Mail\Mail\screens"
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
            # В web_mail_body текст может лежать в HTML-обёртке, например:
            #   <div dir="ltr">Test message ... </div><br/>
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


def wait_clickable(driver, locator, timeout=15):
    """Ждёт первый ВИДИМЫЙ и доступный элемент среди всех совпадений локатора.

    EC.element_to_be_clickable берёт только первое совпадение; на Mail.ru в DOM есть
    скрытые дубли интерфейса, и если первым попадётся скрытый — ожидание зависает.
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
        # Интерфейс Mail.ru может лежать внутри iframe, поэтому ищем и в них;
        # при успехе драйвер остаётся переключённым в найденный фрейм.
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


def open_compose(driver, url=COMPOSE_URL):
    """Сразу открывает окно нового письма и ждёт поле «Кому»."""
    logging.info("Открываем %s Web: %s", name_mess, url)
    driver.get(url)
    driver.implicitly_wait(5)

    try:
        wait_clickable(driver, (By.XPATH, RECIPIENT_XPATH), timeout=30)
    except TimeoutException:
        # Диагностика: на какой странице оказались (вход, капча, редирект и т.п.)
        driver.switch_to.default_content()
        logging.error(
            "Поле «Кому» не найдено. URL: %s | title: %s | окон: %d | iframe в корне: %d | input в корне: %d",
            driver.current_url, driver.title, len(driver.window_handles),
            len(driver.find_elements(By.CSS_SELECTOR, "iframe, frame")),
            len(driver.find_elements(By.TAG_NAME, "input")),
        )
        raise
    logging.info("Окно нового письма открыто")


def compose_mail(driver, recipient, subject, text):

    place = type_with_retry(driver, (By.XPATH, RECIPIENT_XPATH), recipient)
    # Enter превращает адрес в «чип» и закрывает выпадающую подсказку контактов
    place.send_keys(Keys.ENTER)
    logging.info("Получатель указан")

    # Тема нужна, чтобы Mail.ru не спрашивал «Отправить письмо без темы?»;
    # если поле не нашлось — не падаем, письмо уйдёт как раньше.
    try:
        type_with_retry(driver, (By.XPATH, SUBJECT_XPATH), subject, timeout=5)
        logging.info("Тема указана")
    except (TimeoutException, RuntimeError):
        logging.warning("Поле темы не найдено, письмо без темы")

    type_with_retry(driver, (By.XPATH, BODY_XPATH), text)
    logging.info("Текст письма введён")


def attach_file(driver, file_path):
    """Прикрепляет файл: клик по кнопке и ввод пути в нативный диалог ОС через pyautogui."""
    file_path = os.path.abspath(file_path)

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

    send_and_confirm(driver)

    try:
        WebDriverWait(driver, 10).until(
            EC.presence_of_element_located((By.XPATH, SENT_TOAST_XPATH))
        )
    except TimeoutException:
        logging.warning("Уведомление «Письмо отправлено» не найдено")


def compose_window_open(driver):
    """True, пока на странице видна кнопка «Отправить» (то есть окно письма не закрылось)."""
    driver.switch_to.default_content()
    for el in driver.find_elements(By.XPATH, SEND_XPATH):
        try:
            if el.is_displayed():
                return True
        except StaleElementReferenceException:
            continue
    return False


def send_and_confirm(driver, timeout=60):
    """Нажимает «Отправить» и убеждается, что письмо ушло (окно письма закрылось).

    Пока вложение догружается, Mail.ru игнорирует клик, и окно остаётся открытым,
    поэтому клик повторяем до таймаута.
    """
    deadline = time.monotonic() + timeout
    attempt = 0

    while True:
        attempt += 1
        click_with_retry(driver, (By.XPATH, SEND_XPATH), timeout=10)
        logging.info("Нажата «Отправить» (попытка %d)", attempt)

        try:
            WebDriverWait(driver, 5).until(lambda d: not compose_window_open(d))
            logging.info("Окно письма закрылось, письмо отправлено")
            return
        except TimeoutException:
            if time.monotonic() >= deadline:
                raise AssertionError(
                    f"Письмо не отправлено: окно письма не закрылось за {timeout} с "
                    "(возможно, вложение не догрузилось)"
                )
            logging.info("Окно письма ещё открыто (вложение догружается?), повторяем")
            time.sleep(2)


# ===================== FIXTURES =====================

@pytest.fixture(scope="module")
def mailru_web():
    """Запускает Chrome с сохранённым профилем и открывает Mail.ru; закрывает браузер после тестов модуля."""
    ReportFolder("C:/Reports/Mail/Mail").create_folder()

    driver = None
    try:
        with screenshot_on_failure("mailru_start"):
            driver = start_browser(profile_path)
            open_compose(driver)
        yield driver
    finally:
        if driver is not None:
            try:
                driver.quit()
            except Exception:
                logging.exception("Не удалось корректно закрыть браузер")


@pytest.fixture(scope="module")
def sent_mail(mailru_web):
    """Отправляет одно письмо с текстом и вложением; возвращает имя файла."""
    file_name = create_test_file(
        folder=FILES_DIR,
        prefix="Mail",
        extension=".pdf",
        size_bytes=1 * 640 * 199,
    )
    file_path = os.path.join(FILES_DIR, file_name)

    with screenshot_on_failure("mailru_send"):
        compose_mail(mailru_web, RECIPIENT, message, message)
        send_mail_with_file(mailru_web, file_path)
        time.sleep(3)

    return file_name


# ===================== ТЕСТЫ =====================

def test_mail_message_in_db(sent_mail):
    with screenshot_on_failure("mailru_message"):
        wait_for_db_record(lambda: check_database(message=message), "письмо")


def test_mail_file_in_db(sent_mail):
    with screenshot_on_failure("mailru_file"):
        wait_for_db_record(lambda: check_database(file_name=sent_mail), "файл")


if __name__ == "__main__":
    pytest.main([__file__, "-v"])