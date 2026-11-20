from __future__ import annotations

import logging
import os
import shutil
import subprocess
import time
from pathlib import Path
from urllib.parse import urlsplit

import requests

from ..ai.errors import LocalAIError
from ..config import Config

log = logging.getLogger(__name__)

_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


class QwenLifecycle:
    """Start the deep-analysis Qwen server for one job and stop it afterwards.

    The worker only stops a process it started itself. A server that was
    already running (for example, launched by the user) is left untouched.
    """

    def __init__(
        self,
        config: Config,
        *,
        url: str | None = None,
        allow_autostart: bool = True,
    ):
        self.config = config
        self.url = (url or config.deep_ai_url or config.llamacpp_url).rstrip("/")
        self.allow_autostart = allow_autostart
        self._process: subprocess.Popen[bytes] | None = None

    @property
    def owned_pid(self) -> int | None:
        return self._process.pid if self._process is not None else None

    def _parts(self):
        return urlsplit(self.url)

    def _is_local(self) -> bool:
        return (self._parts().hostname or "") in _LOCAL_HOSTS

    def available(self) -> bool:
        """Return True when the endpoint answers like an OpenAI model list."""
        try:
            response = requests.get(self.url + "/v1/models", timeout=3)
            if response.status_code != 200:
                return False
            data = response.json()
            return bool(data.get("data"))
        except (requests.RequestException, ValueError):
            return False

    def ensure_running(self) -> bool:
        """Ensure the server is up; return True if this object started it."""
        if self.available():
            log.info("Qwen уже запущен по адресу %s, не останавливаю его", self.url)
            return False
        if not self.allow_autostart or not self.config.deep_autostart:
            raise LocalAIError(
                f"Qwen не запущен по адресу {self.url}. "
                "Запустите llama-server вручную или включите DEEP_AUTOSTART=true."
            )
        if not self.config.deep_ai_url:
            raise LocalAIError(
                "DEEP_AI_URL не задан: воркер не знает, на каком порту "
                "запускать Qwen. Укажите, например, http://127.0.0.1:8081."
            )
        if not self._is_local():
            raise LocalAIError(
                f"Qwen недоступен по внешнему адресу {self.url}; "
                "автозапуск возможен только для локального сервера."
            )
        self._start()
        return True

    def _command(self) -> list[str]:
        executable = self.config.deep_llama_executable.strip() or "llama"
        resolved = shutil.which(executable)
        if resolved:
            executable = resolved
        args = list(self.config.deep_llama_args)
        parts = self._parts()
        host = parts.hostname or "127.0.0.1"
        port = parts.port or 8081
        if "--host" not in args:
            args.extend(["--host", host])
        if "--port" not in args:
            args.extend(["--port", str(port)])
        return [executable, *args]

    def _start(self) -> None:
        command = self._command()
        log_path = Path(self.config.deep_llama_log)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log.info("Запускаю Qwen: %s", " ".join(command))
        try:
            handle = log_path.open("ab")
        except OSError as exc:
            raise LocalAIError(
                f"Не удалось открыть лог Qwen {log_path}: {exc}"
            ) from exc

        creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        try:
            self._process = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=handle,
                stderr=subprocess.STDOUT,
                cwd=str(self.config.root),
                creationflags=creationflags,
            )
        except (OSError, ValueError) as exc:
            handle.close()
            raise LocalAIError(
                f"Не удалось запустить Qwen ({command[0]}): {exc}. "
                "Проверьте DEEP_LLAMA_EXECUTABLE и DEEP_LLAMA_ARGS."
            ) from exc
        finally:
            # The child inherited its own handle; the parent no longer needs it.
            handle.close()

        timeout = max(0.0, self.config.deep_start_timeout)
        deadline = time.monotonic() + timeout
        while True:
            if self.available():
                pid = self._process.pid if self._process is not None else "?"
                log.info("Qwen запущен (PID %s)", pid)
                return
            code = self._process.poll() if self._process is not None else None
            if code is not None:
                self._process = None
                raise LocalAIError(
                    f"Qwen завершился сразу после запуска (код {code}). "
                    f"Смотрите лог: {log_path}"
                )
            if time.monotonic() >= deadline:
                self.stop(force=True)
                raise LocalAIError(
                    f"Qwen не ответил за {timeout:.0f} сек. "
                    f"Смотрите лог: {log_path}"
                )
            time.sleep(2.0)

    def stop(self, *, force: bool = False) -> None:
        process = self._process
        self._process = None
        if process is None:
            return
        if not force and not self.config.deep_stop_after_job:
            log.info(
                "Qwen оставлен запущенным (DEEP_STOP_AFTER_JOB=false, PID %s)",
                process.pid,
            )
            return
        if process.poll() is not None:
            log.debug("Qwen уже завершился (PID %s)", process.pid)
            return
        log.info("Останавливаю Qwen (PID %s)", process.pid)
        try:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                log.warning("Qwen не завершился за 10 сек, убиваем принудительно")
                process.kill()
                process.wait(timeout=5)
        except Exception as exc:  # noqa: BLE001 - best-effort shutdown
            log.warning("Не удалось остановить Qwen (PID %s): %s", process.pid, exc)
