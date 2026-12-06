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
    sent_messages: list[dict] = []

    def fake_send(text, message_thread_id=None, reply_markup=None):
        sent_messages.append(
            {
                "text": text,
                "thread": message_thread_id,
                "reply_markup": reply_markup,
            }
        )

    monkeypatch.setattr(notifier, "send_message", fake_send)

    results = [make_result(), make_result()]
    sent = notifier.send_results(results)

    assert len(sent) == 2
    assert len(sent_messages) == 2
    assert sent_messages[0]["reply_markup"]["inline_keyboard"][0][0][
        "callback_data"
    ] == "deep:goszakupki:auc1"


def test_send_results_continues_after_error(notifier, monkeypatch):
    monkeypatch.setattr("tender_bot.telegram.time.sleep", lambda _: None)
    calls = {"count": 0}

    def fake_send(text, message_thread_id=None, reply_markup=None) -> None:
        calls["count"] += 1
        if calls["count"] == 1:
            raise TelegramError("network")

    monkeypatch.setattr(notifier, "send_message", fake_send)
    sent = notifier.send_results([make_result(), make_result()])
    assert len(sent) == 1


class FakeResponse:
    def __init__(
        self,
        status_code: int = 200,
        ok: bool = True,
        description: str = "",
        result=None,
    ):
        self.status_code = status_code
        self._ok = ok
        self._description = description
        self._result = result

    def json(self):
        payload = {"ok": self._ok, "description": self._description}
        if self._result is not None:
            payload["result"] = self._result
        return payload


class FakeSession:
    def __init__(
        self,
        status_code: int = 200,
        ok: bool = True,
        description: str = "",
        result=None,
    ):
        self.posts: list[tuple[str, dict]] = []
        self.gets: list[tuple[str, dict]] = []
        self.resp = FakeResponse(status_code, ok, description, result)

    def post(self, url, **kwargs):
        self.posts.append((url, kwargs))
        return self.resp

    def get(self, url, **kwargs):
        self.gets.append((url, kwargs))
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



def test_deep_keyboard_contains_callback_data():
    from tender_bot.telegram import deep_keyboard

    keyboard = deep_keyboard("goszakupki", "auc1")

    assert keyboard is not None
    assert len(keyboard["inline_keyboard"]) == 1
    assert keyboard["inline_keyboard"][0][0]["text"] == "🔎 Глубокий анализ"
    assert (
        keyboard["inline_keyboard"][0][0]["callback_data"]
        == "deep:goszakupki:auc1"
    )


def test_progress_keyboard_uses_status_callback():
    from tender_bot.telegram import progress_keyboard

    keyboard = progress_keyboard("goszakupki", "auc1", "⏳ 40% · Финансы")

    assert keyboard is not None
    assert keyboard["inline_keyboard"][0][0]["text"] == "⏳ 40% · Финансы"
    assert (
        keyboard["inline_keyboard"][0][0]["callback_data"]
        == "deep_status:goszakupki:auc1"
    )


def test_deep_keyboard_omits_too_long_callback_data():
    from tender_bot.telegram import deep_keyboard

    assert deep_keyboard("goszakupki", "x" * 80) is None


def test_send_message_passes_reply_markup_and_returns_result(monkeypatch):
    monkeypatch.setattr("tender_bot.telegram.time.sleep", lambda _: None)
    notifier = TelegramNotifier("123456:TEST", "42")
    session = FakeSession(result={"message_id": 77})
    notifier.session = session  # type: ignore[assignment]

    result = notifier.send_message(
        "текст",
        message_thread_id=7,
        reply_markup={"inline_keyboard": []},
    )

    assert result == {"message_id": 77}
    url, kwargs = session.posts[0]
    assert url.endswith("/sendMessage")
    assert kwargs["json"]["reply_markup"] == {"inline_keyboard": []}


def test_answer_callback_query_posts(monkeypatch):
    monkeypatch.setattr("tender_bot.telegram.time.sleep", lambda _: None)
    notifier = TelegramNotifier("123456:TEST", "42")
    session = FakeSession()
    notifier.session = session  # type: ignore[assignment]

    notifier.answer_callback_query("cb1", "Принято", show_alert=True)

    url, kwargs = session.posts[0]
    assert url.endswith("/answerCallbackQuery")
    assert kwargs["json"] == {
        "callback_query_id": "cb1",
        "text": "Принято",
        "show_alert": True,
    }


