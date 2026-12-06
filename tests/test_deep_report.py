from __future__ import annotations

from tender_bot.deep.report import build_deep_report, write_deep_report


def _data() -> dict:
    return {
        "tender": {
            "id": "auc1",
            "title": "Песок <script>alert(1)</script>",
            "url": "https://example.test/tender",
            "customer": "Заказчик",
            "procedure": "Закупка",
            "deadline": "30.11.2026",
            "price": "167.04 BYN",
        },
        "documents": [{"name": "sand.doc", "size": 100}],
        "extraction": [{"name": "sand.doc", "kind": "doc", "chars": 1000, "note": "Word COM"}],
        "finance": {
            "summary": "Убыток",
            "revenue_byn": 167.04,
            "direct_cost_byn": 680,
            "overheads_byn": 81.6,
            "risk_reserve_byn": 38.08,
            "cost_total_byn": 799.68,
            "margin_byn": -632.64,
            "margin_percent": -378.7,
            "break_even_byn": 799.68,
            "recommended_price_byn": 919.63,
            "items": [
                {
                    "category": "material",
                    "category_label": "материалы",
                    "name": "Песок",
                    "quantity": 20,
                    "unit": "м3",
                    "unit_price": 16,
                    "total": 320,
                    "price_source": "каталог",
                }
            ],
            "assumptions": ["цены без НДС"],
            "missing_data": [],
        },
        "legal": {
            "summary": "Есть риск",
            "verdict": "caution",
            "risks": [
                {
                    "level": "high",
                    "title": "Короткий срок",
                    "quote": "до 30.11.2026",
                    "why": "мало времени",
                    "recommendation": "уточнить",
                }
            ],
            "deadlines": [],
            "payment_terms": "казначейство",
            "penalties": "",
            "required_documents": [],
            "questions_to_customer": ["Можно продлить?"],
        },
        "final": {
            "verdict": "no_go",
            "confidence": 90,
            "headline": "Не участвовать",
            "summary": "Цена ниже себестоимости",
            "top_risks": [{"level": "high", "title": "Убыток", "source": "finance"}],
            "conditions": ["Не подавать"],
            "next_steps": ["Проверить цены"],
            "questions_to_customer": [],
            "rule_verdict": "no_go",
            "rule_notes": ["финансовый расчёт показывает убыток"],
        },
        "model": "Qwen3.6",
        "created_at": "2026-11-19T15:00:00",
        "error": "",
    }


def test_report_escapes_untrusted_text() -> None:
    html = build_deep_report(_data())
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;" in html
    assert "НЕ УЧАСТВОВАТЬ" in html
    assert "799.68 BYN" in html or "799,68 BYN" in html


def test_model_price_shows_range_and_warning() -> None:
    data = _data()
    item = data["finance"]["items"][0]
    item["price_source"] = "оценка модели"
    item["note"] = "Цена без КП поставщика"
    item["price_low"] = 14.0
    item["price_high"] = 18.0

    html = build_deep_report(data)

    assert "Цена без КП поставщика" in html
    assert "14.00 BYN" in html
    assert "18.00 BYN" in html
    assert "оценка модели" in html
    assert "предварительные" in html


def test_documents_table_has_purpose_and_status() -> None:
    data = _data()
    data["documents"] = [
        {"name": "smeta.pdf", "path": "smeta.pdf"},
        {"name": "scan.pdf", "path": "scan.pdf"},
    ]
    data["extraction"] = [
        {
            "name": "smeta.pdf",
            "kind": "pdf",
            "chars": 1200,
            "purpose": "смета / расчёт стоимости",
            "status": "read",
            "note": "",
        },
        {
            "name": "scan.pdf",
            "kind": "pdf",
            "chars": 0,
            "purpose": "скан / изображение",
            "status": "ocr_failed",
            "note": "текст не распознан",
        },
    ]

    html = build_deep_report(data)

    assert "Назначение" in html
    assert "смета / расчёт стоимости" in html
    assert "OCR не распознал" in html


def test_write_report_creates_latest_copy(tmp_path) -> None:
    paths = write_deep_report(tmp_path, "auc1", _data())
    assert paths.html.exists()
    assert paths.json.exists()
    assert paths.latest_html.exists()
    assert paths.latest_html.read_text(encoding="utf-8") == paths.html.read_text(encoding="utf-8")
