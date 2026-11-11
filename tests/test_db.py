from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from tender_bot.db import Database
from tender_bot.models import Analysis, Tender
from tender_bot.textutils import now_iso


def make_tender(**overrides) -> Tender:
    values = {
        "source": "goszakupki",
        "external_id": "auc1",
        "number": "auc1",
        "url": "https://goszakupki.by/single-source/view/1",
        "title": "Доставка песка",
        "customer": "Заказчик",
        "procedure": "Закупка из одного источника на ЭТП",
        "status": "Подача документов/сведений",
        "deadline": "31.12.2027",
        "price_raw": "1 000 BYN",
        "price_byn": 1000.0,
        "region": "Витебская область",
        "industry": "Строительство",
        "published": "09.11.2026",
    }
    values.update(overrides)
    return Tender(**values)


@pytest.fixture
def db(config):
    database = Database(config.db_path)
    database.init()
    yield database
    database.close()


def test_upsert_and_get_tender(db):
    stored = db.upsert_tender(make_tender())
    assert stored.external_id == "auc1"
    assert stored.title == "Доставка песка"
    assert stored.price_byn == pytest.approx(1000.0)
    assert stored.first_seen_at
    assert stored.last_seen_at

    same = db.get_tender("goszakupki", "auc1")
    assert same is not None
    assert same.customer == "Заказчик"
    assert same.region == "Витебская область"


def test_known_and_analyzed_external_ids(db):
    stored = db.upsert_tender(make_tender())
    db.save_analysis(
        stored,
        Analysis(
            score=7,
            relevant=True,
            model="m",
            analyzed_at=now_iso(),
        ),
    )
    db.upsert_tender(make_tender(external_id="auc2"))

    assert db.known_external_ids("goszakupki", {"auc1", "auc2", "auc3"}) == {
        "auc1",
        "auc2",
    }
    assert db.analyzed_external_ids("goszakupki", {"auc1", "auc2", "auc3"}) == {
        "auc1"
    }
    assert db.known_external_ids("goszakupki", set()) == set()


def test_suitable_tenders_returns_only_successful_scores(db):
    high = db.upsert_tender(make_tender(external_id="high", deadline="31.12.2027"))
    db.save_analysis(high, Analysis(score=8, relevant=True, model="m", analyzed_at=now_iso()))

    low = db.upsert_tender(make_tender(external_id="low", deadline="31.12.2027"))
    db.save_analysis(low, Analysis(score=5, relevant=False, model="m", analyzed_at=now_iso()))

    failed = db.upsert_tender(make_tender(external_id="failed", deadline="31.12.2027"))
    db.save_analysis(
        failed,
        Analysis(score=8, relevant=True, model="m", error="timeout", analyzed_at=now_iso()),
    )

    assert [tender.external_id for tender in db.suitable_tenders(6)] == ["high"]
    assert [
        tender.external_id
        for tender in db.suitable_tenders(6, source="goszakupki")
    ] == ["high"]
    assert db.suitable_tenders(6, source="another") == []


def test_upsert_keeps_existing_values_when_new_ones_are_empty(db):
    db.upsert_tender(make_tender())
    updated = db.upsert_tender(make_tender(title="", customer="", price_raw="", price_byn=None))
    assert updated.title == "Доставка песка"
    assert updated.customer == "Заказчик"
    assert updated.price_raw == "1 000 BYN"
    assert updated.price_byn == pytest.approx(1000.0)


def test_upsert_does_not_overwrite_detail_fields(db):
    tender = db.upsert_tender(make_tender())
    tender.title = "Чистое название из карточки"
    tender.customer = "Точный заказчик из карточки"
    tender.price_raw = "1 500 BYN"
    tender.price_byn = 1500.0
    tender.detail_loaded = True
    db.save_detail(tender)

    updated = db.upsert_tender(
        make_tender(
            title="Грязное название из списка",
            customer="Другой заказчик",
            price_raw="999 BYN",
            price_byn=999.0,
            status="Отменена",
        )
    )
    assert updated.title == "Чистое название из карточки"
    assert updated.customer == "Точный заказчик из карточки"
    assert updated.price_raw == "1 500 BYN"
    assert updated.price_byn == pytest.approx(1500.0)
    assert updated.status == "Отменена"


