"""Web price lookup for the estimator agent.

Design notes:

* We never guess a URL: the operator lists supplier pages in
  ``config/price_sources.json`` (category pages, price lists — not search URLs).
* ``robots.txt`` is fetched and honoured per host. A disallowed path is skipped
  with a warning, never bypassed.
* Extraction is structural: JSON-LD ``Product`` first (stable), then HTML tables,
  then plain "name ... price" lines.
* Parsed rows are cached in SQLite, so a daily pass does not hammer the sites.
"""

from __future__ import annotations

import json
import logging
import re
import time
import urllib.robotparser
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from urllib.parse import quote as url_quote
from urllib.parse import urljoin, urlsplit

import requests

from ..textutils import now_iso

log = logging.getLogger(__name__)

USER_AGENT = "tender-bot/1.0 (+local price lookup; respects robots.txt)"
# A price must be a standalone number: the lookbehind stops «м3» or «B22,5»
# from being glued to the following amount.
PRICE_RE = re.compile(
    r"(?<!\w)(\d{1,3}(?:[ \u00a0]\d{3})*(?:[.,]\d{1,2})?|\d+(?:[.,]\d{1,2})?)"
    r"\s*(?:руб|BYN|р\.|бр\.|р(?![а-яё]))",
    re.IGNORECASE,
)

UNIT_PATTERNS = (
    (r"м\s*[3³](?!\d)|куб", "м3"),
    (r"м\s*[2²](?!\d)|кв\.?\s*м", "м2"),
    (r"тонн|т\.|(?:^|\s)т(?:\s|$)", "т"),
    (r"кг", "кг"),
    (r"мешок|меш\.|уп\.", "меш"),
    (r"м\.?\s*п\.|пог\.?\s*м", "м.п."),
    (r"шт", "шт"),
    (r"рейс", "рейс"),
    (r"смена", "смена"),
    (r"(?:^|\s)л(?:\s|$)|литр", "л"),
    (r"мл", "мл"),
)


PACK_SIZE_RE = re.compile(r"\d+(?:[.,]\d+)?\s*(?:кг|г|мл|л)\b", re.IGNORECASE)


def infer_unit(text: str) -> str:
    low = (text or "").lower()
    for pattern, unit in UNIT_PATTERNS:
        if re.search(pattern, low):
            # «Стяжка 30 кг» — цена за упаковку, а не за килограмм: иначе
            # смета в килограммах занизит стоимость в 30 раз.
            if unit in {"кг", "г", "л", "мл"} and PACK_SIZE_RE.search(low):
                return "уп"
            return unit
    return ""


def parse_price(text: str) -> float | None:
    match = PRICE_RE.search(text or "")
    if not match:
        return None
    raw = match.group(1).replace(" ", "").replace("\u00a0", "").replace(",", ".")
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if value > 0 else None


def parse_amount(value: str) -> float | None:
    """Parse a price cell: «18 руб.», «18,50» or a bare «18»."""
    price = parse_price(value)
    if price is not None:
        return price
    text = re.sub(r"[\s\u00a0]", "", str(value or "")).replace(",", ".")
    if re.fullmatch(r"\d+(?:\.\d{1,2})?", text):
        number = float(text)
        return number if number > 0 else None
    return None


def _normalize_currency(value: str) -> str:
    code = str(value or "BYN").strip().upper()
    return "BYN" if code in {"BYR", "BYN", "БЕЛ.РУБ", "БЕЛ РУБ"} else code


def _quote_key(name: str, price: float) -> tuple[str, float]:
    text = re.sub(r"\(id#[^)]*\)", "", str(name or "").lower())
    text = re.sub(r"[^0-9a-zа-яё]+", " ", text).strip()
    return text[:60], round(float(price), 2)


def _quote_key_full(quote: "PriceQuote") -> tuple[str, float]:
    return _quote_key(quote.name, quote.price)


