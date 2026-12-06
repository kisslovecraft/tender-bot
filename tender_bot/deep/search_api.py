"""Yandex Search API v2 client used to find prices for works and materials.

Design notes:

* The API is the only allowed search channel. We never scrape Yandex's own
  result page: the service returns an XML document (base64 in ``rawData``) and
  the bot reads the ordinary result list from it.
* Snippets are not prices: after a search we open the top results (honouring
  ``robots.txt``) and run the structural extractor from :mod:`price_web`.
* Only Belarusian hosts (``.by``) are accepted. Russian shops quote roubles,
  and a rouble price silently labelled BYN would corrupt the estimate.
* Every query is cached in SQLite, so a repeated tender does not pay for the
  same search twice.
* A permission error (no billing account, wrong role) disables the client for
  the rest of the run instead of hammering the API for every position.
"""

from __future__ import annotations

import base64
import binascii
import logging
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Protocol
from urllib.parse import urlsplit

import requests

from .price_web import PriceQuote, RobotsGate, extract_quotes, relevant

log = logging.getLogger(__name__)

SEARCH_ENDPOINT = "https://searchapi.api.cloud.yandex.net/v2/web/search"
PERMISSION_CODES = {401, 403}


class SearchError(RuntimeError):
    """A search request failed; the message is safe to show to the operator."""


@dataclass(frozen=True)
class SearchResult:
    title: str
    url: str
    snippet: str


class SearchClient(Protocol):
    name: str

    @property
    def enabled(self) -> bool: ...

    def search(self, query: str, *, groups: int | None = None) -> list[SearchResult]: ...


def _xml_text(element: ET.Element | None) -> str:
    """Text of an element including ``hlword`` children."""
    if element is None:
        return ""
    return re.sub(r"\s+", " ", "".join(element.itertext())).strip()


def parse_search_response(payload: dict) -> list[SearchResult]:
    """Decode ``rawData`` (base64 XML) into a list of results."""
    raw = payload.get("rawData") if isinstance(payload, dict) else None
    if not raw:
        raise SearchError("Яндекс не вернул выдачу (нет поля rawData)")
    try:
        xml = base64.b64decode(str(raw) + "=" * (-len(str(raw)) % 4))
    except (binascii.Error, ValueError) as exc:
        raise SearchError(f"Выдача Яндекса не декодируется: {exc}") from exc
    try:
        root = ET.fromstring(xml)
    except ET.ParseError as exc:
        raise SearchError(f"Выдача Яндекса не разбирается как XML: {exc}") from exc

    error = root if root.tag == "error" else root.find(".//response/error")
    if error is not None:
        code = error.get("code") or "?"
        text = _xml_text(error) or "без описания"
        raise SearchError(f"Яндекс вернул ошибку {code}: {text}")

    results: list[SearchResult] = []
    for doc in root.findall(".//results/grouping/group/doc"):
        url = _xml_text(doc.find("url"))
        if not url:
            continue
        results.append(
            SearchResult(
                title=_xml_text(doc.find("title")),
                url=url,
                snippet=_xml_text(doc.find("passages/passage")),
            )
        )
    return results


def build_query(name: str, unit: str = "") -> str:
    """Search phrase for a line item: «щебень 5-20 цена за м3 Беларусь»."""
    text = re.sub(r"\s+", " ", str(name or "")).strip(" .,;:-")
    if unit:
        return f"{text} цена за {unit} Беларусь"
    return f"{text} цена Беларусь"


PACK_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*(кг|г|л|мл)\b", re.IGNORECASE)


def parse_pack(text: str) -> tuple[float, str] | None:
    """First pack size in a name: «мешок 50 кг» → (50.0, 'кг')."""
    match = PACK_RE.search(str(text or ""))
    if not match:
        return None
    try:
        value = float(match.group(1).replace(",", "."))
    except ValueError:
        return None
    if value <= 0:
        return None
    return value, match.group(2).lower()


def rescale_to_pack(quote: PriceQuote, query_pack: tuple[float, str]) -> PriceQuote:
    """Bring a 25 kg bag to the 50 kg the tender asks for."""
    pack = parse_pack(quote.name)
    if not pack or pack[1] != query_pack[1] or pack[0] == query_pack[0]:
        return quote
    price = quote.price * query_pack[0] / pack[0]
    if price <= 0:
        return quote
    return replace(
        quote,
        price=round(price, 2),
        name=f"{quote.name} (пересчёт с {pack[0]:g} {pack[1]})",
    )


