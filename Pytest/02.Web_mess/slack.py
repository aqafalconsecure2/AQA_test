import base64
import logging
import mimetypes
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
)
from selenium.webdriver import ActionChains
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
SLACK_URL = "https://app.slack.com/client/TFKAUHDLL/D02GXM6F2SH"
CHAT_NAME = "Капитон Могучий"                  # имя собеседника в списке
name_mess = "Web_slack"

CHAT_XPATH = f"//span[text()='{CHAT_NAME}']"
# У редактора Quill класс ql-blank пропадает, как только в поле есть текст,
# поэтому ищем по ql-editor + contenteditable
MESSAGE_INPUT_SELECTOR = '.ql-editor[contenteditable="true"]'
FILE_INPUT_SELECTOR = 'input[type="file"]'
# Кнопка «+» в поле ввода (из длинного списка классов исходника оставлен устойчивый)
ATTACH_BUTTON_SELECTOR = "button.c-wysiwyg_container__button--shortcuts"
# Название пункта в меню «+» у Slack меняется («Upload from your computer» -> «Upload»),
# поэтому перебираем варианты и берём первый видимый
FILE_MENU_XPATHS = [
    "//*[@role='menuitem'][normalize-space(.)='Upload from your computer']",
    "//*[@role='menuitem'][normalize-space(.)='Upload']",
    "//div[normalize-space(text())='Upload from your computer']",
    "//div[normalize-space(text())='Upload']",
]
SEND_BUTTON_SELECTOR = '[data-qa="texty_send_button"]'

# Уникальный текст на каждый прогон, чтобы не найти в БД запись от прошлого запуска
message = f"Test message {name_mess} {datetime.now():%Y%m%d_%H%M%S}"

FILES_DIR = r"C:\files\Web_mess"

# Скриншоты кладём в workspace Jenkins (если задан), чтобы их можно было заархивировать
_workspace = os.getenv("WORKSPACE")
SCREENSHOT_DIR = (
    os.path.join(_workspace, "reports", "screens")
    if _workspace
    else r"C:\Reports\Web_mess\screens"
)

# JS: подменяет click() у input[type=file], чтобы нативный диалог НЕ открывался,
# а сам input запоминался в window.__fileInput. Дальше путь к файлу уходит в него через send_keys.
INTERCEPT_FILE_INPUT_JS = """
if (!window.__fileInputPatched) {
    window.__fileInputPatched = true;
    const origClick = HTMLInputElement.prototype.click;
    HTMLInputElement.prototype.click = function () {
        if (this.type === 'file') {
            window.__fileInput = this;
            if (!this.isConnected) {
                this.style.display = 'none';
                document.body.appendChild(this);
            }
            return;
        }
        return origClick.apply(this, arguments);
    };
}
window.__fileInput = null;
"""

# JS-запасной вариант: синтетическое событие paste с файлом в поле ввода.
PASTE_FILE_JS = """
const target = arguments[0];
const b64 = arguments[1];
const name = arguments[2];
const mime = arguments[3];

const bytes = Uint8Array.from(atob(b64), c => c.charCodeAt(0));
const file = new File([bytes], name, {type: mime, lastModified: Date.now()});

const dt = new DataTransfer();
dt.items.add(file);

target.focus();
target.dispatchEvent(new ClipboardEvent('paste', {
    clipboardData: dt,
    bubbles: true,
    cancelable: true
}));
"""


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


# ---------- работа с браузером ----------

def start_browser(profile_path, profile_name="Default"):
    logging.info("Запуск браузера")

    options = Options()
    options.add_argument(f"user-data-dir={profile_path}")
    options.add_argument(f"--profile-directory={profile_name}")
    options.add_argument("--start-maximized")
    options.add_argument("--disable-blink-features=AutomationControlled")
    options.add_argument("--disable-notifications")       # без запроса разрешения на уведомления
    options.add_argument("--hide-crash-restore-bubble")   # без окна Chrome «Restore pages?»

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


def close_overlays(driver):
    """Закрывает открытое меню/попап клавишей Esc.

    У Slack под открытым меню лежит невидимая подложка на весь экран: пока меню открыто,
    она перехватывает любые клики по странице (ElementClickInterceptedException).
    """
    try:
        ActionChains(driver).send_keys(Keys.ESCAPE).perform()
        time.sleep(0.5)
    except Exception:
        logging.exception("Не удалось закрыть меню/попап")


def focus_input(driver, element):
    """Ставит фокус в поле ввода.

    Если клик перехвачен (например, открыто меню «+»), закрывает оверлей
    и фокусирует поле через JS.
    """
    try:
        element.click()
    except ElementClickInterceptedException:
        logging.warning("Клик по полю ввода перехвачен, закрываем оверлей и фокусируем через JS")
        close_overlays(driver)
        driver.execute_script("arguments[0].focus();", element)


def click_first_visible(driver, xpaths, timeout=10):
    """Кликает по первому видимому элементу, подходящему под любой из XPath."""
    union = " | ".join(f"({xp})" for xp in xpaths)   # один запрос вместо нескольких (неявное ожидание)

    def _find(d):
        for el in d.find_elements(By.XPATH, union):
            if el.is_displayed():
                return el
        return False

    element = WebDriverWait(driver, timeout).until(
        _find, message=f"Пункт меню не найден ни по одному из XPath: {xpaths}"
    )
    label = element.text.strip()
    try:
        element.click()
    except ElementClickInterceptedException:
        driver.execute_script("arguments[0].click();", element)
    logging.info("Нажат пункт меню: %s", label)
    return element