def test_get_updates_uses_long_polling_params(monkeypatch):
    notifier = TelegramNotifier("123456:TEST", "42")
    session = FakeSession(result=[{"update_id": 11}, {"update_id": 12}])
    notifier.session = session  # type: ignore[assignment]

    updates = notifier.get_updates(offset=5, timeout=3, allowed_updates=["callback_query"])

    assert [item["update_id"] for item in updates] == [11, 12]
    url, kwargs = session.gets[0]
    assert url.endswith("/getUpdates")
    assert kwargs["params"] == {
        "timeout": 3,
        "offset": 5,
        "allowed_updates": '["callback_query"]',
    }
    assert kwargs["timeout"] == notifier.timeout + 3


def test_delete_webhook_posts(monkeypatch):
    monkeypatch.setattr("tender_bot.telegram.time.sleep", lambda _: None)
    notifier = TelegramNotifier("123456:TEST", "42")
    session = FakeSession()
    notifier.session = session  # type: ignore[assignment]

    notifier.delete_webhook(drop_pending_updates=False)

    url, kwargs = session.posts[0]
    assert url.endswith("/deleteWebhook")
    assert kwargs["json"] == {"drop_pending_updates": False}


def test_send_document_returns_message_id(tmp_path):
    notifier = TelegramNotifier("123456:TEST", "42")
    session = FakeSession(result={"message_id": 77})
    notifier.session = session  # type: ignore[assignment]
    path = tmp_path / "digest.html"
    path.write_text("html", encoding="utf-8")

    result = notifier.send_document(path, "caption")

    assert result["message_id"] == 77
    assert session.posts[0][0].endswith("/sendDocument")


def test_edit_message_document_uploads_new_file(tmp_path):
    notifier = TelegramNotifier("123456:TEST", "42")
    session = FakeSession(result={"message_id": 5})
    notifier.session = session  # type: ignore[assignment]
    path = tmp_path / "digest.html"
    path.write_text("html", encoding="utf-8")

    result = notifier.edit_message_document(5, path, "caption")

    assert result["message_id"] == 5
    url, kwargs = session.posts[0]
    assert url.endswith("/editMessageMedia")
    assert kwargs["data"]["message_id"] == 5
    assert "attach://file" in kwargs["data"]["media"]
    assert kwargs["files"]["file"][0] == "digest.html"


def test_edit_message_caption_posts_caption():
    notifier = TelegramNotifier("123456:TEST", "42")
    session = FakeSession(result=True)
    notifier.session = session  # type: ignore[assignment]

    notifier.edit_message_caption(9, "проверено")

    url, kwargs = session.posts[0]
    assert url.endswith("/editMessageCaption")
    assert kwargs["json"]["message_id"] == 9
    assert kwargs["json"]["caption"] == "проверено"
    assert kwargs["json"]["parse_mode"] == "HTML"


def test_delete_message_posts_message_id():
    notifier = TelegramNotifier("123456:TEST", "42")
    session = FakeSession(result=True)
    notifier.session = session  # type: ignore[assignment]

    assert notifier.delete_message(9) is True
    url, kwargs = session.posts[0]
    assert url.endswith("/deleteMessage")
    assert kwargs["json"] == {"chat_id": "42", "message_id": 9}


def test_edit_message_reply_markup_posts(monkeypatch):
    monkeypatch.setattr("tender_bot.telegram.time.sleep", lambda _: None)
    notifier = TelegramNotifier("123456:TEST", "42")
    session = FakeSession()
    notifier.session = session  # type: ignore[assignment]

    assert notifier.edit_message_reply_markup(
        42, 10, {"inline_keyboard": []}
    ) is True

    url, kwargs = session.posts[0]
    assert url.endswith("/editMessageReplyMarkup")
    assert kwargs["json"] == {
        "chat_id": 42,
        "message_id": 10,
        "reply_markup": {"inline_keyboard": []},
    }
