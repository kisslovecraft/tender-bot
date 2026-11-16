from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, datetime, timedelta

import pytest

from tender_bot.ai.ollama import OllamaError
from tender_bot.db import Database
from tender_bot.health import HealthMonitor, format_status
from tender_bot.service import TenderBotService


class FakeNotifier:
    def __init__(self, fail: bool = False):
        self.messages: list[str] = []
        self.threads: list[int | None] = []
        self.fail = fail

    def send_message(self, text: str, message_thread_id: int | None = None) -> None:
        if self.fail:
            raise RuntimeError("telegram is down")
        self.messages.append(text)
        self.threads.append(message_thread_id)


class FailingOllama:
    def check_model(self) -> None:
        raise OllamaError("connection refused")


@pytest.fixture
def db(config):
    database = Database(config.db_path)
    database.init()
    yield database
    database.close()


def make_health(config, db, notifier=None, now=None):
    return HealthMonitor(
        db,
        config,
        notifier,
        now_fn=(lambda: now) if now is not None else None,
    )


def test_alert_goes_to_configured_topic_thread(config, db):
    notifier = FakeNotifier()
    health = HealthMonitor(
        db, replace(config, telegram_alert_thread_id=4), notifier
    )
    assert health.alert_once("cap", "потолок") is True
    assert notifier.threads == [4]
    assert notifier.messages == ["потолок"]


def test_alert_once_is_sent_once_until_resolved(config, db):
    notifier = FakeNotifier()
    health = make_health(config, db, notifier)

    assert health.alert_once("ollama", "down") is True
    assert health.alert_once("ollama", "down") is False
    assert len(notifier.messages) == 1
    assert health.active_incidents() == ["ollama"]

    health.resolve("ollama")
    assert health.alert_once("ollama", "down") is True
    assert len(notifier.messages) == 2


def test_failed_alert_is_not_marked_as_sent(config, db):
    notifier = FakeNotifier(fail=True)
    health = make_health(config, db, notifier)

    assert health.alert_once("ollama", "down") is False
    assert db.get_state("alert:ollama") is None


def test_heartbeat_warns_once_after_threshold_and_resets_on_success(config, db):
    notifier = FakeNotifier()
    start = datetime(2026, 11, 10, 8, 0)
    health = make_health(config, db, notifier, now=start)
    health.record_success(
        collected=100,
        pages=10,
        listing_total=100,
        analyzed=50,
        failed=0,
        now=start,
    )

    assert health.check_heartbeat(start + timedelta(hours=11)) is False
    assert health.check_heartbeat(start + timedelta(hours=13)) is True
    assert health.check_heartbeat(start + timedelta(hours=14)) is False
    assert len(notifier.messages) == 1
    assert "Heartbeat" in notifier.messages[0]

    later = start + timedelta(hours=15)
    health.record_success(
        collected=90,
        pages=9,
        listing_total=90,
        analyzed=40,
        failed=0,
        now=later,
    )
    assert health.check_heartbeat(later + timedelta(hours=13)) is True
    assert len(notifier.messages) == 2


def test_zero_tenders_skips_weekend_and_alerts_on_weekday(config, db):
    notifier = FakeNotifier()
    health = make_health(config, db, notifier)
    health.record_success(
        collected=100,
        pages=10,
        listing_total=100,
        analyzed=50,
        failed=0,
    )

    saturday = date(2026, 11, 14)
    assert health.check_zero_tenders(0, 100, today=saturday) is False
    assert notifier.messages == []

    tuesday = date(2026, 11, 10)
    assert health.check_zero_tenders(0, 100, today=tuesday) is True
    assert health.check_zero_tenders(0, 100, today=tuesday) is False
    assert len(notifier.messages) == 1
    assert "0 тендеров" in notifier.messages[0]

    assert health.check_zero_tenders(5, 100, today=tuesday) is False
    assert health.active_incidents() == []


def test_ai_error_rate_alert_and_recovery(config, db):
    notifier = FakeNotifier()
    health = make_health(config, db, notifier)

    assert health.check_ai_errors(100, 11) is True
    assert health.check_ai_errors(100, 11) is False
    assert len(notifier.messages) == 1
    assert "11.0%" in notifier.messages[0]

    assert health.check_ai_errors(100, 10) is False
    assert health.active_incidents() == []

    assert health.check_ai_errors(5, 2) is False
    assert len(notifier.messages) == 1


