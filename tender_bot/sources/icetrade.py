"""icetrade.by source — mirror of goszakupki (same auction registry).

GET /search/auctions returns the auction list as an HTML table
(#auctions-list). Card pages at /tenders/all/view/<id> carry the full detail
plus a link to the goszakupki.by invite (/request/view/<id>, /etrade/view/<id>,
/marketing/view/<id>, /single-source/view/<id>, …) — that id lets us store the
tender under the same key goszakupki uses (zero-padded auc…) so the two sources
naturally deduplicate in the report.

Collection uses an explicit watermark stored in ``bot_state.icetrade_watermark``.
New cards are processed in ascending id order and each card + tender + the
watermark advance are committed atomically; the watermark only moves to an id
up to which every card is saved. An error or the page cap therefore never
loses the tail: the next run resumes from watermark+1.

Working rules (verified live):
- search is a GET (the POST form is the login form — never used);
- created_from/created_to filters work server-side;
- Verification/403/short stub → IceTradeError; the service alerts and skips
  the source for the cycle, goszakupki keeps running.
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
from ..textutils import clean_text, format_contact, parse_price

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
_RE_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.S)
_RE_ROW = re.compile(r'<tr[^>]*rel="(\d+)"[^>]*>(.*?)</tr>', re.S)
_RE_GZ_LINK = re.compile(
    r'href="https?://(?:www\.)?goszakupki\.by/'
    r"(request|etrade|marketing|single-source|auction|limited|"
    r"two-stage-first|two-stage-second)/view/(\d+)"
)
_BLOCK_TITLE_WORDS = ("заблокирован", "verification", "доступ к странице")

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
        title = _RE_TITLE.search(text)
        title_text = clean_text(title.group(1)).lower() if title else ""
        if any(word in title_text for word in _BLOCK_TITLE_WORDS):
            raise IceTradeError("страница-заглушка (WAF/сброс по заголовку)")
        if len(text) < 5000:
            raise IceTradeError(f"короткий ответ ({len(text)} байт)")
        return text

    def _get_card(self, card_id: str) -> str:
        return self._get(BASE + CARD_PATH.format(card_id=card_id))

    def _get_card_with_retry(self, card_id: str, attempts: int = 3) -> str:
        last: Exception | None = None
        for attempt in range(1, attempts + 1):
            try:
                return self._get_card(card_id)
            except IceTradeError as exc:
                last = exc
                if attempt < attempts:
                    time.sleep(self._min_delay + 1.0)
        raise IceTradeError(f"карточка {card_id}: {last or 'неизвестная ошибка'}")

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
        contact = format_contact(
            value_after("Контактные номера работников")
            or value_after("Контактные данные")
            or value_after("Контакт")
        )
        card_price = value_after("Общая ориентировочная стоимость закупки")
        price_txt = card_price if card_price else listing.get("price_raw", "")
        price_byn = parse_price(price_txt)

        gz_match = _RE_GZ_LINK.search(html)
        gz_id = gz_match.group(2) if gz_match else None
        gz_path = gz_match.group(1) if gz_match else "etrade"

        region = ""
        m = re.search(r"([А-ЯЁа-яё]+ская область)", place)
        if m:
            region = m.group(1)

        card_id = str(listing.get("card_id", ""))
        if gz_id:
            source = GZ_SOURCE_NAME
            external_id = f"auc{int(gz_id):010d}"
            url = f"https://goszakupki.by/{gz_path}/view/{gz_id}"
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
            contact=contact,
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
        db = self._db
        watermark = db.get_icetrade_watermark() if db else 0

        new_rows: list[dict] = []
        pages_read = 0
        seen_total = 0
        stop = "none"
        page = 1
        while page <= cap:
            html = self._get(self._listing_url(date_from, date_to, page, on_page))
            rows = self.parse_listing(html)
            total = self._listing_total(html)
            if total:
                seen_total = total
            if not rows:
                if total > 0:
                    raise IceTradeError(
                        f"пустой список при total={total} (обрыв/блок страницы)"
                    )
                stop = "end"
                break
            pages_read = page
            new_here = [r for r in rows if r["card_id"] > watermark]
            if not new_here:
                stop = "boundary"
                break  # всё новое уже собрано (водяной знак)
            new_rows.extend(new_here)
            if rows[-1]["card_id"] <= watermark:
                stop = "boundary"
                break  # эта страница перекрыла границу знака
            if len(rows) < on_page:
                stop = "end"
                break  # конец списка
            if page >= cap:
                stop = "cap"
                break
            page += 1

        capped = stop == "cap"
        if stop == "cap":
            # Достигли потолка страниц, но не границы знака: есть нечитанный
            # хвост ниже. Ничего не сохраняем и знак не двигаем — пропусков нет.
            self.capped = True
            self.last_collection = IceTradeCollection(
                pages=pages_read,
                listing_total=seen_total,
                listing_collected=0,
                capped=True,
            )
            log.warning(
                "icetrade: потолок %d страниц, сбор отложен (знак %d)", cap, watermark
            )
            return []

        # Обрабатываем по возрастанию id: знак растёт за каждую сохранённую
        # карточку; ошибка карточки останавливает цепочку, оставляя хвост.
        new_rows.sort(key=lambda row: int(row["card_id"]))
        tenders: list[Tender] = []
        truncated = False
        for row in new_rows:
            cid = int(row["card_id"])
            if limit is not None and len(tenders) >= limit:
                truncated = True
                break
            try:
                card_html = self._get_card_with_retry(str(cid))
                tender, _gz = self.parse_card(card_html, row)
            except IceTradeError:
                raise  # знак остаётся на прошлой карточке, следующий цикл доберёт
            except Exception as exc:
                log.warning("icetrade: ошибка карточки %s: %s", cid, exc)
                raise IceTradeError(f"карточка {cid} не обработана: {exc}") from exc
            if db is not None:
                db.commit_icetrade_capture(cid, tender.source, tender.external_id, tender)
            watermark = cid
            tenders.append(tender)

        self.capped = False
        self.last_collection = IceTradeCollection(
            pages=pages_read,
            listing_total=seen_total,
            listing_collected=len(tenders),
            truncated=truncated,
            capped=False,
        )
        log.info(
            "icetrade: собрано %d тендеров за %d стр. (всего ~%d, знак=%d, потолок=%s)",
            len(tenders),
            pages_read,
            seen_total,
            watermark,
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


# --- BUTB spare mapping ---------------------------------------------------
# The BUTB ETP (zakupki.butb.by) hosts the same auction registry as icetrade:
# every BUTB lot carries a column "Номер на сайте icetrade.by" formatted as
# ``2026-1407NNN`` (and mirrors the goszakupki invite when it is one). We do not
# scrape BUTB itself — scraping adds nothing under our criteria (the own-funds
# tenders we care about already come from icetrade, and BUTB's unique procedures
# are out of scope + JSF/verbose). This spare mapper lets a future consumer turn
# a BUTB lot's icetrade number into the same external_id we store, so anything
# sourced later deduplicates against icetrade instead of creating a third copy.

_RE_ICETRADE_NUMBER = re.compile(r"(20\d\d[\s-]?)(\d{4,7})(?=$|[^0-9])")


def butb_to_external_id(number: str | None) -> str | None:
    """Return the dedup external_id for a BUTB lot, or None if not icetrade.

    A BUTB lot number ``MR20261111400731 / 2026-1407149`` maps to icetrade
    external_id ``ice1407149``. Numbers without an icetrade reference return
    ``None`` (not one of ours).
    """
    if not number:
        return None
    m = _RE_ICETRADE_NUMBER.search(number)
    if not m:
        return None
    card_id = int(m.group(2))
    # The registry-year token guards against a bare random number run.
    if card_id < 1000:
        return None
    return f"ice{card_id}"