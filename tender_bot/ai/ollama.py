from __future__ import annotations

import json
import logging
import re
import time

import requests

from ..config import Config
from .prompts import OUTPUT_SCHEMA

log = logging.getLogger(__name__)


class OllamaError(RuntimeError):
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
