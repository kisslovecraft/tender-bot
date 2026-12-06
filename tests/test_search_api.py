from __future__ import annotations

import base64

import pytest

from types import SimpleNamespace

from tender_bot.deep.search_api import (
    FallbackSearchClient,
    SerperClient,
    SerpApiClient,
    SearchError,
    SearchPriceService,
    SearchResult,
    YandexSearchClient,
    build_query,
    build_search_client,
    is_belarusian,
    parse_pack,
    parse_search_response,
    rescale_to_pack,
)
from tender_bot.deep.price_web import PriceQuote

SEARCH_XML = """<?xml version="1.0" encoding="utf-8"?>
<yandexsearch version="1.0">
  <response date="20261206T120000">
    <found priority="all">2</found>
    <results>
      <grouping attr="d" mode="deep" groups-on-page="10" docs-in-group="1">
        <group>
          <doc>
            <url>https://shop.by/cement/</url>
            <domain>shop.by</domain>
            <title>Цемент <hlword>М500</hlword> 50 кг — купить</title>
            <passages><passage>Мешок цемента 50 кг — 18,50 руб.</passage></passages>
          </doc>
        </group>
        <group>
          <doc>
            <url>https://stroy.by/cement/</url>
            <domain>stroy.by</domain>
            <title>Цемент М500 50 кг — СтройБаза</title>
            <passages><passage>Цемент М500 50 кг — 20,00 руб.</passage></passages>
          </doc>
        </group>
        <group>
          <doc>
            <url>https://example.ru/cement</url>
            <domain>example.ru</domain>
            <title>Цемент в Москве</title>
            <passages><passage>Цена 500 руб.</passage></passages>
          </doc>
        </group>
      </grouping>
    </results>
  </response>
</yandexsearch>
"""

PAGE_HTML = """
<html><body>
<table>
  <tr><td>Цемент М500, мешок 50 кг</td><td>18,50 руб.</td></tr>
  <tr><td>Цемент М500, мешок 25 кг</td><td>11,00 руб.</td></tr>
</table>
</body></html>
"""

STROY_HTML = """
<html><body>
<table>
  <tr><td>Цемент М500, мешок 50 кг</td><td>20,00 руб.</td></tr>
</table>
</body></html>
"""


def _payload(xml: str) -> dict:
    return {"rawData": base64.b64encode(xml.encode("utf-8")).decode("ascii")}


class _Response:
    def __init__(self, status: int = 200, text: str = "", payload: dict | None = None):
        self.status_code = status
        self.text = text
        self._payload = payload

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class _Session:
    headers: dict = {}

    def __init__(self, *, search=None, pages=None, robots: str = ""):
        self.search_response = search
        self.pages = pages or {}
        self.robots = robots
        self.posts: list[str] = []
        self.gets: list[str] = []

    def get(self, url, timeout=None):
        self.gets.append(url)
        if url.endswith("/robots.txt"):
            return _Response(200, self.robots)
        return self.pages.get(url, _Response(404, ""))

    def post(self, url, json=None, headers=None, timeout=None):
        self.posts.append(url)
        return self.search_response or _Response(200, payload=_payload(SEARCH_XML))


def test_parse_search_response_reads_docs_and_hlword():
    results = parse_search_response(_payload(SEARCH_XML))

    assert [result.url for result in results] == [
        "https://shop.by/cement/",
        "https://stroy.by/cement/",
        "https://example.ru/cement",
    ]
    assert results[0].title == "Цемент М500 50 кг — купить"
    assert "18,50" in results[0].snippet


def test_parse_search_response_reports_yandex_error():
    xml = (
        "<yandexsearch><response><error code='15'>"
        "Искомая комбинация слов нигде не встречается</error></response></yandexsearch>"
    )

    with pytest.raises(SearchError, match="15"):
        parse_search_response(_payload(xml))


def test_parse_search_response_requires_raw_data():
    with pytest.raises(SearchError, match="rawData"):
        parse_search_response({})


def test_build_query_adds_region_and_unit():
    assert build_query("щебень 5-20") == "щебень 5-20 цена Беларусь"
    assert build_query("щебень 5-20", "м3") == "щебень 5-20 цена за м3 Беларусь"


def test_is_belarusian():
    assert is_belarusian("https://shop.by/cement")
    assert not is_belarusian("https://shop.ru/cement")


def test_client_sends_scope_headers_and_parses():
    session = _Session()
    client = YandexSearchClient("AQVN-key", "folder-1", session=session)

    results = client.search("цемент цена Беларусь")

    assert len(results) == 3
    assert session.posts == [
        "https://searchapi.api.cloud.yandex.net/v2/web/search"
    ]


