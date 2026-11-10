from __future__ import annotations

import logging
from dataclasses import replace
from datetime import date
from pathlib import Path

import pytest

from bs4 import BeautifulSoup

from tender_bot.models import Tender
from tender_bot.sources.goszakupki import (
    DetailData,
    GoszakupkiSource,
    ListingPage,
    _external_id_from_url,
    _extract_delivery,
    _extract_okrb,
    _node_text,
    _parse_region,
    merge_detail,
    parse_detail,
    parse_listing,
    parse_listing_row,
)

FIXTURES = Path(__file__).parent / "fixtures"
BASE_URL = "https://goszakupki.by"


@pytest.fixture(scope="module")
def listing_html() -> str:
    return (FIXTURES / "listing.html").read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def detail_html() -> str:
    return (FIXTURES / "detail.html").read_text(encoding="utf-8")


def test_parse_listing_summary_and_rows(listing_html):
    page = parse_listing(listing_html, BASE_URL)
    assert page.total == 3_729_526
    assert page.page_size == 20
    assert len(page.tenders) == 3

    first = page.tenders[0]
    assert first.external_id == "auc0003824646"
    assert first.number == "auc0003824646"
    assert first.title == "Кабель"
    assert first.customer == "Войсковая часть 2007"
    assert first.procedure == "Закупка из одного источника на ЭТП"
    assert first.status == "Подача документов/сведений"
    assert first.deadline == "12.11.2026"
    assert first.price_raw == "3 960.88 BYN"
    assert first.price_byn == pytest.approx(3960.88)
    assert first.url == "https://goszakupki.by/single-source/view/3824646"
    assert first.source == "goszakupki"


def test_parse_listing_handles_missing_price(listing_html):
    page = parse_listing(listing_html, BASE_URL)
    second = page.tenders[1]
    assert second.title == "МФУ"
    assert second.price_raw == "-"
    assert second.price_byn is None


def test_node_text_keeps_words_together_and_converts_br():
    soup = BeautifulSoup(
        "<div>железнодорож<wbr>ного<br>переезда и <b>путь</b></div>",
        "html.parser",
    )
    assert _node_text(soup.div) == "железнодорожного переезда и путь"


def test_parse_listing_empty_html():
    page = parse_listing("<html><body>Ничего нет</body></html>", BASE_URL)
    assert page.tenders == []
    assert page.total is None


def test_parse_listing_row_requires_enough_cells():
    assert parse_listing_row([], BASE_URL) is None


def test_external_id_from_url():
    assert _external_id_from_url("/single-source/view/3824646") == "single-source:3824646"
    assert _external_id_from_url("https://goszakupki.by/marketing/view/3824645") == (
        "marketing:3824645"
    )
    assert _external_id_from_url("/custom/path") == "custom/path"


def test_parse_detail_real_page(detail_html):
    detail = parse_detail(detail_html, "https://goszakupki.by/single-source/view/3824646", BASE_URL)
    assert detail.loaded is True
    assert detail.title == "Кабель"
    assert detail.customer == "Войсковая часть 2007"
    assert detail.procedure == "Закупка из одного источника на ЭТП"
    assert detail.deadline == "12.11.2026"
    assert detail.price_raw == "3 960.88 BYN"
    assert detail.price_byn == pytest.approx(3960.88)
    assert detail.industry == "Электротехника > Кабель / провод"
    assert detail.published == "09.11.2026"
    assert detail.region == "Минск"
    assert "Минск" in detail.delivery_place
    assert detail.okrb == "27.32.13.723"
    assert len(detail.lots) >= 1
    assert len(detail.documents) == 1
    document = detail.documents[0]
    assert document["name"] == "zayavka-na-pokupku-kabel-vvg-utp-osv055_1794239433.pdf"
    assert document["info_url"] == (
        "https://goszakupki.by/single-source/get-file/3824646?c=detail&f=0"
    )
    assert document["url"] == document["info_url"] + "&download=1"
    assert detail.detail_text


