from __future__ import annotations

import csv
import json
from dataclasses import replace

from tender_bot.models import Analysis, Tender, TenderResult
from tender_bot.report import build_reports


def make_result(**overrides) -> TenderResult:
    tender = Tender(
        source="goszakupki",
        external_id="auc1",
        number="auc1",
        url="https://goszakupki.by/single-source/view/1",
        title='Доставка песка <script>alert("x")</script>',
        customer='КУП "Витебскоблдорстрой"',
        procedure="Закупка из одного источника на ЭТП",
        status="Подача документов/сведений",
        deadline="31.12.2027",
        price_raw="10 000 BYN",
        price_byn=10000.0,
        region="Витебская область",
        industry="Строительство",
        published="09.11.2026",
        delivery_place="г. Витебск",
        okrb="08.12.12.100",
        lots=[{"Лот": "1", "Предмет": "Песок"}],
        documents=[
            {
                "name": "ТЗ.pdf",
                "info_url": "https://goszakupki.by/single-source/get-file/1?c=detail&f=0",
                "url": "https://goszakupki.by/single-source/get-file/1?c=detail&f=0&download=1",
            }
        ],
    )
    analysis = Analysis(
        score=9,
        relevant=True,
        category="Доставка песка",
        topic="equipment",
        reason="Прямое совпадение с профилем.",
        signals=["песок", "доставка"],
        model="qwen2.5:7b",
    )
    result = TenderResult(tender=tender, analysis=analysis)
    for key, value in overrides.items():
        setattr(result, key, value)
    return result


def test_build_reports_creates_all_files(config):
    result = make_result()
    stats = {
        "date_from": "07.11.2026",
        "date_to": "09.11.2026",
        "collected": 100,
        "candidates": 40,
        "analyzed": 40,
        "skipped": 60,
        "failed": 0,
        "results": 1,
        "telegram_sent": 1,
        "duration_sec": 65.0,
        "model": "qwen2.5:7b",
        "errors": [],
    }
    paths = build_reports([result], config, stats)

    assert paths.html.exists()
    assert paths.json.exists()
    assert paths.csv.exists()
    assert paths.latest_html.exists()
    assert (config.report_dir / "latest.json").exists()
    assert (config.report_dir / "latest.csv").exists()

    html_text = paths.html.read_text(encoding="utf-8")
    assert "Доставка песка" in html_text
    assert "&lt;script&gt;" in html_text
    assert '<script>alert("x")</script>' not in html_text
    assert "9<span>/10</span>" in html_text
    assert "qwen2.5:7b" in html_text
    assert "ТЗ.pdf" in html_text
    assert (
        'href="https://goszakupki.by/single-source/get-file/1?c=detail&amp;f=0&amp;download=1"'
        in html_text
    )
    assert "Витебская область" in html_text
    assert 'data-topic="equipment"' in html_text
    assert 'data-price="10000.00"' in html_text
    assert 'data-price-band="below"' in html_text
    assert 'id="min-price"' in html_text
    assert 'id="fprice-20000"' in html_text
    assert 'for="fprice-20000"' in html_text
    assert 'for="fprice-all"' in html_text
    assert '#fprice-20000:checked' in html_text
    assert '[data-price-band~="20000"]' in html_text
    assert "20 000" in html_text
    assert "Тендеры без указанной цены не скрываются" in html_text

    data = json.loads(paths.json.read_text(encoding="utf-8"))
    assert len(data) == 1
    assert data[0]["score"] == 9
    assert data[0]["topic"] == "equipment"
    assert data[0]["title"].startswith("Доставка песка")
    assert data[0]["signals"] == ["песок", "доставка"]
    assert data[0]["documents"][0]["name"] == "ТЗ.pdf"
    assert data[0]["documents"][0]["url"].endswith("&download=1")
    assert data[0]["documents"][0]["info_url"] == (
        "https://goszakupki.by/single-source/get-file/1?c=detail&f=0"
    )

    with paths.csv.open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle, delimiter=";"))
    assert len(rows) == 1
    assert rows[0]["score"] == "9"
    assert rows[0]["topic"] == "equipment"
    assert rows[0]["title"].startswith("Доставка песка")
    assert rows[0]["signals"] == "песок; доставка"


def test_build_reports_handles_empty_results(config):
    paths = build_reports(
        [],
        config,
        {
            "date_from": "07.11.2026",
            "date_to": "09.11.2026",
            "collected": 0,
            "candidates": 0,
            "analyzed": 0,
            "skipped": 0,
            "failed": 0,
            "results": 0,
            "telegram_sent": 0,
            "duration_sec": 1.0,
            "model": "qwen2.5:7b",
            "errors": [],
        },
    )
    html_text = paths.html.read_text(encoding="utf-8")
    assert "Подходящих тендеров не найдено" in html_text
    assert json.loads(paths.json.read_text(encoding="utf-8")) == []


