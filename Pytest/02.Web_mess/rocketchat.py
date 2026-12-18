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
ROCKETCHAT_URL = "https://open.rocket.chat/"
CHAT_NAME = "aby.cho"                        # имя собеседника в списке чатов
name_mess = "Web_Rocketchat"

CHAT_XPATH = f"//div[normalize-space()='{CHAT_NAME}']"
# Вместо длинной цепочки rcx-css-* классов (они хешированные) ищем по устойчивому js-классу
MESSAGE_INPUT_SELECTOR = "textarea.js-input-message"
FILE_INPUT_SELECTOR = 'input[type="file"]'
ATTACH_BUTTON_SELECTOR = '[data-qa-id="file-upload"]'
# Пункт меню вложений. В исходнике этот шаг был закомментирован, т.е. «file-upload»
# сразу открывает выбор файла. Если у вас появляется ещё одно меню — укажите здесь
# CSS-селектор нужного пункта.
FILE_MENU_SELECTOR = None
# Кнопка отправки: сначала кнопка подтверждения в окне предпросмотра файла,
# иначе иконка отправки в поле ввода (имя иконки rcx-icon--name-send устойчиво).
SEND_BUTTON_SELECTOR = ".rcx-modal .rcx-button--primary, .rcx-icon--name-send"

IMPLICIT_WAIT = 5

# Крестики всплывающих окон Rocket.Chat: тосты, баннеры, подсказки, окна входа.
# Если какое-то окно не закрывается, добавьте сюда селектор его крестика (DevTools -> Copy selector);
# в лог пишется, что именно было закрыто («Закрыто всплывающее окно: ...»).
# ВАЖНО: окно предпросмотра файла (.rcx-modal) сюда не входит - в нём находится кнопка отправки файла.
POPUP_CLOSE_SELECTORS = [
    '.rcx-toastbar [aria-label="Close"]',
    '.rcx-toastbar [aria-label="Закрыть"]',
    '.rcx-banner [aria-label="Close"]',
    '.rcx-banner [aria-label="Закрыть"]',
    '.rcx-callout [aria-label="Close"]',
    '.rcx-tooltip [aria-label="Close"]',
    '[role="dialog"] [aria-label="Close"]',
    '[role="dialog"] [aria-label="Закрыть"]',
    '[class*="popup" i] [class*="close" i]',
    '[class*="onboarding" i] [class*="close" i]',
    '[class*="cookie" i] button',
]
# Кнопки подтверждения в подсказках и баннерах по тексту
POPUP_BUTTON_XPATH = (
    "//div[contains(@class,'rcx-banner') or contains(@class,'cookie') or contains(@class,'popup')]"
    "//button[normalize-space()='Понятно' or normalize-space()='Got it' "
    "or normalize-space()='Не сейчас' or normalize-space()='Not now' "
    "or normalize-space()='Dismiss' or normalize-space()='Accept' "
    "or normalize-space()='Пропустить' or normalize-space()='Skip']"
)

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


def dismiss_popups(driver, rounds=3, settle=1.0):
    """Закрывает всплывающие окна Rocket.Chat: баннеры, тосты, окна входа.

    Делает несколько проходов: после закрытия одного окна может появиться следующее.
    Нажатия идут через JS, поэтому их не перехватывает другое окно.
    Возвращает число закрытых окон.
    """
    selector = ", ".join(POPUP_CLOSE_SELECTORS)    # один поиск вместо нескольких
    closed = 0

    # Без этого каждый поиск «ничего не найдено» ждал бы IMPLICIT_WAIT секунд
    driver.implicitly_wait(0)
    try:
        for _ in range(rounds):
            closed_now = 0
            candidates = driver.find_elements(By.CSS_SELECTOR, selector)
            candidates += driver.find_elements(By.XPATH, POPUP_BUTTON_XPATH)
            for el in candidates:
                try:
                    if not el.is_displayed():
                        continue
                    label = (
                        el.get_attribute("aria-label")
                        or (el.text or "").strip()
                        or el.get_attribute("class")
                    )
                    driver.execute_script("arguments[0].click();", el)
                    logging.info("Закрыто всплывающее окно: %s", label)
                    closed_now += 1
                except StaleElementReferenceException:
                    continue    # окно уже исчезло

            if not closed_now:
                break
            closed += closed_now
            time.sleep(settle)
    finally:
        driver.implicitly_wait(IMPLICIT_WAIT)

    return closed


def close_overlays(driver):
    """Страховка: Esc закрывает большинство модальных окон, если селектор не подошёл.

    Не вызывайте, пока в поле отправки висит вложение: Esc может его отменить.
    """
    try:
        ActionChains(driver).send_keys(Keys.ESCAPE).perform()
        time.sleep(0.5)
    except Exception:
        logging.exception("Не удалось закрыть окно клавишей Esc")


def focus_input(driver, element):
    """Ставит фокус в поле ввода; если клик перехвачен окном - закрывает его и фокусирует через JS."""
    try:
        element.click()
    except ElementClickInterceptedException:
        logging.warning("Клик по полю ввода перехвачен, закрываем всплывающие окна и фокусируем через JS")
        dismiss_popups(driver)
        driver.execute_script("arguments[0].focus();", element)


