from __future__ import annotations

import re
import types
from datetime import date, timedelta

import pytest

from tender_bot.sources.icetrade import (
    IceTradeError,
    IceTradeSource,
    butb_to_external_id,
)

LISTING = """<table id="auctions-list">
<tr><th>Краткое описание предмета закупки</th><th>Наименование заказчика</th><th>Страна</th><th>Номер</th><th>Стоимость</th><th>Предложения до</th></tr>
<tr class="rw-1407157" rel="1407157"><td class="lst"><a href="https://icetrade.by/tenders/all/view/1407157">Выбор субподрядчика</a></td><td>РУП &quot;ПО Белоруснефть&quot;</td><td>BLR</td><td>2026-1407157</td><td>211 584.84 BYN</td><td>18.11.2026</td></tr>
<tr class="rw-1407156 nxt" rel="1407156"><td class="lst"><a href="https://icetrade.by/tenders/all/view/1407156">Выбор субподрядчика (чёт)</a></td><td>РУП &quot;ПО&quot;</td><td>BLR</td><td>2026-1407156</td><td>211 584.84 BYN</td><td>18.11.2026</td></tr>
<tr class="rw-1407151" rel="1407151"><td class="lst"><a href="https://icetrade.by/tenders/all/view/1407151">Выполнение работ</a></td><td>Организация</td><td>BLR</td><td>2026-1407151</td><td>5 665 576.79 BYN</td><td>18.11.2026</td></tr>
</table>
<div>Всего: 3319</div>"""

CARD_WITH_GZ = """<html><body>
<div>Просмотр закупки</div>
<div>Процедура закупки № 2026-1407151</div><div>Конкурс</div>
<div>Отрасль</div><div>Строительство / архитектура</div>
<div>Название процедуры закупки</div><div>Выполнение работ по объекту</div>
<div>Сведения о закупающей организации, организаторе</div>
<div>Наименование, место нахождения, УНП</div><div>закупающей организации</div><div>ГУСП &quot;Березовская ПМК-3&quot;</div>
<div>Контактные номера работников</div><div>закупающей организации (организатора)</div><div>Иванов И., +375</div>
<div>Дата размещения приглашения</div><div>11.11.2026</div>
<div>Дата окончания приема предложений</div><div>18.11.2026</div>
<div>Общая ориентировочная стоимость закупки</div><div>5 665 576.79</div><div>BYN</div>
<div>Место поставки товара, выполнения работ, оказания услуг</div><div>Республика Беларусь, Брестская область, 224133, г. Береза</div>
<div>Код группировки предмета закупки по ОКРБ</div><div>43.12.12.400</div>
<a href="https://goszakupki.by/etrade/view/3833599">открыть приглашение на площадке</a>
</body></html>"""

CARD_WITH_GZ_REQUEST = """<html><body>
<div>Просмотр закупки</div>
<div>Процедура закупки № 2026-1407406</div><div>Запрос ценовых предложений</div>
<div>Отрасль</div><div>Строительство / архитектура</div>
<div>Название процедуры закупки</div><div>Гравийно-песчаная смесь С2</div>
<div>Сведения о закупающей организации, организаторе</div>
<div>Наименование, место нахождения, УНП</div><div>закупающей организации</div><div>ДЭУ №35</div>
<div>Дата окончания приема предложений</div><div>18.11.2026</div>
<div>Общая ориентировочная стоимость закупки</div><div>1 000.00</div><div>BYN</div>
<div>Место поставки товара, выполнения работ, оказания услуг</div><div>Республика Беларусь, Витебская область, г. Витебск</div>
<a href="https://www.goszakupki.by/request/view/3835230">открыть приглашение на площадке</a>
<a href="https://www.goszakupki.by/request/get-file/3835230?c=detail&amp;f=0">скачать</a>
</body></html>"""

CARD_NO_GZ = """<html><body>
<div>Просмотр закупки</div>
<div>Процедура закупки № 2026-1407157</div><div>Запрос ценовых предложений</div>
<div>Название процедуры закупки</div><div>Выбор субподрядчика</div>
<div>Наименование, место нахождения, УНП</div><div>закупающей организации</div><div>РУП &quot;ПО Белоруснефть&quot;</div>
<div>Дата окончания приема предложений</div><div>18.11.2026</div>
<div>Место поставки товара, выполнения работ, оказания услуг</div><div>Республика Беларусь, Витебская область, Докшицкий район</div>
</body></html>"""


def test_butb_spare_mapping():
    # BUTB lot numbers map to the icetrade external_id we store (dedup spare).
    assert butb_to_external_id("MR20261111400731 / 2026-1407149") == "ice1407149"
    assert butb_to_external_id("EZ20261109400112 / -") is None
    assert butb_to_external_id("706112 / 4888250 / -") is None
    assert butb_to_external_id("") is None
    assert butb_to_external_id(None) is None


