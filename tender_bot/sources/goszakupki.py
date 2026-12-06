from __future__ import annotations

import logging
import math
import re
from dataclasses import dataclass, field
from datetime import date
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from ..config import Config
from ..documents import normalize_document
from ..http import HttpClient
from ..models import Tender
from ..textutils import clean_text, format_contact, normalize_text, parse_price, truncate

log = logging.getLogger(__name__)

LISTING_PATH = "/tenders/posted"
DEFAULT_PAGE_SIZE = 20


@dataclass
class ListingPage:
    tenders: list[Tender]
    total: int | None = None
    page_size: int = DEFAULT_PAGE_SIZE


@dataclass
class CollectionStats:
    pages: int = 0
    tenders: int = 0
    listing_total: int | None = None
    listing_collected: int = 0
    expected_pages: int | None = None
    page_size: int = DEFAULT_PAGE_SIZE
    page_errors: int = 0
    stopped_early: bool = False
    truncated: bool = False


@dataclass
class DetailData:
    title: str = ""
    customer: str = ""
    procedure: str = ""
    status: str = ""
    deadline: str = ""
    price_raw: str = ""
    price_byn: float | None = None
    region: str = ""
    industry: str = ""
    published: str = ""
    delivery_place: str = ""
    okrb: str = ""
    contact: str = ""
    lots: list[dict[str, str]] = field(default_factory=list)
    documents: list[dict[str, str]] = field(default_factory=list)
    detail_text: str = ""
    loaded: bool = False


def _to_int(value: str | None) -> int | None:
    digits = re.sub(r"\D", "", value or "")
    return int(digits) if digits else None


def _node_text(node) -> str:
    """Extract text without adding spaces around inline tags such as <wbr>.

    The site inserts invisible line-break hints inside long Russian words
    (e.g. "железнодорож<wbr>ного"). Using get_text(" ") turns them into
    "железнодорож ного", so replace <br> with a space and preserve the
    original whitespace between other nodes.
    """
    if node is None:
        return ""
    for br in node.find_all("br"):
        br.replace_with(" ")
    return clean_text(node.get_text("", strip=False))


def _parse_summary(soup: BeautifulSoup) -> tuple[int | None, int]:
    node = soup.select_one(".summary")
    text = _node_text(node)
    if not text:
        text = _node_text(soup)
    match = re.search(
        r"Показаны записи\s+(\d[\d\s\u00a0,]*?)\s*-\s*(\d[\d\s\u00a0,]*?)\s+из\s+(\d[\d\s\u00a0,]*)",
        text,
    )
    if match:
        start = _to_int(match.group(1))
        end = _to_int(match.group(2))
        total = _to_int(match.group(3))
        page_size = (end - start + 1) if start and end and end >= start else DEFAULT_PAGE_SIZE
        return total, page_size
    match = re.search(r"из\s+(\d[\d\s\u00a0,]*)", text)
    return (_to_int(match.group(1)) if match else None), DEFAULT_PAGE_SIZE


def _external_id_from_url(url: str) -> str:
    parsed = urlparse(url)
    parts = [part for part in parsed.path.split("/") if part]
    if "view" in parts:
        index = parts.index("view")
        prefix = parts[index - 1] if index > 0 else "view"
        return f"{prefix}:{parts[-1]}"
    return parsed.path.strip("/") or url


def parse_listing_row(tds, base_url: str) -> Tender | None:
    if len(tds) < 6:
        return None

    first = _node_text(tds[0])
    second = tds[1]
    link = second.find("a", href=True)
    title = _node_text(link) if link else ""
    url = urljoin(base_url, link.get("href", "")) if link else ""
    if not title:
        title = _node_text(second)
    if not url:
        return None

    customer_text = _node_text(second)
    customer = customer_text
    if title and customer.endswith(title):
        customer = customer[: -len(title)].strip()
    elif title:
        customer = customer.replace(title, "", 1).strip()
    customer = customer.strip(" -–—|")

    number_match = re.search(r"([A-Za-z]{2,}\d{5,})", first)
    number = number_match.group(1) if number_match else ""
    external_id = number or _external_id_from_url(url)

    price_raw = _node_text(tds[5])
    return Tender(
        source="goszakupki",
        external_id=external_id,
        number=number,
        url=url,
        title=title,
        customer=customer,
        procedure=_node_text(tds[2]),
        status=_node_text(tds[3]),
        deadline=_node_text(tds[4]),
        price_raw=price_raw,
        price_byn=parse_price(price_raw),
    )


