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
from selenium.common.exceptions import StaleElementReferenceException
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
YAMESSENGER_URL = "https://telemost.yandex.by"
name_mess = "Web_Yamessenger"

# В исходнике открывался ПЕРВЫЙ попавшийся аватар (.ui-avatar__monogram-text), т.е. порядок чатов
# в списке влиял на результат. Чтобы тест был стабильным, задайте имя нужного чата в CHAT_NAME:
# тогда чат ищется по тексту. Если оставить None — работает как раньше (первый аватар).
CHAT_NAME = 'Miyamoto Musashi'
CHAT_LOCATOR = (
    (By.XPATH, f"//span[text()='{CHAT_NAME}']")
    if CHAT_NAME
    else (By.CSS_SELECTOR, "span#3448488330_name")
)

MESSAGE_INPUT_SELECTOR = 'div.ProseMirror[contenteditable="true"]'
FILE_INPUT_SELECTOR = 'div[role="button"][aria-label="Отправить файлы"]'
ATTACH_BUTTON_SELECTOR = '[aria-label="Send files"]'
# Меню вложений в исходнике не использовалось: «Send files» сразу открывает выбор файла.
# Если у вас появляется меню — укажите здесь CSS-селектор нужного пункта.
FILE_MENU_SELECTOR = None
SEND_BUTTON_SELECTOR = 'div[data-test-tag="compose-submit"]'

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


def open_chat(driver, url=YAMESSENGER_URL):
    logging.info("Открываем %s Web", name_mess)
    driver.get(url)
    driver.implicitly_wait(5)

    click_with_retry(driver, CHAT_LOCATOR)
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
            place.click()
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
    if FILE_MENU_SELECTOR:
        click_with_retry(driver, (By.CSS_SELECTOR, FILE_MENU_SELECTOR))
    return WebDriverWait(driver, timeout).until(
        lambda d: d.execute_script("return window.__fileInput || null;")
    )


def attach_file(driver, file_path):
    """Прикрепляет файл без нативного диалога выбора файла.

    Основной способ: перехватываем input[type=file], который сайт открывает по клику
    на «Send files», и отправляем путь в него.
    Запасной: синтетическое событие paste с файлом в поле ввода.
    """
    try:
        file_input = capture_file_input(driver)
        file_input.send_keys(os.path.abspath(file_path))
        logging.info("Файл передан в перехваченный input[type=file]: %s", file_path)
        return
    except Exception:
        logging.exception("Не удалось передать файл через перехваченный input")

    logging.info(
        "В DOM сейчас input[type=file]: %d шт.",
        len(driver.find_elements(By.CSS_SELECTOR, FILE_INPUT_SELECTOR)),
    )
    logging.info("Используем событие paste")
    with open(file_path, "rb") as f:
        b64 = base64.b64encode(f.read()).decode("ascii")
    mime = mimetypes.guess_type(file_path)[0] or "application/octet-stream"

    place = message_input(driver)
    place.click()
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
        place.click()
        place.send_keys(Keys.ENTER)

    logging.info("Файл отправлен: %s", file_path)


# ===================== FIXTURES =====================

@pytest.fixture(scope="module")
def yamessenger_web():
    """Запускает Chrome с сохранённым профилем и открывает чат; закрывает браузер после тестов модуля."""
    ReportFolder("C:/Reports/Web_mess/Yamessenger").create_folder()

    driver = None
    try:
        with screenshot_on_failure("yamessenger_start"):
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

def test_send_message(yamessenger_web):
    with screenshot_on_failure("yamessenger_message"):
        send_message(yamessenger_web, message)
        time.sleep(3)
        wait_for_db_record(lambda: check_database(message=message), "сообщение")


def test_send_file(yamessenger_web):
    file_name = create_test_file(
        folder=FILES_DIR,
        prefix="Web_Yamessenger",
        extension=".pdf",
        size_bytes=1 * 160 * 165,
    )
    file_path = os.path.join(FILES_DIR, file_name)

    with screenshot_on_failure("yamessenger_file"):
        send_file(yamessenger_web, file_path)
        time.sleep(3)
        wait_for_db_record(lambda: check_database(file_name=file_name), "файл")


if __name__ == "__main__":
    pytest.main([__file__, "-v"])