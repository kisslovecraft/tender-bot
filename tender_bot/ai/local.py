from __future__ import annotations

import logging
import time

from ..config import Config
from .errors import LocalAIError
from .llamacpp import LlamaCppClient, LlamaCppLifecycle
from .ollama import OllamaClient, OllamaLifecycle

log = logging.getLogger(__name__)


def create_client(config: Config) -> LlamaCppClient | OllamaClient:
    """Build the client for the backend selected in ``AI_BACKEND``."""
    if config.ai_backend == "llamacpp":
        return LlamaCppClient(config)
    return OllamaClient(config)


def create_lifecycle(config: Config) -> LlamaCppLifecycle | OllamaLifecycle:
    if config.ai_backend == "llamacpp":
        return LlamaCppLifecycle(config)
    return OllamaLifecycle(config)


def model_label(config: Config) -> str:
    if config.ai_backend == "llamacpp":
        return config.llamacpp_model_path or "llama.cpp"
    return config.ollama_model


def wait_for_llm(
    client: LlamaCppClient | OllamaClient,
    timeout: float,
    interval: float = 5.0,
    *,
    clock=time.monotonic,
    sleep=time.sleep,
) -> None:
    """Wait until the local LLM backend responds, then return.

    At Windows startup the scheduled task can start before the server has
    finished launching, so a single immediate check produces false alerts.
    The last error is re-raised when the timeout expires.
    """
    deadline = clock() + max(0.0, timeout)
    warned = False
    while True:
        try:
            client.check_model()
        except LocalAIError:
            remaining = deadline - clock()
            if remaining <= 0:
                raise
            if not warned:
                log.warning(
                    "Локальная модель пока недоступна, ждём запуска до %.0f сек.",
                    remaining,
                )
                warned = True
            sleep(min(interval, remaining))
        else:
            if warned:
                log.info("Локальная модель доступна, продолжаем цикл")
            return
