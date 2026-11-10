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

    data = json.loads(paths.json.read_text(encoding="utf-8"))
    assert len(data) == 1
    assert data[0]["score"] == 9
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