def test_build_reports_shows_analysis_errors(config):
    paths = build_reports(
        [],
        config,
        {
            "date_from": "07.11.2026",
            "date_to": "09.11.2026",
            "collected": 1,
            "candidates": 1,
            "analyzed": 1,
            "skipped": 0,
            "failed": 1,
            "results": 0,
            "telegram_sent": 0,
            "duration_sec": 2.0,
            "model": "qwen2.5:7b",
            "errors": [{"title": "Тендер", "error": "timeout"}],
        },
    )
    html_text = paths.html.read_text(encoding="utf-8")
    assert "Ошибки анализа: 1" in html_text
    assert "timeout" in html_text


def test_build_reports_creates_report_dir_from_scratch(config, tmp_path):
    new_config = replace(config, report_dir=tmp_path / "nested" / "reports")
    paths = build_reports([], new_config, {"date_to": "09.11.2026", "model": "m"})
    assert paths.html.exists()
    assert new_config.report_dir.is_dir()


def test_build_reports_normalizes_legacy_document_urls(config):
    result = make_result()
    result.tender.documents = [
        {
            "name": "старый-ТЗ.pdf",
            "url": "https://goszakupki.by/single-source/get-file/9?c=detail&f=0",
        }
    ]
    paths = build_reports([result], config, {"date_to": "09.11.2026", "model": "m"})

    html_text = paths.html.read_text(encoding="utf-8")
    assert (
        'href="https://goszakupki.by/single-source/get-file/9?c=detail&amp;f=0&amp;download=1"'
        in html_text
    )

    data = json.loads(paths.json.read_text(encoding="utf-8"))
    document = data[0]["documents"][0]
    assert document["name"] == "старый-ТЗ.pdf"
    assert document["info_url"] == (
        "https://goszakupki.by/single-source/get-file/9?c=detail&f=0"
    )
    assert document["url"] == document["info_url"] + "&download=1"


def make_stats(**overrides) -> dict:
    values = {
        "date_from": "07.11.2026",
        "date_to": "09.11.2026",
        "collected": 100,
        "known": 85,
        "new_count": 15,
        "candidates": 11,
        "analyzed": 12,
        "analyzed_first": 10,
        "analyzed_first_new": 10,
        "analyzed_first_known": 0,
        "reanalyzed": 1,
        "rechecks": 1,
        "skipped": 5,
        "skipped_status": 1,
        "skipped_expired": 2,
        "skipped_negative": 2,
        "skipped_other": 0,
        "skipped_new": 4,
        "skipped_repeat": 1,
        "deferred": 1,
        "deferred_new": 1,
        "deferred_repeat": 0,
        "failed": 0,
        "results": 3,
        "telegram_sent": 1,
        "duration_sec": 65.0,
        "model": "qwen2.5:7b",
        "errors": [],
        "skipped_items": [
            {"title": "Канцелярия", "reason": "исключено предфильтром: канцелярия"},
            {"title": "Истёкший", "reason": "срок подачи истёк (01.01.2020)"},
        ],
    }
    values.update(overrides)
    return values


def test_report_funnel_and_skipped_list(config):
    paths = build_reports([make_result()], config, make_stats())

    html_text = paths.html.read_text(encoding="utf-8")
    assert "собрано за окно" in html_text
    assert "новых" in html_text
    assert "отсеяно без ИИ" in html_text
    assert "Оценено ИИ" in html_text
    assert "впервые: 10" in html_text
    assert "повторных анализов: 2" in html_text
    assert "остаются в базе" in html_text
    assert "Новые: 15 — отсеяно без ИИ: 4, оценено ИИ впервые: 10, отложено: 1." in html_text
    assert (
        "Проверено известных из базы: 2 — отсеяно без ИИ: 1, оценено ИИ: 1 "
        "(впервые: 0, повторно: 1), отложено: 0."
    ) in html_text
    assert "Канцелярия" in html_text
    assert "исключено предфильтром: канцелярия" in html_text
    assert "Отсеяно без ИИ: 5 — показать, что именно и почему" in html_text


def test_report_marks_new_and_urgent(config):
    fresh = make_result()
    fresh.is_new = True
    from datetime import date, timedelta

    fresh.tender.deadline = (date.today() + timedelta(days=1)).strftime("%d.%m.%Y")
    results = [fresh]

    paths = build_reports(results, config, make_stats())

    html_text = paths.html.read_text(encoding="utf-8")
    assert "НОВЫЙ" in html_text
    assert "СРОЧНО" in html_text


def test_report_does_not_mark_quiet_and_distant(config):
    quiet = make_result()
    quiet.is_new = False
    from datetime import date, timedelta

    quiet.tender.deadline = (date.today() + timedelta(days=10)).strftime("%d.%m.%Y")

    paths = build_reports([quiet], config, make_stats())
    html_text = paths.html.read_text(encoding="utf-8")
    assert "НОВЫЙ" not in html_text
    assert "СРОЧНО" not in html_text


