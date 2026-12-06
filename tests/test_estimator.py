from __future__ import annotations

from tender_bot.deep.estimator import Estimator
from tender_bot.deep.price_web import PriceQuote
from tender_bot.deep.prices import PriceCatalog, default_catalog


class FakeWeb:
    def __init__(self, quotes=None):
        self.quotes = quotes or []
        self.calls = []

    @property
    def enabled(self) -> bool:
        return True

    def search(self, query, *, unit="", limit=8):
        self.calls.append((query, unit))
        return self.quotes


def make_finance(*items):
    return {"line_items": list(items)}


def test_estimator_fills_missing_price_from_web():
    web = FakeWeb(
        [
            PriceQuote("Щебень 5-20", 50.0, "м3", "BYN", "https://shop.by/p1", "shop", ""),
            PriceQuote("Щебень 5-20", 60.0, "м3", "BYN", "https://shop.by/p2", "shop", ""),
        ]
    )
    finance = make_finance(
        {"name": "Щебень фр. 5-20", "quantity": 10, "unit": "м3", "unit_price": 0}
    )

    stats = Estimator(PriceCatalog(default_catalog()), web).enrich(finance)

    item = finance["line_items"][0]
    assert stats["web"] == 1
    assert item["unit_price"] == 55.0
    assert item["price_source"] == "веб: shop"
    assert item["price_low"] == 50.0
    assert item["price_high"] == 60.0
    assert item["price_basis"] == ["https://shop.by/p1", "https://shop.by/p2"]


def test_estimator_uses_search_when_supplier_pages_are_empty():
    search = FakeWeb(
        [
            PriceQuote("Цемент М500 50 кг", 18.0, "уп", "BYN", "https://fshop.by/p1", "fshop.by", ""),
            PriceQuote("Цемент М500 50 кг", 20.0, "уп", "BYN", "https://682.by/p2", "682.by", ""),
        ]
    )
    finance = make_finance(
        {"name": "Цемент М500, мешок 50 кг", "quantity": 10, "unit": "уп", "unit_price": 0}
    )

    stats = Estimator(
        PriceCatalog(default_catalog()), FakeWeb([]), search_prices=search
    ).enrich(finance)

    item = finance["line_items"][0]
    assert stats["web"] == 0
    assert stats["search"] == 1
    assert item["unit_price"] == 19.0
    assert item["price_source"] == "веб: fshop.by"
    assert search.calls == [("Цемент М500, мешок 50 кг", "уп")]


def test_estimator_keeps_document_price():
    web = FakeWeb([PriceQuote("Щебень", 50.0, "м3", "BYN", "", "shop", "")])
    finance = make_finance(
        {
            "name": "Щебень фр. 5-20",
            "quantity": 10,
            "unit": "м3",
            "unit_price": 48.0,
            "price_source": "документ",
        }
    )

    stats = Estimator(PriceCatalog(default_catalog()), web).enrich(finance)

    assert stats["web"] == 0
    assert finance["line_items"][0]["unit_price"] == 48.0
    assert web.calls == []


def test_estimator_reports_missing_when_no_quotes():
    finance = make_finance(
        {"name": "Мраморная крошка", "quantity": 5, "unit": "т", "unit_price": 0}
    )

    stats = Estimator(PriceCatalog(default_catalog()), FakeWeb([])).enrich(finance)

    assert stats["missing"] == 1
    assert finance["line_items"][0]["unit_price"] == 0


class FakeLLM:
    def __init__(self, payload):
        self.payload = payload
        self.calls = []

    def json(self, system, user, schema, *, schema_name="", max_tokens=None):
        self.calls.append((user, schema_name))
        return self.payload


def test_estimator_uses_model_range_when_web_is_empty():
    llm = FakeLLM(
        {
            "items": [
                {
                    "index": 0,
                    "unit_price_low": 100.0,
                    "unit_price_high": 140.0,
                    "unit": "т",
                    "reason": "средняя цена по области",
                }
            ]
        }
    )
    finance = make_finance(
        {"name": "Арматура А500С Ø12", "quantity": 2, "unit": "т", "unit_price": 0}
    )

    stats = Estimator(PriceCatalog(default_catalog()), FakeWeb([]), llm=llm).enrich(
        finance
    )

    item = finance["line_items"][0]
    assert stats["model"] == 1
    assert item["unit_price"] == 120.0
    assert item["price_source"] == "оценка модели"
    assert item["price_low"] == 100.0
    assert llm.calls[0][1] == "price_estimate_batch"


def test_estimator_batches_several_positions_in_one_call():
    llm = FakeLLM(
        {
            "items": [
                {
                    "index": 0,
                    "unit_price_low": 100.0,
                    "unit_price_high": 100.0,
                    "unit": "т",
                    "reason": "a",
                },
                {
                    "index": 1,
                    "unit_price_low": 50.0,
                    "unit_price_high": 70.0,
                    "unit": "м3",
                    "reason": "b",
                },
            ]
        }
    )
    finance = make_finance(
        {"name": "Арматура", "quantity": 1, "unit": "т", "unit_price": 0},
        {"name": "Бетон", "quantity": 1, "unit": "м3", "unit_price": 0},
    )

    stats = Estimator(PriceCatalog(default_catalog()), FakeWeb([]), llm=llm).enrich(
        finance
    )

    assert stats["model"] == 2
    assert len(llm.calls) == 1
    assert finance["line_items"][1]["unit_price"] == 60.0


def test_estimator_ignores_zero_model_estimate():
    llm = FakeLLM(
        {
            "items": [
                {
                    "index": 0,
                    "unit_price_low": 0,
                    "unit_price_high": 0,
                    "unit": "",
                    "reason": "неизвестно",
                }
            ]
        }
    )
    finance = make_finance(
        {"name": "Экзотический материал", "quantity": 1, "unit": "шт", "unit_price": 0}
    )

    stats = Estimator(PriceCatalog(default_catalog()), FakeWeb([]), llm=llm).enrich(
        finance
    )

    assert stats["missing"] == 1
    assert finance["line_items"][0]["unit_price"] == 0


def test_catalog_wins_over_web_and_document_wins_over_catalog():
    catalog = PriceCatalog(default_catalog())
    finance = make_finance(
        # документ важнее каталога
        {
            "category": "material",
            "name": "песок строительный",
            "quantity": 10,
            "unit": "м3",
            "unit_price": 5.0,
            "price_source": "документ",
        },
        # каталог важнее веб-цены
        {
            "category": "material",
            "name": "песок строительный",
            "quantity": 10,
            "unit": "м3",
            "unit_price": 99.0,
            "price_source": "веб: shop",
        },
        # веб-цена остаётся, если в каталоге нет позиции
        {
            "category": "material",
            "name": "мраморная крошка",
            "quantity": 2,
            "unit": "т",
            "unit_price": 700.0,
            "price_source": "веб: shop",
        },
    )

    result = catalog.calculate(finance)

    assert result["items"][0]["unit_price"] == 5.0
    assert result["items"][1]["unit_price"] == 16.0
    assert result["items"][1]["price_source"] == "каталог"
    assert result["items"][2]["unit_price"] == 700.0
    assert result["items"][2]["price_source"] == "веб: shop"

def test_catalog_matches_work_by_shared_root():
    catalog = PriceCatalog(default_catalog())

    key, entry = catalog.match("labor", "Работа разнорабочего")

    assert key == "разнорабочий"
    assert entry and entry["price"] == 12.0
