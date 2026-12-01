import json
import logging
import os
import subprocess
import time

import psutil
import requests
import websocket

EXE = r"C:\Program Files\Yandex\YandexTelemost\YandexTelemost.exe"
PORT = 9222
SEARCH = 'input[data-testid="orb-textinput-input"]'
COMPOSER = ".ProseMirror"


class TelemostClient:
    def __init__(self, exe=EXE, port=PORT):
        self.exe, self.port = exe, port
        self.ws = None
        self._id = 0

    # ---------- запуск ----------
    def close_app(self):
        for p in psutil.process_iter(["name"]):
            try:
                if p.info["name"] in ("YandexTelemost.exe", "QtWebEngineProcess.exe"):
                    p.terminate()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        time.sleep(3)

    def start(self, timeout=60):
        self.close_app()
        env = os.environ.copy()
        env["QTWEBENGINE_REMOTE_DEBUGGING"] = str(self.port)
        subprocess.Popen(
            [self.exe], env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=0x00000008 | 0x00000200,
        )
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                pages = requests.get(f"http://127.0.0.1:{self.port}/json", timeout=2).json()
                if any(p.get("type") == "page" for p in pages):
                    return
            except requests.RequestException:
                pass
            time.sleep(1)
        raise RuntimeError("Порт отладки не открылся")

    # ---------- CDP ----------
    def connect(self):
        pages = requests.get(f"http://127.0.0.1:{self.port}/json", timeout=5).json()
        page = next(p for p in pages if p.get("type") == "page")
        self.ws = websocket.create_connection(
            page["webSocketDebuggerUrl"], timeout=15, suppress_origin=True
        )

    def call(self, method, **params):
        self._id += 1
        mid = self._id
        self.ws.send(json.dumps({"id": mid, "method": method, "params": params}))
        while True:
            data = json.loads(self.ws.recv())
            if data.get("id") == mid:
                if "error" in data:
                    raise RuntimeError(data["error"])
                return data.get("result", {})

    def js(self, expression):
        r = self.call("Runtime.evaluate", expression=expression,
                      returnByValue=True, awaitPromise=True)
        if "exceptionDetails" in r:
            raise RuntimeError(r["exceptionDetails"])
        return r["result"].get("value")

    def click_at(self, x, y):
        for t in ("mouseMoved", "mousePressed", "mouseReleased"):
            self.call("Input.dispatchMouseEvent", type=t, x=x, y=y,
                      button="left", clickCount=1)

    def center(self, selector):
        return self.js(f"""(() => {{
            const el = document.querySelector({json.dumps(selector)});
            if (!el) return null;
            const r = el.getBoundingClientRect();
            return {{x: r.x + r.width / 2, y: r.y + r.height / 2}};
        }})()""")

    # ---------- действия ----------
    def open_chat(self, name, timeout=15):
        # 1. фокус в поиск, выделить старый текст и вставить имя
        if not self.js(f"""(() => {{
            const el = document.querySelector({json.dumps(SEARCH)});
            if (!el) return false;
            el.focus(); el.select(); return true;
        }})()"""):
            raise RuntimeError("Поле поиска не найдено")
        self.call("Input.insertText", text=name)      # кириллица работает без буфера
        time.sleep(1.5)

        # 2. найти в результатах самый вложенный элемент с этим текстом
        target = self.js(f"""(() => {{
            const name = {json.dumps(name)}.toLowerCase();
            const input = document.querySelector({json.dumps(SEARCH)});
            let best = null;
            for (const el of document.querySelectorAll('body *')) {{
                if (el === input || el.contains(input)) continue;
                if (el.children.length) continue;                 // только листья
                const t = (el.textContent || '').trim().toLowerCase();
                if (!t.includes(name)) continue;
                const r = el.getBoundingClientRect();
                if (r.width === 0 || r.height === 0) continue;
                const exact = t === name;
                if (!best || (exact && !best.exact)) best = {{x: r.x + r.width/2, y: r.y + r.height/2, exact}};
            }}
            return best;
        }})()""")
        if not target:
            raise RuntimeError(f"В результатах поиска нет: {name}")
        self.click_at(target["x"], target["y"])

        # 3. дождаться поля сообщения и поставить в него фокус
        deadline = time.time() + timeout
        while time.time() < deadline:
            pos = self.center(COMPOSER)
            if pos:
                self.click_at(pos["x"], pos["y"])
                logging.info("Чат открыт: %s", name)
                return
            time.sleep(0.5)
        raise RuntimeError("Поле сообщения не появилось")

    def close(self):
        if self.ws:
            self.ws.close()
            self.ws = None