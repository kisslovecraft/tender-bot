from __future__ import annotations

from tender_bot.protocols import parse_protocol, protocol_file_url, protocol_url

REQUEST_PROTOCOL = """
<html><body>
<h1>Протокол оценки и сравнения предложений</h1>
<p>Протокол оценки и сравнения предложений № auc0003869207 по лоту №1</p>
<p>Рассмотрев предложения от 2 участников по лоту №1, комиссия приняла решение:</p>
<table>
<tr><td>1</td>
<td>Регистрационный номер: 10820</td>
<td>Наименование: [данные скрыты]</td>
<td>Ценовое предложение: 28 854.29 BYN</td>
<td>Решение закупающей организации (организатора): допущено</td></tr>
<tr><td>2</td>
<td>Регистрационный номер: 10821</td>
<td>Наименование: [данные скрыты]</td>
<td>Ценовое предложение: 30 100.00 BYN</td>
<td>Решение закупающей организации (организатора): отклонено</td></tr>
</table>
<p>Участником-победителем выбрать участника № 10820 с ценой договора 28 854.29 BYN</p>
</body></html>
"""

AUCTION_PROTOCOL = """
<html><body>
<p>Рассмотрев вторые разделы аукционных предложений от 2 участников по лоту №1:</p>
<p>1 Регистрационный номер: 42688 Ставка: 1 032 747.45 BYN Решение: соответствует</p>
<p>2 Регистрационный номер: 42573 Ставка: 1 033 785.39 BYN Решение: соответствует</p>
<p>Участником-победителем выбрать участника № 42688 с ценой договора 1 032 747.45 BYN</p>
</body></html>
"""

AUCTION_TABLE_PROTOCOL = """
<html><body>
<p>Протокол торгов</p>
<table>
<tr><th>Код участника</th><th>Организация</th><th>Дата подачи</th></tr>
<tr><td>72986</td><td>ООО "АрхСтрой"</td><td>27.11.2026 11:14</td></tr>
<tr><td>19212</td><td>ООО "Зубр"</td><td>27.11.2026 13:23</td></tr>
</table>
<p>Ход торгов</p>
<table>
<tr><th>№</th><th>Дата</th><th>Код участника</th><th>Ценовое предложение, BYN</th><th>Организация</th></tr>
<tr><td>1</td><td>04.12.2026 09:15</td><td>72986</td><td>9 607.48</td><td>ООО "АрхСтрой"</td></tr>
<tr><td>2</td><td>04.12.2026 09:16</td><td>19212</td><td>9 597.87</td><td>ООО "Зубр"</td></tr>
<tr><td>3</td><td>04.12.2026 09:17</td><td>72986</td><td>9 588.25</td><td>ООО "АрхСтрой"</td></tr>
</table>
<p>Победитель: 72986 с ценой договора 9 588.25 BYN</p>
</body></html>
"""

AUCTION_NO_BIDS = """
<html><body>
<p>Протокол торгов</p>
<table>
<tr><th>Код участника</th><th>Организация</th><th>Дата подачи</th></tr>
<tr><td>33375</td><td>ООО "Вимала"</td><td>13.11.2026 14:13</td></tr>
<tr><td>90688</td><td>данные скрыты</td><td>16.11.2026 11:50</td></tr>
</table>
<p>В ходе торгов не сделано ни одной ставки</p>
</body></html>
"""

SINGLE_SOURCE_PROTOCOL = """
<html><body>
<p>Информация по результатам изучения документов, закупки из одного источника
№ auc0003890139 по лоту №1</p>
<p>1 Наименование (фамилия, имя, отчество – для физического лица, в том числе ИП):
ООО "ТеплоЭнергоСпектр" Место нахождения: г. Минск УНП: 193234198
Цена: 1 777.01 BYN Решение заказчика (организатора): соответствует</p>
<p>2 Наименование (фамилия, имя, отчество – для физического лица, в том числе ИП):
ООО "Юнипро Инжиниринг" Место нахождения: г. Минск УНП: 193491757
Цена: 4 993.00 BYN Решение заказчика (организатора): соответствует</p>
<p>Результаты рассмотрения документов и (или) сведений:</p>
<p>1 Наименование (фамилия, имя, отчество – для физического лица, в том числе ИП):
ООО "ТеплоЭнергоСпектр" УНП: 193234198
Выбран поставщиком (подрядчиком, исполнителем): Да
Цена товара (работы, услуги): 1 777.01 BYN</p>
<p>2 Наименование (фамилия, имя, отчество – для физического лица, в том числе ИП):
ООО "Юнипро Инжиниринг" УНП: 193491757
Выбран поставщиком (подрядчиком, исполнителем): Нет</p>
</body></html>
"""


