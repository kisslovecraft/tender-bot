from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import time
from urllib.parse import urlsplit

import requests

from ..config import Config
from .errors import LocalAIError
from .prompts import OUTPUT_SCHEMA

log = logging.getLogger(__name__)


class OllamaError(LocalAIError):
    pass


def parse_json_object(text: str) -> dict:
    """Parse a JSON object, tolerating markdown fences and trailing commas."""
    raw = (text or "").strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*", "", raw, flags=re.IGNORECASE)
        raw = re.sub(r"\s*```$", "", raw)

    candidates = [raw]
    start = raw.find("{")
    end = raw.rfind("}")
    if start >= 0 and end > start:
        candidates.append(raw[start : end + 1])

    for candidate in candidates:
        try:
            data = json.loads(candidate)
            if isinstance(data, dict):
                return data
        except json.JSONDecodeError:
            fixed = re.sub(r",\s*([}\]])", r"\1", candidate)
            try:
                data = json.loads(fixed)
                if isinstance(data, dict):
                    return data
            except json.JSONDecodeError:
                pass
    raise ValueError(f"модель вернула не JSON: {raw[:500]}")


def _model_matches(available: str, requested: str) -> bool:
    if available == requested:
        return True
    if requested in available:
        return True
    if ":" not in requested and available.split(":")[0] == requested:
        return True
    return False


def wait_for_ollama(
    client: "OllamaClient",
    timeout: float,
    interval: float = 5.0,
    *,
    clock=time.monotonic,
    sleep=time.sleep,
) -> None:
    """Wait until Ollama responds, then return.

    At Windows startup the bot's scheduled task can start before Ollama has
    finished launching, so a single immediate check produces false "Ollama
    недоступна" alerts. Re-check for ``timeout`` seconds before giving up.
    The last ``OllamaError`` is re-raised when the timeout expires.
    """
    deadline = clock() + max(0.0, timeout)
    warned = False
    while True:
        try:
            client.check_model()
        except OllamaError:
            remaining = deadline - clock()
            if remaining <= 0:
                raise
            if not warned:
                log.warning(
                    "Ollama пока недоступна, ждём запуска до %.0f сек. "
                    "Проверьте, что приложение Ollama запущено.",
                    remaining,
                )
                warned = True
            sleep(min(interval, remaining))
        else:
            if warned:
                log.info("Ollama доступна, продолжаем цикл")
            return


class OllamaLifecycle:
    """Start Ollama for a bot cycle and stop only the process the bot started.

    A server that is already running (tray app or a manual ``ollama serve``)
    belongs to the user and is never stopped by the bot.
    """

    def __init__(self, config: Config):
        self.config = config
        self._process: subprocess.Popen[bytes] | None = None

    @property
    def owned_pid(self) -> int | None:
        return self._process.pid if self._process is not None else None

    @staticmethod
    def _available(client: "OllamaClient") -> bool:
        try:
            client.list_models()
        except OllamaError:
            return False
        return True

    def ensure_running(self, client: "OllamaClient") -> bool:
        """Ensure the server is up; return True when the bot started it."""
        if self._available(client):
            log.debug("Ollama уже запущена, бот её не останавливает")
            return False
        if not self.config.ollama_autostart:
            log.info(
                "Ollama не запущена, OLLAMA_AUTOSTART=false — ждём внешний запуск"
            )
            return False
        if not self._is_local_url():
            log.info(
                "Ollama URL %s не локальный — автозапуск не выполняем",
                self.config.ollama_url,
            )
            return False
        self._start(client)
        return True

    def _is_local_url(self) -> bool:
        host = urlsplit(self.config.ollama_url).hostname or ""
        return host in {"localhost", "127.0.0.1", "::1"}

    def _serve_env(self) -> dict[str, str]:
        env = os.environ.copy()
        parts = urlsplit(self.config.ollama_url)
        if parts.hostname:
            env["OLLAMA_HOST"] = f"{parts.hostname}:{parts.port or 11434}"
        return env

    def _start(self, client: "OllamaClient") -> None:
        command = [self.config.ollama_executable, "serve"]
        log.info("Ollama не запущена — запускаем: %s", " ".join(command))
        creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        try:
            self._process = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=self._serve_env(),
                creationflags=creationflags,
            )
        except (OSError, ValueError) as exc:
            raise OllamaError(
                f"не удалось запустить Ollama ({self.config.ollama_executable}): {exc}. "
                "Проверьте OLLAMA_EXECUTABLE в config.env."
            ) from exc

        timeout = max(0.0, self.config.ollama_wait_seconds)
        interval = self.config.ollama_wait_interval
        deadline = time.monotonic() + timeout
        while True:
            if self._available(client):
                log.info("Ollama запущена ботом (PID %s)", self._process.pid)
                return
            code = self._process.poll()
            if code is not None:
                self._process = None
                # Another Ollama instance may have taken the port while ours
                # was starting. In that case the server is not ours to stop.
                if self._available(client):
                    log.info("Ollama уже запущена другим процессом, не останавливаем её")
                    return
                raise OllamaError(
                    f"Ollama завершилась сразу после запуска (код {code}). "
                    "Проверьте, что OLLAMA_EXECUTABLE указывает на ollama.exe."
                )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.stop()
                raise OllamaError(
                    f"Ollama не ответила за {timeout:.0f} сек после запуска. "
                    "Проверьте логи Ollama."
                )
            time.sleep(min(interval, remaining))

    def stop(self) -> None:
        """Stop the server if (and only if) this lifecycle started it."""
        process = self._process
        self._process = None
        if process is None:
            return
        if process.poll() is not None:
            log.debug("Ollama уже завершилась (PID %s)", process.pid)
            return
        if not self.config.ollama_stop_after_run:
            log.info(
                "Ollama оставлена запущенной (OLLAMA_STOP_AFTER_RUN=false, PID %s)",
                process.pid,
            )
            return
        log.info("Останавливаем Ollama, запущенную ботом (PID %s)", process.pid)
        try:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                log.warning("Ollama не завершилась за 10 сек, убиваем принудительно")
                process.kill()
                process.wait(timeout=5)
        except Exception as exc:
            log.warning("Не удалось остановить Ollama (PID %s): %s", process.pid, exc)


