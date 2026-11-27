import logging
import os
import time
import ctypes

import psutil
import win32con
import win32gui
import win32process

_user32 = ctypes.windll.user32
_user32.IsHungAppWindow.argtypes = [ctypes.c_void_p]
_user32.IsHungAppWindow.restype = ctypes.c_int

def is_hung(hwnd) -> bool:
    return bool(_user32.IsHungAppWindow(hwnd))

class StartApp:
    def __init__(self, app_path, process_name=None, window_title=None):
        self.app_path = app_path
        self.process_name = process_name or os.path.basename(app_path)
        self.window_title = window_title      # необязательно: часть заголовка окна
        self.hwnd = None

    # ---------- запуск ----------
    def start_chat(self):
        if not os.path.isfile(self.app_path):
            raise FileNotFoundError(f"Приложение не найдено: {self.app_path}")
        logging.info("Запуск приложения: %s", self.app_path)
        os.startfile(self.app_path)

    # ---------- поиск окна ----------
    def _pids(self):
        name = self.process_name.lower()
        return {p.pid for p in psutil.process_iter(["name"])
                if p.info["name"] and p.info["name"].lower() == name}

    def _find_window(self):
        pids = self._pids()
        found = []

        def cb(hwnd, _):
            if not win32gui.IsWindowVisible(hwnd):
                return
            if win32gui.GetWindow(hwnd, win32con.GW_OWNER):    # пропустить дочерние всплывающие
                return
            title = win32gui.GetWindowText(hwnd)
            if not title:
                return
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            if pid not in pids:
                return
            if self.window_title and self.window_title.lower() not in title.lower():
                return
            if not win32gui.IsIconic(hwnd):
                l, t, r, b = win32gui.GetWindowRect(hwnd)
                if r - l < 300 or b - t < 300:                 # заставка или трей-окно
                    return
            found.append(hwnd)

        win32gui.EnumWindows(cb, None)
        return found[0] if found else None
    
    def _snapshot(self, hwnd):
        return (win32gui.GetWindowText(hwnd), win32gui.GetWindowRect(hwnd))    

    def wait_ready(self, timeout=60, stable_checks=4, interval=0.5, max_cpu=15):
        """
        Ждёт, пока главное окно появится, не зависнет и перестанет меняться.
        Возвращает hwnd, при таймауте бросает TimeoutError.
        """
        deadline = time.monotonic() + timeout
        last, stable = None, 0

        while time.monotonic() < deadline:
            hwnd = self._find_window()
            if hwnd and not is_hung(hwnd):
                if win32gui.IsIconic(hwnd):
                    win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
                snap = self._snapshot(hwnd)
                stable = stable + 1 if snap == last else 1
                last = snap

                if stable >= stable_checks and self._cpu_idle(max_cpu):
                    self.hwnd = hwnd
                    logging.info("Окно готово: %r", snap[0])
                    return hwnd
            else:
                last, stable = None, 0
            time.sleep(interval)

        raise TimeoutError(f"Окно {self.process_name} не стало готовым за {timeout} с")

    def _cpu_idle(self, max_cpu):
        pids = self._pids()
        if not pids:
            return False
        total = 0.0
        for pid in pids:
            try:
                total += psutil.Process(pid).cpu_percent(interval=0.2)
            except psutil.NoSuchProcess:
                pass
        return total <= max_cpu

    # ---------- фокус ----------
    def focus(self, timeout=10):
        import pyautogui
        if self.hwnd is None:
            raise RuntimeError("Окно ещё не найдено, вызовите wait_ready()")
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if win32gui.IsIconic(self.hwnd):
                win32gui.ShowWindow(self.hwnd, win32con.SW_RESTORE)
            try:
                win32gui.SetForegroundWindow(self.hwnd)
            except Exception:
                pyautogui.press("alt")       # обход блокировки смены окна в Windows
                time.sleep(0.3)
                continue
            if win32gui.GetForegroundWindow() == self.hwnd:
                return
            time.sleep(0.3)
        raise RuntimeError("Не удалось вывести окно на передний план")

    def run(self, timeout=60):
        self.start_chat()
        self.wait_ready(timeout=timeout)
        self.focus()