def safe_click(driver, element):
    """Клик по кнопке отправки; при перехвате кликает через JS.

    Всплывающие окна здесь НЕ закрываем: кнопка может быть в модальном окне
    предпросмотра файла (.rcx-modal), и его закрытие отменило бы отправку.
    """
    try:
        element.click()
    except ElementClickInterceptedException:
        logging.warning("Клик перехвачен, кликаем через JS")
        driver.execute_script("arguments[0].click();", element)


def click_with_retry(driver, locator, attempts=5, timeout=15):
    """Кликает по элементу.

    Страница перерисовалась (stale): находит элемент заново.
    Клик перехвачен всплывающим окном: закрывает его и повторяет;
    на последней попытке кликает через JS в обход перекрывающего элемента.
    """
    for attempt in range(1, attempts + 1):
        try:
            element = WebDriverWait(driver, timeout).until(
                EC.element_to_be_clickable(locator)
            )
            element.click()
            return element
        except StaleElementReferenceException:
            logging.warning("Элемент обновился в DOM, попытка %d/%d", attempt, attempts)
        except ElementClickInterceptedException as e:
            logging.warning(
                "Клик перехвачен всплывающим окном, попытка %d/%d: %s",
                attempt, attempts, str(e).splitlines()[0][:400],
            )
            dismiss_popups(driver)
            if attempt > 1:
                close_overlays(driver)
            if attempt == attempts:
                logging.warning("Кликаем через JS в обход перекрывающего элемента")
                driver.execute_script("arguments[0].click();", element)
                return element

    raise RuntimeError(f"Не удалось кликнуть по элементу {locator} за {attempts} попыток")


def open_chat(driver, url=ROCKETCHAT_URL):
    logging.info("Открываем %s Web", name_mess)
    driver.get(url)
    driver.implicitly_wait(IMPLICIT_WAIT)

    # Ждём список чатов, затем убираем всплывающие окна
    WebDriverWait(driver, 30).until(EC.presence_of_element_located((By.XPATH, CHAT_XPATH)))
    dismiss_popups(driver, settle=2)
    close_overlays(driver)     # на загрузке в поле отправки ничего нет, Esc безопасен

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
    dismiss_popups(driver)    # окна могли появиться уже после открытия чата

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
    if FILE_MENU_SELECTOR:
        click_with_retry(driver, (By.CSS_SELECTOR, FILE_MENU_SELECTOR))
    return WebDriverWait(driver, timeout).until(
        lambda d: d.execute_script("return window.__fileInput || null;")
    )


def attach_file(driver, file_path):
    """Прикрепляет файл без нативного диалога выбора файла.

    Основной способ: перехватываем input[type=file], который сайт создаёт по клику
    на «file-upload», и отправляем путь в него.
    Запасной: синтетическое событие paste с файлом в поле ввода.
    """
    dismiss_popups(driver)    # окна могут перекрывать кнопку вложений

    try:
        file_input = capture_file_input(driver)
        file_input.send_keys(os.path.abspath(file_path))
        logging.info("Файл передан в перехваченный input[type=file]: %s", file_path)
        return
    except Exception:
        logging.exception("Не удалось передать файл через перехваченный input")
        close_overlays(driver)    # закрываем оставшееся открытым меню (файл ещё не прикреплён)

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
    time.sleep(3)  # ждём, пока вложение прогрузится / появится окно предпросмотра

    buttons = [
        b for b in driver.find_elements(By.CSS_SELECTOR, SEND_BUTTON_SELECTOR)
        if b.is_displayed()
    ]
    if buttons:
        safe_click(driver, buttons[0])
        logging.info("Отправка подтверждена кнопкой")
    else:
        logging.info("Кнопка отправки не найдена, жмём Enter")
        place = message_input(driver)
        focus_input(driver, place)
        place.send_keys(Keys.ENTER)

    logging.info("Файл отправлен: %s", file_path)


# ===================== FIXTURES =====================

@pytest.fixture(scope="module")
def rocketchat_web():
    """Запускает Chrome с сохранённым профилем и открывает чат; закрывает браузер после тестов модуля."""
    ReportFolder("C:/Reports/Web_mess/Rocketchat").create_folder()

    driver = None
    try:
        with screenshot_on_failure("rocketchat_start"):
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

def test_send_message(rocketchat_web):
    with screenshot_on_failure("rocketchat_message"):
        send_message(rocketchat_web, message)
        time.sleep(3)
        wait_for_db_record(lambda: check_database(message=message), "сообщение")


def test_send_file(rocketchat_web):
    file_name = create_test_file(
        folder=FILES_DIR,
        prefix="Web_Rocketchat",
        extension=".pdf",
        size_bytes=1 * 146 * 163,
    )
    file_path = os.path.join(FILES_DIR, file_name)

    with screenshot_on_failure("rocketchat_file"):
        send_file(rocketchat_web, file_path)
        time.sleep(3)
        wait_for_db_record(lambda: check_database(file_name=file_name), "файл")


if __name__ == "__main__":
    pytest.main([__file__, "-v"])