def parse_listing(html: str, base_url: str) -> ListingPage:
    soup = BeautifulSoup(html, "html.parser")
    total, page_size = _parse_summary(soup)
    table = soup.select_one("table.table") or soup.find("table")
    tenders: list[Tender] = []
    if table is not None:
        for row in table.find_all("tr"):
            tender = parse_listing_row(row.find_all("td"), base_url)
            if tender is not None:
                tenders.append(tender)
    return ListingPage(tenders=tenders, total=total, page_size=page_size)


def _extract_pairs(soup: BeautifulSoup) -> dict[str, str]:
    pairs: dict[str, str] = {}
    for row in soup.find_all("tr"):
        header = row.find("th")
        if header is None:
            continue
        value_cell = header.find_next_sibling("td")
        if value_cell is None:
            cells = row.find_all("td")
            value_cell = cells[0] if cells else None
        if value_cell is None:
            continue
        key = _node_text(header).rstrip(":").strip()
        value = _node_text(value_cell)
        if key and value and key not in pairs:
            pairs[key] = value

    if not pairs:
        for row in soup.find_all("tr"):
            cells = row.find_all("td")
            if len(cells) < 2:
                continue
            key = _node_text(cells[0]).rstrip(":").strip()
            value = _node_text(cells[1])
            if key and value and key not in pairs:
                pairs[key] = value
    return pairs


def _field(pairs: dict[str, str], aliases: list[str]) -> str:
    normalized = {normalize_text(key): value for key, value in pairs.items()}
    for alias in aliases:
        needle = normalize_text(alias)
        for key, value in normalized.items():
            if needle and needle in key:
                return value
    return ""


def _extract_lots(soup: BeautifulSoup) -> tuple[list[dict[str, str]], str]:
    for table in soup.find_all("table"):
        rows = table.find_all("tr")
        if not rows:
            continue
        header_cells = [
            _node_text(cell)
            for cell in rows[0].find_all(["th", "td"])
        ]
        header_text = normalize_text(" ".join(header_cells))
        if "лот" not in header_text and "предмет закупки" not in header_text:
            continue

        headers = header_cells
        lots: list[dict[str, str]] = []
        current: dict[str, str] | None = None
        raw_parts: list[str] = []

        for row in rows:
            cells = [
                _node_text(cell)
                for cell in row.find_all(["td", "th"])
            ]
            if not cells:
                continue
            raw_parts.append(" ".join(cells))
            if normalize_text(" ".join(cells)) == header_text:
                continue

            if cells[0].isdigit():
                current = {}
                for index, header in enumerate(headers):
                    key = header or f"col{index}"
                    current[key] = cells[index] if index < len(cells) else ""
                lots.append(current)
            elif current is not None:
                for index, header in enumerate(headers):
                    if index < len(cells) and cells[index]:
                        key = header or f"col{index}"
                        old = current.get(key, "")
                        if old:
                            if cells[index] not in old:
                                current[key] = clean_text(old + " " + cells[index])
                        else:
                            current[key] = cells[index]

        if lots:
            for lot in lots:
                for key, value in list(lot.items()):
                    lot[key] = truncate(value, 2000)
            return lots[:20], clean_text(" ".join(raw_parts))
    return [], ""


def _extract_documents(soup: BeautifulSoup, base_url: str) -> list[dict[str, str]]:
    documents: list[dict[str, str]] = []
    seen: set[str] = set()
    for link in soup.select('a[href*="get-file"]'):
        href = link.get("href")
        if not href:
            continue
        info_url = urljoin(base_url, href)
        if info_url in seen:
            continue
        seen.add(info_url)
        name = _node_text(link)
        if not name:
            name = clean_text(link.get("title", ""))
        if not name:
            name = urlparse(info_url).path.rsplit("/", 1)[-1]
        documents.append(normalize_document({"name": name, "info_url": info_url}))
    return documents[:30]


def _parse_region(*texts: str | None) -> str:
    for text in texts:
        if not text:
            continue
        match = re.search(
            r"(Минская|Витебская|Гомельская|Гродненская|Брестская|Могилевская|Могилёвская)\s+область",
            text,
            re.IGNORECASE,
        )
        if match:
            return clean_text(match.group(0))
        if re.search(r"\bг\.?\s*Минск\b|\bМинск\b", text, re.IGNORECASE):
            return "Минск"
    return ""


def _extract_delivery(raw_text: str) -> str:
    if not raw_text:
        return ""
    patterns = [
        r"Место \(места\) поставки[^:]*:\s*(.*?)(?=\s+(?:Источник финансирования|Порядок оплаты|Размер обеспечения|Код предмета закупки|Позиции лота|Срок поставки|$))",
        r"Место поставки[^:]*:\s*(.*?)(?=\s+(?:Источник финансирования|Порядок оплаты|Размер обеспечения|Код предмета закупки|Позиции лота|Срок поставки|$))",
        r"Место выполнения работ[^:]*:\s*(.*?)(?=\s+(?:Источник финансирования|Порядок оплаты|Размер обеспечения|Код предмета закупки|Позиции лота|Срок поставки|$))",
    ]
    for pattern in patterns:
        match = re.search(pattern, raw_text, re.IGNORECASE | re.DOTALL)
        if match:
            return truncate(match.group(1), 600)
    return ""


