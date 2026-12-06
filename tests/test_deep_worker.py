from __future__ import annotations

import time
from dataclasses import replace

import pytest

from tender_bot.db import Database
from tender_bot.deep.pipeline import DeepResult
from tender_bot.deep.worker import DeepWorker
from tender_bot.models import Tender


def make_tender(external_id: str = "auc1") -> Tender:
    return Tender(
        source="goszakupki",
        external_id=external_id,
        url=f"https://goszakupki.by/single-source/view/{external_id}",
        title="Доставка песка",
        customer="Заказчик",
        deadline="31.12.2027",
        price_raw="1 000 BYN",
        price_byn=1000.0,
    )


def make_update(
    callback_id: str = "cb1",
    data: str = "deep:goszakupki:auc1",
    *,
    date: int | None = None,
    chat_id: int = 42,
    thread_id: int = 7,
    message_id: int = 10,
) -> dict:
    return {
        "update_id": 1,
        "callback_query": {
            "id": callback_id,
            "data": data,
            "message": {
                "message_id": message_id,
                "date": int(time.time()) if date is None else date,
                "chat": {"id": chat_id},
                "message_thread_id": thread_id,
            },
        },
    }


class FakeNotifier:
    def __init__(self):
        self.answers: list[tuple[str, str, bool]] = []
        self.messages: list[tuple[str, int | None]] = []
        self.documents: list[tuple[str, int | None]] = []
        self.edits: list[tuple[str | int, int, dict | None]] = []
        self.closed = False

    def answer_callback_query(
        self, callback_id: str, text: str = "", show_alert: bool = False
    ) -> None:
        self.answers.append((callback_id, text, show_alert))

    def edit_message_reply_markup(
        self, chat_id, message_id, reply_markup=None
    ) -> bool:
        self.edits.append((chat_id, message_id, reply_markup))
        return True

    def send_message(
        self, text: str, message_thread_id: int | None = None, reply_markup=None
    ) -> dict:
        self.messages.append((text, message_thread_id))
        return {"message_id": 1}

    def send_document(
        self, path, caption: str = "", message_thread_id: int | None = None
    ) -> None:
        self.documents.append((str(path), message_thread_id))

    def close(self) -> None:
        self.closed = True


class FakeQwen:
    def __init__(self, started: bool = True):
        self.started = started
        self.ensured = 0
        self.stopped = 0

    def ensure_running(self) -> bool:
        self.ensured += 1
        return self.started

    def stop(self, *, force: bool = False) -> None:
        self.stopped += 1


class FakeAnalyzer:
    def __init__(self, result: DeepResult):
        self.result = result
        self.checks = 0
        self.calls: list[tuple[str, dict]] = []
        self.sent: list[int | None] = []
        self.closed = False

    def check(self) -> None:
        self.checks += 1

    def analyze(self, external_id: str, **kwargs) -> DeepResult:
        self.calls.append((external_id, kwargs))
        return self.result

    def send(self, result: DeepResult, *, thread_id=None) -> None:
        self.sent.append(thread_id)

    def close(self) -> None:
        self.closed = True


class ProgressAnalyzer(FakeAnalyzer):
    def analyze(self, external_id: str, **kwargs) -> DeepResult:
        callback = kwargs.get("progress")
        if callback is not None:
            callback(40, "Финансы")
        return super().analyze(external_id, **kwargs)


@pytest.fixture
def worker_config(config):
    return replace(
        config,
        telegram_enabled=True,
        telegram_bot_token="123456:TEST",
        telegram_chat_id="42",
        deep_ai_url="http://127.0.0.1:8081",
        deep_lock_wait_seconds=0.1,
        ai_lock_poll_seconds=0.01,
        deep_button_cooldown_minutes=60,
        deep_button_max_age_hours=0,
    )


@pytest.fixture
def db(worker_config):
    database = Database(worker_config.db_path)
    database.init()
    database.upsert_tender(make_tender())
    yield database
    database.close()


def make_worker(worker_config, db, notifier=None, qwen=None, analyzer=None):
    return DeepWorker(
        worker_config,
        db=db,
        notifier=notifier or FakeNotifier(),
        qwen=qwen or FakeQwen(),
        analyzer_factory=(lambda: analyzer) if analyzer is not None else None,
    )


def make_deep_result() -> DeepResult:
    return DeepResult(
        tender=make_tender(),
        data={"final": {"verdict": "go", "confidence": 80}},
        paths=None,
    )


def test_callback_enqueues_one_job_and_adds_status_button(worker_config, db):
    notifier = FakeNotifier()
    worker = make_worker(worker_config, db, notifier)

    worker._handle_update(db, notifier, make_update())

    job = db.next_deep_job()
    assert job is not None
    assert job["thread_id"] == 7
    assert notifier.answers[0][1].startswith("✅")
    assert notifier.edits
    keyboard = notifier.edits[0][2]
    assert len(keyboard["inline_keyboard"]) == 1
    assert keyboard["inline_keyboard"][0][0]["callback_data"] == (
        "deep_status:goszakupki:auc1"
    )
    assert "очеред" in keyboard["inline_keyboard"][0][0]["text"].lower()


def test_same_callback_id_is_processed_once(worker_config, db):
    notifier = FakeNotifier()
    worker = make_worker(worker_config, db, notifier)
    update = make_update()

    worker._handle_update(db, notifier, update)
    worker._handle_update(db, notifier, update)

    assert db.deep_stats()["deep_queued"] == 1
    assert notifier.answers[-1][1] == "Уже принято."


