from __future__ import annotations

from pathlib import Path

from tender_bot.deep.prices import PriceCatalog

EXAMPLE = Path(__file__).resolve().parent.parent / "config" / "prices.example.json"


def test_catalog_matches_materials_and_transport() -> None:
    catalog = PriceCatalog.load(EXAMPLE)
    price, unit, _ = catalog.price_for("material", "Песок строительный, фракция 0-5")
    assert price == 16.0
    assert unit == "м3"

    price, unit, _ = catalog.price_for("transport", "Самосвал 20 т, 2 рейса")
    assert price == 180.0
    assert unit == "рейс"

    price, _, _ = catalog.price_for("material", "Неизвестный материал")
    assert price is None


def test_calculation_overrides_ai_arithmetic_and_applies_overheads() -> None:
    catalog = PriceCatalog.load(EXAMPLE)
    finance = {
        "line_items": [
            {
                "category": "material",
                "name": "Песок строительный",
                "quantity": 20,
                "unit": "м3",
                "unit_price": 1.0,
                "price_source": "оценка",
            },
            {
                "category": "transport",
                "name": "Самосвал 20 т",
                "quantity": 2,
                "unit": "рейс",
                "unit_price": 0,
                "price_source": "оценка",
            },
        ],
        "missing_data": [],
        "assumptions": ["доставка до Орши"],
    }
    result = catalog.calculate(finance, revenue_byn=167.04)
    assert result["direct_cost_byn"] == 680.0
    assert result["overheads_byn"] == 81.6
    assert result["risk_reserve_byn"] == 38.08
    assert result["cost_total_byn"] == 799.68
    assert result["margin_byn"] == -632.64
    assert result["verdict"] == "no_go"
    assert result["profitable"] is False
    assert "доставка до Орши" in result["assumptions"]


def test_calculation_keeps_document_price() -> None:
    catalog = PriceCatalog.load(EXAMPLE)
    finance = {
        "line_items": [
            {
                "category": "material",
                "name": "Песок строительный",
                "quantity": 10,
                "unit": "м3",
                "unit_price": 25.0,
                "price_source": "документ",
            }
        ]
    }
    result = catalog.calculate(finance, revenue_byn=1000)
    assert result["items"][0]["unit_price"] == 25.0
    assert result["items"][0]["price_source"] == "документ"
    assert result["direct_cost_byn"] == 250.0


def test_profitable_case_meets_target() -> None:
    catalog = PriceCatalog.load(EXAMPLE)
    finance = {
        "line_items": [
            {
                "category": "material",
                "name": "Песок строительный",
                "quantity": 20,
                "unit": "м3",
                "unit_price": 16,
                "price_source": "каталог",
            }
        ]
    }
    result = catalog.calculate(finance, revenue_byn=1200)
    assert result["verdict"] == "go"
    assert result["margin_byn"] > 0
    assert result["meets_target"] is True


def test_empty_finance_is_unknown() -> None:
    catalog = PriceCatalog.load(EXAMPLE)
    result = catalog.calculate({"line_items": []}, revenue_byn=167.04)
    assert result["verdict"] == "unknown"
    assert result["cost_total_byn"] == 0

def test_calculate_reports_material_share():
    from tender_bot.deep.prices import PriceCatalog, default_catalog

    catalog = PriceCatalog(default_catalog())
    finance = {
        "line_items": [
            {"category": "material", "name": "песок строительный", "quantity": 10, "unit": "м3"},
            {"category": "labor", "name": "разнорабочий", "quantity": 10, "unit": "час"},
        ]
    }

    result = catalog.calculate(finance, revenue_byn=1000.0)

    # песок 16*10=160, работа 12*10=120 → материалы 57%
    assert result["material_cost_byn"] == 160.0
    assert 55 <= result["materials_share_percent"] <= 60


def test_tender_price_line_is_not_counted_as_a_cost():
    # auc0003902876: the ТЗ line «Работы по устройству ступеней…» was copied
    # as one more cost row at exactly the tender price, so a 16.5k tender got a
    # 40k "cost" and a fake -141% margin.
    catalog = PriceCatalog.load(EXAMPLE)
    finance = {
        "line_items": [
            {
                "category": "work",
                "name": "Работы по устройству ступеней и пандусов на входах во дворы",
                "quantity": 1,
                "unit": "шт.",
                "unit_price": 16579.73,
                "price_source": "документ",
            },
            {
                "category": "labor",
                "name": "Копание ям вручную",
                "quantity": 100,
                "unit": "м3",
                "unit_price": 30.7,
                "price_source": "документ",
            },
            {
                "category": "labor",
                "name": "Монтаж перильного ограждения",
                "quantity": 1,
                "unit": "т",
                "unit_price": 7800.79,
                "price_source": "документ",
            },
        ]
    }

    result = catalog.calculate(finance, revenue_byn=16579.73)

    assert not any(item["name"].startswith("Работы по") for item in result["items"])
    assert result["direct_cost_byn"] == 10870.79
    assert result["margin_percent"] > -50
    assert any("цена тендера" in text for text in result["missing_data"])


def test_impossible_line_is_dropped_instead_of_billions():
    catalog = PriceCatalog.load(EXAMPLE)
    finance = {
        "line_items": [
            {
                "category": "transport",
                "name": "Плечо возки 4 км",
                "quantity": 50439.136,
                "unit": "т",
                "unit_price": 60526.96,
                "price_source": "документ",
            },
            {
                "category": "material",
                "name": "Песок строительный",
                "quantity": 20,
                "unit": "м3",
                "unit_price": 16.0,
                "price_source": "документ",
            },
        ]
    }

    result = catalog.calculate(finance, revenue_byn=686_965.08)

    assert [item["name"] for item in result["items"]] == ["Песок строительный"]
    assert any("неправдоподобной" in text for text in result["missing_data"])