def _extract_okrb(raw_text: str) -> str:
    if not raw_text:
        return ""
    match = re.search(r"Код (?:предмета закупки )?по ОКРБ:\s*([\d.]+)", raw_text, re.IGNORECASE)
    if not match:
        match = re.search(r"Код ОКРБ:\s*([\d.]+)", raw_text, re.IGNORECASE)
    return match.group(1) if match else ""


def parse_detail(html: str, url: str, base_url: str) -> DetailData:
    soup = BeautifulSoup(html, "html.parser")
    pairs = _extract_pairs(soup)
    lots, raw_lots = _extract_lots(soup)
    documents = _extract_documents(soup, base_url)

    title = _field(
        pairs,
        [
            "название процедуры закупки из одного источника на этп",
            "название процедуры закупки",
            "наименование предмета закупки",
            "предмет закупки",
            "наименование закупки",
            "название закупки",
        ],
    )
    customer = _field(
        pairs,
        [
            "наименование заказчика",
            "заказчик",
            "организация",
        ],
    )
    procedure = _field(pairs, ["вид процедуры закупки", "вид процедуры"])
    status = _field(pairs, ["статус"])
    deadline = _field(
        pairs,
        [
            "дата окончания приема документов",
            "дата окончания подачи",
            "срок подачи",
            "предложения, документы до",
            "дата окончания",
        ],
    )
    price_raw = _field(
        pairs,
        [
            "общая предельная стоимость",
            "ориентировочная/предельная стоимость",
            "ориентировочная стоимость",
            "предельная стоимость",
            "стоимость закупки",
            "цена",
        ],
    )
    published = _field(
        pairs,
        [
            "дата размещения заявки",
            "дата размещения",
            "дата публикации",
            "дата начала",
        ],
    )
    industry = _field(pairs, ["отрасль"])
    customer_address = _field(
        pairs,
        [
            "место нахождения (место жительства) заказчика",
            "место нахождения заказчика",
            "адрес заказчика",
        ],
    )
    delivery_place = _field(
        pairs,
        [
            "место поставки",
            "место выполнения работ",
            "место оказания услуг",
        ],
    ) or _extract_delivery(raw_lots)
    okrb = _field(pairs, ["код предмета закупки по окрб", "окрб"]) or _extract_okrb(raw_lots)
    region = _field(pairs, ["область", "регион"]) or _parse_region(customer_address, delivery_place)
    contact = format_contact(
        _field(pairs, ["контактные данные", "контактный", "контакты"])
    )

    detail_text = clean_text(soup.get_text("\n", strip=True))[:8000]
    loaded = bool(pairs or lots or documents)
    return DetailData(
        title=title,
        customer=customer,
        procedure=procedure,
        status=status,
        deadline=deadline,
        price_raw=price_raw,
        price_byn=parse_price(price_raw),
        region=region,
        industry=industry,
        published=published,
        delivery_place=delivery_place,
        okrb=okrb,
        contact=contact,
        lots=lots,
        documents=documents,
        detail_text=detail_text,
        loaded=loaded,
    )


def merge_detail(tender: Tender, detail: DetailData) -> Tender:
    for attribute in (
        "title",
        "customer",
        "procedure",
        "status",
        "deadline",
        "price_raw",
        "region",
        "industry",
        "published",
        "delivery_place",
        "okrb",
        "contact",
    ):
        value = getattr(detail, attribute)
        if value:
            setattr(tender, attribute, value)
    if detail.price_byn is not None:
        tender.price_byn = detail.price_byn
    if detail.lots:
        tender.lots = detail.lots
    if detail.documents:
        tender.documents = detail.documents
    if detail.detail_text:
        tender.detail_text = detail.detail_text
    tender.detail_loaded = detail.loaded or tender.detail_loaded
    return tender


