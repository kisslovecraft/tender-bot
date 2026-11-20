from __future__ import annotations

from dataclasses import replace

import pytest

from tender_bot.ai.errors import LocalAIError
from tender_bot.deep.qwen import QwenLifecycle


class FakeResponse:
    def __init__(self, status_code: int, payload: dict):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


class FakeProcess:
    def __init__(self):
        self.pid = 1234
        self.terminated = False
        self.killed = False

    def poll(self):
        return None

    def terminate(self):
        self.terminated = True

    def wait(self, timeout=None):
        return 0

    def kill(self):
        self.killed = True


def test_available_returns_true_for_model_list(monkeypatch, config):
    monkeypatch.setattr(
        "tender_bot.deep.qwen.requests.get",
        lambda *args, **kwargs: FakeResponse(200, {"data": [{"id": "qwen"}]}),
    )
    qwen = QwenLifecycle(replace(config, deep_ai_url="http://127.0.0.1:8081"))

    assert qwen.available() is True


def test_ensure_running_keeps_existing_server(monkeypatch, config):
    qwen = QwenLifecycle(replace(config, deep_ai_url="http://127.0.0.1:8081"))
    monkeypatch.setattr(qwen, "available", lambda: True)
    monkeypatch.setattr(qwen, "_start", lambda: pytest.fail("must not start"))

    assert qwen.ensure_running() is False


def test_ensure_running_requires_autostart_permission(monkeypatch, config):
    qwen = QwenLifecycle(
        replace(config, deep_ai_url="http://127.0.0.1:8081"),
        allow_autostart=False,
    )
    monkeypatch.setattr(qwen, "available", lambda: False)

    with pytest.raises(LocalAIError, match="вручную"):
        qwen.ensure_running()


def test_ensure_running_requires_deep_url(monkeypatch, config):
    qwen = QwenLifecycle(replace(config, deep_ai_url=""))
    monkeypatch.setattr(qwen, "available", lambda: False)

    with pytest.raises(LocalAIError, match="DEEP_AI_URL"):
        qwen.ensure_running()


def test_command_appends_host_and_port(monkeypatch, config):
    monkeypatch.setattr(
        "tender_bot.deep.qwen.shutil.which", lambda value: "C:\\tools\\llama.exe"
    )
    qwen = QwenLifecycle(
        replace(
            config,
            deep_ai_url="http://127.0.0.1:8081",
            deep_llama_executable="llama",
            deep_llama_args=("serve", "-hf", "org/model"),
        )
    )

    command = qwen._command()

    assert command[0] == "C:\\tools\\llama.exe"
    assert command[1:4] == ["serve", "-hf", "org/model"]
    assert command[-4:] == ["--host", "127.0.0.1", "--port", "8081"]


def test_stop_terminates_owned_process(config):
    qwen = QwenLifecycle(
        replace(config, deep_ai_url="http://127.0.0.1:8081")
    )
    process = FakeProcess()
    qwen._process = process  # type: ignore[assignment]

    qwen.stop()

    assert process.terminated is True
    assert process.killed is False
    assert qwen.owned_pid is None


def test_stop_keeps_process_when_configured(config):
    qwen = QwenLifecycle(
        replace(
            config,
            deep_ai_url="http://127.0.0.1:8081",
            deep_stop_after_job=False,
        )
    )
    process = FakeProcess()
    qwen._process = process  # type: ignore[assignment]

    qwen.stop()

    assert process.terminated is False
    assert qwen.owned_pid is None
