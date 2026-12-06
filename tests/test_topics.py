from __future__ import annotations

from tender_bot.models import Analysis, Tender, TenderResult
from tender_bot.topics import (
    REGION_OTHER,
    REGION_UNKNOWN,
    REGION_VITEBSK,
    TOPIC_CONSTRUCTION,
    TOPIC_EQUIPMENT,
    TOPIC_RAILWAY,
    TOPIC_ORDER,
    assign_topic,
    classify_region_text,
    normalize_topic,
    region_allowed,
    tender_region,
    topic_for_text,
    topic_label,
)


def make_result(category: str, title: str, topic: str = "") -> TenderResult:
    tender = Tender(
        source="goszakupki",
        external_id="auc1",
        url="https://goszakupki.by/single-source/view/1",
        title=title,
        deadline="31.12.2027",
    )
    analysis = Analysis(
        score=7, relevant=True, category=category, topic=topic, model="m"
    )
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


def test_repair_with_insulation_stays_construction():
    # «утеплитель» содержит «плит», «пищеблок» — «щеб», «оконный блок» —
    # «блок»; ремонт из-за этого не должен попадать в аренду техники.
    for title in (
        "Текущий ремонт по замене части утеплителя на кровле "
        'в ГУО "Средняя школа №18 г. Витебска"',
        "Текущий ремонт 1 этажа пищеблока ГУО «Гимназия №2 г. Витебска»",
        "Текущий ремонт по замене оконных блоков учебных классов",
        "Грунтовка глубокого проникновения",
    ):
        assert assign_topic(make_result("прочее", title)) == TOPIC_CONSTRUCTION, title


def test_electronics_category_does_not_mean_equipment():
    # «Электротехника» содержит «техника», но это не аренда техники.
    assert (
        assign_topic(
            make_result(
                "Электротехника > Осветительное оборудование",
                "Светильники для выполнения работ по текущему ремонту",
            )
        )
        == TOPIC_CONSTRUCTION
    )
    assert (
        assign_topic(make_result("Аренда техники", "Башенный кран"))
        == TOPIC_EQUIPMENT
    )


def test_equipment_rental_still_wins_over_work_words():
    # «работы по» в названии аренды не должны уводить её в стройку.
    for title in (
        "Аренда автомобильных кранов с экипажем",
        "Аренда строительной техники с экипажем для выполнения работ",
        "Услуги по перевозке дорожно-строительных материалов самосвалами",
    ):
        assert assign_topic(make_result("прочее", title)) == TOPIC_EQUIPMENT, title


def test_ai_topic_wins_over_keywords():
    # AI says construction: a railway-sounding word in the title must not
    # override it. This is the main reason for AI routing.
    result = make_result(
        "монтаж металлоконструкций",
        "Монтаж каркаса и профлиста на рельсовом складе",
        topic=TOPIC_CONSTRUCTION,
    )
    assert assign_topic(result) == TOPIC_CONSTRUCTION

    result = make_result(
        "Услуги техники",
        "Аренда экскаватора",
        topic=TOPIC_RAILWAY,
    )
    assert assign_topic(result) == TOPIC_RAILWAY


def test_missing_or_invalid_ai_topic_falls_back_to_keywords():
    assert (
        assign_topic(make_result("прочее", "Укладка рельсов", topic=""))
        == TOPIC_RAILWAY
    )
    assert (
        assign_topic(make_result("прочее", "Укладка рельсов", topic="unknown"))
        == TOPIC_RAILWAY
    )


def test_normalize_topic_aliases():
    assert normalize_topic("railway") == TOPIC_RAILWAY
    assert normalize_topic(" ЖД ") == TOPIC_RAILWAY
    assert normalize_topic("железнодорожные работы") == TOPIC_RAILWAY
    assert normalize_topic("construction") == TOPIC_CONSTRUCTION
    assert normalize_topic("Строительство") == TOPIC_CONSTRUCTION
    assert normalize_topic("equipment") == TOPIC_EQUIPMENT
    assert normalize_topic("техника") == TOPIC_EQUIPMENT
    assert normalize_topic("неизвестно") == ""