@dataclass(frozen=True)
class PriceQuote:
    name: str
    price: float
    unit: str
    currency: str
    url: str
    source: str
    fetched_at: str


def parse_jsonld_products(html: str, *, url: str, source: str) -> list[PriceQuote]:
    quotes: list[PriceQuote] = []
    for block in re.findall(
        r'<script[^>]*application/ld\+json[^>]*>(.*?)</script>', html, re.S
    ):
        try:
            data = json.loads(block)
        except ValueError:
            continue
        items = data if isinstance(data, list) else [data]
        for item in items:
            if not isinstance(item, dict) or item.get("@type") != "Product":
                continue
            name = str(item.get("name") or "").strip()
            offers = item.get("offers") or {}
            if isinstance(offers, list):
                offers = offers[0] if offers else {}
            if not isinstance(offers, dict):
                continue
            price = parse_amount(str(offers.get("price") or ""))
            if not name or price is None:
                continue
            quotes.append(
                PriceQuote(
                    name=name,
                    price=price,
                    unit=infer_unit(name),
                    currency=_normalize_currency(
                        str(offers.get("priceCurrency") or "BYN")
                    ),
                    url=str(item.get("url") or url),
                    source=source,
                    fetched_at=now_iso(),
                )
            )
    return quotes


def parse_tables(html: str, *, url: str, source: str) -> list[PriceQuote]:
    quotes: list[PriceQuote] = []
    for table in re.findall(r"(?is)<table.*?</table>", html):
        for row in re.findall(r"(?is)<tr.*?</tr>", table):
            cells = [
                re.sub(r"\s+", " ", re.sub(r"(?s)<[^>]+>", " ", cell)).strip()
                for cell in re.findall(r"(?is)<t[dh][^>]*>(.*?)</t[dh]>", row)
            ]
            if len(cells) < 2:
                continue
            name = cells[0]
            if len(name) < 4:
                continue
            for cell in cells[1:]:
                price = parse_amount(cell)
                if price is not None:
                    quotes.append(
                        PriceQuote(
                            name=name[:160],
                            price=price,
                            unit=infer_unit(name) or infer_unit(cell),
                            currency="BYN",
                            url=url,
                            source=source,
                            fetched_at=now_iso(),
                        )
                    )
                    break
    return quotes


def parse_lines(html: str, *, url: str, source: str) -> list[PriceQuote]:
    text = re.sub(r"(?is)<(script|style).*?</\1>", " ", html)
    text = re.sub(r"(?s)<[^>]+>", "\n", text)
    lines = [re.sub(r"\s+", " ", line).strip() for line in text.splitlines()]
    quotes: list[PriceQuote] = []
    for line in lines:
        if len(line) < 8 or len(line) > 300:
            continue
        price = parse_price(line)
        if price is None:
            continue
        name = PRICE_RE.split(line, maxsplit=1)[0].strip(" .;:—-")
        if len(name) < 4:
            continue
        quotes.append(
            PriceQuote(
                name=name[:160],
                price=price,
                unit=infer_unit(line),
                currency="BYN",
                url=url,
                source=source,
                fetched_at=now_iso(),
            )
        )
    return quotes


UNIT_SUFFIX_RE = re.compile(
    r"руб\.?\s*/\s*(м3|м³|м2|м²|шт|т\.?|кг|л|м\.?\s*п\.?|пог\.?\s*м|уп)",
    re.IGNORECASE,
)
SUFFIX_UNITS = {
    "м3": "м3",
    "м³": "м3",
    "м2": "м2",
    "м²": "м2",
    "шт": "шт",
    "т": "т",
    "т.": "т",
    "кг": "кг",
    "л": "л",
    "м.п.": "м.п.",
    "м. п.": "м.п.",
    "мп": "м.п.",
    "пог.м": "м.п.",
    "уп": "уп",
}


