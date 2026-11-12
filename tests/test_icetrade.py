from __future__ import annotations

from tender_bot.sources.icetrade import IceTradeSource

LISTING = """<table id="auctions-list">
<tr><th>Краткое описание предмета закупки</th><th>Наименование заказчика</th><th>Страна</th><th>Номер</th><th>Стоимость</th><th>Предложения до</th></tr>
<tr class="rw-1407157" rel="1407157"><td class="lst"><a href="https://icetrade.by/tenders/all/view/1407157">Выбор субподрядчика</a></td><td>РУП &quot;ПО Белоруснефть&quot;</td><td>BLR</td><td>2026-1407157</td><td>211 584.84 BYN</td><td>18.11.2026</td></tr>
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

CARD_NO_GZ = """<html><body>
<div>Просмотр закупки</div>
<div>Процедура закупки № 2026-1407157</div><div>Запрос ценовых предложений</div>
<div>Название процедуры закупки</div><div>Выбор субподрядчика</div>
<div>Наименование, место нахождения, УНП</div><div>закупающей организации</div><div>РУП &quot;ПО Белоруснефть&quot;</div>
<div>Дата окончания приема предложений</div><div>18.11.2026</div>
<div>Место поставки товара, выполнения работ, оказания услуг</div><div>Республика Беларусь, Витебская область, Докшицкий район</div>
</body></html>"""


def test_parse_listing():
    src = IceTradeSource.__new__(IceTradeSource)
    rows = src.parse_listing(LISTING)
    assert len(rows) == 2
    first = rows[0]
    assert first["card_id"] == "1407157"
    assert first["title"] == "Выбор субподрядчика"
    assert first["customer"] == 'РУП "ПО Белоруснефть"'
    assert first["number"] == "2026-1407157"
    assert first["price_raw"] == "211 584.84 BYN"
    assert first["deadline"] == "18.11.2026"
    assert "/tenders/all/view/1407157" in first["url"]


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
    assert tender.external_id == "auc3833599"
    assert tender.url == "https://goszakupki.by/etrade/view/3833599"
    assert tender.customer == 'ГУСП "Березовская ПМК-3"'
    assert tender.procedure == "Конкурс"
    assert tender.deadline == "18.11.2026"
    assert tender.price_byn == 5665576.79
    assert tender.region == "Брестская область"
    assert "Брестская область" in tender.delivery_place
    assert tender.okrb == "43.12.12.400"
    assert tender.industry.startswith("Строительство")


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