def test_collection_drop_alert_and_recovery(config, db):
    notifier = FakeNotifier()
    health = make_health(config, db, notifier)
    health.record_success(
        collected=100,
        pages=10,
        listing_total=100,
        analyzed=50,
        failed=0,
    )

    assert health.check_collection_drop(30, 3, 100) is True
    assert health.check_collection_drop(30, 3, 100) is False
    assert len(notifier.messages) == 1
    assert "Подозрительно мало данных" in notifier.messages[0]

    assert health.check_collection_drop(90, 9, 100) is False
    assert health.active_incidents() == []


def test_collection_drop_uses_listing_total(config, db):
    notifier = FakeNotifier()
    health = make_health(config, db, notifier)
    health.record_success(
        collected=100,
        pages=10,
        listing_total=100,
        analyzed=50,
        failed=0,
    )

    assert health.check_collection_drop(90, 9, 1000) is True
    assert "сайт сообщает 1000" in notifier.messages[0]


def test_collection_drop_compares_vitebsk_collected_to_listing_total(config, db):
    notifier = FakeNotifier()
    health = make_health(config, db, notifier)
    health.record_success(
        collected=100,
        pages=10,
        listing_total=1000,
        listing_collected=900,
        analyzed=50,
        failed=0,
    )

    assert health.check_collection_drop(100, 10, 1000, listing_collected=900) is False
    assert notifier.messages == []

    assert health.check_collection_drop(100, 10, 1000, listing_collected=100) is True
    assert "сайт сообщает 1000, собрано 100" in notifier.messages[0]


def test_collection_drop_skips_listing_total_when_collection_is_truncated(config, db):
    notifier = FakeNotifier()
    health = make_health(config, db, notifier)
    health.record_success(
        collected=100,
        pages=2,
        listing_total=1000,
        listing_collected=40,
        analyzed=50,
        failed=0,
    )

    assert (
        health.check_collection_drop(
            100,
            2,
            1000,
            listing_collected=40,
            truncated=True,
        )
        is False
    )
    assert notifier.messages == []
    assert health.active_incidents() == []


def test_status_and_status_file(config, db, tmp_path):
    start = datetime(2026, 11, 10, 8, 0)
    health = make_health(config, db, None, now=start)
    health.record_success(
        collected=100,
        pages=10,
        listing_total=100,
        listing_collected=95,
        analyzed=50,
        failed=1,
        now=start,
    )

    status = health.status(start + timedelta(hours=1))
    assert status.stale is False
    assert status.last_collected == 100
    assert status.last_pages == 10
    assert status.last_listing_total == 100
    assert status.last_listing_collected == 95
    assert status.last_ai_analyzed == 50
    assert status.last_ai_failed == 1

    stale = health.status(start + timedelta(hours=13))
    assert stale.stale is True

    path = health.write_status(tmp_path / "status.json")
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["last_collected"] == 100
    assert data["last_listing_collected"] == 95
    assert data["active_incidents"] == []

    text = format_status(status, config, path)
    assert "Последний успешный цикл" in text
    assert "100 тендеров" in text
    assert "собрано по запросу: 95" in text
    assert "ошибок: 1" in text


def test_run_once_wrapper_alerts_on_exception(config, db):
    notifier = FakeNotifier()
    service = TenderBotService.__new__(TenderBotService)
    service.config = config
    service.db = db
    service.health = make_health(config, db, notifier)

    def fail(**kwargs):
        raise RuntimeError("boom")

    service._run_once = fail
    with pytest.raises(RuntimeError, match="boom"):
        service.run_once()
    with pytest.raises(RuntimeError, match="boom"):
        service.run_once()

    assert len(notifier.messages) == 1
    assert "Цикл упал" in notifier.messages[0]
    assert db.get_state("alert:cycle_exception")
    assert (config.data_dir / "status.json").exists()


def test_llm_alert_is_sent_once_without_duplicate_cycle_alert(config, db):
    notifier = FakeNotifier()
    service = TenderBotService.__new__(TenderBotService)
    service.config = config
    service.db = db
    service.health = make_health(config, db, notifier)
    service.llm = FailingOllama()

    with pytest.raises(OllamaError):
        service.run_once()
    with pytest.raises(OllamaError):
        service.run_once()

    assert len(notifier.messages) == 1
    assert "Локальная модель" in notifier.messages[0]
    assert db.get_state("alert:llm")
    assert db.get_state("alert:cycle_exception") is None
