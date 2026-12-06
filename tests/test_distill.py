from __future__ import annotations

from tender_bot.deep.distill import (
    Distiller,
    chunk_text,
    digests_as_text,
    merge_digests,
    merge_line_items,
    positions_to_line_items,
)
from tender_bot.deep.extract import ExtractedDocument
from tender_bot.deep.tables import parse_resource_rows
from tender_bot.models import Tender


def make_tender() -> Tender:
    return Tender(
        source="goszakupki",
        external_id="auc1",
        url="https://goszakupki.by/request/view/1",
        title="Текущий ремонт",
        customer="Заказчик",
        deadline="10.12.2026",
        price_byn=100_000.0,
    )


def test_chunk_text_covers_document_with_overlap():
    text = "\n".join(f"строка {index} " + "данные " * 10 for index in range(400))

    chunks = chunk_text(text, size=2000)

    assert len(chunks) > 1
    assert all(len(chunk) <= 2000 for chunk in chunks)
    # Первая и последняя строки попали в разбор.
    assert "строка 0 " in chunks[0]
    assert "строка 399 " in chunks[-1]


def test_chunk_text_keeps_short_text_whole():
    assert chunk_text("короткий документ", size=2000) == ["короткий документ"]
    assert chunk_text("   ", size=2000) == []


def test_merge_digests_dedupes_positions_and_terms():
    parts = [
        {
            "summary": "Смета на ремонт.",
            "positions": [
                {"name": "Прокладка кабеля", "kind": "work", "quantity": 100,
                 "unit": "м", "unit_price": 2.5, "total": 250},
                {"name": "Кабель ВВГнг", "kind": "material", "quantity": 100,
                 "unit": "м", "unit_price": 3.0, "total": 300},
            ],
            "terms": [{"topic": "Оплата", "quote": "в течение 30 дней", "risk": "medium"}],
        },
        {
            "summary": "Продолжение сметы.",
            "positions": [
                {"name": "прокладка кабеля", "kind": "work", "quantity": 100,
                 "unit": "м", "unit_price": 2.5, "total": 250},
                {"name": "Штробление стен", "kind": "work", "quantity": 50,
                 "unit": "м", "unit_price": 11.5, "total": 575},
            ],
            "terms": [{"topic": "Оплата", "quote": "в течение 30 дней", "risk": "medium"}],
        },
    ]

    merged = merge_digests(parts, name="smeta.pdf")

    assert len(merged["positions"]) == 3
    assert len(merged["terms"]) == 1
    assert "Смета на ремонт." in merged["summary"]
    assert "Продолжение сметы." in merged["summary"]


class FakeLLM:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    def json(self, system, user, schema, *, schema_name="", max_tokens=None):
        self.calls.append(user)
        reply = self.replies.pop(0)
        return reply


def test_distiller_runs_each_chunk_and_merges():
    llm = FakeLLM(
        [
            {
                "summary": "Первая часть.",
                "positions": [
                    {"name": "Работа А", "kind": "work", "quantity": 1,
                     "unit": "шт", "unit_price": 100.0, "total": 100.0}
                ],
                "terms": [],
            },
            {
                "summary": "Вторая часть.",
                "positions": [
                    {"name": "Работа Б", "kind": "work", "quantity": 2,
                     "unit": "шт", "unit_price": 50.0, "total": 100.0}
                ],
                "terms": [{"topic": "Срок", "quote": "30 дней", "risk": "low"}],
            },
        ]
    )
    document = ExtractedDocument(
        name="smeta.pdf",
        path="smeta.pdf",
        kind="pdf",
        text="смета " * 2500,
        chars=15000,
    )

    digests = Distiller(llm, chunk_chars=9000).run(make_tender(), [document])

    assert len(llm.calls) == 2
    assert len(digests) == 1
    assert len(digests[0]["positions"]) == 2
    assert digests[0]["chunks"] == 2
    assert "Первая часть." in digests[0]["summary"]


