from __future__ import annotations

from tender_bot.models import Analysis, Tender, TenderResult
from tender_bot.topics import (
    TOPIC_CONSTRUCTION,
    TOPIC_EQUIPMENT,
    TOPIC_RAILWAY,
    TOPIC_ORDER,
    assign_topic,
    topic_label,
)


def make_result(category: str, title: str) -> TenderResult:
    tender = Tender(
        source="goszakupki",
        external_id="auc1",
        url="https://goszakupki.by/single-source/view/1",
        title=title,
        deadline="31.12.2027",
    )
    analysis = Analysis(score=7, relevant=True, category=category, model="m")
    return TenderResult(tender=tender, analysis=analysis)


def test_topic_order_and_labels():
    assert TOPIC_ORDER == (TOPIC_RAILWAY, TOPIC_CONSTRUCTION, TOPIC_EQUIPMENT)
    assert topic_label(TOPIC_RAILWAY) == "🚂 Железка"
    assert topic_label(TOPIC_CONSTRUCTION) == "🏗 Стройка и материалы"
    assert topic_label(TOPIC_EQUIPMENT) == "🚜 Аренда техники"
    assert topic_label("unknown") == "unknown"


def test_railway_by_category():
    assert assign_topic(make_result("ЖД-работы", "Укладка плит на переезде")) == TOPIC_RAILWAY
    assert assign_topic(make_result("ЖД-материалы", "Купля профилей")) == TOPIC_RAILWAY


def test_railway_by_title():
    result = make_result("строительство", "Закупка профилей резиновых на рельс Р65")
    assert assign_topic(result) == TOPIC_RAILWAY

    result = make_result("материалы", "Комплект настила из плит железнодорожного переезда")
    assert assign_topic(result) == TOPIC_RAILWAY


def test_equipment_by_category():
    assert (
        assign_topic(make_result("Перевозка сыпучих материалов", "Закупка бетонной смеси"))
        == TOPIC_EQUIPMENT
    )
    assert assign_topic(make_result("техника", "Аренда автокрана")) == TOPIC_EQUIPMENT


def test_equipment_by_title():
    for title in (
        "Аренда экскаватора",
        "Услуги манипулятора с экипажем",
        "Доставка и разгрузка самосвалом",
        "Аренда генератора",
    ):
        assert assign_topic(make_result("прочее", title)) == TOPIC_EQUIPMENT


def test_materials_we_haul_go_to_equipment():
    # Поставка/перевозка материалов своей техникой — тема техники.
    for title in (
        "Песок",
        "Поставка песка",
        "Щебень фракций 5-20",
        "Закупка товарного бетона",
        "Плиты перекрытия",
    ):
        assert assign_topic(make_result("прочее", title)) == TOPIC_EQUIPMENT, title


def test_railway_materials_win_over_equipment():
    # В ЖД поставка материалов тоже относится к железке, а не к технике.
    result = make_result(
        "прочее",
        "Закупка комплекта настила из железобетонных плит железнодорожного переезда",
    )
    assert assign_topic(result) == TOPIC_RAILWAY


def test_construction_is_default():
    result = make_result("ремонт кровли", "Текущий ремонт шиферной кровли")
    assert assign_topic(result) == TOPIC_CONSTRUCTION

    result = make_result("строительство", "Выбор подрядчика на СМР по строительству объекта")
    assert assign_topic(result) == TOPIC_CONSTRUCTION


def test_construction_does_not_leak_equipment_keyword():
    # "кран" не должен уводить строительные работы в тему техники, если это
    # не про нашу технику; здесь категория ремонт и про кран ничего нет.
    assert (
        assign_topic(make_result("ремонт помещений", "Текущий ремонт кабинетов"))
        == TOPIC_CONSTRUCTION
    )