import logging
import subprocess
import time

import psutil
import requests
from playwright.sync_api import sync_playwright


class MtsLinkClient:
    def __init__(self, exe_path, process_name="МТС Линк.exe", port=9222):
        self.exe_path = exe_path
        self.process_name = process_name
        self.port = port
        self._pw = None
        self.page = None

    def close_app(self):
        for p in psutil.process_iter(["name"]):
            try:
                if p.info["name"] and p.info["name"].lower() == self.process_name.lower():
                    p.terminate()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        time.sleep(3)

    def start(self, timeout=60):
        """Закрывает старый экземпляр и запускает клиент с портом отладки."""
        self.close_app()
        subprocess.Popen(
            [self.exe_path,
             f"--remote-debugging-port={self.port}",
             "--remote-allow-origins=*"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=0x00000008 | 0x00000200,   # отсоединить от родителя
        )
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                pages = requests.get(f"http://127.0.0.1:{self.port}/json", timeout=2).json()
                if any(p.get("type") == "page" for p in pages):
                    logging.info("Порт отладки открыт")
                    return
            except requests.RequestException:
                pass
            time.sleep(1)
        raise RuntimeError("Порт отладки не открылся")

    def connect(self):
        self._pw = sync_playwright().start()
        browser = self._pw.chromium.connect_over_cdp(f"http://127.0.0.1:{self.port}")
        self.page = next(
            pg for pg in browser.contexts[0].pages if "my.mts-link.ru" in pg.url
        )
        logging.info("Подключились к странице: %s", self.page.url)

    def open_dialog(self, url, timeout=15000):
        dialog_id = url.rstrip("/").split("/")[-1]
        self.page.goto(url, wait_until="domcontentloaded")
        self.page.wait_for_url(f"**/{dialog_id}", timeout=timeout)
        self.page.bring_to_front()
        self.page.wait_for_timeout(2000)   # дать интерфейсу дорисоваться
        logging.info("Диалог открыт: %s", self.page.url)

    def stop(self):
        """Отключает Playwright. Само приложение не закрывает."""
        if self._pw:
            self._pw.stop()
            self._pw = None