def test_distiller_survives_failed_chunk():
    class BrokenLLM:
        def json(self, *args, **kwargs):
            raise RuntimeError("модель недоступна")

    document = ExtractedDocument(
        name="smeta.pdf", path="smeta.pdf", kind="pdf", text="смета " * 100, chars=600
    )

    digests = Distiller(BrokenLLM()).run(make_tender(), [document])

    assert len(digests) == 1
    assert digests[0]["positions"] == []


def test_digests_as_text_lists_positions_and_terms():
    text = digests_as_text(
        [
            {
                "name": "smeta.pdf",
                "summary": "Смета.",
                "positions": [
                    {"name": "Кабель", "kind": "material", "quantity": 10,
                     "unit": "м", "unit_price": 3.0, "total": 30.0}
                ],
                "terms": [{"topic": "Оплата", "quote": "по факту", "risk": "low"}],
            }
        ]
    )

    assert "smeta.pdf" in text
    assert "Кабель" in text
    assert "Оплата" in text

def test_positions_become_document_line_items():
    digests = [
        {
            "name": "smeta.xls",
            "positions": [
                {"name": "Затраты труда рабочих-строителей", "kind": "work",
                 "quantity": 32831.377514, "unit": "чел.-ч", "unit_price": 0,
                 "total": 0},
                {"name": "Краны на автомобильном ходу (16 т)", "kind": "equipment",
                 "quantity": 5.53, "unit": "маш.-ч", "unit_price": 60.12,
                 "total": 332.46},
                {"name": "Строка без объёма", "kind": "work", "quantity": 0,
                 "unit": "", "unit_price": 10, "total": 0},
            ],
        }
    ]

    items = positions_to_line_items(digests)

    assert len(items) == 2
    assert items[0]["category"] == "labor"
    assert items[0]["price_source"] == "оценка"
    assert items[1]["price_source"] == "документ"
    assert items[1]["unit_price"] == 60.12


def test_merge_line_items_keeps_document_rows_and_adds_gaps():
    document_items = [
        {"name": "Краны на автомобильном ходу", "unit": "маш.-ч", "quantity": 5.5,
         "unit_price": 60.0, "price_source": "документ"},
    ]
    agent_items = [
        {"name": "Кран автомобильный 16 т", "unit": "маш.-ч", "quantity": 5.5,
         "unit_price": 99.0, "price_source": "оценка модели"},
        {"name": "Доставка материалов", "unit": "рейс", "quantity": 2,
         "unit_price": 100.0, "price_source": "оценка"},
    ]

    merged = merge_line_items(document_items, agent_items)

    assert len(merged) == 2
    assert any(item["name"] == "Доставка материалов" for item in merged)
    assert not any(item.get("unit_price") == 99.0 for item in merged)

def test_positions_from_unreadable_table_are_not_used():
    digests = [
        {
            "name": "smeta.pdf",
            "summary": "Документ представляет собой нечитаемый фрагмент таблицы: "
                       "колонки съехали, невозможно выделить наименования и объёмы.",
            "positions": [
                {"name": "Копание ям вручную", "kind": "work", "quantity": 100,
                 "unit": "м3", "unit_price": 30.7, "total": 3070.0},
            ],
            "readable": False,
        }
    ]

    assert positions_to_line_items(digests) == []


def test_partially_readable_estimate_keeps_valid_positions():
    digests = [
        {
            "name": "smeta.pdf",
            "summary": "Часть таблицы нечитаема, но основные строки разобраны.",
            "positions": [
                {"name": "Монтаж перильного ограждения", "kind": "work",
                 "quantity": 1, "unit": "т", "unit_price": 7800.79,
                 "total": 7800.79},
            ],
            "readable": False,
            "chunks": 13,
        }
    ]

    items = positions_to_line_items(digests)

    assert [item["name"] for item in items] == ["Монтаж перильного ограждения"]