def unit_from_price_text(text: str) -> str:
    match = UNIT_SUFFIX_RE.search(text or "")
    if not match:
        return ""
    return SUFFIX_UNITS.get(match.group(1).lower().replace(" ", ""), "")


def parse_product_page(html: str, *, url: str, source: str) -> list[PriceQuote]:
    """One product per page: name from H1, price from the block right after it.

    Catalogue pages list related products too, so the loose parser would pick
    their prices. For sitemap-driven sources we keep only the main product.
    """
    heading = re.search(r"(?is)<h1[^>]*>(.*?)</h1>", html)
    if not heading:
        return []
    name = re.sub(r"(?s)<[^>]+>", " ", heading.group(1))
    name = re.sub(r"\s+", " ", name).strip()[:160]
    if len(name) < 4:
        return []
    block = html[heading.end() : heading.end() + 8000]
    text = re.sub(r"(?is)<(script|style).*?</\1>", " ", block)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text)
    match = PRICE_RE.search(text)
    if not match:
        return []
    price = parse_price(match.group(0))
    if price is None:
        return []
    tail = text[match.end() : match.end() + 40]
    unit = unit_from_price_text(match.group(0) + tail) or infer_unit(name)
    return [
        PriceQuote(
            name=name,
            price=price,
            unit=unit,
            currency="BYN",
            url=url,
            source=source,
            fetched_at=now_iso(),
        )
    ]


def parse_loose(html: str, *, url: str, source: str) -> list[PriceQuote]:
    """Last-resort parser for minified markups (classifieds, JS pages).

    We drop tags, then take the text right before every price as the name.
    """
    text = re.sub(r"(?is)<(script|style).*?</\1>", " ", html)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    quotes: list[PriceQuote] = []
    for match in PRICE_RE.finditer(text):
        start = match.start()
        before = text[max(0, start - 140) : start].strip(" ,.;:—-")
        name = before[-100:]
        # a name must contain letters, not just numbers and dashes
        letters = sum(1 for ch in name if ch.isalpha())
        if letters < 4:
            continue
        price = parse_price(match.group(0))
        if price is None:
            continue
        quotes.append(
            PriceQuote(
                name=name,
                price=price,
                unit=infer_unit(name),
                currency="BYN",
                url=url,
                source=source,
                fetched_at=now_iso(),
            )
        )
    return quotes


def extract_quotes(html: str, *, url: str, source: str) -> list[PriceQuote]:
    quotes: list[PriceQuote] = []
    quotes.extend(parse_jsonld_products(html, url=url, source=source))
    quotes.extend(parse_tables(html, url=url, source=source))
    quotes.extend(parse_lines(html, url=url, source=source))
    # Loose parsing is noisy but catches minified/JS-heavy pages; relevance
    # filtering happens later, when a specific material is requested.
    quotes.extend(parse_loose(html, url=url, source=source))
    unique: dict[tuple[str, float], PriceQuote] = {}
    for quote in quotes:
        unique[(quote.name, quote.price)] = quote
    return list(unique.values())


class RobotsGate:
    """Caches robots.txt decisions per host."""

    def __init__(self, session: requests.Session):
        self.session = session
        self._parsers: dict[str, urllib.robotparser.RobotFileParser | None] = {}

    def allowed(self, url: str) -> bool:
        parts = urlsplit(url)
        host = f"{parts.scheme}://{parts.netloc}"
        if host not in self._parsers:
            parser = urllib.robotparser.RobotFileParser()
            try:
                response = self.session.get(host + "/robots.txt", timeout=15)
                if response.status_code == 200:
                    parser.parse(response.text.splitlines())
                else:
                    parser.parse([])
            except requests.RequestException:
                parser.parse([])
            self._parsers[host] = parser
        parser = self._parsers[host]
        return True if parser is None else parser.can_fetch(USER_AGENT, url)


