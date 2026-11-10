from __future__ import annotations

from datetime import date

import pytest

from tender_bot.models import Analysis, Tender, TenderResult
from tender_bot.telegram import TelegramError, TelegramNotifier


def make_result(title: str = "Доставка песка") -> TenderResult:
    tender = Tender(
        source="goszakupki",
        external_id="auc1",
        url="https://goszakupki.by/single-source/view/1",
        title=title,
        customer="КУП «Витебскоблдорстрой»",
        deadline="31.12.2027",
        price_raw="10 000 BYN",
        price_byn=10000.0,
    )
    analysis = Analysis(
        score=9,
        relevant=True,
        category="Песок",
        reason="Подходит по профилю.",
        signals=["песок"],
        model="qwen2.5:7b",
    )
    return TenderResult(tender=tender, analysis=analysis)


@pytest.fixture
def notifier() -> TelegramNotifier:
    return TelegramNotifier("123456:TEST", "42")


def test_format_result_contains_main_fields(notifier):
    text = notifier._format_result(make_result())
    assert "9/10" in text
    assert "Доставка песка" in text
    assert "Заказчик:" in text
    assert "Цена:" in text
    assert "31.12.2027" in text
    assert "Песок" in text
    assert "Подходит по профилю." in text
    assert 'href="https://goszakupki.by/single-source/view/1"' in text


def test_format_result_escapes_html(notifier):
    text = notifier._format_result(make_result(title='Песок <b>и "щебень"</b>'))
    assert "&lt;b&gt;" in text
    assert "&quot;щебень&quot;" in text
    assert "<b>и" not in text


def test_format_result_marks_deadline_today(notifier):
    result = make_result()
    result.tender.deadline = date.today().strftime("%d.%m.%Y")
    text = notifier._format_result(result)
    assert "истекает сегодня" in text


def test_send_results_marks_only_sent(notifier, monkeypatch):
    monkeypatch.setattr("tender_bot.telegram.time.sleep", lambda _: None)
    sent_messages: list[str] = []
    monkeypatch.setattr(notifier, "send_message", sent_messages.append)

    results = [make_result(), make_result()]
    sent = notifier.send_results(results)

    assert len(sent) == 2
    assert len(sent_messages) == 2


def test_send_results_continues_after_error(notifier, monkeypatch):
    monkeypatch.setattr("tender_bot.telegram.time.sleep", lambda _: None)
    calls = {"count": 0}

    def fake_send(text: str) -> None:
        calls["count"] += 1
        if calls["count"] == 1:
            raise TelegramError("network")

    monkeypatch.setattr(notifier, "send_message", fake_send)
    sent = notifier.send_results([make_result(), make_result()])
    assert len(sent) == 1