def _host(url: str) -> str:
    return urlsplit(url or "").netloc.lower()


def _site(url: str) -> str:
    """Registrable-ish site: pinsk.deal.by and deal.by are the same shop."""
    parts = _host(url).split(".")
    return ".".join(parts[-2:]) if len(parts) >= 2 else _host(url)


def is_belarusian(url: str) -> bool:
    host = _host(url)
    return host.endswith(".by") or host == "by"


def _norm(value: str) -> str:
    text = str(value or "").lower().replace("ё", "е")
    text = re.sub(r"[^0-9a-zа-я]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


@dataclass
class YandexSearchClient:
    api_key: str
    folder_id: str
    endpoint: str = SEARCH_ENDPOINT
    timeout: float = 30.0
    groups_on_page: int = 10
    name: str = "Яндекс"
    session: requests.Session | None = None
    disabled_reason: str = field(default="", init=False)
    _disabled: bool = field(default=False, init=False, repr=False)

    def __post_init__(self) -> None:
        if self.session is None:
            self.session = requests.Session()
        self.api_key = str(self.api_key or "").strip()
        self.folder_id = str(self.folder_id or "").strip()

    @property
    def enabled(self) -> bool:
        return bool(self.api_key and self.folder_id) and not self._disabled

    def search(self, query: str, *, groups: int | None = None) -> list[SearchResult]:
        if not self.api_key or not self.folder_id:
            raise SearchError(
                "не заданы YANDEX_SEARCH_API_KEY / YANDEX_SEARCH_FOLDER_ID"
            )
        if self._disabled:
            raise SearchError(self.disabled_reason or "поиск отключён")
        body = {
            "query": {
                "searchType": "SEARCH_TYPE_RU",
                "queryText": query,
                "familyMode": "FAMILY_MODE_MODERATE",
                "page": "0",
                "fixTypoMode": "FIX_TYPO_MODE_ON",
            },
            "sortSpec": {
                "sortMode": "SORT_MODE_BY_RELEVANCE",
                "sortOrder": "SORT_ORDER_DESC",
            },
            "groupSpec": {
                "groupsOnPage": str(groups or self.groups_on_page),
                "groupMode": "GROUP_MODE_DEEP",
                "docsInGroup": "1",
            },
            "maxPassages": "3",
            "l10n": "LOCALIZATION_RU",
            "folderId": self.folder_id,
            "responseFormat": "FORMAT_XML",
        }
        assert self.session is not None
        try:
            response = self.session.post(
                self.endpoint,
                json=body,
                headers={
                    "Authorization": f"Api-Key {self.api_key}",
                    "Content-Type": "application/json",
                },
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise SearchError(f"сеть: {exc}") from exc

        if response.status_code != 200:
            message = _http_error_message(response)
            if response.status_code in PERMISSION_CODES:
                # No billing account, missing role or a key without the
                # yc.search-api.execute scope: retrying every position is
                # pointless and costs time, so fail once per run.
                self._disabled = True
                self.disabled_reason = (
                    f"поиск недоступен: HTTP {response.status_code} — {message}"
                )
                log.warning(
                    "Yandex Search API: HTTP %s — %s. Поиск цен отключён до "
                    "следующего запуска.",
                    response.status_code,
                    message,
                )
            raise SearchError(f"HTTP {response.status_code}: {message}")
        try:
            payload = response.json()
        except ValueError as exc:
            raise SearchError("ответ поиска — не JSON") from exc
        return parse_search_response(payload)


@dataclass
class SerpApiClient:
    """Free SerpApi plan: 250 Google searches a month, no card.

    The result shape is Google's, and Google indexes Belarusian shops much
    better than a small local crawler would.
    """

    api_key: str
    endpoint: str = "https://serpapi.com/search.json"
    timeout: float = 30.0
    num: int = 10
    gl: str = "by"
    hl: str = "ru"
    name: str = "SerpApi"
    session: requests.Session | None = None
    disabled_reason: str = field(default="", init=False)
    _disabled: bool = field(default=False, init=False, repr=False)

    def __post_init__(self) -> None:
        if self.session is None:
            self.session = requests.Session()
        self.api_key = str(self.api_key or "").strip()

    @property
    def enabled(self) -> bool:
        return bool(self.api_key) and not self._disabled

    def search(self, query: str, *, groups: int | None = None) -> list[SearchResult]:
        if not self.api_key:
            raise SearchError("не задан SERPAPI_KEY")
        if self._disabled:
            raise SearchError(self.disabled_reason or "поиск отключён")
        assert self.session is not None
        params = {
            "engine": "google",
            "q": query,
            "gl": self.gl,
            "hl": self.hl,
            "num": str(groups or self.num),
            "api_key": self.api_key,
        }
        try:
            response = self.session.get(
                self.endpoint, params=params, timeout=self.timeout
            )
        except requests.RequestException as exc:
            raise SearchError(f"сеть: {type(exc).__name__}") from exc

        try:
            data = response.json()
        except ValueError as exc:
            raise SearchError("ответ SerpApi — не JSON") from exc

        if response.status_code != 200 or (
            isinstance(data, dict) and data.get("error")
        ):
            message = ""
            if isinstance(data, dict):
                message = str(data.get("error") or "")
            message = message or (response.text or "").strip()[:300] or "пустой ответ"
            if response.status_code in PERMISSION_CODES or response.status_code == 429:
                self._disabled = True
                self.disabled_reason = (
                    f"поиск недоступен: HTTP {response.status_code} — {message}"
                )
                log.warning(
                    "SerpApi: HTTP %s — %s. Поиск цен отключён до следующего "
                    "запуска.",
                    response.status_code,
                    message,
                )
            raise SearchError(f"HTTP {response.status_code}: {message}")

        results: list[SearchResult] = []
        rows = data.get("organic_results") if isinstance(data, dict) else None
        for item in rows if isinstance(rows, list) else []:
            if not isinstance(item, dict):
                continue
            link = str(item.get("link") or "").strip()
            if not link:
                continue
            results.append(
                SearchResult(
                    title=str(item.get("title") or "").strip(),
                    url=link,
                    snippet=str(item.get("snippet") or "").strip(),
                )
            )
        return results


@dataclass
class SerperClient:
    """Serper.dev: 2 500 free Google queries on signup, no card or phone."""

    api_key: str
    endpoint: str = "https://google.serper.dev/search"
    timeout: float = 30.0
    num: int = 10
    gl: str = "by"
    hl: str = "ru"
    session: requests.Session | None = None
    name: str = "Serper"
    disabled_reason: str = field(default="", init=False)
    _disabled: bool = field(default=False, init=False, repr=False)

    def __post_init__(self) -> None:
        if self.session is None:
            self.session = requests.Session()
        self.api_key = str(self.api_key or "").strip()

    @property
    def enabled(self) -> bool:
        return bool(self.api_key) and not self._disabled

    def search(self, query: str, *, groups: int | None = None) -> list[SearchResult]:
        if not self.api_key:
            raise SearchError("не задан SERPER_API_KEY")
        if self._disabled:
            raise SearchError(self.disabled_reason or "поиск отключён")
        assert self.session is not None
        try:
            response = self.session.post(
                self.endpoint,
                json={
                    "q": query,
                    "gl": self.gl,
                    "hl": self.hl,
                    "num": groups or self.num,
                },
                headers={
                    "X-API-KEY": self.api_key,
                    "Content-Type": "application/json",
                },
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise SearchError(f"сеть: {type(exc).__name__}") from exc

        try:
            data = response.json()
        except ValueError as exc:
            raise SearchError("ответ Serper — не JSON") from exc

        if response.status_code != 200:
            message = ""
            if isinstance(data, dict):
                message = str(
                    data.get("message") or data.get("error") or ""
                )
            message = message or (response.text or "").strip()[:300] or "пустой ответ"
            if response.status_code in PERMISSION_CODES or response.status_code == 429:
                self._disabled = True
                self.disabled_reason = (
                    f"поиск недоступен: HTTP {response.status_code} — {message}"
                )
                log.warning(
                    "Serper: HTTP %s — %s. Поиск цен отключён до следующего "
                    "запуска.",
                    response.status_code,
                    message,
                )
            raise SearchError(f"HTTP {response.status_code}: {message}")

        results: list[SearchResult] = []
        rows = data.get("organic") if isinstance(data, dict) else None
        for item in rows if isinstance(rows, list) else []:
            if not isinstance(item, dict):
                continue
            link = str(item.get("link") or "").strip()
            if not link:
                continue
            results.append(
                SearchResult(
                    title=str(item.get("title") or "").strip(),
                    url=link,
                    snippet=str(item.get("snippet") or "").strip(),
                )
            )
        return results


@dataclass
class FallbackSearchClient:
    """Try providers in order; a failed one is skipped for the rest of the run."""

    clients: list
    disabled_reason: str = field(default="", init=False)

    @property
    def enabled(self) -> bool:
        return any(client.enabled for client in self.clients)

    @property
    def name(self) -> str:
        return "→".join(client.name for client in self.clients if client.enabled)

    def search(self, query: str, *, groups: int | None = None) -> list[SearchResult]:
        errors: list[str] = []
        for client in self.clients:
            if not client.enabled:
                continue
            try:
                return client.search(query, groups=groups)
            except SearchError as exc:
                errors.append(str(exc))
                continue
        self.disabled_reason = "; ".join(errors[-2:]) or "поиск недоступен"
        raise SearchError(self.disabled_reason)


def build_search_client(config: object) -> object | None:
    """Pick search providers; ``auto`` = Yandex first, then SerpApi."""
    provider = str(getattr(config, "search_provider", "auto") or "auto").lower()
    timeout = float(getattr(config, "search_web_timeout", 30.0))
    clients: list = []
    if provider in {"auto", "yandex"}:
        clients.append(
            YandexSearchClient(
                getattr(config, "yandex_search_api_key", ""),
                getattr(config, "yandex_search_folder_id", ""),
                timeout=timeout,
            )
        )
    if provider in {"auto", "serper"}:
        clients.append(
            SerperClient(getattr(config, "serper_api_key", ""), timeout=timeout)
        )
    if provider in {"auto", "serpapi"}:
        clients.append(
            SerpApiClient(getattr(config, "serpapi_key", ""), timeout=timeout)
        )
    clients = [client for client in clients if client.enabled]
    if not clients:
        return None
    if len(clients) == 1:
        return clients[0]
    return FallbackSearchClient(clients)


def _http_error_message(response: requests.Response) -> str:
    """Pull the human-readable message out of a Yandex error body."""
    try:
        data = response.json()
    except ValueError:
        text = (response.text or "").strip()
        return text[:300] or "пустой ответ"
    if isinstance(data, dict):
        message = data.get("message") or data.get("error")
        if isinstance(message, dict):
            message = message.get("message")
        if message:
            return str(message)[:400]
    return str(data)[:300]


@dataclass
class SearchPriceService:
    """Search the web for a line item and return prices with their pages."""

    client: SearchClient
    db: object | None = None
    ttl_hours: float = 168.0
    max_results: int = 3
    session: requests.Session | None = None
    _gate: RobotsGate | None = field(default=None, init=False, repr=False)
    _rows: dict[str, list[dict]] = field(default_factory=dict, init=False, repr=False)

    def __post_init__(self) -> None:
        if self.session is None:
            self.session = requests.Session()
        self.session.headers.setdefault(
            "User-Agent", "tender-bot/1.0 (+local price lookup; respects robots.txt)"
        )
        self._gate = RobotsGate(self.session)

    @property
    def enabled(self) -> bool:
        return self.client.enabled

    def _fresh(self, fetched_at: str) -> bool:
        if not fetched_at:
            return False
        try:
            age = datetime.now() - datetime.fromisoformat(fetched_at)
        except ValueError:
            return False
        return age.total_seconds() < self.ttl_hours * 3600

    def _cached(self, key: str) -> list[dict] | None:
        row = self._rows.get(key)
        if row is not None:
            return row
        if self.db is None:
            return None
        rows, fetched_at = self.db.search_cache_get(key)
        if rows is None or not self._fresh(fetched_at):
            return None
        self._rows[key] = rows
        return rows

    def _store(self, key: str, query: str, rows: list[dict]) -> None:
        self._rows[key] = rows
        if self.db is not None:
            self.db.search_cache_put(key, query, rows)

    def _fetch(self, url: str) -> str | None:
        assert self._gate is not None and self.session is not None
        if not self._gate.allowed(url):
            log.info("Поиск цен: robots.txt запрещает %s", url)
            return None
        try:
            response = self.session.get(url, timeout=25)
        except requests.RequestException as exc:
            log.info("Поиск цен: не открылась %s (%s)", url, exc)
            return None
        if response.status_code != 200:
            log.info("Поиск цен: HTTP %s на %s", response.status_code, url)
            return None
        return response.text

    def _lookup(self, query: str, unit: str) -> list[dict]:
        results = self.client.search(build_query(query, unit))
        belarusian = [result for result in results if is_belarusian(result.url)]
        if not belarusian:
            log.info("Поиск цен «%s»: белорусских сайтов не найдено", query)
            return []
        rows: list[dict] = []
        for result in belarusian[: max(1, self.max_results)]:
            html = self._fetch(result.url)
            if html is None:
                continue
            host = _host(result.url)
            for quote in extract_quotes(html, url=result.url, source=host):
                if not relevant(query, quote.name):
                    continue
                rows.append(
                    {
                        "name": quote.name,
                        "price": quote.price,
                        "unit": quote.unit,
                        "currency": quote.currency,
                        "url": quote.url,
                        "source": host,
                        "fetched_at": quote.fetched_at,
                    }
                )
        log.info(
            "Поиск цен «%s»: просмотрено страниц %d, цен %d",
            query,
            min(len(belarusian), self.max_results),
            len(rows),
        )
        return rows

    def search(self, query: str, *, unit: str = "", limit: int = 8) -> list[PriceQuote]:
        key = _norm(query)
        if not key:
            return []
        rows = self._cached(key)
        if rows is None:
            try:
                rows = self._lookup(query, unit)
            except SearchError as exc:
                log.warning("Поиск цен «%s»: %s", query, exc)
                return []
            self._store(key, query, rows)

        quotes: list[PriceQuote] = []
        for row in rows:
            try:
                price = float(row.get("price") or 0)
            except (TypeError, ValueError):
                continue
            if price <= 0:
                continue
            quotes.append(
                PriceQuote(
                    name=str(row.get("name") or ""),
                    price=price,
                    unit=str(row.get("unit") or ""),
                    currency=str(row.get("currency") or "BYN"),
                    url=str(row.get("url") or ""),
                    source=str(row.get("source") or ""),
                    fetched_at=str(row.get("fetched_at") or ""),
                )
            )
        filtered = [
            quote
            for quote in quotes
            if relevant(query, quote.name)
            and (not unit or not quote.unit or quote.unit == unit)
        ]
        filtered.sort(key=lambda quote: quote.price)
        query_pack = parse_pack(query)
        if query_pack:
            filtered = [rescale_to_pack(quote, query_pack) for quote in filtered]

        # One shop can publish a dozen variants of the same product and drag
        # the median anywhere. Keep one representative per site and require
        # at least two sites before a searched price is trusted.
        by_site: dict[str, list[PriceQuote]] = {}
        for quote in filtered:
            by_site.setdefault(_site(quote.url), []).append(quote)
        if len(by_site) < 2:
            log.info(
                "Поиск цен «%s»: цена есть только на одном сайте (%s) — "
                "не используем, нужна проверка",
                query,
                ", ".join(by_site) or "нет",
            )
            return []
        representatives: list[PriceQuote] = []
        for host_quotes in by_site.values():
            # Median of the distinct prices on that page: duplicates from
            # several parsers must not shift the shop's own figure.
            prices = sorted({round(quote.price, 2) for quote in host_quotes})
            middle = len(prices) // 2
            center = (
                prices[middle]
                if len(prices) % 2
                else (prices[middle - 1] + prices[middle]) / 2.0
            )
            nearest = min(host_quotes, key=lambda q: abs(q.price - center))
            representatives.append(replace(nearest, price=round(center, 2)))
        representatives.sort(key=lambda quote: quote.price)
        return representatives[:limit]
