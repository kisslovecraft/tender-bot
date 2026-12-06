from __future__ import annotations

import threading
from dataclasses import replace
from pathlib import Path

import pytest

from tender_bot.db import Database
from tender_bot.models import Analysis, Tender
from tender_bot.service import RunStats, TenderBotService
from tender_bot.sources.goszakupki import CollectionStats


class FakeNotifier:
    def __init__(self, fail: bool = False):
        self.sent: list[Tender] = []
        self.threads: list[int | None] = []
        self.messages: list[tuple[str, int | None]] = []
        self.fail = fail

    def send_results(self, results, message_thread_id=None):
        if self.fail:
            return []
        self.sent.extend(result.tender for result in results)
        self.threads.extend([message_thread_id] * len(results))
        return list(results)

    def send_message(self, text: str, message_thread_id: int | None = None):
        self.messages.append((text, message_thread_id))
        return {"message_id": 1}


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


class FakeLifecycle:
    def __init__(self):
        self.stopped = 0

    def stop(self) -> None:
        self.stopped += 1


def test_run_once_stops_llm_lifecycle_after_success(config):
    service = TenderBotService.__new__(TenderBotService)
    service.config = config
    service.llm_lifecycle = FakeLifecycle()
    service._run_once = lambda **kwargs: RunStats(results=1)

    stats = service.run_once()

    assert stats.results == 1
    assert service.llm_lifecycle.stopped == 1


def test_run_once_stops_llm_lifecycle_after_error(config):
    service = TenderBotService.__new__(TenderBotService)
    service.config = config
    service.llm_lifecycle = FakeLifecycle()
    service._alert_cycle_exception = lambda exc: None

    def fail(**kwargs):
        raise RuntimeError("boom")

    service._run_once = fail

    with pytest.raises(RuntimeError, match="boom"):
        service.run_once()

    assert service.llm_lifecycle.stopped == 1


class FakeLock:
    def __init__(self):
        self.released = 0

    def release(self) -> None:
        self.released += 1


def test_repass_stops_llm_lifecycle_after_success(config):
    service = TenderBotService.__new__(TenderBotService)
    service.config = config
    service.llm_lifecycle = FakeLifecycle()
    lock = FakeLock()
    service._wait_for_ai = lambda **kwargs: lock
    service._repass_no_prefilter = lambda **kwargs: (1, [])

    analyzed, missed = service.repass_no_prefilter()

    assert analyzed == 1
    assert missed == []
    assert service.llm_lifecycle.stopped == 1
    assert lock.released == 1


def test_repass_stops_llm_lifecycle_after_error(config):
    service = TenderBotService.__new__(TenderBotService)
    service.config = config
    service.llm_lifecycle = FakeLifecycle()
    lock = FakeLock()
    service._wait_for_ai = lambda **kwargs: lock

    def fail(**kwargs):
        raise RuntimeError("boom")

    service._repass_no_prefilter = fail

    with pytest.raises(RuntimeError, match="boom"):
        service.repass_no_prefilter()

    assert service.llm_lifecycle.stopped == 1
    assert lock.released == 1


def test_run_once_skips_cycle_when_ai_is_busy(config, monkeypatch):
    service = TenderBotService.__new__(TenderBotService)
    service.config = config
    service.notifier = FakeNotifier()
    service._run_once = lambda **kwargs: pytest.fail("cycle must not start")

    monkeypatch.setattr(
        "tender_bot.service.wait_for_lock", lambda *args, **kwargs: False
    )

    stats = service.run_once()

    assert stats.skipped_reason
    assert "занят" in stats.skipped_reason
    assert service.notifier.messages
    assert "занят" in service.notifier.messages[0][0].lower()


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