def test_protocol_url_from_view_page():
    url = "https://goszakupki.by/request/view/3869207"
    assert protocol_url(url) == (
        "https://goszakupki.by/request/wprotocol/3869207?lot_id=1"
    )
    auction = "https://goszakupki.by/auction/view/3824958"
    assert protocol_url(auction, lot_id=2) == (
        "https://goszakupki.by/auction/bprotocol/3824958?lot_id=2"
    )


def test_protocol_url_ignores_unknown_pages():
    assert protocol_url("https://goszakupki.by/tenders/posted") == ""
    assert protocol_url("") == ""


def test_protocol_file_url_per_procedure_kind():
    assert protocol_file_url(
        "https://goszakupki.by/etrade/view/3887993", lot_id=1
    ) == (
        "https://goszakupki.by/etrade/get-win-protocol/3887993"
        "?lot_id=1&f=0&download=1"
    )
    assert protocol_file_url(
        "https://goszakupki.by/single-source/view/3888126", lot_id=2
    ) == (
        "https://goszakupki.by/single-source/get-ess-protocol/3888126"
        "?lot_id=2&f=0&download=1"
    )
    assert protocol_file_url(
        "https://goszakupki.by/auction/view/3860279", lot_id=3
    ) == (
        "https://goszakupki.by/auction/download/3860279"
        "?c=bProtocol&lot_id=3"
    )
    assert protocol_file_url("https://icetrade.by/tenders/all/view/1") == ""


def test_parse_request_protocol():
    data = parse_protocol(REQUEST_PROTOCOL)

    assert data["participants"] == 2
    assert len(data["bids"]) == 2
    assert data["min_price_byn"] == 28854.29
    assert data["max_price_byn"] == 30100.0
    assert data["winner_price_byn"] == 28854.29
    assert data["winner_reg"] == "10820"
    assert data["state"] == "winner"
    assert data["bids"][0]["decision"].startswith("допущено")


def test_parse_auction_protocol_uses_stavka():
    data = parse_protocol(AUCTION_PROTOCOL)

    assert data["participants"] == 2
    assert data["min_price_byn"] == 1032747.45
    assert data["winner_price_byn"] == 1032747.45
    assert all(bid["price"] for bid in data["bids"])


def test_parse_auction_table_protocol():
    data = parse_protocol(AUCTION_TABLE_PROTOCOL)

    assert data["participants"] == 2
    assert data["min_price_byn"] == 9588.25
    assert data["max_price_byn"] == 9597.87
    assert data["winner_price_byn"] == 9588.25
    assert data["winner_reg"] == "72986"
    assert "АрхСтрой" in data["winner_name"]
    assert len(data["bids"]) == 2
    assert data["state"] == "winner"


def test_parse_auction_no_bids_protocol():
    data = parse_protocol(AUCTION_NO_BIDS)

    assert data["participants"] == 2
    assert data["bids"] == []
    assert data["min_price_byn"] is None
    assert data["state"] == "empty"


def test_parse_single_source_protocol():
    # Раньше такие протоколы читались как «заявок нет»: формат другой, без
    # «Регистрационного номера». На auc0003890139 было две заявки.
    data = parse_protocol(SINGLE_SOURCE_PROTOCOL)

    assert data["participants"] == 2
    assert data["min_price_byn"] == 1777.01
    assert data["max_price_byn"] == 4993.0
    assert data["winner_price_byn"] == 1777.01
    assert "ТеплоЭнергоСпектр" in data["winner_name"]
    assert data["state"] == "winner"
    assert [bid["decision"] for bid in data["bids"]] == [
        "соответствует",
        "соответствует",
    ]


def test_parse_empty_page_has_no_bids():
    data = parse_protocol("<html><body>404</body></html>")

    assert data["bids"] == []
    assert data["participants"] is None
    assert data["min_price_byn"] is None
    assert data["state"] == ""


class _StubResponse:
    def __init__(self, text: str):
        self.text = text


class _StubClient:
    def __init__(self, *, text: str = "", error: Exception | None = None):
        self.text = text
        self.error = error
        self.calls = 0

    def get(self, url: str):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return _StubResponse(self.text)


def _tender(external_id: str = "auc0003890139"):
    from types import SimpleNamespace

    number = external_id[3:]
    return SimpleNamespace(
        source="goszakupki",
        external_id=external_id,
        url=f"https://goszakupki.by/single-source/view/{number}",
    )


