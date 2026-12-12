from __future__ import annotations

from dataclasses import replace

import pytest

from tender_bot.ai.errors import LocalAIError
from tender_bot.config import Config
from tender_bot.deep.llm import DeepLLM
from tender_bot.deep.qwen import QwenLifecycle


def _load(monkeypatch, tmp_path, **values) -> Config:
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    return Config.load(tmp_path / "missing.env")


def test_cloud_mode_forces_local_autostart_off(monkeypatch, tmp_path):
    for key in ("DEEP_MODEL_HINT", "LLAMACPP_API_KEY", "LLAMACPP_MODEL_NAME"):
        monkeypatch.delenv(key, raising=False)
    config = _load(
        monkeypatch,
        tmp_path,
        MODEL_MODE="cloud",
        AI_BACKEND="ollama",
        DEEP_AUTOSTART="true",
        LLAMACPP_AUTOSTART="true",
        OLLAMA_AUTOSTART="true",
        DEEP_AI_URL="https://cloud.example",
        DEEP_AI_KEY="cloud-key",
        DEEP_MODEL_NAME="qwen-max",
        LLAMACPP_URL="",
    )

    assert config.model_mode == "cloud"
    assert config.is_cloud_model is True
    assert config.ai_backend == "llamacpp"
    assert config.deep_autostart is False
    assert config.llamacpp_autostart is False
    assert config.ollama_autostart is False
    assert config.deep_model_hint == ""
    # One cloud endpoint serves the gate unless LLAMACPP_* overrides it.
    assert config.llamacpp_url == "https://cloud.example"
    assert config.llamacpp_api_key == "cloud-key"
    assert config.llamacpp_model_name == "qwen-max"


def test_auto_cloud_reuses_the_deep_endpoint_for_the_gate(monkeypatch, tmp_path):
    for key in ("MODEL_MODE", "DEEP_MODEL_HINT", "LLAMACPP_API_KEY", "LLAMACPP_MODEL_NAME"):
        monkeypatch.delenv(key, raising=False)
    config = _load(
        monkeypatch,
        tmp_path,
        DEEP_AI_URL="https://cloud.example",
        DEEP_AI_KEY="cloud-key",
        DEEP_MODEL_NAME="qwen-max",
        LLAMACPP_URL="",
    )

    assert config.model_mode == "auto"
    assert config.effective_model_mode == "cloud"
    assert config.llamacpp_url == "https://cloud.example"
    assert config.llamacpp_api_key == "cloud-key"
    assert config.llamacpp_model_name == "qwen-max"


def test_local_mode_keeps_autostart(monkeypatch, tmp_path):
    config = _load(
        monkeypatch,
        tmp_path,
        MODEL_MODE="local",
        AI_BACKEND="llamacpp",
        DEEP_AUTOSTART="true",
        LLAMACPP_AUTOSTART="true",
        DEEP_AI_URL="http://127.0.0.1:8081",
        LLAMACPP_URL="",
    )

    assert config.effective_model_mode == "local"
    assert config.deep_autostart is True
    assert config.llamacpp_autostart is True
    assert config.llamacpp_url == "http://127.0.0.1:8080"


def test_auto_mode_detects_remote_endpoint(config):
    remote = replace(
        config,
        model_mode="auto",
        deep_ai_url="https://cloud.example",
        deep_ai_key="",
    )
    local = replace(config, model_mode="auto", deep_ai_url="http://127.0.0.1:8081")

    assert remote.effective_model_mode == "cloud"
    assert local.effective_model_mode == "local"


def test_cloud_validation_rejects_local_autostart(config):
    with pytest.raises(ValueError, match="DEEP_AUTOSTART"):
        replace(
            config,
            model_mode="cloud",
            ai_backend="llamacpp",
            deep_autostart=True,
            llamacpp_autostart=False,
        ).validate()
    with pytest.raises(ValueError, match="LLAMACPP_AUTOSTART"):
        replace(
            config,
            model_mode="cloud",
            ai_backend="llamacpp",
            deep_autostart=False,
            llamacpp_autostart=True,
        ).validate()


def test_qwen_available_sends_cloud_key(monkeypatch, config):
    seen: dict = {}

    class Response:
        status_code = 200

        @staticmethod
        def json():
            return {"data": [{"id": "qwen-max"}]}

    def fake_get(url, **kwargs):
        seen["url"] = url
        seen["headers"] = kwargs.get("headers") or {}
        return Response()

    monkeypatch.setattr("tender_bot.deep.qwen.requests.get", fake_get)
    qwen = QwenLifecycle(
        replace(
            config,
            model_mode="cloud",
            deep_autostart=False,
            llamacpp_autostart=False,
            deep_ai_url="https://cloud.example",
            deep_ai_key="secret",
        )
    )

    assert qwen.available() is True
    assert seen["url"] == "https://cloud.example/v1/models"
    assert seen["headers"]["Authorization"] == "Bearer secret"


def test_qwen_never_starts_a_remote_endpoint(monkeypatch, config):
    qwen = QwenLifecycle(
        replace(
            config,
            model_mode="cloud",
            deep_autostart=False,
            llamacpp_autostart=False,
            deep_ai_url="https://cloud.example",
        )
    )
    monkeypatch.setattr(qwen, "available", lambda: False)
    monkeypatch.setattr(qwen, "_start", lambda: pytest.fail("must not start"))

    with pytest.raises(LocalAIError, match="Облачная"):
        qwen.ensure_running()


def test_qwen_never_starts_local_server_in_cloud_mode(monkeypatch, config):
    qwen = QwenLifecycle(
        replace(
            config,
            model_mode="cloud",
            deep_autostart=False,
            llamacpp_autostart=False,
            deep_ai_url="http://127.0.0.1:8081",
        )
    )
    monkeypatch.setattr(qwen, "available", lambda: False)
    monkeypatch.setattr(qwen, "_start", lambda: pytest.fail("must not start"))

    with pytest.raises(LocalAIError, match="MODEL_MODE=cloud"):
        qwen.ensure_running()


def test_deep_llm_requires_cloud_url(config):
    cfg = replace(
        config,
        model_mode="cloud",
        deep_autostart=False,
        llamacpp_autostart=False,
        deep_ai_url="",
    )

    with pytest.raises(LocalAIError, match="DEEP_AI_URL"):
        DeepLLM(cfg)
