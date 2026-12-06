from __future__ import annotations

import threading

from tender_bot.models import Tender
from tender_bot.service import TenderBotService
from tender_bot.sources.goszakupki import CollectionStats


class _FakeSource:
    def __init__(self, tenders):
        self._tenders = tenders
        self.last_collection = CollectionStats(
            pages=3, listing_total=10, listing_collected=10
        )

    def collect(self, date_from, date_to):
        return list(self._tenders)


class _FakeHealth:
    def __init__(self):
        self.success = []
        self.zero_checks = []

    def check_heartbeat(self):
        return False

    def check_zero_tenders(self, collected, total):
        self.zero_checks.append((collected, total))
        return False

    def check_collection_drop(self, *args, **kwargs):
        return False

    def record_success(self, **kwargs):
        self.success.append(kwargs)

    def resolve(self, key):
        return None

    def write_status(self, path):
        return None

    def alert_once(self, key, text):
        return True


def make_tender(external_id: str) -> Tender:
    return Tender(
        source="goszakupki",
        external_id=external_id,
        url=f"https://goszakupki.by/single-source/view/{external_id}",
        title="Ремонт",
        status="Подача предложений",
        deadline="08.12.2026",
        price_byn=1000.0,
    )


def make_service(config, db, tenders):
    service = TenderBotService.__new__(TenderBotService)
    service.config = config
    service.db = db
    service.http = None
    service.source = _FakeSource(tenders)
    service.ice = None
    service._icetrade_init_error = ""
    service.llm = None
    service.llm_lifecycle = None
    service.notifier = None
    service.health = _FakeHealth()
    service.analyzer = None
    service._stop = threading.Event()
    return service


def test_collect_only_stores_tenders_without_analysis(config, db, monkeypatch):
    service = make_service(config, db, [make_tender("a1"), make_tender("a2")])

    stats = service.collect_only()

    assert stats.collected == 2
    assert stats.new_count == 2
    assert db.get_tender("goszakupki", "a1") is not None
    assert db.get_tender("goszakupki", "a2") is not None
    # AI was never used
    assert service.analyzer is None
    assert db.get_analysis("goszakupki", "a1") is None
    assert service.health.success


def test_collect_only_counts_only_really_new_tenders(config, db):
    db.upsert_tender(make_tender("a1"))
    service = make_service(config, db, [make_tender("a1"), make_tender("a3")])

    stats = service.collect_only()

    assert stats.collected == 2
    assert stats.new_count == 1
    assert stats.known == 1


def test_collect_only_handles_empty_result(config, db):
    service = make_service(config, db, [])

    stats = service.collect_only()

    assert stats.collected == 0
    assert stats.new_count == 0
    assert service.health.success
