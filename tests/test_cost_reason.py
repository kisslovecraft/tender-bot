from __future__ import annotations

from tender_bot.review import _cost_reason


def test_reason_when_smeta_is_unreadable():
    data = {
        "extraction": [
            {"name": "lokalnaya-smeta.pdf", "chars": 0},
            {"name": "dogovor.pdf", "chars": 5000},
        ]
    }

    assert "не распознана" in _cost_reason(data)


def test_reason_when_no_smeta_in_documents():
    data = {"extraction": [{"name": "dogovor.pdf", "chars": 5000}]}

    assert "нет сметы" in _cost_reason(data)


def test_reason_when_smeta_has_no_prices():
    data = {"extraction": [{"name": "smeta.pdf", "chars": 4000}]}

    assert "нет цен" in _cost_reason(data)
