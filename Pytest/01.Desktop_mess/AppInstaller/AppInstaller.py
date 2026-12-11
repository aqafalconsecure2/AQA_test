import logging
import os
import subprocess
import time

import psutil


class AppInstaller:
    """Запуск установщика (.exe или .msi).

    Обратная совместимость: при вызове AppInstaller(installer_path, install_args)
    поведение прежнее: успех только при коде 0, без ожидания msiexec.

    Дополнительные возможности включаются явно:
      success_codes - допустимые коды возврата (например, (0, 3010, 100) для Viber)
      wait_idle     - после установщика дождаться завершения msiexec/бутстраппера
    """

    # Процессы, пока работают которые установка считается незавершённой
    INSTALLER_PROCESSES = {"msiexec.exe", "vibersetup.exe"}

    def __init__(self, installer_path, install_args=None,
                 success_codes=(0,), wait_idle=False):
        self.installer_path = installer_path
        self.install_args = install_args or []
        self.success_codes = set(success_codes)
        self.wait_idle = wait_idle

    def get_install_command(self):
        ext = os.path.splitext(self.installer_path)[1].lower()

        # Если MSI, запускаем через msiexec
        if ext == ".msi":
            return [
                "msiexec",
                "/i",
                self.installer_path,
                "/qn",
            ] + self.install_args

        # Если EXE, запускаем напрямую
        return [self.installer_path] + self.install_args

    def _busy_installers(self):
        """Список активных процессов установки (служебный msiexec /V игнорируется)."""
        busy = []
        for p in psutil.process_iter(["name", "cmdline"]):
            try:
                name = (p.info["name"] or "").lower()
                if name not in self.INSTALLER_PROCESSES:
                    continue

                cmd = " ".join(p.info["cmdline"] or []).lower()
                # Служебный экземпляр службы Windows Installer висит в памяти и без установки
                if name == "msiexec.exe" and " /v" in cmd:
                    continue

                busy.append(name)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        return busy

    def wait_until_idle(self, timeout=180, quiet_for=10):
        """Ждёт, пока установщики не исчезнут и не продержатся так quiet_for секунд."""
        deadline = time.monotonic() + timeout
        quiet_since = None

        while time.monotonic() < deadline:
            if self._busy_installers():
                quiet_since = None
            else:
                if quiet_since is None:
                    quiet_since = time.monotonic()
                if time.monotonic() - quiet_since >= quiet_for:
                    return True
            time.sleep(2)

        return False

    def install(self, timeout=None):
        if not os.path.exists(self.installer_path):
            logging.error("Файл инсталлятора не найден.")
            return False

        command = self.get_install_command()
        logging.info("Запуск установки: %s", " ".join(command))

        try:
            result = subprocess.run(
                command,
                timeout=timeout,
                check=False
            )
        except subprocess.TimeoutExpired:
            logging.error("Превышено время ожидания установки.")
            return False
        except OSError:
            logging.exception("Ошибка запуска процесса")
            return False
        except Exception:
            logging.exception("Неожиданная ошибка")
            return False

        if result.returncode not in self.success_codes:
            logging.error("Установщик завершился с кодом: %s", result.returncode)
            # Даже при ошибке дожидаемся завершения фоновой установки,
            # чтобы следующие шаги не работали с наполовину записанными файлами
            if self.wait_idle:
                self.wait_until_idle()
            return False

        if result.returncode != 0:
            logging.info("Установщик завершился с допустимым кодом: %s", result.returncode)

        if self.wait_idle and not self.wait_until_idle():
            logging.error("msiexec не завершился за отведённое время")
            return False

        logging.info("Установка завершена успешно.")
        return True