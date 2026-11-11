from __future__ import annotations

from dataclasses import replace

import pytest

from tender_bot.ai.ollama import (
    OllamaError,
    OllamaLifecycle,
    _model_matches,
    parse_json_object,
    wait_for_ollama,
)


def test_parse_json_object_plain():
    assert parse_json_object('{"score": 7, "relevant": true}') == {
        "score": 7,
        "relevant": True,
    }


def test_parse_json_object_markdown_fence():
    raw = '```json\n{"score": 8, "signals": ["песок"]}\n```'
    assert parse_json_object(raw) == {"score": 8, "signals": ["песок"]}


def test_parse_json_object_with_text_around():
    raw = 'Вот результат: {"score": 6, "reason": "проверить"} — готово.'
    assert parse_json_object(raw) == {"score": 6, "reason": "проверить"}


def test_parse_json_object_trailing_comma():
    assert parse_json_object('{"score": 9, "signals": ["щебень",],}') == {
        "score": 9,
        "signals": ["щебень"],
    }


def test_parse_json_object_rejects_non_object_or_broken_json():
    with pytest.raises(ValueError):
        parse_json_object("[1, 2, 3]")
    with pytest.raises(ValueError):
        parse_json_object("совсем не json")


@pytest.mark.parametrize(
    ("available", "requested", "expected"),
    [
        ("qwen2.5:7b", "qwen2.5:7b", True),
        ("qwen2.5:7b", "qwen2.5", True),
        ("qwen2.5:7b-instruct", "qwen2.5:7b", True),
        ("qwen2.5-coder:7b", "qwen2.5:7b", False),
        ("llama3.2:3b", "qwen2.5:7b", False),
    ],
)
def test_model_matches(available, requested, expected):
    assert _model_matches(available, requested) is expected


class FlakyOllama:
    def __init__(self, failures: int):
        self.failures = failures
        self.calls = 0

    def check_model(self) -> None:
        self.calls += 1
        if self.calls <= self.failures:
            raise OllamaError("connection refused")


def test_wait_for_ollama_retries_until_available():
    client = FlakyOllama(failures=2)
    now = [0.0]
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    wait_for_ollama(
        client,
        timeout=10,
        interval=2,
        clock=lambda: now[0],
        sleep=sleep,
    )

    assert client.calls == 3
    assert sleeps == [2.0, 2.0]


def test_wait_for_ollama_raises_after_timeout():
    client = FlakyOllama(failures=99)
    now = [0.0]
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    with pytest.raises(OllamaError):
        wait_for_ollama(
            client,
            timeout=3,
            interval=2,
            clock=lambda: now[0],
            sleep=sleep,
        )

    assert client.calls == 3
    assert sleeps == [2.0, 1.0]


def test_wait_for_ollama_checks_once_when_timeout_is_zero():
    client = FlakyOllama(failures=99)

    with pytest.raises(OllamaError):
        wait_for_ollama(
            client,
            timeout=0,
            interval=1,
            clock=lambda: 0.0,
            sleep=lambda seconds: None,
        )

    assert client.calls == 1


class FakeClient:
    def __init__(self, responses: list):
        self.responses = list(responses)

    def list_models(self) -> list[str]:
        if not self.responses:
            raise OllamaError("connection refused")
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


class FakeProcess:
    def __init__(self, pid: int = 4321, returncode: int | None = None):
        self.pid = pid
        self.returncode = returncode
        self.terminated = False
        self.killed = False
        self.waits: list[float | None] = []

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = 0

    def wait(self, timeout: float | None = None) -> int | None:
        self.waits.append(timeout)
        return self.returncode

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9


def test_lifecycle_leaves_existing_server_running(config, monkeypatch):
    started = []
    monkeypatch.setattr(
        "tender_bot.ai.ollama.subprocess.Popen",
        lambda *args, **kwargs: started.append((args, kwargs)),
    )
    lifecycle = OllamaLifecycle(config)

    assert lifecycle.ensure_running(FakeClient([[]])) is False
    assert started == []

    lifecycle.stop()
    assert lifecycle.owned_pid is None