def test_topic_morning_digest_sends_each_topic(config, db, tmp_path):
    """Утренняя рассылка: каждая тема отправляется независимо.

    Регрессия: раньше общий digest_morning_at «съедал» утреннюю отправку
    для остальных тем (первая тема устанавливала ключ, остальные гасли).
    """
    import tender_bot.service as service_module
    from datetime import datetime

    from tender_bot.models import TenderResult
    from tender_bot.report import build_reports

    notifier = DigestNotifier()
    service = make_service(config, db, notifier)
    service.config = replace(
        config,
        telegram_send_report="changes",
        telegram_topics_enabled=True,
        telegram_thread_railway=2,
        telegram_thread_construction=4,
        telegram_thread_equipment=6,
        report_dir=tmp_path / "reports",
    )

    def result(external_id, category, title):
        return TenderResult(
            tender=make_tender(external_id=external_id, title=title),
            analysis=make_analysis(category=category),
        )

    rail = result("rail", "ЖД-работы", "Укладка рельсов")
    constr = result("constr", "ремонт", "Текущий ремонт помещений")
    equip = result("equip", "техника", "Аренда экскаватора")
    stats = service_module.RunStats(collected=3, new_count=0, results=3, model="m")
    stats.report_paths = build_reports(
        [rail, constr, equip], service.config, stats.as_report_dict()
    )

    # Предзаполняем хеши тем равными текущему: единственная причина отправить —
    # утро. На старом коде (общий digest_morning_at) отправлялась бы 1 тема.
    from tender_bot.digest import report_fingerprint

    for topic in ("railway", "construction", "equipment"):
        db.set_state(f"digest_hash:{topic}", report_fingerprint(stats.report_paths.json))

    morning = datetime(2026, 11, 12, 8, 5, 0)
    service._send_topic_digests(stats, [rail, constr, equip], now=morning)
    assert len(notifier.documents) == 3  # все три темы, а не одна

    for topic in ("railway", "construction", "equipment"):
        assert db.get_state(f"digest_morning_at:{topic}") == morning.isoformat(
            timespec="seconds"
        )

    # второй утренний прогон при тех же данных — ничего не шлём
    service._send_topic_digests(stats, [rail, constr, equip], now=morning)
    assert len(notifier.documents) == 3


def test_topic_digest_routes_by_ai_topic_not_keywords(config, db, tmp_path):
    """AI topic wins over railway-sounding title words."""
    import tender_bot.service as service_module
    from datetime import datetime

    from tender_bot.models import TenderResult
    from tender_bot.report import build_reports

    notifier = DigestNotifier()
    service = make_service(config, db, notifier)
    service.config = replace(
        config,
        telegram_send_report="daily",
        telegram_topics_enabled=True,
        telegram_thread_railway=2,
        telegram_thread_construction=4,
        telegram_thread_equipment=6,
        report_dir=tmp_path / "reports-ai-topic",
    )

    result = TenderResult(
        tender=make_tender(
            external_id="metal-frame",
            title="Монтаж каркаса и металлоконструкций возле рельсового склада",
        ),
        analysis=make_analysis(
            category="Общестроительные работы / Монтаж",
            topic="construction",
        ),
    )
    stats = service_module.RunStats(collected=1, new_count=0, results=1, model="m")
    stats.report_paths = build_reports([result], service.config, stats.as_report_dict())

    service._send_topic_digests(
        stats, [result], now=datetime(2026, 11, 18, 12, 0, 0)
    )

    assert len(notifier.documents) == 1
    assert notifier.documents[0][2] == 4  # construction, not railway (2)