def test_report_renders_zero_counters(config):
    paths = build_reports(
        [],
        config,
        {
            "date_from": "07.11.2026",
            "date_to": "09.11.2026",
            "collected": 0,
            "known": 0,
            "new_count": 0,
            "candidates": 0,
            "analyzed": 0,
            "analyzed_first": 0,
            "reanalyzed": 0,
            "rechecks": 0,
            "skipped": 0,
            "skipped_status": 0,
            "skipped_expired": 0,
            "skipped_negative": 0,
            "skipped_other": 0,
            "skipped_new": 0,
            "skipped_repeat": 0,
            "deferred": 0,
            "deferred_new": 0,
            "deferred_repeat": 0,
            "failed": 0,
            "results": 0,
            "telegram_sent": 0,
            "duration_sec": 0,
            "model": "qwen2.5:7b",
            "errors": [],
            "skipped_items": [],
        },
    )
    html_text = paths.html.read_text(encoding="utf-8")

    for label in (
        "собрано за окно",
        "новых",
        "отсеяно без ИИ",
        "оценено ИИ",
        "подходящих",
        "в Telegram",
    ):
        assert f'<div class="stat"><b>0</b><span>{label}</span></div>' in html_text
    assert '<div class="stat"><b>0 сек</b><span>время</span></div>' in html_text

    assert "Собрано за окно: 0 — новых тендеров нет." in html_text
    assert "Отсеяно без ИИ: 0." in html_text
    assert "Новые: 0 — отсеяно без ИИ: 0, оценено ИИ впервые: 0, отложено: 0." in html_text
    assert "Оценено ИИ: 0 (впервые: 0, повторных анализов: 0)." in html_text
    assert (
        "Подходящих сейчас в базе: 0 · Немедленных уведомлений в Telegram: 0 · "
        "Времени: 0 сек."
    ) in html_text


def test_report_uses_ai_topic_over_keywords(config):
    result = make_result()
    result.tender.title = "Монтаж каркаса и металлоконструкций возле рельсового склада"
    result.analysis = replace(result.analysis, topic="construction")

    paths = build_reports([result], config, make_stats())
    html_text = paths.html.read_text(encoding="utf-8")
    data = json.loads(paths.json.read_text(encoding="utf-8"))

    assert data[0]["topic"] == "construction"
    assert 'data-topic="construction"' in html_text
    assert '<span class="topic-badge topic-construction">🏗 Стройка</span>' in html_text


def test_report_price_filter_marks_unknown_prices(config):
    result = make_result()
    result.tender.price_byn = None
    result.tender.price_raw = ""

    paths = build_reports([result], config, make_stats())
    html_text = paths.html.read_text(encoding="utf-8")

    assert 'data-price=""' in html_text
    assert 'data-price-band="none"' in html_text
    assert "Тендеры без указанной цены не скрываются" in html_text


def test_report_price_bands_cover_presets(config):
    cheap = make_result()
    cheap.tender.price_byn = 25_000.0
    mid = make_result()
    mid.tender.external_id = "auc2"
    mid.tender.price_byn = 60_000.0
    big = make_result()
    big.tender.external_id = "auc3"
    big.tender.price_byn = 150_000.0

    paths = build_reports([cheap, mid, big], config, make_stats())
    html_text = paths.html.read_text(encoding="utf-8")

    assert 'data-price-band="20000"' in html_text
    assert 'data-price-band="20000 50000"' in html_text
    assert 'data-price-band="20000 50000 100000"' in html_text
    assert 'id="fprice-50000"' in html_text
    assert 'id="fprice-100000"' in html_text


def test_report_mobile_layout_does_not_overflow(config):
    paths = build_reports([make_result()], config, make_stats())
    html_text = paths.html.read_text(encoding="utf-8")

    assert "html { max-width: 100%; overflow-x: hidden; }" in html_text
    assert "body {" in html_text and "overflow-x: hidden;" in html_text
    assert (
        ".card-head h2 { flex: 1 1 220px; min-width: 0; overflow-wrap: anywhere; }"
        in html_text
    )
    assert (
        ".badges { display: flex; flex-direction: column; gap: 6px; "
        "align-items: flex-end; max-width: 100%; }"
    ) in html_text
    assert "grid-template-columns: auto minmax(0, 1fr);" in html_text
    assert ".documents li { overflow-wrap: anywhere; }" in html_text


def test_report_marks_three_day_deadline_urgent(config):
    from datetime import date, timedelta

    urgent = make_result()
    urgent.tender.deadline = (date.today() + timedelta(days=3)).strftime("%d.%m.%Y")
    paths = build_reports([urgent], config, make_stats())
    assert "СРОЧНО — 3 дн." in paths.html.read_text(encoding="utf-8")

    distant = make_result()
    distant.tender.deadline = (date.today() + timedelta(days=4)).strftime("%d.%m.%Y")
    paths = build_reports([distant], config, make_stats())
    assert "СРОЧНО" not in paths.html.read_text(encoding="utf-8")
