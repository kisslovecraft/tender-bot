"""icetrade.by source — mirror of goszakupki (same auction registry).

GET /search/auctions returns the auction list as an HTML table
(#auctions-list). Card pages at /tenders/all/view/<id> carry the full detail
plus a link to the goszakupki.by invite (/etrade/view/<id>) — that id lets us
store the tender under the same key goszakupki uses, so the two sources
naturally deduplicate in the report.

Transport: plain ``requests`` + the Windows trust store (truststore), because
the site's TLS chain is installed in Windows certs and not in python's bundle.
A browser-like UA is used; the server does not require session cookies for the
GET listing used here (verified live, HTTP 200 with the real page).
"""

from __future__ import annotations

import logging
import re
import threading
import time
import html as _html
from datetime import date

import requests

from ..models import Tender
from ..textutils import parse_price, clean_text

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

# Default "every region" markers from the user's list URL (r[1..7] checked).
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

_RE_TOTAL = re.compile(r"Всего\s*:\s*([\d\s]+)")
_RE_GZ_LINK = re.compile(r'href="https://goszakupki\.by/etrade/view/(\d+)"')

_request_lock = threading.Lock()


class IceTradeCollection:
    def __init__(
        self,
        pages: int = 0,
        listing_total: int = 0,
        listing_collected: int = 0,
        truncated: bool = False,
    ):
        self.pages = pages
        self.listing_total = listing_total
        self.listing_collected = listing_collected
        self.truncated = truncated


class IceTradeSource:
    """Collects tenders from icetrade.by (mirror of goszakupki)."""

    def __init__(self, config):
        self.config = config
        self.session = requests.Session()
        self.session.headers.update(HEADERS)
        self.session.headers["User-Agent"] = UA
        # Ensure TLS uses the Windows trust store (icetrade's chain is there).
        try:
            import truststore

            truststore.inject_into_ssl()
        except Exception as exc:  # pragma: no cover
            log.warning("truststore недоступен: %s", exc)
        self.last_collection = IceTradeCollection()
        self._min_delay = max(0.0, min(getattr(config, "request_delay", 1.0), 5.0))

    # -- transport --------------------------------------------------------
    def _get(self, url: str) -> str:
        with _request_lock:
            time.sleep(self._min_delay + 2.5)
            response = self.session.get(url, timeout=max(40, self.config.request_timeout))
            response.raise_for_status()
        return response.text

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

    # -- parsing ----------------------------------------------------------
    def parse_listing(self, html: str) -> list[dict]:
        rows: list[dict] = []
        m = _RE_TOTAL.search(html)
        total = int(re.sub(r"\D", "", m.group(1))) if m else 0

        row_blocks = re.findall(
            r'<tr class="rw-(\d+)"[^>]*>(.*?)</tr>', html, re.S
        )
        for card_id, block in row_blocks:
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
                    "card_id": card_id,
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

        import html as _html_mod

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

        card_id = listing.get("card_id", "")
        if gz_id:
            source = GZ_SOURCE_NAME
            external_id = f"auc{gz_id}"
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
            procedure=procedure or "Закупка",
            status="Подача предложений",
            deadline=deadline,
            price_raw=price_txt,
            price_byn=price_byn,
            region=region,
            industry=industry,
            published=published,
            delivery_place=place or listing.get("delivery_place", ""),
            okrb=okrb,
            detail_loaded=True,
            detail_rechecked=False,
        )
        return tender, gz_id

    @staticmethod
    def _buckets(html: str) -> list[str]:
        body = re.sub(r"<script.*?</script>|<style.*?</style>", " ", html, flags=re.S)
        raw = re.findall(r"<[^>]+>([^<]*)", body)
        import html as _html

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
        cap = max_pages if max_pages else getattr(self.config, "icetrade_max_pages", 5)
        on_page = 100
        page = 1
        tenders: list[Tender] = []
        total = 0
        pages_used = 0
        truncated = False
        while page <= cap:
            html = self._get(
                self._listing_url(date_from, date_to, page, on_page)
            )
            rows = self.parse_listing(html)
            listing_total = total if total else self._listing_total(html)
            if not rows:
                break
            pages_used = page
            for row in rows:
                if limit is not None and len(tenders) >= limit:
                    truncated = True
                    break
                try:
                    card_html = self._get_card(row["card_id"])
                    tender, _ = self.parse_card(card_html, row)
                    tenders.append(tender)
                except Exception as exc:
                    log.warning("icetrade: ошибка карточки %s: %s", row["card_id"], exc)
            if truncated or len(rows) < on_page:
                break
            page += 1

        self.last_collection = IceTradeCollection(
            pages=1 if pages_used else 0,
            listing_total=total,
            listing_collected=len(tenders),
            truncated=truncated,
        )
        log.info(
            "icetrade: собрано %d тендеров за %d стр. (всего ~%d)",
            len(tenders),
            self.last_collection.pages,
            total,
        )
        return tenders

    def _listing_total(self, html: str) -> int:
        m = _RE_TOTAL.search(html)
        return int(re.sub(r"\D", "", m.group(1))) if m else 0

    def check_access(self) -> dict:
        try:
            html = self._get(self._listing_url(date.today(), date.today(), 1, 5))
            rows = self.parse_listing(html)
            return {
                "ok": True,
                "total": self._listing_total(html),
                "detail_ok": bool(rows),
            }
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