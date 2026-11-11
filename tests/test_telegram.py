from __future__ import annotations

from datetime import date

import pytest
import requests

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


class FakeResponse:
    def __init__(self, status_code: int = 200, ok: bool = True, description: str = ""):
        self.status_code = status_code
        self._ok = ok
        self._description = description

    def json(self):
        return {"ok": self._ok, "description": self._description}


class FakeSession:
    def __init__(self, status_code: int = 200, ok: bool = True, description: str = ""):
        self.posts: list[tuple[str, dict]] = []
        self.resp = FakeResponse(status_code, ok, description)

    def post(self, url, **kwargs):
        self.posts.append((url, kwargs))
        return self.resp


def test_send_message_with_thread(monkeypatch):
    monkeypatch.setattr("tender_bot.telegram.time.sleep", lambda _: None)
    notifier = TelegramNotifier("123456:TEST", "42")
    session = FakeSession()
    notifier.session = session  # type: ignore[assignment]

    notifier.send_message("текст", message_thread_id=7)

    url, kwargs = session.posts[0]
    assert url.endswith("/sendMessage")
    assert kwargs["json"]["chat_id"] == "42"
    assert kwargs["json"]["message_thread_id"] == 7


def test_send_message_omits_thread_when_unset(monkeypatch):
    monkeypatch.setattr("tender_bot.telegram.time.sleep", lambda _: None)
    notifier = TelegramNotifier("123456:TEST", "42")
    session = FakeSession()
    notifier.session = session  # type: ignore[assignment]

    notifier.send_message("текст")

    url, kwargs = session.posts[0]
    assert url.endswith("/sendMessage")
    assert "message_thread_id" not in kwargs["json"]


def test_send_results_passes_thread(monkeypatch):
    monkeypatch.setattr("tender_bot.telegram.time.sleep", lambda _: None)
    notifier = TelegramNotifier("123456:TEST", "42")
    session = FakeSession()
    notifier.session = session  # type: ignore[assignment]

    sent = notifier.send_results([make_result()], message_thread_id=9)

    assert len(sent) == 1
    url, kwargs = session.posts[0]
    assert url.endswith("/sendMessage")
    assert kwargs["json"]["message_thread_id"] == 9


def test_send_document_posts_multipart(monkeypatch, tmp_path):
    monkeypatch.setattr("tender_bot.telegram.time.sleep", lambda _: None)
    notifier = TelegramNotifier("123456:TEST", "42")
    session = FakeSession()
    notifier.session = session  # type: ignore[assignment]

    path = tmp_path / "latest.html"
    path.write_text("<html>дайджест</html>", encoding="utf-8")
    notifier.send_document(path, "Сводка")

    url, kwargs = session.posts[0]
    assert url.endswith("/sendDocument")
    assert kwargs["data"]["chat_id"] == "42"
    assert kwargs["data"]["caption"] == "Сводка"
    assert kwargs["data"]["parse_mode"] == "HTML"
    assert kwargs["files"]["document"][0] == "latest.html"
    assert kwargs["files"]["document"][2] == "text/html"


def test_send_document_with_thread(monkeypatch, tmp_path):
    monkeypatch.setattr("tender_bot.telegram.time.sleep", lambda _: None)
    notifier = TelegramNotifier("123456:TEST", "42")
    session = FakeSession()
    notifier.session = session  # type: ignore[assignment]

    path = tmp_path / "latest.html"
    path.write_text("<html>дайджест</html>", encoding="utf-8")
    notifier.send_document(path, "Сводка", message_thread_id=9)

    url, kwargs = session.posts[0]
    assert url.endswith("/sendDocument")
    assert kwargs["data"]["message_thread_id"] == 9


def test_send_document_raises_on_rejection(monkeypatch, tmp_path):
    monkeypatch.setattr("tender_bot.telegram.time.sleep", lambda _: None)
    notifier = TelegramNotifier("123456:TEST", "42")
    notifier.session = FakeSession(ok=False, description="file too big")

    path = tmp_path / "latest.html"
    path.write_text("<html>x</html>", encoding="utf-8")

    with pytest.raises(TelegramError, match="file too big"):
        notifier.send_document(path, "Сводка")


def test_send_document_retries_after_429(monkeypatch, tmp_path):
    monkeypatch.setattr("tender_bot.telegram.time.sleep", lambda _: None)
    notifier = TelegramNotifier("123456:TEST", "42")

    class FlakySession(FakeSession):
        def __init__(self):
            self.posts = []
            self.calls = 0

        def post(self, url, **kwargs):
            self.posts.append((url, kwargs))
            self.calls += 1
            if self.calls == 1:
                return FakeResponse(status_code=429, ok=False)
            return FakeResponse(status_code=200, ok=True)

    session = FlakySession()
    notifier.session = session  # type: ignore[assignment]

    path = tmp_path / "latest.html"
    path.write_text("<html>x</html>", encoding="utf-8")
    notifier.send_document(path, "Сводка")

    assert len(session.posts) == 2


def test_send_document_retries_with_full_file_content(monkeypatch, tmp_path):
    monkeypatch.setattr("tender_bot.telegram.time.sleep", lambda _: None)
    notifier = TelegramNotifier("123456:TEST", "42")

    class FlakySession:
        def __init__(self):
            self.calls = 0
            self.payloads: list[bytes] = []

        def post(self, url, **kwargs):
            self.calls += 1
            self.payloads.append(kwargs["files"]["document"][1])
            if self.calls == 1:
                raise requests.ConnectionError("network")
            return FakeResponse(status_code=200, ok=True)

    session = FlakySession()
    notifier.session = session  # type: ignore[assignment]

    path = tmp_path / "latest.html"
    path.write_text("<html>дайджест</html>", encoding="utf-8")
    notifier.send_document(path, "Сводка")

    expected = "<html>дайджест</html>".encode("utf-8")
    assert session.calls == 2
    assert session.payloads == [expected, expected]
