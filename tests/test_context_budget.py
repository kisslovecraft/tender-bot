from __future__ import annotations

import json

from tender_bot.deep.extract import ExtractedDocument
from tender_bot.deep.prices import PriceCatalog, default_catalog
from tender_bot.deep.prompts import (
    CHARS_PER_TOKEN,
    _smart_truncate,
    build_aggregate_prompt,
    build_context,
    slim_finance,
)
from tender_bot.models import Tender


def make_tender() -> Tender:
    return Tender(
        source="goszakupki",
        external_id="auc1",
        url="https://goszakupki.by/request/view/1",
        title="Текущий ремонт помещений",
        customer="Заказчик",
        deadline="10.12.2026",
        price_byn=100_000.0,
        detail_text="Описание работ",
    )


def long_contract(padding: int = 400) -> str:
    boiler = "Договор подряда. Стороны заключили настоящий договор о нижеследующем. " * padding
    rows = "\n".join(
        f"{index}. Прокладка кабеля ВВГнг 3х2,5 | м.п. | 150 | 2,65 | 397,50"
        for index in range(1, 40)
    )
    return boiler + "\n" + rows + "\nПодписи сторон"


def test_smart_truncate_keeps_numeric_table_rows():
    text = long_contract()
    assert len(text) > 12_000

    cut = _smart_truncate(text, 6000)

    assert len(cut) <= 6100
    assert "середина сокращена" in cut
    # Строки сметы из середины документа сохранились.
    assert "Прокладка кабеля ВВГнг" in cut
    assert cut.count("Прокладка кабеля") >= 5


def test_smart_truncate_keeps_short_text_untouched():
    assert _smart_truncate("короткий текст", 6000) == "короткий текст"


def test_context_budget_is_token_aware():
    document = ExtractedDocument(
        name="smeta.pdf",
        path="smeta.pdf",
        kind="pdf",
        text="строка сметы\n" * 20_000,
        chars=280_000,
    )
    catalog = PriceCatalog(default_catalog())

    context = build_context(
        make_tender(), [document], catalog, max_chars=100_000, max_prompt_tokens=6000
    )

    # Бюджет документа считается в токенах, а не в символах.
    assert len(context) / CHARS_PER_TOKEN < 6200


def test_context_keeps_estimates_when_documents_exceed_budget():
    big = ExtractedDocument(
        name="konkurs.pdf",
        path="konkurs.pdf",
        kind="pdf",
        text=long_contract(2000),
        chars=400_000,
    )
    smeta = ExtractedDocument(
        name="smeta.pdf",
        path="smeta.pdf",
        kind="pdf",
        text="Позиция 1 | шт | 10 | 25,00 | 250,00",
        chars=40,
    )
    catalog = PriceCatalog(default_catalog())

    context = build_context(make_tender(), [big, smeta], catalog)

    assert "smeta.pdf" in context
    assert "Позиция 1" in context
    # JSON каталога и заголовок тендера на месте.
    assert json.loads(
        context.split("ДАННЫЕ ТЕНДЕРА (JSON):\n", 1)[1].split("\n\nОПИСАНИЕ", 1)[0]
    )["title"]

def test_slim_finance_drops_notes_and_raw_items():
    finance = {
        "cost_total_byn": 100.0,
        "line_items": [
            {
                "name": "Кабель ВВГнг",
                "category": "material",
                "quantity": 10,
                "unit": "м",
                "unit_price": 2.5,
                "total": 25.0,
                "price_source": "документ",
                "note": "очень длинное обоснование расчёта " * 50,
            }
        ],
        "items": [{"raw": "дубль сырого ответа модели"}],
        "assumptions": ["a"] * 20,
        "missing_data": ["m"] * 20,
    }

    slim = slim_finance(finance)

    assert "items" not in slim
    assert "note" not in slim["line_items"][0]
    assert slim["line_items"][0]["name"] == "Кабель ВВГнг"
    assert len(slim["assumptions"]) == 8
    assert len(slim["missing_data"]) == 8


def test_aggregate_prompt_stays_compact_with_many_positions():
    finance = {
        "cost_total_byn": 5000.0,
        "line_items": [
            {
                "name": f"Позиция {index}",
                "quantity": index,
                "unit": "шт",
                "unit_price": 10.0,
                "total": 10.0 * index,
                "note": "обоснование " * 100,
            }
            for index in range(1, 41)
        ],
        "items": [{"raw": "x" * 500}] * 40,
        "assumptions": ["допущение " * 100] * 20,
        "missing_data": ["пропуск " * 100] * 20,
    }
    legal = {
        "verdict": "ok",
        "risks": [
            {"title": f"Риск {i}", "level": "medium", "quote": "цитата " * 200,
             "recommendation": "рекомендация " * 100}
            for i in range(10)
        ],
    }

    prompt = build_aggregate_prompt(
        make_tender(), finance, legal, []
    )

    assert len(prompt) < 20000
    assert '"note"' not in prompt
    assert "Риск 9" not in prompt
    assert "Позиция 40" in prompt

def test_every_document_gets_a_share_of_the_budget():
    documents = [
        ExtractedDocument(
            name="aukcionnye-dokumenty.pdf",
            path="a.pdf",
            kind="pdf",
            text="аукционная документация " * 3000,
            chars=66000,
        ),
        ExtractedDocument(
            name="proekt-dogovora.docx",
            path="b.docx",
            kind="docx",
            text="проект договора " * 3000,
            chars=45000,
        ),
    ]
    for index in range(7):
        documents.append(
            ExtractedDocument(
                name=f"razdel-{index}.zip",
                path=f"z{index}.zip",
                kind="zip",
                text=f"раздел проекта {index} " * 200,
                chars=4000,
            )
        )
    catalog = PriceCatalog(default_catalog())

    context = build_context(make_tender(), documents, catalog)

    for index in range(7):
        assert f"razdel-{index}.zip" in context
    assert "раздел проекта 3" in context
    assert "исчерпан лимит" not in context