def test_ai_topic_controls_region_scope():
    # AI says railway -> allowed anywhere in Belarus.
    railway = make_result("прочее", "Работы на объекте", topic=TOPIC_RAILWAY)
    railway.tender.delivery_place = "г. Могилев"
    assert region_allowed(railway) is True

    # AI says construction -> outside Vitebsk is dropped even if the title
    # contains a railway-sounding word.
    construction = make_result(
        "прочее",
        "Монтаж каркаса возле рельсового склада",
        topic=TOPIC_CONSTRUCTION,
    )
    construction.tender.delivery_place = "г. Могилев"
    assert region_allowed(construction) is False


def test_classify_region_vitebsk():
    for text in (
        "Республика Беларусь, Витебская область, г. Витебск, ул. Гоголя, 2",
        "210010, г. Витебск, ул. Суворова, 16",
        "Витебский район, аг. Задубровье, ул. Садовая, 19",
        "Витебская обл., Витебский р-н, д. Новка",
    ):
        assert classify_region_text(text) == REGION_VITEBSK, text


def test_classify_region_other():
    for text in (
        "г. Полоцк, ул. Войкова, 5",
        "Витебская область, Оршанский р-н, РМТК",
        "г.Орша, ул.Ленина, 59",
        "Могилевская область, г. Могилев",
        "Республика Беларусь, Минск",
    ):
        assert classify_region_text(text) == REGION_OTHER, text


def test_classify_region_unknown():
    for text in (
        "В соответствии с документацией о закупке (прилагается отдельным файлом).",
        "Согласно техническому заданию.",
        "Витебская область",
        "",
    ):
        assert classify_region_text(text) == REGION_UNKNOWN, text


def test_region_allowed_railway_anywhere():
    result = make_result("ЖД-работы", "Укладка рельсов")
    result.tender.delivery_place = "г. Могилев"
    assert region_allowed(result) is True

    result.tender.region = "Могилевская область"
    result.tender.delivery_place = ""
    assert region_allowed(result) is True


def test_region_allowed_construction_equipment_local_only():
    for category, title in (("ремонт", "Текущий ремонт кровли"), ("техника", "Аренда экскаватора")):
        local = make_result(category, title)
        local.tender.delivery_place = "г. Витебск, ул. 1"
        assert region_allowed(local) is True

        raion = make_result(category, title)
        raion.tender.delivery_place = "Витебский район, аг. Добросельцы"
        assert region_allowed(raion) is True

        unknown = make_result(category, title)
        unknown.tender.delivery_place = "согласно документации"
        assert region_allowed(unknown) is True

        far = make_result(category, title)
        far.tender.delivery_place = "г. Орша, ул. 1"
        assert region_allowed(far) is False

        far2 = make_result(category, title)
        far2.tender.delivery_place = "г. Полоцк"
        assert region_allowed(far2) is False


def test_tender_region_uses_delivery_place_then_region():
    result = make_result("ремонт", "Ремонт")
    result.tender.delivery_place = ""
    result.tender.region = "Витебская область"
    assert tender_region(result.tender) == REGION_UNKNOWN

    result.tender.delivery_place = "г. Витебск"
    assert tender_region(result.tender) == REGION_VITEBSK


def test_railway_traps_do_not_route_to_railway_topic():
    for title in (
        "Реконструкция улицы с переустройством трубы-переезда через канал",
        "Текущий ремонт ограждения ГУО «Железнодорожного района г. Витебска»",
        "Поставка шпалерных столбов",
        "Закупка вагона-бытовки на шасси",
        "Аренда автобуса-вагона",
    ):
        assert topic_for_text(title) != TOPIC_RAILWAY, title


def test_real_railway_title_still_routes_to_railway_topic():
    for title in (
        "Рихтовка железнодорожного пути",
        "Замена шпал и рельсов",
        "Устройство настила железнодорожного переезда",
    ):
        assert topic_for_text(title) == TOPIC_RAILWAY, title