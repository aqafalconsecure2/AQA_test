import ctypes
import logging
import os
import subprocess
import time

import psutil
import pyautogui
import win32api
import win32con
import win32gui
import win32process


# ===================== WINDOWS API =====================

_user32 = ctypes.windll.user32

_user32.IsHungAppWindow.argtypes = [ctypes.c_void_p]
_user32.IsHungAppWindow.restype = ctypes.c_int

VK_F24 = 0x87             # клавиша F24: на клавиатурах её нет, приложения на неё не реагируют
KEYEVENTF_KEYUP = 0x0002


def is_hung(hwnd):
    """Проверяет, зависло ли окно Windows."""
    try:
        return bool(_user32.IsHungAppWindow(hwnd))
    except Exception:
        return True


# ===================== START APP =====================

class StartApp:

    def __init__(
        self,
        app_path,
        process_name=None,
        window_title=None,
        min_width=300,
        min_height=300,
        launch=None,
    ):
        """
        launch - необязательный способ запуска вместо прямого запуска app_path
        (нужен для Store/UWP-приложений, чей exe лежит в недоступной WindowsApps):
          - строка "shell:AppsFolder\\<AUMID>" - запуск через explorer;
          - строка-протокол ("whatsapp:", "https://...") - запуск через os.startfile;
          - любая другая строка - командная строка;
          - callable - вызывается без аргументов.
        При заданном launch app_path может быть None, но тогда обязателен process_name.
        """
        if not app_path and not process_name:
            raise ValueError("Нужно указать app_path или process_name")

        self.app_path = app_path
        self.launch = launch
        self.process_name = process_name or os.path.basename(app_path)
        self.window_title = window_title

        self.min_width = min_width
        self.min_height = min_height

        self.hwnd = None
        self.pid = None

    # ==================================================
    # ЗАПУСК ПРИЛОЖЕНИЯ
    # ==================================================

    def start_chat(self):
        if self.launch:
            self._start_by_launch()
        else:
            if not os.path.isfile(self.app_path):
                raise FileNotFoundError(f"Приложение не найдено: {self.app_path}")

            logging.info("Запуск приложения: %s", self.app_path)

            os.startfile(self.app_path)

        logging.info("Команда запуска %s отправлена", self.process_name)

    def _start_by_launch(self):
        launch = self.launch

        if callable(launch):
            logging.info("Запуск приложения через функцию запуска")
            launch()
        elif launch.lower().startswith("shell:"):
            logging.info("Запуск приложения через explorer: %s", launch)
            subprocess.Popen(["explorer.exe", launch])
        elif launch.endswith(":") or "://" in launch:
            logging.info("Запуск приложения по ссылке: %s", launch)
            os.startfile(launch)
        else:
            logging.info("Запуск приложения командой: %s", launch)
            subprocess.Popen(launch, shell=True)

    # ==================================================
    # ПОИСК ПРОЦЕССОВ
    # ==================================================

    def _get_processes(self):
        processes = []

        for proc in psutil.process_iter(["pid", "name"]):
            try:
                name = proc.info["name"]

                if name and name.lower() == self.process_name.lower():
                    processes.append(proc)

            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue

        return processes

    def _pids(self):
        return {proc.pid for proc in self._get_processes()}

    # ==================================================
    # ДИАГНОСТИКА ПРОЦЕССОВ
    # ==================================================

    def _log_processes(self):
        processes = self._get_processes()

        if not processes:
            logging.warning("Процесс %s не найден", self.process_name)
            return

        for proc in processes:
            try:
                logging.info(
                    "Процесс: %s | PID: %s | Статус: %s",
                    proc.name(), proc.pid, proc.status(),
                )
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue

    # ==================================================
    # ПОИСК ГЛАВНОГО ОКНА
    # ==================================================

    def _find_window(self):
        pids = self._pids()

        if not pids:
            return None

        found = []

        def callback(hwnd, _):
            try:
                if not win32gui.IsWindow(hwnd):
                    return

                if not win32gui.IsWindowVisible(hwnd):
                    return

                # Исключаем окна с владельцем
                if win32gui.GetWindow(hwnd, win32con.GW_OWNER):
                    return

                # Проверяем PID окна
                _, pid = win32process.GetWindowThreadProcessId(hwnd)

                if pid not in pids:
                    return

                title = win32gui.GetWindowText(hwnd)

                # Фильтр по заголовку, если задан
                if self.window_title:
                    if self.window_title.lower() not in title.lower():
                        return

                # Проверяем размеры окна
                left, top, right, bottom = win32gui.GetWindowRect(hwnd)
                width = right - left
                height = bottom - top

                if width < self.min_width or height < self.min_height:
                    return

                found.append({
                    "hwnd": hwnd,
                    "pid": pid,
                    "title": title,
                    "area": width * height,
                })

            except Exception as exc:
                logging.debug("Ошибка проверки HWND %s: %s", hwnd, exc)

        win32gui.EnumWindows(callback, None)

        if not found:
            return None

        # Выбираем самое большое окно
        found.sort(key=lambda item: item["area"], reverse=True)

        selected = found[0]
        self.pid = selected["pid"]

        return selected["hwnd"]

    # ==================================================
    # ИНФОРМАЦИЯ ОБ ОКНЕ
    # ==================================================

    def _snapshot(self, hwnd):
        title = win32gui.GetWindowText(hwnd)
        rect = win32gui.GetWindowRect(hwnd)
        return title, rect

    # ==================================================
    # ОЖИДАНИЕ ЗАПУСКА ПРОЦЕССА
    # ==================================================

    def wait_process(self, timeout=30):
        deadline = time.monotonic() + timeout

        logging.info("Ожидание процесса %s", self.process_name)

        while time.monotonic() < deadline:
            processes = self._get_processes()

            if processes:
                logging.info("Процесс найден. PID: %s", [p.pid for p in processes])
                return True

            time.sleep(0.5)

        self._log_processes()

        raise TimeoutError(
            f"Процесс {self.process_name} не запустился за {timeout} секунд"
        )

    # ==================================================
    # ВОССТАНОВЛЕНИЕ ОКНА
    # ==================================================

    def restore_window(self, hwnd):
        try:
            if win32gui.IsIconic(hwnd):
                logging.info("Восстанавливаем свёрнутое окно")
                win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
                time.sleep(0.5)

            return True

        except Exception:
            logging.exception("Не удалось восстановить окно")
            return False

    # ==================================================
    # ОЖИДАНИЕ ГОТОВНОСТИ ОКНА
    # ==================================================

    def wait_ready(self, timeout=90, stable_checks=4, interval=0.5):
        deadline = time.monotonic() + timeout

        last_snapshot = None
        stable_count = 0

        logging.info("Ожидание готовности окна %s", self.process_name)

        while time.monotonic() < deadline:
            hwnd = self._find_window()

            if hwnd is None:
                stable_count = 0
                last_snapshot = None
                time.sleep(interval)
                continue

            try:
                if not win32gui.IsWindow(hwnd):
                    time.sleep(interval)
                    continue

                self.restore_window(hwnd)

                if is_hung(hwnd):
                    logging.warning("Окно HWND %s не отвечает", hwnd)
                    stable_count = 0
                    last_snapshot = None
                    time.sleep(interval)
                    continue

                snapshot = self._snapshot(hwnd)

                if snapshot == last_snapshot:
                    stable_count += 1
                else:
                    stable_count = 1
                    last_snapshot = snapshot

                logging.info(
                    "Окно обнаружено: %r | Проверка %d/%d",
                    snapshot[0], stable_count, stable_checks,
                )

                if stable_count >= stable_checks:
                    self.hwnd = hwnd

                    logging.info(
                        "Окно готово: %s | HWND: %s | PID: %s",
                        snapshot[0], hwnd, self.pid,
                    )

                    return hwnd

            except Exception:
                logging.exception("Ошибка проверки окна")
                stable_count = 0
                last_snapshot = None

            time.sleep(interval)

        # Диагностика при таймауте
        logging.error("Не удалось обнаружить готовое окно %s", self.process_name)

        self._log_processes()

        raise TimeoutError(
            f"Окно {self.process_name} не стало готовым за {timeout} секунд"
        )

    # ==================================================
    # ВЫВОД ОКНА НА ПЕРЕДНИЙ ПЛАН
    # ==================================================

    def _force_foreground(self, hwnd):
        """
        Надёжный вывод окна на передний план.

        Windows разрешает SetForegroundWindow только процессу, который
        недавно получал пользовательский ввод. Из-под агента Jenkins это
        условие не выполняется, поэтому:
          1) имитируем пользовательский ввод клавишей F24 (снимает блокировку
             смены переднего плана; Alt использовать нельзя: Electron-приложения,
             например Signal, показывают по нему меню и перехватывают дальнейший ввод);
          2) подключаем поток к потоку текущего активного окна;
          3) кратко делаем окно TOPMOST и возвращаем обратно.
        """
        # 1. Имитация ввода клавишей F24
        _user32.keybd_event(VK_F24, 0, 0, 0)
        _user32.keybd_event(VK_F24, 0, KEYEVENTF_KEYUP, 0)

        fg = win32gui.GetForegroundWindow()
        cur_tid = win32api.GetCurrentThreadId()
        fg_tid = win32process.GetWindowThreadProcessId(fg)[0] if fg else 0

        attached = False
        try:
            # 2. Подключение к потоку активного окна
            if fg_tid and fg_tid != cur_tid:
                win32process.AttachThreadInput(cur_tid, fg_tid, True)
                attached = True

            # 3. Кратковременный TOPMOST
            flags = (
                win32con.SWP_NOMOVE
                | win32con.SWP_NOSIZE
                | win32con.SWP_SHOWWINDOW
            )
            win32gui.SetWindowPos(hwnd, win32con.HWND_TOPMOST, 0, 0, 0, 0, flags)
            win32gui.SetWindowPos(hwnd, win32con.HWND_NOTOPMOST, 0, 0, 0, 0, flags)

            win32gui.BringWindowToTop(hwnd)
            win32gui.SetForegroundWindow(hwnd)

        finally:
            if attached:
                win32process.AttachThreadInput(cur_tid, fg_tid, False)

    def _is_foreground(self, hwnd):
        fg = win32gui.GetForegroundWindow()

        if fg == hwnd:
            return True

        # Допускаем другое окно того же процесса (например, диалог Telegram)
        if fg and self.pid:
            try:
                return win32process.GetWindowThreadProcessId(fg)[1] == self.pid
            except Exception:
                return False

        return False

    def focus(self, timeout=15):
        if self.hwnd is None:
            raise RuntimeError("Окно не найдено. Сначала вызовите wait_ready()")

        deadline = time.monotonic() + timeout

        logging.info("Перевод окна %s на передний план", self.process_name)

        while time.monotonic() < deadline:
            if not win32gui.IsWindow(self.hwnd):
                raise RuntimeError("Окно приложения было закрыто")

            self.restore_window(self.hwnd)

            # Окно уже на переднем плане - ничего не трогаем (лишний ввод не нужен)
            if self._is_foreground(self.hwnd):
                logging.info("Окно уже на переднем плане")
                return True

            try:
                self._force_foreground(self.hwnd)
            except Exception:
                logging.exception("Ошибка при выводе окна на передний план")

            if self._is_foreground(self.hwnd):
                logging.info("Окно успешно переведено на передний план")
                return True

            time.sleep(0.5)

        # Диагностика: кто держит передний план
        fg = win32gui.GetForegroundWindow()
        logging.error(
            "Передний план: HWND=%s, заголовок=%r",
            fg, win32gui.GetWindowText(fg) if fg else None,
        )

        raise TimeoutError(
            f"Не удалось активировать окно {self.process_name} за {timeout} секунд"
        )

    # ==================================================
    # КЛИК ВНУТРИ ОКНА (передача клавиатурного фокуса)
    # ==================================================

    def click_inside(self, rel_x=0.5, rel_y=0.5):
        """
        Кликает внутри окна; координаты - доли ширины/высоты клиентской области.

        Нужно приложениям на WebView2/Chromium: окно уже на переднем плане,
        но клавиатурный фокус не передан внутрь страницы, поэтому горячие клавиши
        (Ctrl+F и т.п.) не работают, пока не кликнуть внутри окна.
        Кликать нужно в нейтральное место, где нет кнопок и ссылок.
        """
        if self.hwnd is None:
            raise RuntimeError("Окно не найдено. Сначала вызовите wait_ready()")

        _, _, right, bottom = win32gui.GetClientRect(self.hwnd)
        x, y = win32gui.ClientToScreen(
            self.hwnd, (int(right * rel_x), int(bottom * rel_y))
        )

        logging.info("Клик внутри окна %s: (%d, %d)", self.process_name, x, y)

        pyautogui.click(x, y)
        time.sleep(0.5)

    # ==================================================
    # ПОЛНЫЙ ЗАПУСК
    # ==================================================

    def run(self, timeout=90, process_timeout=30, focus_timeout=15):
        logging.info("========== ЗАПУСК %s ==========", self.process_name)

        self.start_chat()

        self.wait_process(timeout=process_timeout)

        self.wait_ready(timeout=timeout)

        self.focus(timeout=focus_timeout)

        logging.info("========== %s УСПЕШНО ЗАПУЩЕН ==========", self.process_name)

        return self.hwnd