def test_topic_daily_digest_sends_each_topic(config, db, tmp_path):
    """Режим daily: каждая тема шлётся независимо (раньше — только первая)."""
    import tender_bot.service as service_module
    from datetime import datetime

    from tender_bot.models import TenderResult
    from tender_bot.report import build_reports

    notifier = DigestNotifier()
    service = make_service(config, db, notifier)
    service.config = replace(
        config,
        telegram_send_report="daily",
        telegram_topics_enabled=True,
        telegram_thread_railway=2,
        telegram_thread_construction=4,
        telegram_thread_equipment=6,
        report_dir=tmp_path / "reports-daily",
    )

    def result(external_id, category, title):
        return TenderResult(
            tender=make_tender(external_id=external_id, title=title),
            analysis=make_analysis(category=category),
        )

    rail = result("rail", "ЖД-работы", "Укладка рельсов")
    constr = result("constr", "ремонт", "Текущий ремонт помещений")
    equip = result("equip", "техника", "Аренда экскаватора")
    stats = service_module.RunStats(collected=3, new_count=0, results=3, model="m")
    stats.report_paths = build_reports(
        [rail, constr, equip], service.config, stats.as_report_dict()
    )

    midday = datetime(2026, 11, 12, 12, 0, 0)
    service._send_topic_digests(stats, [rail, constr, equip], now=midday)
    assert len(notifier.documents) == 3  # на старом коде было бы 1

    for topic in ("railway", "construction", "equipment"):
        assert db.get_state(f"digest_sent_at:{topic}") == midday.isoformat(
            timespec="seconds"
        )

    # повтор в тот же день — ничего
    service._send_topic_digests(stats, [rail, constr, equip], now=midday)
    assert len(notifier.documents) == 3


def test_load_suitable_results_includes_suitable_icetrade(config, db, tmp_path):
    """Фальшивая icetrade-карточка (Витебск/стройка) должна дойти до отчёта.

    Живые icetrade-тендеры из текущего окна не набирают порог, поэтому
    pipeline «icetrade -> предфильтр -> регион -> отбор -> отчёт» фиксируем
    тестом на заведомо подходящей карточке.
    """
    from tender_bot.textutils import now_iso

    service = make_service(config, db, FakeNotifier())
    service.config = replace(config, icetrade_enabled=True)

    # подходящая: Витебск, стройка, высокая оценка — должна пройти
    fake = db.upsert_tender(
        make_tender(
            source="icetrade",
            external_id="ice999001",
            title="Текущий ремонт кровли в г. Витебске",
            delivery_place="г. Витебск, ул. Гоголя, 2",
            deadline="31.12.2027",
        )
    )
    db.save_analysis(
        fake, make_analysis(score=7, category="ремонт кровли", analyzed_at=now_iso())
    )

    # не подходящая по региону: icetrade из Орши — не должна попасть
    far = db.upsert_tender(
        make_tender(
            source="icetrade",
            external_id="ice999002",
            title="Ремонт в Орше",
            delivery_place="г. Орша, ул. Ленина, 1",
            deadline="31.12.2027",
        )
    )
    db.save_analysis(
        far, make_analysis(score=9, category="ремонт", analyzed_at=now_iso())
    )

    results = service._load_suitable_results(new_ids=set(), min_score=6)
    pairs = [(r.tender.source, r.tender.external_id) for r in results]
    assert ("icetrade", "ice999001") in pairs
    assert ("icetrade", "ice999002") not in pairs  # Орша вне Витебска/района

    # подходящая icetrade-карточка добирается и до HTML-отчёта
    from dataclasses import replace as _replace

    cfg = _replace(config, report_dir=tmp_path / "ice-reports")
    from tender_bot.report import build_reports

    paths = build_reports(
        results,
        cfg,
        {"date_to": "12.11.2026", "date_from": "10.11.2026", "model": "m"},
    )
    html = paths.html.read_text(encoding="utf-8")
    assert "Текущий ремонт кровли в г. Витебске" in html


def test_load_suitable_results_drops_outside_region(config, db):
    from tender_bot.textutils import now_iso

    service = make_service(config, db, FakeNotifier())

    local = db.upsert_tender(
        make_tender(external_id="local", title="Ремонт в Витебске", delivery_place="г. Витебск, ул. 1")
    )
    db.save_analysis(local, make_analysis(score=7, analyzed_at=now_iso()))

    far = db.upsert_tender(
        make_tender(external_id="far", title="Ремонт в Орше", delivery_place="г. Орша, ул. 1")
    )
    db.save_analysis(far, make_analysis(score=7, analyzed_at=now_iso()))

    rail = db.upsert_tender(
        make_tender(external_id="rail", title="Укладка рельсов", delivery_place="г. Могилев")
    )
    db.save_analysis(rail, make_analysis(score=7, category="ЖД-работы", analyzed_at=now_iso()))

    results = service._load_suitable_results(new_ids=set(), min_score=6)
    ids = [r.tender.external_id for r in results]
    assert "local" in ids
    assert "rail" in ids  # Железка — по всей РБ
    assert "far" not in ids  # другой регион вне Витебска/района


