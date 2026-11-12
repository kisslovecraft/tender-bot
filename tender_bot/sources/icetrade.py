"""icetrade.by source — mirror of goszakupki (same auction registry).

GET /search/auctions returns the auction list as an HTML table
(#auctions-list). Card pages at /tenders/all/view/<id> carry the full detail
plus a link to the goszakupki.by invite (/etrade/view/<id>) — that id lets us
store the tender under the same key goszakupki uses (zero-padded auc…) so the
two sources naturally deduplicate in the report.

Working rules (production, verified live):
- search is a GET (the POST form we must never touch is the login form);
- created_from/created_to filters work server-side (kept);
- region markers r[1..7]: r2 = Витебская область;
- cards are cached in the ``icetrade_cards`` table; we crawl by a watermark
  (max already-seen card_id) and never re-download known cards;
- Verification/403/empty → IceTradeError; the service alerts and skips the
  source for that cycle, goszakupki keeps running.
"""

from __future__ import annotations

import html as _html
import logging
import re
import threading
import time
from datetime import date

import requests

from ..models import Tender
from ..textutils import clean_text, parse_price

log = logging.getLogger(__name__)

SOURCE_NAME = "icetrade"
GZ_SOURCE_NAME = "goszakupki"

BASE = "https://icetrade.by"
LISTING_PATH = "/search/auctions"
CARD_PATH = "/tenders/all/view/{card_id}"

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/157.0.0.0 Safari/537.36 Edg/157.0.0.0"
)
HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "ru,en-US;q=0.9,en;q=0.8",
    "Cache-Control": "no-cache",
}

# Hard ceiling for listing pages per cycle (watermark normally stops earlier).
PAGE_CAP = 15

_DEFAULT_FILTERS = {
    "search_text": "",
    "search": "Найти",
    "zakup_type[1]": "1",
    "zakup_type[2]": "1",
    "auc_num": "",
    "okrb": "",
    "company_title": "",
    "establishment": "0",
    "request_end_from": "",
    "request_end_to": "",
    "r[1]": "1",
    "r[2]": "2",
    "r[3]": "3",
    "r[4]": "4",
    "r[5]": "5",
    "r[6]": "6",
    "r[7]": "7",
    "sort": "num:desc",
}

_RE_TOTAL = re.compile(r"Всего\s*[:]?\s*([\d\s]+)")
# Every row (odd/even) carries rel="<id>"; even rows have an extra "nxt" class.
_RE_ROW = re.compile(r'<tr[^>]*rel="(\d+)"[^>]*>(.*?)</tr>', re.S)
_RE_GZ_LINK = re.compile(r'href="https://goszakupki\.by/etrade/view/(\d+)"')
_RE_BLOCK = re.compile(r"заблокирован|Verification|Доступ к странице")

_request_lock = threading.Lock()


class IceTradeError(RuntimeError):
    """icetrade is unavailable (WAF block, Verification, HTTP error)."""


class IceTradeCollection:
    def __init__(
        self,
        pages: int = 0,
        listing_total: int = 0,
        listing_collected: int = 0,
        truncated: bool = False,
        capped: bool = False,
    ):
        self.pages = pages
        self.listing_total = listing_total
        self.listing_collected = listing_collected
        self.truncated = truncated
        self.capped = capped