def test_needs_analysis_lifecycle(db):
    tender = db.upsert_tender(make_tender())
    assert db.needs_analysis(tender.source, tender.external_id) is True

    analysis = Analysis(
        score=8,
        relevant=True,
        category="Песок",
        reason="Подходит",
        signals=["песок"],
        model="qwen2.5:7b",
        analyzed_at=now_iso(),
    )
    db.save_analysis(tender, analysis)
    assert db.needs_analysis(tender.source, tender.external_id) is False

    loaded = db.get_analysis(tender.source, tender.external_id)
    assert loaded is not None
    assert loaded.score == 8
    assert loaded.relevant is True
    assert loaded.signals == ["песок"]
    assert loaded.attempts == 1


def test_analysis_stores_criteria_hash_and_guardrails_version(db):
    tender = db.upsert_tender(make_tender())
    db.save_analysis(
        tender,
        Analysis(
            score=8,
            relevant=True,
            model="qwen2.5:7b",
            criteria_hash="criteria-hash",
            guardrails_version="2",
            analyzed_at=now_iso(),
        ),
    )
    loaded = db.get_analysis(tender.source, tender.external_id)
    assert loaded is not None
    assert loaded.criteria_hash == "criteria-hash"
    assert loaded.guardrails_version == "2"
    assert loaded.model == "qwen2.5:7b"


def test_needs_analysis_detects_metadata_changes(db):
    tender = db.upsert_tender(make_tender())
    db.save_analysis(
        tender,
        Analysis(
            score=8,
            relevant=True,
            model="qwen2.5:7b",
            criteria_hash="hash-1",
            guardrails_version="1",
            analyzed_at=now_iso(),
        ),
    )

    assert (
        db.needs_analysis(
            tender.source,
            tender.external_id,
            criteria_hash="hash-1",
            guardrails_version="1",
            model="qwen2.5:7b",
        )
        is False
    )
    assert (
        db.needs_analysis(
            tender.source,
            tender.external_id,
            criteria_hash="hash-2",
            guardrails_version="1",
            model="qwen2.5:7b",
        )
        is True
    )
    assert (
        db.needs_analysis(
            tender.source,
            tender.external_id,
            criteria_hash="hash-1",
            guardrails_version="2",
            model="qwen2.5:7b",
        )
        is True
    )
    assert (
        db.needs_analysis(
            tender.source,
            tender.external_id,
            criteria_hash="hash-1",
            guardrails_version="1",
            model="another-model",
        )
        is True
    )


def test_needs_analysis_reanalyzes_legacy_rows_without_metadata(db):
    tender = db.upsert_tender(make_tender())
    db.save_analysis(
        tender,
        Analysis(
            score=8,
            relevant=True,
            model="qwen2.5:7b",
            analyzed_at=now_iso(),
        ),
    )
    assert (
        db.needs_analysis(
            tender.source,
            tender.external_id,
            criteria_hash="hash",
            guardrails_version="2",
            model="qwen2.5:7b",
        )
        is True
    )


def test_needs_analysis_ignores_metadata_for_prefilter(db):
    tender = db.upsert_tender(make_tender())
    db.save_analysis(
        tender,
        Analysis(
            score=0,
            relevant=False,
            category="Предфильтр",
            reason="статус",
            model="prefilter",
            analyzed_at=now_iso(),
        ),
    )
    assert (
        db.needs_analysis(
            tender.source,
            tender.external_id,
            criteria_hash="new-hash",
            guardrails_version="new-version",
            model="another-model",
        )
        is False
    )


def test_failed_analysis_is_retried_three_times(db):
    tender = db.upsert_tender(make_tender())
    for attempt in range(1, 4):
        db.save_analysis(
            tender,
            Analysis(
                score=0,
                relevant=False,
                category="Ошибка ИИ",
                reason="timeout",
                error="timeout",
                model="qwen2.5:7b",
                analyzed_at=now_iso(),
            ),
        )
        expected = attempt < 3
        assert db.needs_analysis(tender.source, tender.external_id) is expected

    loaded = db.get_analysis(tender.source, tender.external_id)
    assert loaded is not None
    assert loaded.attempts == 3
    assert loaded.error == "timeout"


def test_save_analysis_inserts_missing_tender(db):
    tender = make_tender(external_id="auc-missing")
    db.save_analysis(
        tender,
        Analysis(score=7, relevant=True, model="qwen2.5:7b", analyzed_at=now_iso()),
    )
    assert db.get_tender(tender.source, tender.external_id) is not None
    loaded = db.get_analysis(tender.source, tender.external_id)
    assert loaded is not None
    assert loaded.score == 7