def test_extract_documents_builds_download_urls():
    html = """
    <html><body>
      <a class="modal-link" href="/single-source/get-file/1?c=detail&amp;f=0">file.pdf</a>
      <a class="modal-link" href="/marketing/get-file/2?c=detail&amp;f=0&amp;download=1">
        already.doc
      </a>
      <a class="modal-link" href="/request/get-file/3">plain.txt</a>
    </body></html>
    """
    detail = parse_detail(
        html,
        "https://goszakupki.by/single-source/view/1",
        BASE_URL,
    )
    documents = {document["name"]: document for document in detail.documents}

    file_document = documents["file.pdf"]
    assert file_document["info_url"] == (
        "https://goszakupki.by/single-source/get-file/1?c=detail&f=0"
    )
    assert file_document["url"] == file_document["info_url"] + "&download=1"

    already_document = documents["already.doc"]
    assert already_document["url"] == (
        "https://goszakupki.by/marketing/get-file/2?c=detail&f=0&download=1"
    )

    plain_document = documents["plain.txt"]
    assert plain_document["info_url"] == "https://goszakupki.by/request/get-file/3"
    assert plain_document["url"] == plain_document["info_url"]


def test_merge_detail_overrides_only_non_empty_values():
    tender = Tender(
        source="goszakupki",
        external_id="auc1",
        url="https://goszakupki.by/single-source/view/1",
        title="Старое название",
        customer="Старый заказчик",
        price_raw="100 BYN",
        price_byn=100.0,
    )
    detail = DetailData(
        title="Новое название",
        customer="",
        price_raw="",
        price_byn=250.0,
        region="Витебская область",
        lots=[{"Лот": "1", "Предмет": "Песок"}],
        documents=[{"name": "ТЗ.pdf", "url": "https://goszakupki.by/get-file?id=1"}],
        loaded=True,
    )
    merged = merge_detail(tender, detail)
    assert merged is tender
    assert merged.title == "Новое название"
    assert merged.customer == "Старый заказчик"
    assert merged.price_raw == "100 BYN"
    assert merged.price_byn == 250.0
    assert merged.region == "Витебская область"
    assert merged.lots == [{"Лот": "1", "Предмет": "Песок"}]
    assert merged.documents[0]["name"] == "ТЗ.pdf"
    assert merged.detail_loaded is True


def test_parse_region():
    assert _parse_region("Витебская область, г. Орша") == "Витебская область"
    assert _parse_region("Могилёвская область") == "Могилёвская область"
    assert _parse_region("г. Минск, ул. Ленина") == "Минск"
    assert _parse_region("") == ""


def test_extract_delivery_and_okrb_from_lot_text():
    raw = (
        "Место (места) поставки: г. Витебск, ул. Заводская, 1 "
        "Источник финансирования: бюджет "
        "Код предмета закупки по ОКРБ: 08.12.12.100"
    )
    assert _extract_delivery(raw) == "г. Витебск, ул. Заводская, 1"
    assert _extract_okrb(raw) == "08.12.12.100"


def test_extract_delivery_returns_empty_without_marker():
    assert _extract_delivery("Обычный текст") == ""
    assert _extract_okrb("Обычный текст") == ""


def make_listing_page(
    ids: list[str],
    total: int | None = None,
    page_size: int = 20,
) -> ListingPage:
    tenders = [
        Tender(
            source="goszakupki",
            external_id=external_id,
            url=f"https://goszakupki.by/single-source/view/{external_id}",
            title=f"Тендер {external_id}",
        )
        for external_id in ids
    ]
    return ListingPage(tenders=tenders, total=total, page_size=page_size)


class FakeListingSource(GoszakupkiSource):
    def __init__(self, config, pages: dict[int, ListingPage], error_pages=()):
        super().__init__(client=None, config=config)
        self.pages = pages
        self.error_pages = set(error_pages)
        self.requested: list[int] = []

    def fetch_listing_page(self, params, page: int) -> ListingPage:
        self.requested.append(page)
        if page in self.error_pages:
            raise RuntimeError("listing page failed")
        return self.pages[page]