class OllamaClient:
    def __init__(self, config: Config):
        self.config = config
        self.base_url = config.ollama_url.rstrip("/")
        self.model = config.ollama_model
        self.session = requests.Session()
        self.session.headers.update({"Content-Type": "application/json"})

    def list_models(self) -> list[str]:
        try:
            response = self.session.get(self.base_url + "/api/tags", timeout=15)
            response.raise_for_status()
            data = response.json()
            return [str(item.get("name", "")) for item in data.get("models", [])]
        except requests.RequestException as exc:
            raise OllamaError(
                f"Ollama недоступна по адресу {self.base_url}: {exc}. "
                "Проверьте, что приложение Ollama запущено."
            ) from exc

    def check_model(self) -> None:
        models = self.list_models()
        if not any(_model_matches(name, self.model) for name in models):
            raise OllamaError(
                f"Модель {self.model} не найдена в Ollama. Выполните: ollama pull {self.model}"
            )

    def chat_json(self, system: str, user: str) -> dict:
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "stream": False,
            "format": OUTPUT_SCHEMA,
            "keep_alive": self.config.ai_keep_alive,
            "options": {
                "temperature": 0,
                "top_p": 0.9,
                "num_ctx": self.config.ai_num_ctx,
                "num_predict": self.config.ai_num_predict,
            },
        }

        last_error: Exception | None = None
        for attempt in range(1, self.config.ai_retries + 1):
            started = time.monotonic()
            try:
                response = self.session.post(
                    self.base_url + "/api/chat",
                    json=payload,
                    timeout=self.config.ai_timeout,
                )
                response.raise_for_status()
                data = response.json()
                content = data.get("message", {}).get("content", "")
                elapsed = time.monotonic() - started
                log.debug(
                    "Ollama: %.1f с, eval=%s, prompt=%s",
                    elapsed,
                    data.get("eval_count"),
                    data.get("prompt_eval_count"),
                )
                if not str(content).strip():
                    raise OllamaError("пустой ответ модели")
                return parse_json_object(str(content))
            except (requests.RequestException, OllamaError, ValueError) as exc:
                last_error = exc
                log.warning("Ошибка Ollama (попытка %d/%d): %s", attempt, self.config.ai_retries, exc)
                if attempt < self.config.ai_retries:
                    time.sleep(min(5, attempt * 2))

        raise OllamaError(
            f"не удалось получить корректный ответ после {self.config.ai_retries} попыток: {last_error}"
        )

    def close(self) -> None:
        self.session.close()