def test_notify_result_skips_outside_region(config, db):
    from tender_bot.textutils import now_iso

    notifier = FakeNotifier()
    service = make_service(config, db, notifier)
    far = db.upsert_tender(
        make_tender(external_id="far", title="Ремонт в Полоцке", delivery_place="г. Полоцк")
    )
    analysis = make_analysis(score=10, analyzed_at=now_iso())
    db.save_analysis(far, analysis)

    assert service._notify_result(far, analysis, False, RunStats()) is False
    assert notifier.sent == []


def test_load_suitable_results_includes_tenders_outside_current_window(config, db):
    from tender_bot.textutils import now_iso

    service = make_service(config, db, FakeNotifier())
    old = db.upsert_tender(make_tender(external_id="old", deadline="31.12.2027"))
    db.save_analysis(old, make_analysis(score=7, analyzed_at=now_iso()))

    expired = db.upsert_tender(
        make_tender(external_id="expired", deadline="01.01.2020")
    )
    db.save_analysis(expired, make_analysis(score=9, analyzed_at=now_iso()))

    low = db.upsert_tender(make_tender(external_id="low"))
    db.save_analysis(low, make_analysis(score=5, analyzed_at=now_iso()))

    failed = db.upsert_tender(make_tender(external_id="failed"))
    db.save_analysis(
        failed,
        make_analysis(score=8, error="timeout", analyzed_at=now_iso()),
    )

    results = service._load_suitable_results(new_ids={"old"}, min_score=6)
    assert [result.tender.external_id for result in results] == ["old"]
    assert results[0].is_new is True


class DigestNotifier(FakeNotifier):
    def __init__(self, fail: bool = False):
        super().__init__(fail=fail)
        self.documents: list[tuple[str, str, int | None]] = []

    def send_document(self, path, caption="", message_thread_id=None):
        if self.fail:
            raise RuntimeError("file send failed")
        self.documents.append((str(path), caption, message_thread_id))


def test_send_digest_sends_only_when_changed(config, db, tmp_path):
    import tender_bot.service as service_module
    from tender_bot.models import TenderResult
    from tender_bot.report import build_reports

    def make_result_repr(tender):
        return TenderResult(tender=tender, analysis=make_analysis())

    notifier = DigestNotifier()
    service = make_service(config, db, notifier)
    service.config = replace(config, telegram_send_report="changes")
    service.config = replace(service.config, report_dir=tmp_path / "reports")

    stats = service_module.RunStats(
        collected=10,
        new_count=2,
        skipped=1,
        results=2,
        telegram_sent=1,
        model="m",
    )
    results = [make_result_repr(make_tender(external_id="auc1"))]
    first = make_result_repr(make_tender(external_id="auc2"))

    stats.report_paths = build_reports(results, service.config, stats.as_report_dict())

    # First run: no state -> sent because hash differs
    service._send_digest(stats, results, no_telegram=False)
    assert len(notifier.documents) >= 1
    sent_hash = db.get_state("digest_hash")
    assert sent_hash

    # Same content again: skip
    before = len(notifier.documents)
    service._send_digest(stats, results, no_telegram=False)
    assert len(notifier.documents) == before

    # Content changed: send again
    stats.report_paths = build_reports(
        [first, results[0]], service.config, stats.as_report_dict()
    )
    service._send_digest(stats, results, no_telegram=False)
    assert len(notifier.documents) == before + 1
    assert db.get_state("digest_hash") != sent_hash