def test_tender_price_copied_as_a_cost_line_is_dropped():
    digests = [
        {
            "name": "zadanie.pdf",
            "summary": "Задание на выполнение работ.",
            "positions": [
                {"name": "Работы по устройству ступеней и пандусов на входах во дворы",
                 "kind": "work", "quantity": 1, "unit": "шт.",
                 "unit_price": 16579.73, "total": 16579.73},
            ],
            "readable": True,
        },
        {
            "name": "smeta.pdf",
            "summary": "Смета.",
            "positions": [
                {"name": "Монтаж перильного ограждения", "kind": "work",
                 "quantity": 1, "unit": "т", "unit_price": 7800.79,
                 "total": 7800.79},
            ],
            "readable": True,
        },
    ]

    items = positions_to_line_items(digests, revenue_byn=16579.73)

    assert [item["name"] for item in items] == ["Монтаж перильного ограждения"]


def test_positions_above_document_total_are_rejected():
    digests = [
        {
            "name": "smeta.pdf",
            "summary": "Смета.",
            "positions": [
                {"name": "Работа А", "kind": "work", "quantity": 1,
                 "unit": "шт.", "unit_price": 9000.0, "total": 9000.0},
            ],
            "document_total": 1000.0,
            "readable": True,
        }
    ]

    assert positions_to_line_items(digests) == []


def test_merge_digests_drops_positions_of_garbled_chunk():
    parts = [
        {
            "summary": "Нормальная часть сметы.",
            "positions": [{"name": "Работа А", "kind": "work", "quantity": 1,
                           "unit": "шт.", "unit_price": 100.0, "total": 100.0}],
            "terms": [],
            "readable": True,
            "document_total": 100.0,
        },
        {
            "summary": "Таблица нечитаема, невозможно выделить наименования.",
            "positions": [{"name": "Выдуманная работа", "kind": "work",
                           "quantity": 100, "unit": "м3", "unit_price": 30.0,
                           "total": 3000.0}],
            "terms": [],
            "readable": False,
            "document_total": 100.0,
        },
    ]

    merged = merge_digests(parts, name="smeta.pdf")

    assert [position["name"] for position in merged["positions"]] == ["Работа А"]
    assert merged["readable"] is False
    assert merged["document_total"] == 100.0


    text = "\n".join(
        [
            "1 | 1-1 | ЗАТРАТЫ ТРУДА РАБОЧИХ-СТРОИТЕЛЕЙ | ЧЕЛ.Ч | 32831.377514 | 12.5 | 410392,22",
            "2 | 1-3 | ЗАТРАТЫ ТРУДА МАШИНИСТОВ | ЧЕЛ.-Ч | 1799.259831 | 16 | 28788,16",
            "17 | М040502 | УСТАНОВКИ ДЛЯ СВАРКИ | МАШ.Ч | 226.981163 | 4.29 | 973,75",
            "99 | С101 | ПЕСОК СТРОИТЕЛЬНЫЙ | М3 | 120 | 16.5 | 1 980,00",
            "строка без чисел | А | Б | В",
            "7 | Х | МУСОР | ШТ | 0 | 10 | 0",
        ]
    )

    rows = parse_resource_rows(text)

    assert len(rows) == 4
    assert rows[0]["kind"] == "work"
    assert rows[0]["quantity"] == 32831.377514
    assert rows[0]["unit_price"] == 12.5
    assert rows[1]["kind"] == "work"
    assert rows[2]["kind"] == "equipment"
    assert rows[3]["kind"] == "material"
    assert rows[3]["total"] == 1980.0


def test_parse_resource_rows_ignores_noise():
    assert parse_resource_rows("") == []
    assert parse_resource_rows("Arial Cyr | 12 | 13") == []


def test_parse_resource_rows_rejects_tariff_table():
    # «Расчетная таблица стоимости» (плечо возки | тариф | объём | стоимость)
    # has six pipe cells like a resource list, but its third column is a number.
    # Reading it as a ведомость produced a 24-billion cost on auc0003893712.
    text = "\n".join(
        [
            "4 | 1.73 | 1.73 | 29155.57 | 50439.136099999996 | 60526.963319999995",
            "7 | 2.59 | 2.59 | 5376.17 | 13924.280299999999 | 16709.136359999997",
            "12 | 3.92 | 3.92 | 26344 | 103268.48 | 123922.17599999999",
        ]
    )

    assert parse_resource_rows(text) == []