@dataclass
class SupplierSource:
    name: str
    url: str
    enabled: bool = True
    # Crawl allowed catalogue pages linked from ``url`` (never /search).
    discover: bool = False
    max_pages: int = 30
    link_prefixes: tuple[str, ...] = ("/g",)
    # Optional on-demand search endpoint, with {query} placeholder.
    search_url: str = ""
    # Optional sitemap URL; only pages matching ``keywords`` are fetched.
    sitemap: str = ""
    keywords: tuple[str, ...] = ()


def load_sources(path: Path | None) -> tuple[list[SupplierSource], float]:
    """Read config/price_sources.json; missing file means no web lookups."""
    if path is None or not Path(path).exists():
        return [], 3.0
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        log.warning("Не удалось прочитать источники цен %s: %s", path, exc)
        return [], 3.0
    interval = float(data.get("min_interval_seconds") or 3.0)
    sources: list[SupplierSource] = []
    for raw in data.get("sources") or []:
        if not isinstance(raw, dict):
            continue
        url = str(raw.get("url") or "").strip()
        if not url:
            continue
        sources.append(
            SupplierSource(
                name=str(raw.get("name") or urlsplit(url).netloc),
                url=url,
                enabled=bool(raw.get("enabled", True)),
                discover=bool(raw.get("discover", False)),
                max_pages=int(raw.get("max_pages") or 30),
                link_prefixes=tuple(
                    str(item)
                    for item in (raw.get("link_prefixes") or ("/g",))
                ),
                search_url=str(raw.get("search_url") or ""),
                sitemap=str(raw.get("sitemap") or ""),
                keywords=tuple(str(item) for item in (raw.get("keywords") or ())),
            )
        )
    return sources, interval


STOPWORDS = {"для", "или", "под", "над", "при", "без", "типа", "марки", "вида"}
OFFTOPIC = (
    "станок",
    "шина",
    "аккумулятор",
    "ноутбук",
    "принтер",
    "клей",
    "краска",
    "насос",
    "котёл",
    "котел",
    "мебель",
    "игрушка",
)