def test_send_digest_never_raises(config, db, tmp_path):
    import tender_bot.service as service_module
    from tender_bot.report import build_reports

    notifier = DigestNotifier(fail=True)
    service = make_service(config, db, notifier)
    service.config = replace(config, telegram_send_report="always")

    stats = service_module.RunStats(
        collected=5,
        new_count=1,
        results=1,
        model="m",
    )
    service.config = replace(service.config, report_dir=tmp_path / "reports")
    from tender_bot.models import TenderResult

    stats.report_paths = build_reports(
        [TenderResult(tender=make_tender(), analysis=make_analysis())],
        service.config,
        stats.as_report_dict(),
    )

    service._send_digest(stats, [], no_telegram=False)  # must not raise
    assert db.get_state("digest_sent_at") is None  # failed -> not recorded


def test_topic_thread_maps_config_to_thread_ids(config):
    service = make_service(config, db=None, notifier=None)
    service.config = replace(
        config,
        telegram_thread_railway=2,
        telegram_thread_construction=4,
        telegram_thread_equipment=6,
    )
    assert service._topic_thread("railway") == 2
    assert service._topic_thread("construction") == 4
    assert service._topic_thread("equipment") == 6
    assert service._topic_thread("unknown") is None

    service.config = replace(service.config, telegram_thread_equipment=0)
    assert service._topic_thread("equipment") is None


def test_notify_result_sends_to_topic_thread(config, db):
    notifier = FakeNotifier()
    service = make_service(config, db, notifier)
    service.config = replace(
        config,
        telegram_thread_railway=2,
        telegram_thread_construction=4,
        telegram_thread_equipment=6,
    )
    tender = db.upsert_tender(make_tender(title="Укладка рельсов", deadline="31.12.2027"))
    analysis = make_analysis(category="ЖД-работы")

    assert service._notify_result(tender, analysis, False, RunStats()) is True
    assert notifier.threads == [2]


def test_send_digest_sends_per_topic_files(config, db, tmp_path):
    import tender_bot.service as service_module
    from tender_bot.models import TenderResult
    from tender_bot.report import build_reports

    notifier = DigestNotifier()
    service = make_service(config, db, notifier)
    service.config = replace(
        config,
        telegram_send_report="always",
        telegram_topics_enabled=True,
        telegram_thread_railway=2,
        telegram_thread_construction=4,
        telegram_thread_equipment=6,
        report_dir=tmp_path / "reports",
    )

    rail = TenderResult(
        tender=make_tender(external_id="rail", title="Укладка рельсов на стрелке"),
        analysis=make_analysis(category="ЖД-работы"),
    )
    construction = TenderResult(
        tender=make_tender(external_id="constr", title="Текущий ремонт кровли"),
        analysis=make_analysis(category="ремонт кровли"),
    )
    equip = TenderResult(
        tender=make_tender(external_id="equip", title="Аренда экскаватора"),
        analysis=make_analysis(category="техника"),
    )
    stats = service_module.RunStats(collected=5, new_count=3, results=3, model="m")
    stats.report_paths = build_reports(
        [rail, construction, equip], service.config, stats.as_report_dict()
    )

    service._send_digest(stats, [rail, construction, equip], no_telegram=False)

    assert len(notifier.documents) == 3
    threads = {thread for _, _, thread in notifier.documents}
    assert threads == {2, 4, 6}

    presets: dict[int | None, str] = {}
    for path, _, thread in notifier.documents:
        text = Path(path).read_text(encoding="utf-8")
        # Each topic gets the FULL report ...
        assert "Укладка рельсов" in text
        assert "Аренда экскаватора" in text
        assert "Текущий ремонт кровли" in text
        # ... but opens with its own topic filter radio pre-checked (pure CSS).
        for topic in ("railway", "construction", "equipment"):
            if f'id="ftopic-{topic}"' in text and ' checked' in text.split(f'id="ftopic-{topic}"')[1][:12]:
                presets[thread] = topic
        assert "data-topic=\"railway\"" in text
    assert presets[2] == "railway"
    assert presets[4] == "construction"
    assert presets[6] == "equipment"

    for topic in ("railway", "construction", "equipment"):
        assert db.get_state(f"digest_hash:{topic}")


