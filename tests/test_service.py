from __future__ import annotations

from dataclasses import replace

import pytest

from tender_bot.db import Database
from tender_bot.models import Analysis, Tender
from tender_bot.service import RunStats, TenderBotService


class FakeNotifier:
    def __init__(self, fail: bool = False):
        self.sent: list[Tender] = []
        self.fail = fail

    def send_results(self, results):
        if self.fail:
            return []
        self.sent.extend(result.tender for result in results)
        return list(results)


def make_tender(**overrides) -> Tender:
    values = {
        "source": "goszakupki",
        "external_id": "auc1",
        "number": "auc1",
        "url": "https://goszakupki.by/single-source/view/1",
        "title": "Доставка песка",
        "customer": "Заказчик",
        "deadline": "31.12.2027",
        "price_raw": "1 000 BYN",
        "price_byn": 1000.0,
        "region": "Витебская область",
    }
    values.update(overrides)
    return Tender(**values)


def make_analysis(**overrides) -> Analysis:
    values = {
        "score": 9,
        "relevant": True,
        "category": "Песок",
        "reason": "Подходит по профилю.",
        "signals": ["песок"],
        "model": "qwen2.5:7b",
    }
    values.update(overrides)
    return Analysis(**values)


@pytest.fixture
def db(config):
    database = Database(config.db_path)
    database.init()
    yield database
    database.close()


def make_service(config, db, notifier=None) -> TenderBotService:
    service = TenderBotService.__new__(TenderBotService)
    service.config = config
    service.db = db
    service.notifier = notifier
    return service


def test_notify_result_sends_once_and_marks_notified(config, db):
    notifier = FakeNotifier()
    service = make_service(config, db, notifier)
    tender = db.upsert_tender(make_tender())
    analysis = make_analysis()
    stats = RunStats()

    assert service._notify_result(tender, analysis, False, stats) is True
    assert len(notifier.sent) == 1
    assert stats.telegram_sent == 1
    assert db.is_notified(tender.source, tender.external_id)

    assert service._notify_result(tender, analysis, False, stats) is False
    assert len(notifier.sent) == 1
    assert stats.telegram_sent == 1


def test_notify_result_failed_send_stays_unnotified(config, db):
    notifier = FakeNotifier(fail=True)
    service = make_service(config, db, notifier)
    tender = db.upsert_tender(make_tender())
    analysis = make_analysis()
    stats = RunStats()

    assert service._notify_result(tender, analysis, False, stats) is False
    assert stats.telegram_sent == 0
    assert not db.is_notified(tender.source, tender.external_id)

    notifier.fail = False
    assert service._notify_result(tender, analysis, False, stats) is True
    assert stats.telegram_sent == 1


def test_notify_result_skips_below_threshold(config, db):
    notifier = FakeNotifier()
    service = make_service(config, db, notifier)
    tender = db.upsert_tender(make_tender())
    analysis = make_analysis(score=config.telegram_min_score - 1)

    assert service._notify_result(tender, analysis, False, RunStats()) is False
    assert notifier.sent == []


def test_notify_result_skips_expired_and_errors(config, db):
    notifier = FakeNotifier()
    service = make_service(config, db, notifier)
    tender = db.upsert_tender(make_tender(deadline="01.01.2020"))
    analysis = make_analysis()

    assert service._notify_result(tender, analysis, False, RunStats()) is False
    assert notifier.sent == []

    fresh = db.upsert_tender(make_tender(external_id="auc2"))
    assert (
        service._notify_result(
            fresh,
            make_analysis(error="timeout"),
            False,
            RunStats(),
        )
        is False
    )
    assert notifier.sent == []


def test_notify_result_respects_no_telegram_and_missing_notifier(config, db):
    notifier = FakeNotifier()
    service = make_service(config, db, notifier)
    tender = db.upsert_tender(make_tender())

    assert service._notify_result(tender, make_analysis(), True, RunStats()) is False
    assert notifier.sent == []

    service.notifier = None
    assert service._notify_result(tender, make_analysis(), False, RunStats()) is False


def test_will_recheck_defers_loaded_tender_until_recheck(config, db):
    service = make_service(config, db, FakeNotifier())
    tender = make_tender(detail_loaded=True, detail_rechecked=False)

    assert service._will_recheck(tender, make_analysis()) is False

    recheck_config = replace(config, ai_detail_recheck=True)
    service.config = recheck_config
    assert service._will_recheck(tender, make_analysis()) is True

    tender.detail_rechecked = True
    assert service._will_recheck(tender, make_analysis()) is False


def test_will_recheck_defers_high_score_when_details_will_be_loaded(config, db):
    service = make_service(config, db, FakeNotifier())

    high = make_tender(detail_loaded=False)
    # Without AI_DETAIL_RECHECK the first score is final: notify immediately.
    assert service._will_recheck(high, make_analysis(score=10)) is False

    service.config = replace(config, ai_detail_recheck=True)
    assert service._will_recheck(high, make_analysis(score=config.detail_min_score)) is True
    assert service._will_recheck(high, make_analysis(score=config.detail_min_score - 1)) is False

    service.config = replace(config, ai_detail_recheck=True, fetch_details=False)
    assert service._will_recheck(high, make_analysis(score=10)) is False
