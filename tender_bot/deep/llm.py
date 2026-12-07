from __future__ import annotations

import logging
from dataclasses import replace
from pathlib import Path

from ..ai.errors import LocalAIError
from ..ai.llamacpp import LlamaCppClient, LlamaCppError
from ..config import Config

log = logging.getLogger(__name__)


class DeepLLM:
    """OpenAI-compatible client used by the deep-analysis agents.

    It talks to the same llama.cpp server as the main bot, but can point to a
    different URL (``DEEP_AI_URL``) and uses longer timeouts / output limits.
    The model is checked by a substring hint (``DEEP_MODEL_HINT``, default
    ``qwen``) so a deep run does not silently use the fast Gemma model.
    """

    def __init__(
        self,
        config: Config,
        *,
        url: str | None = None,
        model_hint: str | None = None,
        allow_any_model: bool = False,
    ):
        self.config = config
        self.url = (
            url
            or getattr(config, "deep_ai_url", "")
            or config.llamacpp_url
        ).rstrip("/")
        self.model_hint = (
            getattr(config, "deep_model_hint", "qwen")
            if model_hint is None
            else model_hint
        ).strip()
        self.allow_any_model = allow_any_model
        self.client = LlamaCppClient(
            replace(
                config,
                llamacpp_url=self.url,
                llamacpp_model_path="",
                llamacpp_api_key=(
                    getattr(config, "deep_ai_key", "")
                    or getattr(config, "llamacpp_api_key", "")
                ),
                llamacpp_model_name=(
                    getattr(config, "deep_model_name", "")
                    or getattr(config, "llamacpp_model_name", "")
                ),
                ai_timeout=getattr(config, "deep_timeout", config.ai_timeout),
                ai_num_predict=getattr(config, "deep_num_predict", config.ai_num_predict),
            )
        )
        self.models: list[str] = []

    def check(self) -> list[str]:
        try:
            models = self.client.list_models()
        except LlamaCppError as exc:
            raise LocalAIError(
                f"Сервер глубокого анализа недоступен по адресу {self.url}: {exc}. "
                "Запустите llama-server с Qwen (или укажите --deep-url / DEEP_AI_URL)."
            ) from exc
        if not models:
            raise LocalAIError(f"Сервер {self.url} не сообщил ни одной модели")
        self.models = models
        if self.model_hint and not self.allow_any_model:
            if not any(self.model_hint.lower() in name.lower() for name in models):
                raise LocalAIError(
                    f"На {self.url} загружена не та модель: {', '.join(models)}. "
                    f"Ожидалась модель, содержащая «{self.model_hint}». "
                    "Для глубокого разбора нужен Qwen; если хотите продолжить с любой "
                    "моделью, добавьте --deep-allow-any-model."
                )
        log.info("Глубокий анализ: сервер %s, модель(и): %s", self.url, ", ".join(models))
        return models

    @property
    def model_name(self) -> str:
        return self.models[0] if self.models else (self.model_hint or "local")

    def json(
        self,
        system: str,
        user: str,
        schema: dict,
        *,
        schema_name: str = "response",
        max_tokens: int | None = None,
    ) -> dict:
        return self.client.chat_json_schema(
            system,
            user,
            schema,
            schema_name=schema_name,
            max_tokens=max_tokens,
        )

    def vision(self, path: Path | str) -> str:
        return self.client.describe_image(path)

    def close(self) -> None:
        self.client.close()