def test_send_digest_synchronizes_all_topics(config, db, tmp_path):
    import tender_bot.service as service_module
    from tender_bot.models import TenderResult
    from tender_bot.report import build_reports

    notifier = DigestNotifier()
    service = make_service(config, db, notifier)
    service.config = replace(
        config,
        telegram_send_report="changes",
        telegram_topics_enabled=True,
        telegram_thread_railway=2,
        telegram_thread_construction=4,
        telegram_thread_equipment=6,
        report_dir=tmp_path / "reports",
    )

    def result(external_id: str, category: str, title: str) -> TenderResult:
        return TenderResult(
            tender=make_tender(external_id=external_id, title=title),
            analysis=make_analysis(category=category),
        )

    rail = result("rail", "ЖД-работы", "Укладка рельсов")
    construction = result("constr", "ремонт", "Текущий ремонт помещений")
    stats = service_module.RunStats(collected=5, new_count=2, results=2, model="m")
    stats.report_paths = build_reports(
        [rail, construction], service.config, stats.as_report_dict()
    )

    # Topics share one full report, so they stay in sync: first run sends all.
    service._send_digest(stats, [rail, construction], no_telegram=False)
    assert len(notifier.documents) == 2

    # Same full content: nothing resent.
    service._send_digest(stats, [rail, construction], no_telegram=False)
    assert len(notifier.documents) == 2

    # One tender added to the railway -> full content changed -> both topics
    # with tenders get the updated file.
    rail2 = result("rail2", "ЖД-работы", "Замена шпал")
    stats.report_paths = build_reports(
        [rail, rail2, construction], service.config, stats.as_report_dict()
    )
    service._send_digest(stats, [rail, rail2, construction], no_telegram=False)
    assert len(notifier.documents) == 4


def test_send_digest_respects_no_telegram(config, db):
    import tender_bot.service as service_module

    notifier = DigestNotifier()
    service = make_service(config, db, notifier)
    stats = service_module.RunStats(results=1, model="m")

    service._send_digest(stats, [], no_telegram=True)
    assert notifier.documents == []

    service.notifier = None
    service._send_digest(stats, [], no_telegram=False)
    assert notifier.documents == []


def test_skip_reason_kind_classifies_prefilter_reasons():
    from tender_bot.service import skip_reason_kind

    assert skip_reason_kind("статус «Закупка отменена»") == "status"
    assert skip_reason_kind("срок подачи истёк (01.01.2020)") == "expired"
    assert skip_reason_kind("исключено предфильтром: мебель") == "negative"
    assert skip_reason_kind("что-то ещё") == "other"


def test_funnel_lines_are_readable_and_consistent():
    from tender_bot.service import funnel_lines

    stats = RunStats(
        collected=1289,
        known=1183,
        new_count=106,
        candidates=110,
        skipped=14,
        skipped_status=6,
        skipped_expired=5,
        skipped_negative=3,
        skipped_new=10,
        skipped_repeat=4,
        deferred=4,
        deferred_new=4,
        deferred_repeat=0,
        analyzed=117,
        analyzed_first=92,
        analyzed_first_new=92,
        analyzed_first_known=0,
        reanalyzed=14,
        rechecks=11,
        failed=1,
        results=53,
        telegram_sent=3,
        duration_sec=348.0,
    )
    lines = funnel_lines(stats)
    text = "\n".join(lines)

    assert "1289" in text
    assert "новых: 106" in text
    assert "Отсеяно без ИИ" in text
    assert "статус/отмена: 6" in text
    assert "истёк срок: 5" in text
    assert "не наша тема: 3" in text
    assert "остаются в базе" in text
    assert "Новые: 106" in text
    assert "отсеяно без ИИ: 10" in text
    assert "оценено ИИ впервые: 92" in text
    assert "отложено: 4" in text
    assert "Проверено известных из базы: 18" in text
    assert "оценено ИИ: 14 (впервые: 0, повторно: 14)" in text
    assert "отложено: 0" in text
    assert "впервые: 92" in text
    assert "повторных анализов: 25" in text
    assert "Подходящих сейчас в базе: 53" in text
    assert "Немедленных уведомлений в Telegram: 3" in text