def _norm(value: str) -> str:
    text = str(value or "").lower().replace("ё", "е")
    text = re.sub(r"[^0-9a-zа-я]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _tokens(value: str) -> list[str]:
    return [t for t in _norm(value).split() if len(t) >= 4 and t not in STOPWORDS]


def relevant(query: str, name: str) -> bool:
    query_tokens = _tokens(query)
    if not query_tokens:
        return False
    name_norm = _norm(name)
    hits = sum(1 for token in query_tokens if token in name_norm)
    if hits < max(1, (len(query_tokens) + 1) // 2):
        return False
    for word in OFFTOPIC:
        if word in name_norm and word not in _norm(query):
            return False
    return True


@dataclass
class WebPriceService:
    """Fetches configured supplier pages, caches rows and matches queries."""

    sources: list[SupplierSource]
    db: object | None = None
    min_interval: float = 3.0
    ttl_hours: float = 24.0
    session: requests.Session | None = None
    _gate: RobotsGate | None = field(default=None, init=False, repr=False)
    _memory: list[PriceQuote] = field(default_factory=list, init=False, repr=False)
    _queries: dict[tuple[str, str], list[PriceQuote]] = field(
        default_factory=dict, init=False, repr=False
    )

    def __post_init__(self) -> None:
        if self.session is None:
            self.session = requests.Session()
        self.session.headers.setdefault("User-Agent", USER_AGENT)
        self._gate = RobotsGate(self.session)

    @property
    def enabled(self) -> bool:
        return any(source.enabled for source in self.sources)

    def _is_fresh(self, source: SupplierSource) -> bool:
        if self.db is None:
            return False
        fetched = self.db.price_cache_fetched_at(source.name)
        if not fetched:
            return False
        try:
            age = datetime.now() - datetime.fromisoformat(fetched)
        except ValueError:
            return False
        return age.total_seconds() < self.ttl_hours * 3600

    def _fetch(self, url: str) -> str | None:
        """Fetch a URL if robots.txt allows it; never bypasses a ban."""
        assert self._gate is not None and self.session is not None
        if not self._gate.allowed(url):
            log.warning("robots.txt запрещает %s — пропущено", url)
            return None
        try:
            response = self.session.get(url, timeout=25)
        except requests.RequestException as exc:
            log.warning("Не удалось получить %s: %s", url, exc)
            return None
        if response.status_code != 200:
            log.warning("Источник цен: HTTP %s на %s", response.status_code, url)
            return None
        text = response.text
        time.sleep(max(0.0, self.min_interval))
        return text

    def _collect_sitemap(self, source: SupplierSource) -> list[PriceQuote]:
        """Index a slice of a catalogue sitemap, filtered by material keywords."""
        assert self._gate is not None
        if not self._gate.allowed(source.sitemap):
            log.warning(
                "robots.txt запрещает sitemap %s — источник пропущен", source.sitemap
            )
            return []
        xml = self._fetch(source.sitemap)
        if xml is None:
            return []
        urls = re.findall(r"<loc>([^<]+)</loc>", xml)
        if source.keywords:
            urls = [
                url
                for url in urls
                if any(keyword in url.lower() for keyword in source.keywords)
            ]
        urls = urls[: max(1, source.max_pages)]
        log.info(
            "Источник «%s»: sitemap дал %d подходящих страниц", source.name, len(urls)
        )
        quotes: list[PriceQuote] = []
        for url in urls:
            html = self._fetch(url)
            if html is None:
                continue
            page_quotes = parse_product_page(html, url=url, source=source.name)
            if not page_quotes:
                page_quotes = extract_quotes(html, url=url, source=source.name)
            quotes.extend(page_quotes)
        unique: dict[tuple[str, float], PriceQuote] = {}
        for quote in quotes:
            unique[_quote_key_full(quote)] = quote
        return list(unique.values())

    def _collect(self, source: SupplierSource) -> list[PriceQuote]:
        if source.sitemap:
            return self._collect_sitemap(source)
        if not source.discover:
            html = self._fetch(source.url)
            if html is None:
                return []
            return extract_quotes(html, url=source.url, source=source.name)

        # Descend through catalogue pages of the same host. Only paths allowed
        # by robots.txt and matching ``link_prefixes`` are visited.
        host = urlsplit(source.url).netloc
        queue: list[str] = [source.url]
        seen: set[str] = set()
        quotes: list[PriceQuote] = []
        while queue and len(seen) < max(1, source.max_pages):
            url = queue.pop(0)
            if url in seen:
                continue
            seen.add(url)
            html = self._fetch(url)
            if html is None:
                continue
            quotes.extend(extract_quotes(html, url=url, source=source.name))
            for link in re.findall(r'href="([^"]+)"', html):
                absolute = urljoin(source.url, link).split("#")[0]
                parts = urlsplit(absolute)
                if parts.netloc != host:
                    continue
                if not any(
                    parts.path.startswith(prefix)
                    for prefix in source.link_prefixes
                ):
                    continue
                if absolute not in seen and absolute not in queue:
                    queue.append(absolute)

        unique: dict[tuple[str, float], PriceQuote] = {}
        for quote in quotes:
            unique[_quote_key_full(quote)] = quote
        log.info(
            "Источник «%s»: обойдено страниц %d, уникальных цен %d",
            source.name,
            len(seen),
            len(unique),
        )
        return list(unique.values())

    def refresh(self, *, force: bool = False) -> int:
        """Fetch every enabled source that is missing or stale."""
        fetched = 0
        assert self._gate is not None and self.session is not None
        if self.db is not None and self.sources:
            active = {
                source.name
                for source in self.sources
                if source.enabled and (source.discover or source.sitemap)
            }
            for name in {row["source"] for row in self.db.price_rows()} - active:
                log.info("Источник цен «%s» отключён — очищаю кэш", name)
                self.db.replace_price_rows(name, [])
        for source in self.sources:
            if not source.enabled:
                continue
            if source.search_url and not source.discover:
                # Search-only source: fetched on demand, not crawled upfront.
                continue
            if not force and self._is_fresh(source):
                continue
            if not self._gate.allowed(source.url):
                log.warning(
                    "robots.txt запрещает %s — источник «%s» пропущен",
                    source.url,
                    source.name,
                )
                continue
            quotes = self._collect(source)
            if not quotes:
                log.warning("Источник цен «%s»: цен не найдено", source.name)
                continue
            if self.db is not None:
                self.db.replace_price_rows(
                    source.name,
                    [
                        {
                            "name": q.name,
                            "price": q.price,
                            "unit": q.unit,
                            "currency": q.currency,
                            "url": q.url,
                            "fetched_at": q.fetched_at,
                        }
                        for q in quotes
                    ],
                )
            else:
                self._memory.extend(quotes)
            fetched += len(quotes)
            log.info(
                "Источник цен «%s»: %d позиций", source.name, len(quotes)
            )
        return fetched

    def rows(self) -> list[dict]:
        if self.db is not None:
            return self.db.price_rows()
        return [
            {
                "source": q.source,
                "name": q.name,
                "price": q.price,
                "unit": q.unit,
                "currency": q.currency,
                "url": q.url,
                "fetched_at": q.fetched_at,
            }
            for q in self._memory
        ]

    def _search_live(self, query: str) -> list[PriceQuote]:
        """Ask search-enabled sources right now (cached per query per run)."""
        found: list[PriceQuote] = []
        assert self.session is not None
        for source in self.sources:
            if not source.enabled or not source.search_url:
                continue
            key = (source.name, _norm(query))
            if key in self._queries:
                found.extend(self._queries[key])
                continue
            url = source.search_url.replace("{query}", url_quote(query, safe=""))
            html = self._fetch(url)
            if html is None:
                continue
            quotes = extract_quotes(html, url=url, source=source.name)
            log.info(
                "Поиск цен «%s»: %s → %d позиций", source.name, query, len(quotes)
            )
            self._queries[key] = quotes
            found.extend(quotes)
        return found

    def search(self, query: str, *, unit: str = "", limit: int = 8) -> list[PriceQuote]:
        self.refresh()
        candidates: list[PriceQuote] = []
        for row in self.rows():
            candidates.append(
                PriceQuote(
                    name=str(row.get("name") or ""),
                    price=float(row.get("price") or 0),
                    unit=str(row.get("unit") or ""),
                    currency=str(row.get("currency") or "BYN"),
                    url=str(row.get("url") or ""),
                    source=str(row.get("source") or ""),
                    fetched_at=str(row.get("fetched_at") or ""),
                )
            )
        candidates.extend(self._search_live(query))

        quotes: list[PriceQuote] = []
        for quote in candidates:
            if not relevant(query, quote.name):
                continue
            if unit and quote.unit and quote.unit != unit:
                continue
            quotes.append(quote)
        quotes.sort(key=lambda q: q.price)
        unique: dict[tuple[str, float], PriceQuote] = {}
        for quote in quotes:
            unique[_quote_key_full(quote)] = quote
        return list(unique.values())[:limit]


def median_price(quotes: list[PriceQuote], *, max_spread: float = 4.0) -> float | None:
    """Median price, or None when the sample mixes incomparable products."""
    prices = [q.price for q in quotes if q.price > 0]
    if not prices:
        return None
    prices.sort()
    if len(prices) > 2 and prices[-1] / prices[0] > max_spread:
        return None
    middle = len(prices) // 2
    if len(prices) % 2:
        return prices[middle]
    return round((prices[middle - 1] + prices[middle]) / 2, 2)