def test_refresh_marks_missing_protocol_as_pending(db):
    from tender_bot.http import HttpError
    from tender_bot.protocols import ProtocolFetcher

    fetcher = ProtocolFetcher(_StubClient(error=HttpError(404, "x")))
    stats = fetcher.refresh(db, [_tender()])

    row = db.tender_proposals("goszakupki", "auc0003890139")
    assert stats == {
        "checked": 1,
        "with_bids": 0,
        "pending": 1,
        "empty": 0,
        "skipped": 0,
        "errors": 0,
    }
    assert row is not None
    assert row["state"] == "pending"
    assert row["participants"] is None


def test_refresh_does_not_cache_server_errors(db):
    from tender_bot.http import HttpError
    from tender_bot.protocols import ProtocolFetcher

    fetcher = ProtocolFetcher(_StubClient(error=HttpError(500, "x")))
    stats = fetcher.refresh(db, [_tender()])

    assert stats["errors"] == 1
    assert stats["checked"] == 0
    # 500 is a server problem, not «заявок нет»: the next digest must retry.
    assert db.tender_proposals("goszakupki", "auc0003890139") is None


def test_refresh_discovers_auction_bprotocol_and_lot(db):
    from types import SimpleNamespace

    from tender_bot.http import HttpError
    from tender_bot.protocols import ProtocolFetcher

    view_url = "https://goszakupki.by/auction/view/3899999"
    protocol_url = "https://goszakupki.by/auction/bprotocol/3899999?lot_id=3"
    pages = {
        view_url: '<a href="/auction/bprotocol/3899999?lot_id=3">Протокол торгов</a>',
        protocol_url: AUCTION_TABLE_PROTOCOL,
    }

    class _UrlStub:
        def get(self, url: str):
            if url not in pages:
                raise HttpError(404, "not found")
            return _StubResponse(pages[url])

    fetcher = ProtocolFetcher(_UrlStub())
    tender = SimpleNamespace(
        source="goszakupki",
        external_id="auc0003899999",
        url=view_url,
    )

    stats = fetcher.refresh(db, [tender])

    row = db.tender_proposals("goszakupki", "auc0003899999", lot_id=3)
    assert stats["with_bids"] == 1
    assert row["state"] == "winner"
    assert row["participants"] == 2
    assert row["min_price_byn"] == 9588.25
    assert row["winner_reg"] == "72986"
    assert "АрхСтрой" in row["winner_name"]
    assert row["url"] == protocol_url


def test_refresh_keeps_each_lot_separately(db):
    from types import SimpleNamespace

    from tender_bot.http import HttpError
    from tender_bot.protocols import ProtocolFetcher

    view_url = "https://goszakupki.by/auction/view/3899998"
    pages = {
        view_url: (
            '<a href="/auction/bprotocol/3899998?lot_id=1">лот 1</a>'
            '<a href="/auction/bprotocol/3899998?lot_id=2">лот 2</a>'
        ),
        "https://goszakupki.by/auction/bprotocol/3899998?lot_id=1": AUCTION_TABLE_PROTOCOL,
        "https://goszakupki.by/auction/bprotocol/3899998?lot_id=2": AUCTION_TABLE_PROTOCOL,
    }

    class _UrlStub:
        def get(self, url: str):
            if url not in pages:
                raise HttpError(404, "not found")
            return _StubResponse(pages[url])

    tender = SimpleNamespace(
        source="goszakupki",
        external_id="auc0003899998",
        url=view_url,
    )

    stats = ProtocolFetcher(_UrlStub()).refresh(db, [tender])

    rows = db.conn.execute(
        "SELECT lot_id, participants FROM tender_proposals "
        "WHERE external_id = 'auc0003899998' ORDER BY lot_id"
    ).fetchall()
    summary = db.tender_proposals_summary("goszakupki", "auc0003899998")
    assert stats["with_bids"] == 1
    assert [(row["lot_id"], row["participants"]) for row in rows] == [
        (1, 2),
        (2, 2),
    ]
    assert summary["participants"] == 4
    assert len(summary["bids"]) == 4
    assert summary["lot_count"] == 2
    assert summary["winner_lot"] == 1
    assert summary["winner_count"] == 2
    assert len(summary["lot_winners"]) == 2
    assert summary["state"] == "winner"


def test_refresh_saves_single_source_bids(db):
    from tender_bot.protocols import ProtocolFetcher

    fetcher = ProtocolFetcher(_StubClient(text=SINGLE_SOURCE_PROTOCOL))
    stats = fetcher.refresh(db, [_tender()])

    row = db.tender_proposals("goszakupki", "auc0003890139")
    assert stats["with_bids"] == 1
    assert row["state"] == "winner"
    assert row["participants"] == 2
    assert row["min_price_byn"] == 1777.01
    assert "ТеплоЭнергоСпектр" in row["winner_name"]
    assert len(row["bids"]) == 2