def test_collect_uses_stable_page_size_and_stops_at_last_page(config):
    config = replace(config, extra_keywords=(), max_pages_per_query=5)
    pages = {
        1: make_listing_page([f"a{i}" for i in range(1, 21)], total=21, page_size=20),
        2: make_listing_page(["a21"], total=21, page_size=1),
    }
    source = FakeListingSource(config, pages)

    tenders = source.collect(date(2026, 11, 1), date(2026, 11, 10))
    stats = source.last_collection

    assert source.requested == [1, 2]
    assert len(tenders) == 21
    assert stats.listing_total == 21
    assert stats.listing_collected == 21
    assert stats.expected_pages == 2
    assert stats.page_size == 20
    assert stats.truncated is False
    assert stats.stopped_early is False


def test_collect_marks_truncated_when_max_pages_is_reached(config):
    config = replace(config, extra_keywords=(), max_pages_per_query=2)
    pages = {
        1: make_listing_page([f"a{i}" for i in range(1, 21)], total=100, page_size=20),
        2: make_listing_page([f"a{i}" for i in range(21, 41)], total=100, page_size=20),
    }
    source = FakeListingSource(config, pages)

    tenders = source.collect(date(2026, 11, 1), date(2026, 11, 10))
    stats = source.last_collection

    assert source.requested == [1, 2]
    assert len(tenders) == 40
    assert stats.expected_pages == 5
    assert stats.listing_collected == 40
    assert stats.truncated is True
    assert stats.stopped_early is False


def test_collect_does_not_warn_on_repeat_at_expected_end(config, caplog):
    config = replace(config, extra_keywords=(), max_pages_per_query=5)
    first_page = [f"a{i}" for i in range(1, 21)]
    pages = {
        1: make_listing_page(first_page, total=40, page_size=20),
        2: make_listing_page(first_page, total=40, page_size=20),
    }
    source = FakeListingSource(config, pages)

    with caplog.at_level(logging.INFO, logger="tender_bot.sources.goszakupki"):
        tenders = source.collect(date(2026, 11, 1), date(2026, 11, 10))

    stats = source.last_collection
    assert source.requested == [1, 2]
    assert len(tenders) == 20
    assert stats.stopped_early is False
    repeats = [record for record in caplog.records if "повторяет" in record.message]
    assert repeats
    assert all(record.levelno == logging.INFO for record in repeats)


def test_collect_warns_on_repeat_before_expected_end(config, caplog):
    config = replace(config, extra_keywords=(), max_pages_per_query=5)
    first_page = [f"a{i}" for i in range(1, 21)]
    second_page = ["a1", *[f"b{i}" for i in range(2, 21)]]
    pages = {
        1: make_listing_page(first_page, total=100, page_size=20),
        2: make_listing_page(second_page, total=100, page_size=20),
    }
    source = FakeListingSource(config, pages)

    with caplog.at_level(logging.INFO, logger="tender_bot.sources.goszakupki"):
        tenders = source.collect(date(2026, 11, 1), date(2026, 11, 10))

    stats = source.last_collection
    assert source.requested == [1, 2]
    assert len(tenders) == 20
    assert stats.stopped_early is True
    repeats = [record for record in caplog.records if "повторяется" in record.message]
    assert repeats
    assert any(record.levelno == logging.WARNING for record in repeats)


def test_collect_records_page_error(config):
    config = replace(config, extra_keywords=(), max_pages_per_query=5)
    pages = {
        1: make_listing_page([f"a{i}" for i in range(1, 21)], total=100, page_size=20),
    }
    source = FakeListingSource(config, pages, error_pages={2})

    tenders = source.collect(date(2026, 11, 1), date(2026, 11, 10))
    stats = source.last_collection

    assert len(tenders) == 20
    assert stats.page_errors == 1
    assert stats.stopped_early is True