class IceTradeSource:
    def __init__(self, config, db=None):
        self.config = config
        self._db = db
        self.session = requests.Session()
        self.session.headers.update(HEADERS)
        self.session.headers["User-Agent"] = UA
        try:
            import truststore

            truststore.inject_into_ssl()
        except Exception as exc:  # pragma: no cover
            log.warning("truststore недоступен: %s", exc)
        self.last_collection = IceTradeCollection()
        self.capped = False
        self._min_delay = max(0.0, min(getattr(config, "request_delay", 1.0), 5.0))
        if db is not None:
            db.init()  # гарантирует наличие таблиц (изначальная инициализация может идти позже)
            db.seed_icetrade_cards_from_tenders()

    # -- transport --------------------------------------------------------
    def _get(self, url: str) -> str:
        with _request_lock:
            time.sleep(self._min_delay + 2.5)
            try:
                response = self.session.get(
                    url, timeout=max(40, self.config.request_timeout)
                )
            except requests.RequestException as exc:
                raise IceTradeError(f"сеть: {exc}") from exc
        text = response.text
        if response.status_code in (403, 429):
            raise IceTradeError(f"HTTP {response.status_code} (блок автозапросов)")
        if _RE_BLOCK.search(text):
            raise IceTradeError("страница-заглушка (WAF/сброс)")
        if len(text) < 5000:
            raise IceTradeError(f"короткий ответ ({len(text)} байт)")
        return text

    def _get_card(self, card_id: str) -> str:
        return self._get(BASE + CARD_PATH.format(card_id=card_id))

    # -- listing ----------------------------------------------------------
    def _listing_url(self, date_from: date, date_to: date, page: int, on_page: int) -> str:
        params = dict(_DEFAULT_FILTERS)
        params["created_from"] = date_from.isoformat()
        params["created_to"] = date_to.isoformat()
        params["p"] = str(page)
        params["onPage"] = str(on_page)
        query = "&".join(f"{k}={_urlquote(str(v))}" for k, v in params.items())
        return f"{BASE}{LISTING_PATH}?{query}"

    def _listing_total(self, html: str) -> int:
        m = _RE_TOTAL.search(html)
        if not m:
            return 0
        digits = re.sub(r"\D", "", m.group(1))
        return int(digits) if digits else 0

    # -- parsing ----------------------------------------------------------
    def parse_listing(self, html: str) -> list[dict]:
        rows: list[dict] = []
        for card_id, block in _RE_ROW.findall(html):
            tds = re.findall(r"<td[^>]*>(.*?)</td>", block, re.S)
            if len(tds) < 6:
                continue

            def text(raw: str) -> str:
                return _html.unescape(clean_text(re.sub(r"<[^>]+>", " ", raw)))

            title = text(tds[0]) or ""
            link = re.search(r'href="([^"]+)"', tds[0])
            if not title:
                continue
            rows.append(
                {
                    "card_id": int(card_id),
                    "url": (link.group(1) if link else BASE + CARD_PATH.format(card_id=card_id)),
                    "title": title,
                    "customer": text(tds[1]),
                    "country": text(tds[2]),
                    "number": text(tds[3]),
                    "price_raw": text(tds[4]),
                    "deadline": text(tds[5]),
                }
            )
        return rows

    def parse_card(self, html: str, listing: dict) -> tuple[Tender, str | None]:
        buckets = self._buckets(html)

        def value_after(label: str) -> str:
            for i, bucket in enumerate(buckets):
                if label in bucket:
                    for j in range(i + 1, min(i + 20, len(buckets))):
                        if buckets[j]:
                            return buckets[j]
            return ""

        place = value_after("Место поставки товара, выполнения работ, оказания услуг")
        org = listing.get("customer", "")
        for i, bucket in enumerate(buckets):
            if bucket == "Наименование, место нахождения, УНП":
                if i + 1 < len(buckets) and buckets[i + 1].strip().lower() == "закупающей организации":
                    if i + 2 < len(buckets):
                        org = buckets[i + 2]
                break

        procedure = "Закупка"
        for i, bucket in enumerate(buckets):
            if bucket.startswith("Процедура закупки №"):
                if i + 1 < len(buckets):
                    procedure = buckets[i + 1]
                break

        industry = value_after("Отрасль")
        published = value_after("Дата размещения приглашения")
        deadline = value_after("Дата окончания приема предложений") or listing.get("deadline", "")
        okrb = value_after("Код группировки предмета закупки по ОКРБ")
        card_price = value_after("Общая ориентировочная стоимость закупки")
        price_txt = card_price if card_price else listing.get("price_raw", "")
        price_byn = parse_price(price_txt)

        gz_match = _RE_GZ_LINK.search(html)
        gz_id = gz_match.group(1) if gz_match else None

        region = ""
        m = re.search(r"([А-ЯЁа-яё]+ская область)", place)
        if m:
            region = m.group(1)

        card_id = str(listing.get("card_id", ""))
        if gz_id:
            source = GZ_SOURCE_NAME
            # goszakupki stores ids zero-padded to 10 digits, e.g. auc0003830500.
            external_id = f"auc{int(gz_id):010d}"
            url = f"https://goszakupki.by/etrade/view/{gz_id}"
        else:
            source = SOURCE_NAME
            external_id = f"ice{card_id}"
            url = listing.get("url", "") or (BASE + CARD_PATH.format(card_id=card_id))

        tender = Tender(
            source=source,
            external_id=external_id,
            url=url,
            title=listing.get("title", "") or external_id,
            number=listing.get("number", ""),
            customer=org,
            procedure=procedure,
            status="Подача предложений",
            deadline=deadline,
            price_raw=price_txt,
            price_byn=price_byn,
            region=region,
            industry=industry,
            published=published,
            delivery_place=place,
            okrb=okrb,
            detail_loaded=True,
            detail_rechecked=False,
        )
        return tender, gz_id

    @staticmethod
    def _buckets(html: str) -> list[str]:
        body = re.sub(r"<script.*?</script>|<style.*?</style>", " ", html, flags=re.S)
        raw = re.findall(r"<[^>]+>([^<]*)", body)
        return [
            _html.unescape(re.sub(r"\s+", " ", b)).strip()
            for b in raw
            if b.strip()
        ]

    # -- collection -------------------------------------------------------
    def collect(
        self,
        date_from: date,
        date_to: date,
        limit: int | None = None,
        max_pages: int | None = None,
    ) -> list[Tender]:
        cap = min(max_pages or getattr(self.config, "icetrade_max_pages", PAGE_CAP), PAGE_CAP)
        on_page = 100
        known = self._db.get_icetrade_cards() if self._db else set()
        watermark = self._db.icetrade_watermark() if self._db else 0

        tenders: list[Tender] = []
        pages_read = 0
        seen_total = 0
        truncated = False
        capped = False
        page = 1
        while page <= cap:
            html = self._get(self._listing_url(date_from, date_to, page, on_page))
            rows = self.parse_listing(html)
            total = self._listing_total(html)
            if total:
                seen_total = total
            if not rows:
                break
            pages_read = page
            new_rows = [r for r in rows if r["card_id"] > watermark]
            if not new_rows:
                break  # всё на этой и следующих страницах уже видели
            for row in new_rows:
                if limit is not None and len(tenders) >= limit:
                    truncated = True
                    break
                cid = str(row["card_id"])
                if cid in known:
                    continue
                try:
                    card_html = self._get_card(cid)
                    tender, _gz = self.parse_card(card_html, row)
                except IceTradeError as exc:
                    raise
                except Exception as exc:
                    log.warning("icetrade: ошибка карточки %s: %s", cid, exc)
                    continue
                if self._db is not None:
                    self._db.add_icetrade_card(cid, tender.source, tender.external_id)
                    known.add(cid)
                tenders.append(tender)
            if truncated:
                break
            if page >= cap:
                capped = True
                break
            page += 1

        self.capped = capped
        self.last_collection = IceTradeCollection(
            pages=pages_read,
            listing_total=seen_total,
            listing_collected=len(tenders),
            truncated=truncated,
            capped=capped,
        )
        log.info(
            "icetrade: собрано %d тендеров за %d стр. (всего ~%d, потолок=%s)",
            len(tenders),
            pages_read,
            seen_total,
            capped,
        )
        return tenders

    def check_access(self) -> dict:
        try:
            html = self._get(self._listing_url(date.today(), date.today(), 1, 5))
            rows = self.parse_listing(html)
            return {"ok": True, "total": self._listing_total(html), "detail_ok": bool(rows)}
        except Exception as exc:
            log.warning("icetrade: check_access ошибка: %s", exc)
            return {"ok": False, "error": str(exc)}

    def close(self) -> None:
        try:
            self.session.close()
        except Exception:
            pass


def _urlquote(value: str) -> str:
    from urllib.parse import quote

    return quote(value, safe="")