def test_client_disables_itself_on_permission_error():
    denied = _Response(
        403,
        text='{"code":7,"message":"Permission to folder denied"}',
        payload={"code": 7, "message": "Permission to folder denied"},
    )
    session = _Session(search=denied)
    client = YandexSearchClient("AQVN-key", "folder-1", session=session)

    with pytest.raises(SearchError, match="Permission"):
        client.search("цемент")
    assert client.enabled is False
    with pytest.raises(SearchError, match="недоступен"):
        client.search("цемент")
    assert len(session.posts) == 1


def test_service_returns_prices_from_belarusian_pages(db):
    session = _Session(
        pages={
            "https://shop.by/cement/": _Response(200, PAGE_HTML),
            "https://stroy.by/cement/": _Response(200, STROY_HTML),
        }
    )
    client = YandexSearchClient("key", "folder", session=session)
    service = SearchPriceService(client, db=db, max_results=3, session=session)

    quotes = service.search("цемент М500")

    # one representative per shop, so the marketplace cannot outvote the rest
    assert {quote.source for quote in quotes} == {"shop.by", "stroy.by"}
    # shop.by has 11.00 (25 кг) and 18.50 (50 кг) → median 14.75
    assert [quote.price for quote in quotes] == [14.75, 20.0]
    # .ru results are ignored: rouble prices must not look like BYN
    assert not any("example.ru" in quote.url for quote in quotes)


def test_service_rejects_price_from_a_single_site(db):
    session = _Session(
        pages={"https://shop.by/cement/": _Response(200, PAGE_HTML)}
    )
    client = YandexSearchClient("key", "folder", session=session)
    service = SearchPriceService(client, db=db, max_results=3, session=session)

    # Only shop.by confirms the price (stroy.by page is missing) — not enough.
    assert service.search("цемент М500") == []


def test_service_caches_rows_per_query(db):
    session = _Session(
        pages={
            "https://shop.by/cement/": _Response(200, PAGE_HTML),
            "https://stroy.by/cement/": _Response(200, STROY_HTML),
        }
    )
    client = YandexSearchClient("key", "folder", session=session)
    first = SearchPriceService(client, db=db, session=session)
    first.search("цемент М500")

    rows, _ = db.search_cache_get("цемент м500")
    assert rows

    calls = len(session.posts)
    second = SearchPriceService(client, db=db, session=session)
    assert second.search("цемент М500")
    assert len(session.posts) == calls


def test_service_skips_when_no_belarusian_results(db):
    only_ru = """<yandexsearch><response><results><grouping><group><doc>
      <url>https://example.ru/cement</url>
      <title>Цемент</title>
      <passages><passage>18 руб.</passage></passages>
    </doc></group></grouping></results></response></yandexsearch>"""
    session = _Session(search=_Response(200, payload=_payload(only_ru)))
    service = SearchPriceService(
        YandexSearchClient("key", "folder", session=session),
        db=db,
        session=session,
    )

    assert service.search("цемент") == []


def test_service_survives_api_error(db):
    denied = _Response(
        403, text='{"message":"denied"}', payload={"message": "denied"}
    )
    session = _Session(search=denied)
    service = SearchPriceService(
        YandexSearchClient("key", "folder", session=session),
        db=db,
        session=session,
    )

    assert service.search("цемент") == []


def test_search_result_is_comparable_dataclass():
    assert SearchResult("t", "https://a.by", "s") == SearchResult(
        "t", "https://a.by", "s"
    )


def test_parse_pack_reads_mass_and_volume():
    assert parse_pack("Цемент М500, мешок 50 кг") == (50.0, "кг")
    assert parse_pack("Пена 750 мл") == (750.0, "мл")
    # «М500» — марка, а не упаковка
    assert parse_pack("Цемент М500") is None


def test_rescale_brings_25kg_bag_to_requested_50kg():
    quote = PriceQuote(
        "Цемент М500 Д0 25 кг", 10.8, "уп", "BYN", "https://deal.by/x", "deal.by", ""
    )

    scaled = rescale_to_pack(quote, (50.0, "кг"))

    assert scaled.price == 21.6
    assert "пересчёт" in scaled.name


def test_rescale_ignores_other_units():
    quote = PriceQuote(
        "Арматура 2 м", 5.0, "шт", "BYN", "https://shop.by/x", "shop.by", ""
    )

    assert rescale_to_pack(quote, (50.0, "кг")) == quote