def test_parse_listing():
    src = IceTradeSource.__new__(IceTradeSource)
    rows = src.parse_listing(LISTING)
    assert len(rows) == 3  # чётные строки (класс ' nxt') тоже входят
    first = rows[0]
    assert first["card_id"] == 1407157
    assert first["title"] == "Выбор субподрядчика"
    assert first["customer"] == 'РУП "ПО Белоруснефть"'
    assert first["number"] == "2026-1407157"
    assert first["price_raw"] == "211 584.84 BYN"
    assert first["deadline"] == "18.11.2026"
    assert "/tenders/all/view/1407157" in first["url"]
    assert rows[1]["card_id"] == 1407156
    assert rows[1]["title"] == "Выбор субподрядчика (чёт)"


def test_parse_listing_rows_equal_unique_card_links():
    import re as _re

    src = IceTradeSource.__new__(IceTradeSource)
    rows = src.parse_listing(LISTING)
    links = set(_re.findall(r"/tenders/all/view/(\d+)", LISTING))
    assert len(rows) == len(links)
    assert {str(r["card_id"]) for r in rows} == links


def test_parse_card_maps_to_goszakupki():
    src = IceTradeSource.__new__(IceTradeSource)
    listing = {
        "card_id": "1407151",
        "url": "https://icetrade.by/tenders/all/view/1407151",
        "title": "x",
        "price_raw": "5 665 576.79 BYN",
        "number": "2026-1407151",
        "deadline": "18.11.2026",
    }
    tender, gz = src.parse_card(CARD_WITH_GZ, listing)
    assert gz == "3833599"
    assert tender.source == "goszakupki"
    assert tender.external_id == "auc0003833599"
    assert tender.url == "https://goszakupki.by/etrade/view/3833599"
    assert tender.customer == 'ГУСП "Березовская ПМК-3"'
    assert tender.procedure == "Конкурс"
    assert tender.deadline == "18.11.2026"
    assert tender.price_byn == 5665576.79
    assert tender.region == "Брестская область"
    assert "Брестская область" in tender.delivery_place
    assert tender.okrb == "43.12.12.400"
    assert tender.industry.startswith("Строительство")


@pytest.mark.parametrize(
    "prefix",
    [
        "request",
        "etrade",
        "marketing",
        "single-source",
        "auction",
        "limited",
        "two-stage-first",
        "two-stage-second",
    ],
)
def test_parse_card_maps_goszakupki_view_links(prefix):
    # Live icetrade cards link to https://www.goszakupki.by/request/view/<id>,
    # not only /etrade/view/. Missing that form produced cross-source duplicates.
    src = IceTradeSource.__new__(IceTradeSource)
    listing = {
        "card_id": "1407406",
        "url": "https://icetrade.by/tenders/all/view/1407406",
        "title": "Гравийно-песчаная смесь С2",
        "number": "2026-1407406",
        "price_raw": "1 000.00 BYN",
        "deadline": "18.11.2026",
    }
    html = CARD_WITH_GZ_REQUEST.replace(
        "https://www.goszakupki.by/request/view/3835230",
        f"https://www.goszakupki.by/{prefix}/view/3835230",
    )
    tender, gz = src.parse_card(html, listing)
    assert gz == "3835230"
    assert tender.source == "goszakupki"
    assert tender.external_id == "auc0003835230"
    assert tender.url == f"https://goszakupki.by/{prefix}/view/3835230"


def test_parse_card_without_gz_link_uses_ice_source():
    src = IceTradeSource.__new__(IceTradeSource)
    listing = {"card_id": "1407157", "url": "u", "title": "t", "number": "2026-1407157",
               "price_raw": "211 584.84 BYN", "deadline": "18.11.2026"}
    tender, gz = src.parse_card(CARD_NO_GZ, listing)
    assert gz is None
    assert tender.source == "icetrade"
    assert tender.external_id == "ice1407157"
    assert tender.procedure == "Запрос ценовых предложений"
    assert tender.region == "Витебская область"


# --- watermark (bot_state) + atomic capture ---------------------------------
class FakeIceDb:
    def __init__(self, seed: int = 0):
        self.watermark = int(seed)
        self.committed: list[tuple[int, str, str]] = []  # (card_id, source, external_id)

    def get_icetrade_watermark(self) -> int:
        return self.watermark

    def commit_icetrade_capture(self, card_id, source, external_id, tender):
        self.watermark = int(card_id)
        self.committed.append((int(card_id), source, external_id))


