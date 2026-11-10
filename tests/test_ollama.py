from __future__ import annotations

import pytest

from tender_bot.ai.ollama import _model_matches, parse_json_object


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