SERPAPI_PAYLOAD = {
    "organic_results": [
        {
            "title": "Цемент М500 50 кг — купить в Минске",
            "link": "https://shop.by/cement/",
            "snippet": "18,50 руб. за мешок",
        },
        {"title": "Без ссылки", "snippet": "цена 10 руб."},
    ]
}


class _SerpSession:
    def __init__(self, response):
        self.response = response
        self.calls: list[dict] = []

    def get(self, url, params=None, timeout=None):
        self.calls.append(params or {})
        return self.response


def test_serpapi_parses_organic_results():
    session = _SerpSession(_Response(200, payload=SERPAPI_PAYLOAD))
    client = SerpApiClient("serp-key", session=session)

    results = client.search("цемент цена Беларусь")

    assert [result.url for result in results] == ["https://shop.by/cement/"]
    assert results[0].title.startswith("Цемент")
    assert session.calls[0]["gl"] == "by"
    assert session.calls[0]["hl"] == "ru"
    assert session.calls[0]["api_key"] == "serp-key"


def test_serpapi_disables_on_bad_key():
    session = _SerpSession(
        _Response(401, text='{"error":"Invalid API key"}',
                  payload={"error": "Invalid API key"})
    )
    client = SerpApiClient("bad-key", session=session)

    with pytest.raises(SearchError, match="Invalid API key"):
        client.search("цемент")
    assert client.enabled is False


def test_build_search_client_falls_back_to_serpapi():
    config = SimpleNamespace(
        search_provider="auto",
        yandex_search_api_key="",
        yandex_search_folder_id="",
        serpapi_key="serp-key",
        search_web_timeout=10.0,
    )

    client = build_search_client(config)

    assert isinstance(client, SerpApiClient)
    assert client.name == "SerpApi"


def test_build_search_client_combines_yandex_and_serpapi():
    config = SimpleNamespace(
        search_provider="auto",
        yandex_search_api_key="ya-key",
        yandex_search_folder_id="folder",
        serpapi_key="serp-key",
        search_web_timeout=10.0,
    )

    client = build_search_client(config)

    assert isinstance(client, FallbackSearchClient)
    assert client.name == "Яндекс→SerpApi"


class _SerperSession:
    def __init__(self, response):
        self.response = response
        self.calls: list[dict] = []

    def post(self, url, json=None, headers=None, timeout=None):
        self.calls.append({"json": json or {}, "headers": headers or {}})
        return self.response


def test_serper_parses_organic_results():
    session = _SerperSession(
        _Response(
            200,
            payload={
                "organic": [
                    {
                        "title": "Песок строительный — цена за м3",
                        "link": "https://pesok.by/sand",
                        "snippet": "16,40 руб.",
                    }
                ]
            },
        )
    )
    client = SerperClient("serper-key", session=session)

    results = client.search("песок цена Беларусь")

    assert [result.url for result in results] == ["https://pesok.by/sand"]
    call = session.calls[0]
    assert call["json"]["gl"] == "by"
    assert call["headers"]["X-API-KEY"] == "serper-key"


def test_serper_disables_on_unauthorized():
    session = _SerperSession(
        _Response(403, text='{"message":"Unauthorized"}',
                  payload={"message": "Unauthorized"})
    )
    client = SerperClient("bad-key", session=session)

    with pytest.raises(SearchError, match="Unauthorized"):
        client.search("песок")
    assert client.enabled is False


def test_build_search_client_uses_serper():
    config = SimpleNamespace(
        search_provider="auto",
        yandex_search_api_key="",
        yandex_search_folder_id="",
        serper_api_key="serper-key",
        serpapi_key="",
        search_web_timeout=10.0,
    )

    client = build_search_client(config)

    assert isinstance(client, SerperClient)
    assert client.name == "Serper"


class _BrokenClient:
    name = "broken"
    enabled = True

    def search(self, query, *, groups=None):
        raise SearchError("403 denied")


class _WorkingClient:
    name = "working"
    enabled = True

    def search(self, query, *, groups=None):
        return [SearchResult("t", "https://a.by", "s")]


def test_fallback_uses_next_provider_after_error():
    client = FallbackSearchClient([_BrokenClient(), _WorkingClient()])

    results = client.search("цемент")

    assert [result.url for result in results] == ["https://a.by"]


def test_fallback_reports_last_errors():
    client = FallbackSearchClient([_BrokenClient()])

    with pytest.raises(SearchError, match="403"):
        client.search("цемент")
