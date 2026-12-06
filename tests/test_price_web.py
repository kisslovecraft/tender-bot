from __future__ import annotations

from tender_bot.deep.price_web import (
    PriceQuote,
    RobotsGate,
    WebPriceService,
    infer_unit,
    median_price,
    parse_amount,
    parse_jsonld_products,
    parse_lines,
    parse_price,
    parse_tables,
    relevant,
)

JSONLD_HTML = """
<html><body>
<script type="application/ld+json">
{"@context":"https://schema.org","@type":"Product",
 "name":"Щебень гранитный фр 5-20, м3",
 "url":"https://shop.by/p1.html",
 "offers":{"@type":"Offer","price":"55.50","priceCurrency":"BYN"}}
</script>
</body></html>
"""

TABLE_HTML = """
<table>
  <tr><th>Материал</th><th>Цена</th></tr>
  <tr><td>Песок строительный, м3</td><td>16,40 руб.</td></tr>
  <tr><td>Цемент М500, мешок 50 кг</td><td>18 руб.</td></tr>
</table>
"""

LINES_HTML = """
<div>Арматура А500С Ø12, т — 2 150 руб.</div>
<div>Доставка по городу</div>
<div>Бетон B22,5, м3 145,00 руб.</div>
"""


def test_infer_unit():
    assert infer_unit("Щебень, м3") == "м3"
    assert infer_unit("Песок м.куб") == "м3"
    assert infer_unit("Арматура, тонна") == "т"
    # «50 кг» в названии — это упаковка, а не единица измерения
    assert infer_unit("Цемент, мешок 50 кг") == "уп"
    assert infer_unit("Пена монтажная 750 мл") == "уп"
    assert infer_unit("Дизельное топливо, л") == "л"
    # «М200» — марка, а не квадратные метры
    assert infer_unit("Стяжка Bergauf М200 25 кг") == "уп"
    assert infer_unit("Бетон М300") == ""
    assert infer_unit("Без единицы") == ""


def test_parse_price():
    assert parse_price("55,50 руб.") == 55.5
    assert parse_price("1 234,00 BYN") == 1234.0
    assert parse_price("нет цены") is None
    # «м3» и «B22,5» не должны склеиваться с ценой
    assert parse_price("Бетон B22,5, м3 145,00 руб.") == 145.0
    assert parse_amount("18") == 18.0
    assert parse_amount("18,50") == 18.5


def test_parse_jsonld_products():
    quotes = parse_jsonld_products(JSONLD_HTML, url="https://shop.by", source="shop")

    assert len(quotes) == 1
    assert quotes[0].price == 55.5
    assert quotes[0].unit == "м3"
    assert quotes[0].url.endswith("p1.html")


def test_parse_tables():
    quotes = parse_tables(TABLE_HTML, url="https://shop.by/prices", source="shop")

    assert len(quotes) == 2
    assert quotes[0].name.startswith("Песок")
    assert quotes[0].price == 16.4
    assert quotes[0].unit == "м3"


def test_parse_lines():
    quotes = parse_lines(LINES_HTML, url="https://shop.by/prices", source="shop")

    prices = {quote.name: quote.price for quote in quotes}
    assert any("Арматура" in name and price == 2150 for name, price in prices.items())
    assert any("Бетон" in name and price == 145 for name, price in prices.items())


def test_relevance_filters_offtopic():
    assert relevant("щебень фракция 5 20", "Щебень гранитный фр 5-20") is True
    assert relevant("арматура 12", "Станок для гибки арматуры") is False
    assert relevant("песок строительный", "Аккумулятор для ноутбука") is False


def test_median_price():
    quotes = [
        PriceQuote("a", 10.0, "м3", "BYN", "", "s", ""),
        PriceQuote("b", 20.0, "м3", "BYN", "", "s", ""),
        PriceQuote("c", 30.0, "м3", "BYN", "", "s", ""),
    ]

    assert median_price(quotes) == 20.0
    assert median_price([]) is None
    # слишком широкий разброс — в выборке разные товары
    assert median_price(
        [PriceQuote("a", 5.0, "уп", "BYN", "", "s", ""),
         PriceQuote("b", 10.0, "уп", "BYN", "", "s", ""),
         PriceQuote("c", 100.0, "уп", "BYN", "", "s", "")]
    ) is None


class _FakeResponse:
    status_code = 200

    def __init__(self, text: str):
        self.text = text


class _FakeSession:
    headers: dict = {}

    def __init__(self, robots: str):
        self.robots = robots
        self.calls: list[str] = []

    def get(self, url, timeout=None):
        self.calls.append(url)
        return _FakeResponse(self.robots)


def test_robots_gate_blocks_disallowed_path():
    session = _FakeSession("User-agent: *\nDisallow: /search\n")
    gate = RobotsGate(session)

    assert gate.allowed("https://shop.by/prices") is True
    assert gate.allowed("https://shop.by/search?q=щебень") is False


def test_refresh_skips_disallowed_source(db):
    from tender_bot.deep.price_web import SupplierSource

    session = _FakeSession("User-agent: *\nDisallow: /search\n")
    service = WebPriceService(
        [SupplierSource("shop", "https://shop.by/search?q=x")],
        db=db,
        session=session,
    )

    assert service.refresh() == 0
    assert db.price_rows() == []


def test_search_matches_cached_rows(db):
    db.replace_price_rows(
        "shop",
        [
            {"name": "Щебень гранитный 5-20, м3", "price": 55.0, "unit": "м3",
             "url": "https://shop.by/p1"},
            {"name": "Щебень гранитный 20-40, м3", "price": 52.0, "unit": "м3",
             "url": "https://shop.by/p2"},
            {"name": "Станок для гибки арматуры", "price": 170.0, "unit": "шт",
             "url": "https://shop.by/p3"},
        ],
    )
    service = WebPriceService([], db=db, session=_FakeSession(""))

    quotes = service.search("щебень гранитный 5 20", unit="м3")

    assert [quote.price for quote in quotes] == [52.0, 55.0]
    assert all(quote.source == "shop" for quote in quotes)


def test_currency_byr_is_normalized():
    from tender_bot.deep.price_web import _normalize_currency

    assert _normalize_currency("BYR") == "BYN"
    assert _normalize_currency("byN") == "BYN"


def test_product_page_takes_h1_and_first_price():
    from tender_bot.deep.price_web import parse_product_page

    html = (
        "<html><body>"
        "<h1>Гипсокартон KNAUF огнестойкий 12,5х1200х3000 мм</h1>"
        '<div class="product"><span class="price">26,75 руб./шт.</span></div>'
        '<div class="related"><span>Угольник 45 - 0,48 руб./шт.</span></div>'
        "</body></html>"
    )

    quotes = parse_product_page(html, url="https://shop.by/p1", source="shop")

    assert len(quotes) == 1
    assert quotes[0].price == 26.75
    assert quotes[0].unit == "шт"
    assert "Гипсокартон" in quotes[0].name


def test_loose_parser_handles_minified_markup():
    from tender_bot.deep.price_web import parse_loose

    html = (
        "<div><span>Цемент М500 50 кг</span><b>18,50 р.</b>"
        "<span>доставка</span></div>"
    )

    quotes = parse_loose(html, url="https://shop.by", source="shop")

    assert any(quote.price == 18.5 for quote in quotes)
