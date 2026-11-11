from __future__ import annotations

import pytest

from tender_bot.ai.ollama import (
    OllamaError,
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