def open_chat(driver, url=SLACK_URL):
    logging.info("Открываем %s Web", name_mess)
    driver.get(url)
    driver.implicitly_wait(5)

    click_with_retry(driver, (By.XPATH, CHAT_XPATH))
    logging.info("Чат открыт")


def message_input(driver, timeout=15):
    """Возвращает видимое поле ввода сообщения."""
    def _find(d):
        for el in d.find_elements(By.CSS_SELECTOR, MESSAGE_INPUT_SELECTOR):
            if el.is_displayed():
                return el
        return False

    return WebDriverWait(driver, timeout).until(_find)


def send_message(driver, text, attempts=5):
    for attempt in range(1, attempts + 1):
        try:
            place = message_input(driver)
            focus_input(driver, place)
            place.send_keys(text)
            place.send_keys(Keys.ENTER)
            logging.info("Сообщение отправлено")
            return
        except StaleElementReferenceException:
            logging.warning("Поле ввода обновилось в DOM, попытка %d/%d", attempt, attempts)

    raise RuntimeError(f"Не удалось отправить сообщение за {attempts} попыток")


def capture_file_input(driver, timeout=10):
    """Включает перехват, открывает меню вложений и возвращает input[type=file], который создал сайт."""
    driver.execute_script(INTERCEPT_FILE_INPUT_JS)
    click_with_retry(driver, (By.CSS_SELECTOR, ATTACH_BUTTON_SELECTOR))
    click_first_visible(driver, FILE_MENU_XPATHS)
    return WebDriverWait(driver, timeout).until(
        lambda d: d.execute_script("return window.__fileInput || null;")
    )


def attach_file(driver, file_path):
    """Прикрепляет файл без нативного диалога выбора файла.

    Основной способ: перехватываем input[type=file], который сайт создаёт по клику
    на «Upload from your computer», и отправляем путь в него.
    Запасной: синтетическое событие paste с файлом в поле ввода.
    """
    try:
        file_input = capture_file_input(driver)
        file_input.send_keys(os.path.abspath(file_path))
        logging.info("Файл передан в перехваченный input[type=file]: %s", file_path)
        return
    except Exception:
        logging.exception("Не удалось передать файл через перехваченный input")
        # Меню «+» могло остаться открытым: закрываем, иначе его подложка перехватит клики
        close_overlays(driver)

    logging.info(
        "В DOM сейчас input[type=file]: %d шт.",
        len(driver.find_elements(By.CSS_SELECTOR, FILE_INPUT_SELECTOR)),
    )
    logging.info("Используем событие paste")
    with open(file_path, "rb") as f:
        b64 = base64.b64encode(f.read()).decode("ascii")
    mime = mimetypes.guess_type(file_path)[0] or "application/octet-stream"

    place = message_input(driver)
    focus_input(driver, place)
    driver.execute_script(
        PASTE_FILE_JS, place, b64, os.path.basename(file_path), mime
    )
    logging.info("Файл вставлен событием paste: %s", file_path)


def send_file(driver, file_path):
    if not os.path.isfile(file_path):
        raise FileNotFoundError(f"Файл для отправки не найден: {file_path}")

    attach_file(driver, file_path)
    time.sleep(3)  # ждём, пока вложение прогрузится в поле отправки

    buttons = [
        b for b in driver.find_elements(By.CSS_SELECTOR, SEND_BUTTON_SELECTOR)
        if b.is_displayed()
    ]
    if buttons:
        buttons[-1].click()
        logging.info("Отправка подтверждена кнопкой")
    else:
        logging.info("Кнопка отправки не найдена, жмём Enter")
        place = message_input(driver)
        focus_input(driver, place)
        place.send_keys(Keys.ENTER)

    logging.info("Файл отправлен: %s", file_path)


# ===================== FIXTURES =====================

@pytest.fixture(scope="module")
def slack_web():
    """Запускает Chrome с сохранённым профилем и открывает чат; закрывает браузер после тестов модуля."""
    ReportFolder("C:/Reports/Web_mess/Slack_web").create_folder()

    driver = None
    try:
        with screenshot_on_failure("slack_start"):
            driver = start_browser(profile_path)
            open_chat(driver)
        yield driver
    finally:
        if driver is not None:
            try:
                driver.quit()
            except Exception:
                logging.exception("Не удалось корректно закрыть браузер")


# ===================== ТЕСТЫ =====================

def test_send_message(slack_web):
    with screenshot_on_failure("slack_message"):
        send_message(slack_web, message)
        time.sleep(3)
        wait_for_db_record(lambda: check_database(message=message), "сообщение")


def test_send_file(slack_web):
    file_name = create_test_file(
        folder=FILES_DIR,
        prefix="Web_slack",
        extension=".pdf",
        size_bytes=1 * 110 * 160,
    )
    file_path = os.path.join(FILES_DIR, file_name)

    with screenshot_on_failure("slack_file"):
        send_file(slack_web, file_path)
        time.sleep(3)
        wait_for_db_record(lambda: check_database(file_name=file_name), "файл")


if __name__ == "__main__":
    pytest.main([__file__, "-v"])