def test_funnel_lines_separate_new_and_known_unanalyzed():
    from tender_bot.service import funnel_lines

    stats = RunStats(
        collected=100,
        known=90,
        new_count=10,
        skipped=2,
        skipped_new=2,
        skipped_repeat=0,
        analyzed=4,
        analyzed_first=3,
        analyzed_first_new=1,
        analyzed_first_known=2,
        reanalyzed=1,
        rechecks=0,
        deferred=9,
        deferred_new=7,
        deferred_repeat=2,
        results=5,
        duration_sec=60.0,
    )
    text = "\n".join(funnel_lines(stats))

    assert "Новые: 10 — отсеяно без ИИ: 2, оценено ИИ впервые: 1, отложено: 7." in text
    assert (
        "Проверено известных из базы: 5 — отсеяно без ИИ: 0, оценено ИИ: 3 "
        "(впервые: 2, повторно: 1), отложено: 2."
    ) in text
    assert "Оценено ИИ: 4 (впервые: 3, повторных анализов: 1)." in text


class FakeRepassAnalyzer:
    def __init__(self, analysis):
        self.analysis = analysis
        self.calls = 0
        self.criteria_hash = "test"

    def analyze(self, tender, include_detail=True):
        self.calls += 1
        return self.analysis


class FakeRepassHealth:
    def __init__(self):
        self.resolved = []

    def alert_once(self, key, message):
        return True

    def resolve(self, key):
        self.resolved.append(key)


def _repass_service(config, db, analyzer, notifier=None):
    service = TenderBotService.__new__(TenderBotService)
    service.config = config
    service.db = db
    service.analyzer = analyzer
    service.notifier = notifier
    service.health = FakeRepassHealth()
    service.llm_lifecycle = None
    service.llm = None
    return service


def test_repass_analyzes_prefilter_skips_and_reports_misses(config, db, monkeypatch):
    # Тендер, который предфильтр ранее отбраковал (ai_model='prefilter').
    skipped = db.upsert_tender(make_tender(
        external_id="auc2", title="Выполнение работ по ремонту крыши",
    ))
    db.conn.execute(
        "UPDATE tenders SET ai_model='prefilter', analyzed_at='2026-11-10T08:00:00', "
        "ai_reason='исключено предфильтром: обучен', ai_score=0 WHERE source=? AND external_id=?",
        (skipped.source, skipped.external_id),
    )
    db.conn.commit()

    analyzer = FakeRepassAnalyzer(make_analysis(score=7, relevant=True, category="Кровля",
                                                reason="Ремонт кровли в профиле."))
    service = _repass_service(config, db, analyzer)
    service._send_repass_report = lambda *a, **k: None  # отчёт проверим отдельным тестом
    monkeypatch.setattr("tender_bot.service.wait_for_llm", lambda *a, **k: None)

    analyzed, missed = service.repass_no_prefilter(alert_to_telegram=False)

    assert analyzed == 1
    assert analyzer.calls == 1
    assert len(missed) == 1
    assert missed[0]["tender"].external_id == "auc2"
    assert missed[0]["old_reason"] == "исключено предфильтром: обучен"
    row = db.conn.execute(
        "SELECT ai_model, ai_score FROM tenders WHERE source='goszakupki' AND external_id='auc2'"
    ).fetchone()
    assert row["ai_model"] == "qwen2.5:7b"
    assert row["ai_score"] == 7
    assert db.get_state("last_repass_at")