def test_lifecycle_starts_and_stops_owned_server(config, monkeypatch):
    process = FakeProcess()
    commands = []
    environments = []

    def fake_popen(command, **kwargs):
        commands.append(command)
        environments.append(kwargs.get("env"))
        return process

    monkeypatch.setattr("tender_bot.ai.ollama.subprocess.Popen", fake_popen)
    lifecycle = OllamaLifecycle(config)
    client = FakeClient([OllamaError("connection refused"), []])

    assert lifecycle.ensure_running(client) is True
    assert lifecycle.owned_pid == 4321
    assert commands == [["ollama", "serve"]]
    assert environments[0]["OLLAMA_HOST"] == "localhost:11434"

    lifecycle.stop()
    assert process.terminated is True
    assert process.killed is False
    assert process.waits == [10]
    assert lifecycle.owned_pid is None


def test_lifecycle_does_not_start_remote_server(config, monkeypatch):
    started = []
    monkeypatch.setattr(
        "tender_bot.ai.ollama.subprocess.Popen",
        lambda *args, **kwargs: started.append((args, kwargs)),
    )
    lifecycle = OllamaLifecycle(
        replace(config, ollama_url="http://192.168.1.50:11434")
    )

    assert lifecycle.ensure_running(FakeClient([OllamaError("down")])) is False
    assert started == []


def test_lifecycle_does_not_start_when_autostart_disabled(config, monkeypatch):
    started = []
    monkeypatch.setattr(
        "tender_bot.ai.ollama.subprocess.Popen",
        lambda *args, **kwargs: started.append((args, kwargs)),
    )
    lifecycle = OllamaLifecycle(replace(config, ollama_autostart=False))

    assert lifecycle.ensure_running(FakeClient([OllamaError("down")])) is False
    assert started == []


def test_lifecycle_reports_missing_executable(config, monkeypatch):
    def fake_popen(command, **kwargs):
        raise FileNotFoundError("ollama.exe not found")

    monkeypatch.setattr("tender_bot.ai.ollama.subprocess.Popen", fake_popen)
    lifecycle = OllamaLifecycle(config)

    with pytest.raises(OllamaError, match="OLLAMA_EXECUTABLE"):
        lifecycle.ensure_running(FakeClient([OllamaError("down")]))


def test_lifecycle_reports_immediate_exit(config, monkeypatch):
    process = FakeProcess(returncode=1)
    monkeypatch.setattr(
        "tender_bot.ai.ollama.subprocess.Popen",
        lambda *args, **kwargs: process,
    )
    lifecycle = OllamaLifecycle(config)
    client = FakeClient(
        [OllamaError("down"), OllamaError("down"), OllamaError("down")]
    )

    with pytest.raises(OllamaError, match="завершилась сразу"):
        lifecycle.ensure_running(client)

    assert lifecycle.owned_pid is None
    assert process.terminated is False


def test_lifecycle_stops_owned_server_on_start_timeout(config, monkeypatch):
    process = FakeProcess()
    monkeypatch.setattr(
        "tender_bot.ai.ollama.subprocess.Popen",
        lambda *args, **kwargs: process,
    )
    lifecycle = OllamaLifecycle(replace(config, ollama_wait_seconds=0))

    with pytest.raises(OllamaError, match="не ответила"):
        lifecycle.ensure_running(FakeClient([OllamaError("down")]))

    assert process.terminated is True
    assert lifecycle.owned_pid is None


def test_lifecycle_keeps_server_when_stop_disabled(config, monkeypatch):
    process = FakeProcess()
    monkeypatch.setattr(
        "tender_bot.ai.ollama.subprocess.Popen",
        lambda *args, **kwargs: process,
    )
    lifecycle = OllamaLifecycle(
        replace(config, ollama_stop_after_run=False)
    )
    client = FakeClient([OllamaError("down"), []])

    assert lifecycle.ensure_running(client) is True
    lifecycle.stop()

    assert process.terminated is False
    assert lifecycle.owned_pid is None


def test_lifecycle_stop_without_start_is_noop(config):
    lifecycle = OllamaLifecycle(config)
    lifecycle.stop()
    assert lifecycle.owned_pid is None
