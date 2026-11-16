from __future__ import annotations

import logging
import os
import subprocess
import time
from pathlib import Path
from urllib.parse import urlsplit

import requests

from ..config import Config
from .errors import LocalAIError
from .ollama import parse_json_object
from .prompts import OUTPUT_SCHEMA

log = logging.getLogger(__name__)


class LlamaCppError(LocalAIError):
    pass


def _normalized_path(value: str) -> str:
    try:
        return str(Path(value).resolve()).lower()
    except OSError:
        return value.replace("/", "\\").lower()


def _model_matches(available: str, requested: str) -> bool:
    if not requested:
        return True
    if available == requested:
        return True
    return _normalized_path(available) == _normalized_path(requested)


class LlamaCppClient:
    """Client for a local ``llama-server`` OpenAI-compatible endpoint."""

    def __init__(self, config: Config):
        self.config = config
        self.base_url = config.llamacpp_url.rstrip("/")
        self.model = config.llamacpp_model_path
        self.session = requests.Session()
        self.session.headers.update({"Content-Type": "application/json"})

    def list_models(self) -> list[str]:
        try:
            response = self.session.get(self.base_url + "/v1/models", timeout=15)
            response.raise_for_status()
            data = response.json()
            return [str(item.get("id", "")) for item in data.get("data", [])]
        except requests.RequestException as exc:
            raise LlamaCppError(
                f"llama.cpp недоступен по адресу {self.base_url}: {exc}. "
                "Проверьте, что llama-server запущен."
            ) from exc

    def check_model(self) -> None:
        models = self.list_models()
        if not models:
            raise LlamaCppError(
                f"llama-server по адресу {self.base_url} не сообщил ни одной модели"
            )
        if self.model and not any(
            _model_matches(name, self.model) for name in models
        ):
            raise LlamaCppError(
                f"llama-server загрузил другую модель: {', '.join(models)}. "
                f"Ожидалась {self.model}."
            )
        if self.model and not Path(self.model).exists():
            raise LlamaCppError(f"Файл модели не найден: {self.model}")

    def _payload(self, system: str, user: str) -> dict:
        payload: dict = {
            "model": self.model or "local",
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": 0,
            "top_p": 0.9,
            "max_tokens": self.config.ai_num_predict,
            "stream": False,
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "tender_analysis",
                    "schema": OUTPUT_SCHEMA,
                    "strict": True,
                },
            },
        }
        if self.config.llamacpp_reasoning == "off":
            payload["chat_template_kwargs"] = {"enable_thinking": False}
        elif self.config.llamacpp_reasoning == "on":
            payload["chat_template_kwargs"] = {"enable_thinking": True}
        return payload

    def chat_json(self, system: str, user: str) -> dict:
        payload = self._payload(system, user)
        last_error: Exception | None = None
        for attempt in range(1, self.config.ai_retries + 1):
            started = time.monotonic()
            try:
                response = self.session.post(
                    self.base_url + "/v1/chat/completions",
                    json=payload,
                    timeout=self.config.ai_timeout,
                )
                if response.status_code == 400:
                    raise LlamaCppError(
                        f"llama.cpp отклонил запрос: {response.text[:500]}"
                    )
                response.raise_for_status()
                data = response.json()
                elapsed = time.monotonic() - started
                content = data.get("choices", [{}])[0].get("message", {}).get(
                    "content", ""
                )
                timings = data.get("timings") or {}
                log.debug(
                    "llama.cpp: %.1f с, eval=%s (%.1f tok/s), prompt=%s",
                    elapsed,
                    timings.get("predicted_n"),
                    timings.get("predicted_per_second") or 0.0,
                    timings.get("prompt_n"),
                )
                if not str(content).strip():
                    reasoning = data.get("choices", [{}])[0].get(
                        "message", {}
                    ).get("reasoning_content", "")
                    if reasoning:
                        raise LlamaCppError(
                            "модель ушла в reasoning и не вернула JSON; "
                            "проверьте --reasoning-budget 0 и enable_thinking=false"
                        )
                    raise LlamaCppError("пустой ответ модели")
                return parse_json_object(str(content))
            except (requests.RequestException, LlamaCppError, ValueError) as exc:
                last_error = exc
                log.warning(
                    "Ошибка llama.cpp (попытка %d/%d): %s",
                    attempt,
                    self.config.ai_retries,
                    exc,
                )
                if attempt < self.config.ai_retries:
                    time.sleep(min(5, attempt * 2))

        raise LlamaCppError(
            f"не удалось получить корректный ответ после "
            f"{self.config.ai_retries} попыток: {last_error}"
        )

    def close(self) -> None:
        self.session.close()