def test_repass_skips_already_analyzed_and_empty_missed_report(config, db, monkeypatch):
    analyzed_tender = db.upsert_tender(make_tender(
        external_id="auc3", title="Уже оценён",
    ))
    db.conn.execute(
        "UPDATE tenders SET ai_model='qwen2.5:7b', analyzed_at='2026-11-10T08:00:00', "
        "ai_score=9 WHERE source=? AND external_id=?",
        (analyzed_tender.source, analyzed_tender.external_id),
    )
    db.conn.commit()

    analyzer = FakeRepassAnalyzer(make_analysis(score=9))
    service = _repass_service(config, db, analyzer)
    monkeypatch.setattr("tender_bot.service.wait_for_llm", lambda *a, **k: None)
    service._send_repass_report = lambda *a, **k: None

    analyzed, missed = service.repass_no_prefilter(alert_to_telegram=False)

    # qwen-проанализированный тендер переанализирован не должен быть.
    assert analyzed == 0
    assert analyzer.calls == 0
    assert missed == []


def test_split_message_keeps_chunks_under_limit():
    from tender_bot.service import _split_message

    text = "\n".join("строка данных " * 10 for _ in range(200))
    chunks = _split_message(text, limit=1000)

    assert len(chunks) > 1
    assert all(len(chunk) <= 1000 for chunk in chunks)
    assert "".join(chunks) == text


def test_split_message_hard_splits_a_long_line():
    from tender_bot.service import _split_message

    text = "x" * 2500
    chunks = _split_message(text, limit=1000)

    assert len(chunks) == 3
    assert all(len(chunk) <= 1000 for chunk in chunks)
    assert "".join(chunks) == text


def test_repass_report_is_split_into_telegram_sized_messages(config):
    notifier = FakeNotifier()
    service = TenderBotService.__new__(TenderBotService)
    service.config = replace(config, telegram_alert_thread_id=59)
    service.notifier = notifier

    missed = [
        {
            "tender": make_tender(title="Очень длинное название тендера " * 10),
            "analysis": make_analysis(
                score=7,
                reason="Очень длинное объяснение модели " * 10,
            ),
            "old_reason": "статус «Завершен»",
        }
        for _ in range(20)
    ]

    service._send_repass_report(
        missed,
        analyzed=20,
        errors=0,
        alert_to_telegram=True,
        elapsed=60.0,
    )

    assert len(notifier.messages) >= 2
    assert all(len(text) <= 4096 for text, _ in notifier.messages)
    assert all(thread == 59 for _, thread in notifier.messages)


class _FakeHealth:
    def __init__(self):
        self.success = []

    def check_heartbeat(self):
        return False

    def check_zero_tenders(self, *args, **kwargs):
        return False

    def check_collection_drop(self, *args, **kwargs):
        return False

    def check_ai_errors(self, *args, **kwargs):
        return None

    def record_success(self, **kwargs):
        self.success.append(kwargs)

    def resolve(self, key):
        return None

    def write_status(self, path):
        return None

    def alert_once(self, key, text):
        return True


class _FakeSource:
    def __init__(self, stats):
        self.last_collection = stats

    def collect(self, date_from, date_to):
        return []


class _FakeLLM:
    def close(self):
        return None


def _cycle_service(config, db, stats):
    service = TenderBotService.__new__(TenderBotService)
    service.config = config
    service.db = db
    service.http = None
    service.source = _FakeSource(stats)
    service.ice = None
    service._icetrade_init_error = ""
    service.llm = _FakeLLM()
    service.llm_lifecycle = None
    service.notifier = None
    service.health = _FakeHealth()
    service.analyzer = None
    service._stop = threading.Event()
    return service


def test_failed_collection_does_not_refresh_heartbeat(config, db, monkeypatch):
    monkeypatch.setattr("tender_bot.service.wait_for_llm", lambda *a, **k: None)
    service = _cycle_service(
        config, db, CollectionStats(pages=0, page_errors=20, listing_total=None)
    )

    service._run_once(no_telegram=True)

    assert service.health.success == []


def test_empty_but_reachable_collection_refreshes_heartbeat(config, db, monkeypatch):
    monkeypatch.setattr("tender_bot.service.wait_for_llm", lambda *a, **k: None)
    service = _cycle_service(
        config, db, CollectionStats(pages=5, page_errors=0, listing_total=0)
    )

    service._run_once(no_telegram=True)

    assert len(service.health.success) == 1
    assert service.health.success[0]["collected"] == 0