def test_save_detail_updates_fields_and_json(db):
    tender = db.upsert_tender(make_tender())
    tender.title = "Доставка песка и щебня"
    tender.lots = [{"Лот": "1", "Предмет": "Песок"}]
    tender.documents = [{"name": "ТЗ.pdf", "url": "https://goszakupki.by/get-file?id=1"}]
    tender.detail_text = "Полный текст карточки"
    tender.detail_loaded = True
    tender.detail_rechecked = True
    db.save_detail(tender)

    loaded = db.get_tender(tender.source, tender.external_id)
    assert loaded is not None
    assert loaded.title == "Доставка песка и щебня"
    assert loaded.lots == [{"Лот": "1", "Предмет": "Песок"}]
    assert loaded.documents[0]["name"] == "ТЗ.pdf"
    assert loaded.detail_text == "Полный текст карточки"
    assert loaded.detail_loaded is True
    assert loaded.detail_rechecked is True


def test_get_tender_normalizes_legacy_document_urls(db):
    tender = db.upsert_tender(make_tender())
    tender.documents = [
        {
            "name": "ТЗ.pdf",
            "url": "https://goszakupki.by/single-source/get-file/1?c=detail&f=0",
        }
    ]
    tender.detail_loaded = True
    db.save_detail(tender)

    loaded = db.get_tender(tender.source, tender.external_id)
    assert loaded is not None
    document = loaded.documents[0]
    assert document["info_url"] == (
        "https://goszakupki.by/single-source/get-file/1?c=detail&f=0"
    )
    assert document["url"] == document["info_url"] + "&download=1"


def test_state_roundtrip(db):
    assert db.get_state("missing") is None
    assert db.get_state("missing", "default") == "default"

    db.set_state("last_success_at", "2026-11-10T08:00:00")
    assert db.get_state("last_success_at") == "2026-11-10T08:00:00"

    db.set_state("last_success_at", "2026-11-10T09:00:00")
    assert db.get_state("last_success_at") == "2026-11-10T09:00:00"
    assert db.get_states("last_") == {"last_success_at": "2026-11-10T09:00:00"}

    db.delete_state("last_success_at")
    assert db.get_state("last_success_at") is None


def test_notification_state(db):
    tender = db.upsert_tender(make_tender())
    assert db.is_notified(tender.source, tender.external_id) is False
    db.mark_notified([tender])
    assert db.is_notified(tender.source, tender.external_id) is True


def test_stats(db):
    first = db.upsert_tender(make_tender())
    second = db.upsert_tender(make_tender(external_id="auc2", number="auc2"))
    db.save_analysis(
        first,
        Analysis(score=9, relevant=True, model="qwen2.5:7b", analyzed_at=now_iso()),
    )
    db.save_analysis(
        second,
        Analysis(score=3, relevant=False, model="qwen2.5:7b", analyzed_at=now_iso()),
    )
    db.mark_notified([first])

    stats = db.get_stats()
    assert stats["total"] == 2
    assert stats["analyzed"] == 2
    assert stats["high_score"] == 1
    assert stats["notified"] == 1
    assert stats["errors"] == 0
    assert stats["last_analyzed_at"]


def test_cleanup_removes_old_low_score_rows(db):
    old = db.upsert_tender(make_tender(external_id="old", number="old"))
    fresh = db.upsert_tender(make_tender(external_id="fresh", number="fresh"))
    db.save_analysis(
        old,
        Analysis(score=2, relevant=False, model="m", analyzed_at=now_iso()),
    )
    db.save_analysis(
        fresh,
        Analysis(score=9, relevant=True, model="m", analyzed_at=now_iso()),
    )
    past = (datetime.now() - timedelta(days=90)).isoformat(timespec="seconds")
    db.conn.execute(
        "UPDATE tenders SET last_seen_at = ? WHERE external_id IN ('old', 'fresh')",
        (past,),
    )
    db.conn.commit()

    removed = db.cleanup(30)
    assert removed == 1
    assert db.get_tender("goszakupki", "old") is None
    assert db.get_tender("goszakupki", "fresh") is not None


def test_database_persists_after_reopen(config):
    first = Database(config.db_path)
    first.init()
    first.upsert_tender(make_tender())
    first.close()

    second = Database(config.db_path)
    second.init()
    try:
        assert second.get_tender("goszakupki", "auc1") is not None
    finally:
        second.close()