class LlamaCppLifecycle:
    """Start ``llama-server`` for a bot cycle and stop only our own process."""

    def __init__(self, config: Config):
        self.config = config
        self._process: subprocess.Popen[bytes] | None = None

    @property
    def owned_pid(self) -> int | None:
        return self._process.pid if self._process is not None else None

    @staticmethod
    def _available(client: LlamaCppClient) -> bool:
        try:
            client.list_models()
        except LlamaCppError:
            return False
        return True

    def ensure_running(self, client: LlamaCppClient) -> bool:
        if self._available(client):
            log.debug("llama-server уже запущен, бот его не останавливает")
            return False
        if not self.config.llamacpp_autostart:
            log.info(
                "llama-server не запущен, LLAMACPP_AUTOSTART=false — "
                "ждём внешний запуск"
            )
            return False
        if not self._is_local_url():
            log.info(
                "llama.cpp URL %s не локальный — автозапуск не выполняем",
                self.config.llamacpp_url,
            )
            return False
        self._start(client)
        return True

    def _is_local_url(self) -> bool:
        host = urlsplit(self.config.llamacpp_url).hostname or ""
        return host in {"localhost", "127.0.0.1", "::1"}

    def _server_env(self) -> dict[str, str]:
        env = os.environ.copy()
        backend_path = self.config.llamacpp_backend_path.strip()
        if backend_path:
            env["GGML_BACKEND_PATH"] = backend_path
            backend_dir = str(Path(backend_path).parent)
            env["PATH"] = backend_dir + os.pathsep + env.get("PATH", "")
        return env

    def _command(self) -> list[str]:
        parts = urlsplit(self.config.llamacpp_url)
        host = parts.hostname or "127.0.0.1"
        port = parts.port or 8080
        command = [
            self.config.llamacpp_executable,
            "-m",
            self.config.llamacpp_model_path,
            "-c",
            str(self.config.ai_num_ctx),
            "-ngl",
            str(self.config.llamacpp_gpu_layers),
            "-fa",
            "on",
            "-ctk",
            "q8_0",
            "-ctv",
            "q8_0",
            "--parallel",
            "1",
            "--no-webui",
            "--host",
            host,
            "--port",
            str(port),
        ]
        if self.config.llamacpp_reasoning != "auto":
            command.extend(
                ["--reasoning", self.config.llamacpp_reasoning]
            )
            if self.config.llamacpp_reasoning == "off":
                command.extend(["--reasoning-budget", "0"])
        command.extend(self.config.llamacpp_extra_args)
        return command

    def _start(self, client: LlamaCppClient) -> None:
        if not self.config.llamacpp_model_path:
            raise LlamaCppError(
                "LLAMACPP_MODEL_PATH не задан — нечего загружать. "
                "Укажите путь к .gguf в config.env."
            )
        if not Path(self.config.llamacpp_model_path).exists():
            raise LlamaCppError(
                f"Файл модели не найден: {self.config.llamacpp_model_path}"
            )
        command = self._command()
        log.info("llama-server не запущен — запускаем: %s", " ".join(command))
        creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        try:
            self._process = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=self._server_env(),
                creationflags=creationflags,
            )
        except (OSError, ValueError) as exc:
            raise LlamaCppError(
                f"не удалось запустить llama-server "
                f"({self.config.llamacpp_executable}): {exc}. "
                "Проверьте LLAMACPP_EXECUTABLE в config.env."
            ) from exc

        timeout = max(0.0, self.config.llamacpp_wait_seconds)
        interval = self.config.llamacpp_wait_interval
        deadline = time.monotonic() + timeout
        while True:
            if self._available(client):
                log.info("llama-server запущен ботом (PID %s)", self._process.pid)
                return
            code = self._process.poll()
            if code is not None:
                self._process = None
                if self._available(client):
                    log.info(
                        "llama-server уже запущен другим процессом, "
                        "не останавливаем его"
                    )
                    return
                raise LlamaCppError(
                    f"llama-server завершился сразу после запуска (код {code}). "
                    "Проверьте LLAMACPP_EXECUTABLE и путь к модели."
                )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.stop()
                raise LlamaCppError(
                    f"llama-server не ответил за {timeout:.0f} сек после запуска. "
                    "Проверьте видеопамять и логи llama.cpp."
                )
            time.sleep(min(interval, remaining))

    def stop(self) -> None:
        process = self._process
        self._process = None
        if process is None:
            return
        if process.poll() is not None:
            log.debug("llama-server уже завершился (PID %s)", process.pid)
            return
        if not self.config.llamacpp_stop_after_run:
            log.info(
                "llama-server оставлен запущенным "
                "(LLAMACPP_STOP_AFTER_RUN=false, PID %s)",
                process.pid,
            )
            return
        log.info("Останавливаем llama-server, запущенный ботом (PID %s)", process.pid)
        try:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                log.warning(
                    "llama-server не завершился за 10 сек, убиваем принудительно"
                )
                process.kill()
                process.wait(timeout=5)
        except Exception as exc:  # noqa: BLE001 - best effort shutdown
            log.warning(
                "Не удалось остановить llama-server (PID %s): %s",
                process.pid,
                exc,
            )