class GoszakupkiSource:
    def __init__(self, client: HttpClient, config: Config):
        self.client = client
        self.config = config
        self.last_collection = CollectionStats()

    def _get(self, path_or_url: str, params: dict | None = None):
        response = self.client.get(path_or_url, params=params)
        if "/site/login" in response.url:
            log.warning("Сайт перенаправил на страницу входа, повторный вход")
            self.client.reset_session()
            response = self.client.get(path_or_url, params=params)
        return response

    @staticmethod
    def _date_params(date_from: date, date_to: date) -> dict[str, str]:
        return {
            "TendersSearch[created_from]": date_from.strftime("%d.%m.%Y"),
            "TendersSearch[created_to]": date_to.strftime("%d.%m.%Y"),
        }

    def fetch_listing_page(self, params: dict, page: int) -> ListingPage:
        query = dict(params)
        query["page"] = page
        response = self._get(LISTING_PATH, query)
        return parse_listing(response.text, self.config.base_url)

    def collect(self, date_from: date, date_to: date) -> list[Tender]:
        queries: list[tuple[str, dict, int]] = []

        vitebsk = self._date_params(date_from, date_to)
        vitebsk["TendersSearch[region][]"] = str(self.config.vitebsk_region_id)
        queries.append(
            (self.config.region_name, vitebsk, self.config.max_pages_per_query)
        )

        for keyword in self.config.extra_keywords:
            params = self._date_params(date_from, date_to)
            params["TendersSearch[text]"] = keyword
            queries.append((f"поиск: {keyword}", params, self.config.max_pages_per_keyword))

        stats = CollectionStats()
        self.last_collection = stats
        seen: dict[str, Tender] = {}
        for query_index, (label, params, max_pages) in enumerate(queries):
            log.info("Сбор: %s", label)
            previous_first: str | None = None
            query_seen: set[str] = set()
            query_total: int | None = None
            query_expected_pages: int | None = None
            query_page_size = DEFAULT_PAGE_SIZE
            query_truncated = False

            for page_number in range(1, max_pages + 1):
                try:
                    page = self.fetch_listing_page(params, page_number)
                except Exception as exc:
                    stats.page_errors += 1
                    stats.stopped_early = True
                    log.warning("Не удалось получить «%s», страница %d: %s", label, page_number, exc)
                    break
                stats.pages += 1

                if page.total is not None:
                    # Remember the first page size: the summary on the last
                    # partial page reports its own row count (e.g. 1), which
                    # must not be used to calculate the number of pages.
                    if query_total is None:
                        query_page_size = max(1, page.page_size)
                    query_total = page.total
                    query_expected_pages = math.ceil(query_total / query_page_size)
                    query_truncated = (
                        query_expected_pages is not None
                        and query_expected_pages > max_pages
                    )
                    if query_index == 0:
                        stats.listing_total = query_total
                        stats.expected_pages = query_expected_pages
                        stats.page_size = query_page_size
                        stats.truncated = query_truncated

                if not page.tenders:
                    if query_expected_pages and page_number < query_expected_pages:
                        stats.stopped_early = True
                        log.warning(
                            "«%s»: пустая страница %d до ожидаемого конца (%d стр.)",
                            label,
                            page_number,
                            query_expected_pages,
                        )
                    break

                first_id = page.tenders[0].external_id
                if first_id == previous_first:
                    normal_end = (
                        query_expected_pages is not None
                        and page_number >= query_expected_pages
                    )
                    if normal_end:
                        log.info(
                            "«%s»: страница %d повторяет предыдущую после "
                            "ожидаемого конца (%d стр.), остановка",
                            label,
                            page_number,
                            query_expected_pages,
                        )
                    else:
                        stats.stopped_early = True
                        log.warning(
                            "Страница %d для «%s» повторяется, остановка",
                            page_number,
                            label,
                        )
                    break
                previous_first = first_id

                for tender in page.tenders:
                    tender.search_query = label
                    seen.setdefault(tender.external_id, tender)
                    query_seen.add(tender.external_id)

                log.debug(
                    "«%s», стр. %d: %d тендеров, всего %d",
                    label,
                    page_number,
                    len(page.tenders),
                    len(seen),
                )
                if query_expected_pages is not None:
                    if page_number >= query_expected_pages:
                        break
                elif len(page.tenders) < query_page_size:
                    break

            if query_index == 0:
                stats.listing_collected = len(query_seen)
            if query_truncated:
                log.info(
                    "«%s»: достигнут лимит %d страниц (сайт сообщает %s)",
                    label,
                    max_pages,
                    query_total,
                )

        stats.tenders = len(seen)
        return list(seen.values())

    def fetch_detail(self, tender: Tender) -> Tender:
        response = self._get(tender.url)
        detail = parse_detail(response.text, tender.url, self.config.base_url)
        return merge_detail(tender, detail)

    def check_access(self) -> dict[str, object]:
        today = date.today()
        params = self._date_params(today, today)
        params["TendersSearch[region][]"] = str(self.config.vitebsk_region_id)
        page = self.fetch_listing_page(params, 1)
        total = page.total if page.total is not None else len(page.tenders)

        detail_ok = False
        detail_error = ""
        if page.tenders:
            try:
                self.fetch_detail(page.tenders[0])
                detail_ok = True
            except Exception as exc:
                detail_error = str(exc)
        return {"total": total, "detail_ok": detail_ok, "detail_error": detail_error}