def _listing(ids):
    rows = "".join(
        f'<tr class="rw-{i}{" nxt" if i % 2 == 0 else ""}" rel="{i}">'
        f'<td class="lst"><a href="https://icetrade.by/tenders/all/view/{i}">Заголовок {i}</a></td>'
        f"<td>Заказчик</td><td>BLR</td><td>2026-{i}</td><td>10 BYN</td><td>18.11.2026</td></tr>"
        for i in ids
    )
    return (
        f'<html><table id="auctions-list"><tr>'
        f"<th>Краткое описание</th><th>З</th><th>С</th><th>Н</th><th>Стоимость</th><th>Предложения до</th></tr>"
        f"{rows}</table><div>Всего: {len(ids)}</div></html>"
    )


def _card(cid):
    return (
        "<html><body>"
        f"<div>Процедура закупки № 2026-{cid}</div><div>Конкурс</div>"
        f"<div>Название процедуры закупки</div><div>Заголовок {cid}</div>"
        "<div>Сведения о закупающей организации, организаторе</div>"
        "<div>Наименование, место нахождения, УНП</div><div>закупающей организации</div>"
        "<div>Организация</div>"
        f"<div>Дата окончания приема предложений</div><div>18.11.2026</div>"
        "<div>Место поставки товара, выполнения работ, оказания услуг</div>"
        "<div>г. Витебск, ул. 1</div></body></html>"
    )


def _make_source(fake_db, pages, fetched=None, cap=15, fail_cards=()):
    src = IceTradeSource.__new__(IceTradeSource)
    src._db = fake_db
    src._min_delay = 0.0
    src.config = types.SimpleNamespace(
        request_timeout=30, request_delay=0.0, icetrade_max_pages=cap
    )
    fails = {int(x) for x in fail_cards}

    def fake_get(url):
        m = re.search(r"[?&]p=(\d+)", url)
        p = int(m.group(1)) if m else 1
        if fetched is not None:
            fetched.append(p)
        return _listing(pages.get(p, []))

    def fake_card(cid):
        if int(cid) in fails:
            raise IceTradeError(f"fail {cid}")
        return _card(cid)

    src._get = fake_get
    src._get_card = fake_card
    src.capped = False
    src.last_collection = None
    return src


TODAY = date(2026, 11, 12)


def test_collect_ascending_and_watermark_stops():
    pages = {1: [5, 4, 3, 2, 1]}
    fake = FakeIceDb(seed=0)
    src = _make_source(fake, pages)

    res = src.collect(TODAY - timedelta(days=2), TODAY)
    assert sorted(r.external_id for r in res) == ["ice1", "ice2", "ice3", "ice4", "ice5"]
    assert fake.watermark == 5
    assert [c[0] for c in fake.committed] == [1, 2, 3, 4, 5]

    # повтор: все id <= знака -> сразу остановка
    res2 = src.collect(TODAY - timedelta(days=2), TODAY)
    assert res2 == []
    assert fake.watermark == 5


def test_collect_after_card_failure_resumes_next_run():
    pages = {1: [5, 4, 3, 2, 1]}
    fake = FakeIceDb(seed=0)
    src = _make_source(fake, pages, fail_cards=(2,))

    with pytest.raises(IceTradeError):
        src.collect(TODAY - timedelta(days=2), TODAY)
    assert fake.watermark == 1  # карточка 1 сохранена, 2 упала -> знак 1
    assert [c[0] for c in fake.committed] == [1]

    # следующий запуск добирает хвост
    src2 = _make_source(fake, pages)
    res = src2.collect(TODAY - timedelta(days=2), TODAY)
    assert sorted(r.external_id for r in res) == ["ice2", "ice3", "ice4", "ice5"]
    assert fake.watermark == 5


def test_collect_end_of_list_processes_all_fetched():
    # Конца списка достаточно: обрабатываем по возрастанию всё, что увидели.
    pages = {1: [3, 2]}
    fake = FakeIceDb(seed=0)
    src = _make_source(fake, pages)

    res = src.collect(TODAY - timedelta(days=2), TODAY)
    assert sorted(r.external_id for r in res) == ["ice2", "ice3"]
    assert fake.watermark == 3
    assert src.capped is False
    assert [c[0] for c in fake.committed] == [2, 3]


def test_collect_page_cap_marks_capped_and_keeps_tail():
    pages = {1: list(range(2, 102))}  # 100 новых, но watermark далеко внизу
    fake = FakeIceDb(seed=0)
    src = _make_source(fake, pages, cap=1)

    res = src.collect(TODAY - timedelta(days=2), TODAY)
    assert res == []
    assert fake.watermark == 0
    assert src.capped is True
    assert fake.committed == []