def test_second_click_while_active_is_rejected(worker_config, db):
    notifier = FakeNotifier()
    worker = make_worker(worker_config, db, notifier)

    worker._handle_update(db, notifier, make_update())
    worker._handle_update(db, notifier, make_update(callback_id="cb2"))

    assert db.deep_stats()["deep_queued"] == 1
    assert "уже" in notifier.answers[-1][1].lower()


def test_cooldown_after_finished_job(worker_config, db):
    notifier = FakeNotifier()
    worker = make_worker(worker_config, db, notifier)
    worker._handle_update(db, notifier, make_update())
    job = db.next_deep_job()
    assert job is not None
    db.claim_deep_job(job["id"])
    db.finish_deep_job(job["id"], "done", verdict="go")

    worker._handle_update(db, notifier, make_update(callback_id="cb2"))

    assert db.next_deep_job() is None
    assert "Недавно" in notifier.answers[-1][1]


def test_old_button_is_accepted_when_age_limit_disabled(worker_config, db):
    notifier = FakeNotifier()
    worker = make_worker(worker_config, db, notifier)

    worker._handle_update(
        db,
        notifier,
        make_update(date=int(time.time()) - 13 * 3600),
    )

    assert db.next_deep_job() is not None
    assert notifier.answers[-1][1].startswith("✅")


def test_stale_button_is_rejected_when_age_limit_set(worker_config, db):
    notifier = FakeNotifier()
    worker = make_worker(
        replace(worker_config, deep_button_max_age_hours=1),
        db,
        notifier,
    )

    worker._handle_update(
        db,
        notifier,
        make_update(date=int(time.time()) - 13 * 3600),
    )

    assert db.next_deep_job() is None
    assert "устарела" in notifier.answers[-1][1]


def test_callback_from_foreign_chat_is_rejected(worker_config, db):
    notifier = FakeNotifier()
    worker = make_worker(worker_config, db, notifier)

    worker._handle_update(db, notifier, make_update(chat_id=999))

    assert db.next_deep_job() is None
    assert notifier.answers[-1][1] == "Недоступно"


def test_status_button_reports_queue_and_result(worker_config, db):
    notifier = FakeNotifier()
    worker = make_worker(worker_config, db, notifier)
    worker._handle_update(db, notifier, make_update())

    worker._handle_update(
        db, notifier, make_update(callback_id="status1", data="deep_status:goszakupki:auc1")
    )
    assert "позиция" in notifier.answers[-1][1].lower()

    job = db.next_deep_job()
    assert job is not None
    db.claim_deep_job(job["id"])
    db.finish_deep_job(job["id"], "done", verdict="no_go")

    worker._handle_update(
        db, notifier, make_update(callback_id="status2", data="deep_status:goszakupki:auc1")
    )
    assert "Готово" in notifier.answers[-1][1]
    assert "no_go" in notifier.answers[-1][1]


def test_run_once_executes_job_in_clicked_thread(worker_config, db):
    notifier = FakeNotifier()
    qwen = FakeQwen(started=True)
    analyzer = FakeAnalyzer(make_deep_result())
    worker = make_worker(worker_config, db, notifier, qwen, analyzer)
    worker._handle_update(db, notifier, make_update())

    assert worker.run_once() is True

    job = db.get_deep_job(1)
    assert job is not None
    assert job["status"] == "done"
    assert job["verdict"] == "go"
    assert analyzer.checks == 1
    assert analyzer.calls[0][0] == "auc1"
    assert analyzer.calls[0][1]["send"] is False
    assert analyzer.calls[0][1]["include_expired"] is True
    assert analyzer.sent == [7]
    assert analyzer.closed is True
    assert qwen.ensured == 1
    assert qwen.stopped == 1
    assert "progress" in analyzer.calls[0][1]
    assert job["progress"] == 1
    assert job["stage"] == "Подготовка"


def test_progress_updates_job_and_button(worker_config, db):
    notifier = FakeNotifier()
    analyzer = ProgressAnalyzer(make_deep_result())
    worker = make_worker(worker_config, db, notifier=notifier, analyzer=analyzer)
    worker._handle_update(db, notifier, make_update())

    assert worker.run_once() is True

    job = db.get_deep_job(1)
    assert job is not None
    assert job["progress"] == 40
    assert job["stage"] == "Финансы"
    labels = [
        edit[2]["inline_keyboard"][0][0]["text"]
        for edit in notifier.edits
        if edit[2]
    ]
    assert any("40% · Финансы" in label for label in labels)
    assert any("✅ Готово · go" in label for label in labels)


def test_run_once_reports_busy_ai_and_marks_job_error(worker_config, db, monkeypatch):
    notifier = FakeNotifier()
    qwen = FakeQwen()
    worker = make_worker(worker_config, db, notifier, qwen)
    worker._handle_update(db, notifier, make_update())
    monkeypatch.setattr(
        "tender_bot.deep.worker.wait_for_lock", lambda *args, **kwargs: False
    )

    assert worker.run_once() is True

    job = db.get_deep_job(1)
    assert job is not None
    assert job["status"] == "error"
    assert "не дождался" in job["error"]
    assert qwen.ensured == 0
    assert notifier.messages


def test_run_once_returns_false_for_empty_queue(worker_config, db):
    worker = make_worker(worker_config, db)
    assert worker.run_once() is False
