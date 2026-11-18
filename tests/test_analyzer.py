from __future__ import annotations

from dataclasses import replace

import pytest

from tender_bot.ai.analyzer import (
    GUARDRAILS_VERSION,
    TenderAnalyzer,
    _is_equipment_purchase,
    _is_non_profile_service,
    _is_passenger_transport,
    _is_railway,
    _is_railway_material_supply,
    _region_status,
    apply_guardrails,
    compute_criteria_hash,
    normalize_analysis,
    prefilter,
)
from tender_bot.models import Analysis, Tender
from tender_bot.topics import TOPIC_CONSTRUCTION, TOPIC_RAILWAY


def make_tender(**overrides) -> Tender:
    values = {
        "source": "goszakupki",
        "external_id": "auc1",
        "url": "https://goszakupki.by/single-source/view/1",
        "title": "Доставка песка строительного",
        "customer": "КУП «Витебскоблдорстрой»",
        "procedure": "Закупка из одного источника на ЭТП",
        "status": "Подача документов/сведений",
        "deadline": "31.12.2027",
        "price_raw": "10 000 BYN",
        "price_byn": 10000.0,
    }
    values.update(overrides)
    return Tender(**values)


def test_prefilter_allows_relevant_tender(config):
    skip, reason = prefilter(make_tender(), config)
    assert skip is False
    assert reason == ""


def test_prefilter_skips_cancelled_status(config):
    skip, reason = prefilter(make_tender(status="Закупка отменена"), config)
    assert skip is True
    assert "отмен" in reason.lower()


def test_prefilter_skips_expired_deadline(config):
    skip, reason = prefilter(make_tender(deadline="01.01.2020"), config)
    assert skip is True
    assert "истёк" in reason


def test_prefilter_skips_negative_keyword(config):
    skip, reason = prefilter(make_tender(title="Поставка продуктов питания"), config)
    assert skip is True
    assert "предфильтр" in reason


def test_prefilter_keeps_negative_keyword_when_positive_present(config):
    tender = make_tender(title="Ремонт принтеров и доставка песка")
    skip, reason = prefilter(tender, config)
    assert skip is False
    assert reason == ""


def test_prefilter_can_be_disabled(config):
    disabled = replace(config, prefilter_enabled=False)
    skip, reason = prefilter(make_tender(title="Поставка продуктов питания"), disabled)
    assert skip is False
    assert reason == ""


def test_normalize_analysis_valid_data():
    analysis = normalize_analysis(
        {
            "score": "8",
            "relevant": True,
            "category": "  Доставка песка  ",
            "reason": "  Подходит по профилю.  ",
            "signals": ["песок", " доставка ", ""],
        },
        "qwen2.5:7b",
    )
    assert analysis.score == 8
    assert analysis.relevant is True
    assert analysis.category == "Доставка песка"
    assert analysis.reason == "Подходит по профилю."
    assert analysis.signals == ["песок", "доставка"]
    assert analysis.model == "qwen2.5:7b"
    assert analysis.error == ""
    assert analysis.ok is True


def test_normalize_analysis_clamps_score_and_infers_relevance():
    low = normalize_analysis({"score": -5, "signals": []}, "m")
    high = normalize_analysis({"score": 99, "signals": []}, "m")
    assert low.score == 0
    assert low.relevant is False
    assert high.score == 10
    assert high.relevant is True


def test_normalize_analysis_accepts_string_signals_and_limits_list():
    analysis = normalize_analysis(
        {"score": 6, "relevant": False, "signals": "песок"},
        "m",
    )
    assert analysis.signals == ["песок"]
    assert analysis.relevant is False

    many = normalize_analysis(
        {"score": 6, "signals": [f"signal-{index}" for index in range(20)]},
        "m",
    )
    assert len(many.signals) == 8


def test_normalize_analysis_handles_bad_score_type():
    analysis = normalize_analysis({"score": "не число", "reason": "x"}, "m")
    assert analysis.score == 0
    assert analysis.relevant is False


def test_normalize_analysis_parses_topic_and_aliases():
    analysis = normalize_analysis(
        {"score": 7, "category": "Монтаж", "topic": "construction"}, "m"
    )
    assert analysis.topic == TOPIC_CONSTRUCTION

    alias = normalize_analysis(
        {"score": 7, "category": "ЖД", "topic": "ЖД-работы"}, "m"
    )
    assert alias.topic == TOPIC_RAILWAY

    invalid = normalize_analysis({"score": 7, "topic": "unknown"}, "m")
    assert invalid.topic == ""


def test_guardrails_preserve_ai_topic():
    tender = make_tender(
        title="Монтаж каркаса и металлоконструкций для крепления профлиста",
        region="Витебская область",
        delivery_place="г. Витебск",
    )
    result = apply_guardrails(
        tender, make_analysis(score=7, topic=TOPIC_CONSTRUCTION)
    )
    assert result.topic == TOPIC_CONSTRUCTION


def make_analysis(
    score: int = 8,
    relevant: bool = True,
    reason: str = "Подходит по профилю.",
    topic: str = "",
) -> Analysis:
    return Analysis(
        score=score,
        relevant=relevant,
        category="",
        topic=topic,
        reason=reason,
        signals=[],
        model="qwen2.5:7b",
    )


def test_region_status_detects_vitebsk_other_and_unknown():
    assert _region_status(make_tender(region="Витебская область")) == "vitebsk"
    assert _region_status(make_tender(region="Минск")) == "other"
    assert (
        _region_status(
            make_tender(
                region="",
                delivery_place="Республика Беларусь, 220033, г. Минск, пер. Велосипедный, 6",
            )
        )
        == "other"
    )
    assert _region_status(make_tender(region="", delivery_place="")) == "unknown"
    assert (
        _region_status(
            make_tender(region="Витебская область", delivery_place="г. Минск")
        )
        == "vitebsk"
    )
    assert (
        _region_status(
            make_tender(
                region="Республика Беларусь",
                delivery_place="г. Минск, ул. Ленина, 1",
            )
        )
        == "other"
    )
    assert (
        _region_status(
            make_tender(region="Минская область", delivery_place="г. Витебск")
        )
        == "other"
    )


def test_is_railway_detects_keywords_and_abbreviation():
    assert _is_railway(
        make_tender(title="Закупка настила из железобетонных плит железнодорожного переезда")
    )
    assert _is_railway(make_tender(title="Ремонт ЖД пути"))
    assert _is_railway(make_tender(title="Поставка рельсов и шпал"))
    assert not _is_railway(make_tender(title="Ремонт железобетонного забора"))
    assert not _is_railway(make_tender(title="Ремонт принтеров"))


def test_is_railway_detects_crane_and_subcrane_track_work():
    assert _is_railway(make_tender(title="Ремонт подкрановых путей"))
    assert _is_railway(make_tender(title="Ремонт подкранового пути"))
    assert _is_railway(
        make_tender(title="Закупка работ по ремонту кранового пути козлового крана КК-1-20")
    )
    assert _is_railway(make_tender(title="Устройство крановых путей"))
    assert not _is_railway(make_tender(title="Ремонт автомобильной дороги"))


def test_is_railway_material_supply_detects_pure_supply():
    assert _is_railway_material_supply(
        make_tender(
            title=(
                "Закупка комплекта настила из железобетонных плит "
                "железнодорожного переезда"
            )
        )
    )
    assert _is_railway_material_supply(make_tender(title="Поставка шпал и рельсов"))
    assert _is_railway_material_supply(
        make_tender(title="Поставка рельсов для ремонта пути")
    )
    assert _is_railway_material_supply(
        make_tender(title="Закупка запчастей подвижного состава")
    )


def test_is_railway_material_supply_keeps_work_tenders():
    assert not _is_railway_material_supply(
        make_tender(title="Замена шпал и ремонт пути")
    )
    assert not _is_railway_material_supply(
        make_tender(title="Закупка работ по ремонту кранового пути козлового крана")
    )
    assert not _is_railway_material_supply(
        make_tender(title="Рихтовка железнодорожного пути")
    )
    assert not _is_railway_material_supply(
        make_tender(title="Поставка песка строительного")
    )


def test_guardrails_cap_railway_material_supply():
    tender = make_tender(
        title=(
            "Закупка комплекта настила из железобетонных плит "
            "железнодорожного переезда"
        ),
        region="Могилевская область",
        delivery_place="г. Могилев",
    )
    result = apply_guardrails(tender, make_analysis(score=8, reason="ЖД-работы"))
    assert result.score == 2
    assert result.relevant is False
    assert "ЖД-материалы" in result.reason


def test_is_railway_ignores_address_and_station_delivery():
    assert not _is_railway(
        make_tender(
            title=(
                "выполнение проектно-изыскательских работ по объекту: "
                "«Реконструкция отделения», расположенного по адресу: "
                "г. Лунинец, ул. Железнодорожная, 10"
            )
        )
    )
    assert not _is_railway(
        make_tender(
            title=(
                "Транспортно-экспедиционные услуги по организации "
                "автоперевозки до железнодорожной станции отправления"
            )
        )
    )
    assert _is_railway(make_tender(title="Ремонт верхнего строения пути"))
    assert _is_railway(
        make_tender(title="Поставка ЖБИ для железнодорожного строительства")
    )
    assert _is_railway(make_tender(title="Закупка профилей резиновых на рельс Р65"))
    assert not _is_railway(
        make_tender(
            title="Закупка материалов для опорной конструкции сада",
            lots=[{"Предмет закупки": "якорь анкер шпалерный"}],
        )
    )
    assert not _is_railway(
        make_tender(
            title="Работы по ремонту автобуса для Негорельской средней школы"
        )
    )
    assert not _is_railway(
        make_tender(
            title=(
                "Интерактивная панель и рельсовые системы "
                "для интерактивной панели"
            )
        )
    )


def test_is_equipment_purchase_detects_purchase_and_repair():
    assert _is_equipment_purchase(
        make_tender(
            title="Погрузчик",
            procedure=(
                "Заявка о ценах (тарифах) на товары (работы, услуги) "
                "для определения ориентировочной стоимости"
            ),
        )
    )
    assert _is_equipment_purchase(
        make_tender(title="Кран автомобильный КС-55713-6К-2 бывший в употреблении")
    )
    assert _is_equipment_purchase(make_tender(title="Мини-экскаватор 2,5-2,85 т. новый"))
    assert _is_equipment_purchase(make_tender(title="Ремонт экскаватора (Ходовая)"))
    assert _is_equipment_purchase(
        make_tender(title="Услуги по техническому обслуживанию погрузчиков")
    )
    assert not _is_equipment_purchase(
        make_tender(title="Аренда экскаватора-погрузчика с экипажем")
    )
    assert not _is_equipment_purchase(
        make_tender(title="Услуги экскаватора-погрузчика по объекту строительства")
    )
    assert not _is_equipment_purchase(
        make_tender(title="Перевозка гравийно-песчаной смеси самосвалом")
    )
    assert not _is_equipment_purchase(
        make_tender(title="Текущий ремонт автомобильной дороги")
    )
    assert not _is_equipment_purchase(
        make_tender(title="Строительство автобусной остановки")
    )
    assert not _is_equipment_purchase(
        make_tender(title="Ремонт общежития техникума")
    )


@pytest.mark.parametrize(
    ("title", "lots"),
    [
        (
            "Закупка материалов для опорной конструкции сада",
            [{"Предмет закупки": "якорь анкер шпалерный"}],
        ),
        (
            "Работы по ремонту автобуса для Негорельской средней школы",
            [],
        ),
        (
            "Интерактивная панель и рельсовые системы для интерактивной панели",
            [],
        ),
    ],
)
def test_railway_word_boundaries_do_not_false_match(title, lots):
    assert not _is_railway(make_tender(title=title, lots=lots))


@pytest.mark.parametrize(
    "title",
    [
        "Текущий ремонт автомобильной дороги",
        "Строительство автобусной остановки",
        "Ремонт общежития техникума",
        "Ремонт экрана",
        "Поставка экрана для актового зала",
    ],
)
def test_equipment_word_boundaries_do_not_false_match(title):
    assert not _is_equipment_purchase(make_tender(title=title))


@pytest.mark.parametrize(
    "title",
    [
        "Автобетоносмеситель",
        "Автосамосвал",
        "Мини-экскаватор",
        "Автопогрузчик",
        "Автокран",
    ],
)
def test_equipment_word_boundaries_keep_prefixed_terms(title):
    assert _is_equipment_purchase(make_tender(title=title))


def test_is_non_profile_service_detects_supervision_design_and_survey():
    assert _is_non_profile_service(
        make_tender(title="Услуги инженерной организации по техническому надзору")
    )
    assert _is_non_profile_service(
        make_tender(title="Выполнение проектно-изыскательских работ")
    )
    assert _is_non_profile_service(
        make_tender(title="Оценка эксплуатационных запасов подземных вод")
    )
    assert _is_non_profile_service(
        make_tender(title="Транспортно-экспедиционные услуги по организации экспорта")
    )
    assert _is_non_profile_service(
        make_tender(title="Создание ГРО и вынос в натуру основных зданий")
    )
    assert not _is_non_profile_service(make_tender(title="Текущий ремонт кровли"))
    assert _is_non_profile_service(
        make_tender(
            title="Текущий ремонт по замене участков электрической сети",
            lots=[
                {
                    "Предмет закупки": (
                        "Услуга по техническому надзору за выполнением "
                        "строительно-монтажных работ"
                    )
                }
            ],
        )
    )


def test_is_passenger_transport_detects_school_runs():
    assert _is_passenger_transport(make_tender(title="Транспортные услуги (ДЮСШ)"))
    assert _is_passenger_transport(
        make_tender(title="Транспортные услуги (отдел по образованию)")
    )
    assert _is_passenger_transport(make_tender(title="Перевозка детей в школу"))
    assert not _is_passenger_transport(make_tender(title="Перевозка песка строительного"))
    assert not _is_passenger_transport(
        make_tender(title="Транспортные услуги по доставке щебня")
    )
    assert not _is_passenger_transport(
        make_tender(
            title="Транспортные услуги по доставке песка для школы",
            lots=[{"Предмет закупки": "Перевозка сыпучих материалов"}],
        )
    )


def test_guardrails_cap_equipment_purchase():
    tender = make_tender(
        title="Погрузчик",
        region="Витебская область",
        delivery_place="г. Витебск",
    )
    result = apply_guardrails(tender, make_analysis(score=7))
    assert result.score == 5
    assert result.relevant is False
    assert "покупка/ремонт техники" in result.reason


def test_guardrails_cap_passenger_transport():
    tender = make_tender(
        title="Транспортные услуги (ДЮСШ)",
        region="Витебская область",
        delivery_place="г. Витебск",
    )
    result = apply_guardrails(tender, make_analysis(score=7))
    assert result.score == 5
    assert result.relevant is False
    assert "пассажирские перевозки" in result.reason


def test_guardrails_cap_non_profile_service():
    tender = make_tender(
        title="Услуги инженерной организации по техническому надзору",
        region="Витебская область",
        delivery_place="г. Витебск",
    )
    result = apply_guardrails(tender, make_analysis(score=7))
    assert result.score == 5
    assert result.relevant is False
    assert "услуга вне профиля" in result.reason


def test_guardrails_cap_medical_equipment_service():
    tender = make_tender(
        title="Ремонт и замена оборудования",
        region="Витебская область",
        delivery_place="г. Витебск",
        lots=[
            {
                "Предмет закупки": "лампа люминесцентная18Вт",
                "Количество, Предельная стоимость": (
                    "25 штук(шт.), 178.00 BYN Место поставки: г. Витебск"
                ),
            }
        ],
        detail_text="Ремонт и обслуживание медицинской техники",
    )
    result = apply_guardrails(
        tender,
        make_analysis(score=10, reason="медицинское оборудование"),
    )
    assert result.score == 2
    assert result.relevant is False
    assert "не профиль" in result.reason


def test_guardrails_cap_building_materials_supply_without_works():
    tender = make_tender(
        title="Строительный материалы",
        region="Витебская область",
        delivery_place="г. Витебск",
        lots=[
            {"Предмет закупки": "Тумба с умывальником Axus Кира 60 или аналог"},
            {"Предмет закупки": "Краска ВД-АК фасадная для наружных работ"},
        ],
    )
    result = apply_guardrails(
        tender,
        make_analysis(score=10, reason="поставка сантехники и красок"),
    )
    assert result.score == 2
    assert result.relevant is False
    assert "не профиль" in result.reason


def test_guardrails_keep_haulage_of_building_materials():
    tender = make_tender(
        title="Перевозка строительных материалов",
        region="Витебская область",
        delivery_place="г. Витебск",
        lots=[{"Предмет закупки": "щебень гранитный с доставкой"}],
    )
    result = apply_guardrails(tender, make_analysis(score=8))
    assert result.score == 8
    assert result.relevant is True


def test_guardrails_keep_repair_work_with_material_lots():
    tender = make_tender(
        title="Ремонт кровли",
        region="Витебская область",
        delivery_place="г. Витебск",
        lots=[{"Предмет закупки": "штукатурка и краска по объекту"}],
    )
    result = apply_guardrails(tender, make_analysis(score=8))
    assert result.score == 8
    assert result.relevant is True


def test_guardrails_do_not_raise_non_profile_railway_service():
    tender = make_tender(
        title="Технический надзор за ремонтом железнодорожного пути",
        region="Могилевская область",
        delivery_place="г. Могилев",
    )
    result = apply_guardrails(
        tender,
        make_analysis(
            score=7,
            relevant=True,
            reason="Регион не Витебская область, но это ЖД-работы.",
        ),
    )
    assert result.score == 5
    assert result.relevant is False
    assert "услуга вне профиля" in result.reason


def test_guardrails_cap_non_vitebsk_non_railway():
    tender = make_tender(region="Гродненская область", delivery_place="г. Гродно")
    result = apply_guardrails(tender, make_analysis(score=8))
    assert result.score == 5
    assert result.relevant is False
    assert "регион вне Витебской области" in result.reason


def test_guardrails_cap_unknown_geography_to_six():
    tender = make_tender(region="", delivery_place="")
    result = apply_guardrails(tender, make_analysis(score=9))
    assert result.score == 6
    assert result.relevant is True
    assert "география не подтверждена" in result.reason


def test_guardrails_do_not_cap_railway_outside_vitebsk():
    tender = make_tender(
        title="Ремонт железнодорожного пути",
        region="Могилевская область",
        delivery_place="г. Могилев",
    )
    result = apply_guardrails(tender, make_analysis(score=8))
    assert result.score == 8
    assert result.relevant is True


def test_guardrails_cap_score_when_reason_reports_mismatch():
    tender = make_tender(region="Витебская область", delivery_place="г. Витебск")
    result = apply_guardrails(
        tender,
        make_analysis(
            score=6,
            relevant=True,
            reason="Не соответствует профилю компании.",
        ),
    )
    assert result.score == 5
    assert result.relevant is False
    assert "несоответствие профилю" in result.reason


def test_guardrails_do_not_cap_lower_priority_works():
    tender = make_tender(region="Витебская область", delivery_place="г. Витебск")
    result = apply_guardrails(
        tender,
        make_analysis(
            score=7,
            relevant=True,
            reason=(
                "Ремонт кровли подходит по профилю, но не входит "
                "в основные направления компании."
            ),
        ),
    )
    assert result.score == 7
    assert result.relevant is True
    assert "несоответствие профилю" not in result.reason


def test_guardrails_raise_uncertain_railway_works_to_seven():
    # «Ремонт кранового пути» — ЖД-работа, распознанная по паттерну; модель
    # дала 5 «техника не в арсенале» без явного «не профиль». Должна подняться
    # до 7: путевые работы — профиль по всей Беларуси.
    tender = make_tender(
        title="Закупка работ по ремонту кранового пути козлового крана КК-1-20",
        region="Витебская область",
        delivery_place="г. Витебск",
    )
    result = apply_guardrails(
        tender,
        make_analysis(
            score=5,
            relevant=False,
            reason="Работы соответствуют профилю, но техника не в основном арсенале.",
        ),
    )
    assert result.score == 7
    assert result.relevant is True
    assert "ЖД-работы" in result.reason


def test_guardrails_do_not_raise_high_score_railway():
    # Балл уже выше 5 — мягкое поднятие не применяется.
    tender = make_tender(
        title="Ремонт стрелочного перевода железнодорожного пути",
        region="Могилевская область",
    )
    result = apply_guardrails(tender, make_analysis(score=7, relevant=True))
    assert result.score == 7


def test_guardrails_ignore_model_geography_error_in_reason():
    tender = make_tender(region="Витебская область", delivery_place="г. Орша")
    result = apply_guardrails(
        tender,
        make_analysis(
            score=7,
            relevant=True,
            reason="Регион Орша не входит в Витебскую область.",
        ),
    )
    assert result.score == 7
    assert result.relevant is True


def test_guardrails_raise_railway_penalized_only_by_geography():
    tender = make_tender(
        title="Замена шпал на железнодорожном пути",
        region="Могилевская область",
        delivery_place="г. Могилев",
    )
    result = apply_guardrails(
        tender,
        make_analysis(
            score=0,
            relevant=False,
            reason="Тендер на железнодорожные работы, но регион не Витебская область.",
        ),
    )
    assert result.score == 7
    assert result.relevant is True
    assert "ЖД-работы" in result.reason


def test_guardrails_raise_railway_work_when_model_denies_railway():
    # Реальный кейс auc0003833957: замена двутавровой балки и рихтовка пути,
    # Бобруйск. Модель ошибочно решила, что это «не железнодорожные работы».
    tender = make_tender(
        title=(
            "Работы по частичной замене двутавровой балки 36М в количестве "
            "48 м.п. фрагментами (12м х 4), рихтовке пути на высоте 8м."
        ),
        region="Могилевская область",
        delivery_place="г. Бобруйск",
    )
    result = apply_guardrails(
        tender,
        make_analysis(
            score=0,
            relevant=False,
            reason=(
                "Тендер не относится к нашему профилю, так как речь идет о "
                "замене балки и рихтовке пути, а не о железнодорожных работах "
                "в нашем понимании, и география не соответствует приоритетам."
            ),
        ),
    )
    assert result.score == 7
    assert result.relevant is True
    assert "ЖД-работы" in result.reason


def test_guardrails_do_not_raise_railway_product_without_work():
    # «Диафрагма для производства шпал» — изделие, а не путевая работа.
    tender = make_tender(
        title="Разделительная диафрагма для производства шпал железобетонных",
        region="",
        delivery_place="",
    )
    result = apply_guardrails(
        tender,
        make_analysis(
            score=1,
            relevant=False,
            reason="Поставка оснастки для производства, не наши работы.",
        ),
    )
    assert result.score == 1
    assert result.relevant is False


def test_guardrails_do_not_raise_non_railway_activity():
    tender = make_tender(
        title="Ремонт железнодорожного киоска",
        region="Могилевская область",
        delivery_place="г. Могилев",
    )
    result = apply_guardrails(
        tender,
        make_analysis(
            score=3,
            relevant=False,
            reason="Не является железнодорожными работами, регион не Витебская область.",
        ),
    )
    assert result.score == 3
    assert result.relevant is False


def test_guardrails_keep_vitebsk_match():
    tender = make_tender(region="Витебская область", delivery_place="г. Витебск")
    result = apply_guardrails(tender, make_analysis(score=9))
    assert result.score == 9
    assert result.relevant is True
    assert "Автоограничение" not in result.reason


def test_compute_criteria_hash_is_stable_and_line_ending_insensitive():
    first = compute_criteria_hash("Критерии компании\r\nВторая строка")
    second = compute_criteria_hash("  Критерии компании\nВторая строка  ")
    changed = compute_criteria_hash("Критерии компании\nДругая строка")
    assert first == second
    assert first != changed
    assert len(first) == 64


class FakeOllama:
    def __init__(self, data: dict | None = None, error: Exception | None = None):
        self.data = data
        self.error = error

    def chat_json(self, system: str, user: str) -> dict:
        if self.error is not None:
            raise self.error
        assert self.data is not None
        return self.data


def test_analyzer_stores_criteria_hash_guardrails_version_and_model(config):
    criteria = "Тестовые критерии"
    analyzer = TenderAnalyzer(
        FakeOllama({"score": 8, "relevant": True, "reason": "Подходит"}),
        config,
        criteria,
    )
    analysis = analyzer.analyze(make_tender())
    assert analysis.criteria_hash == compute_criteria_hash(criteria)
    assert analysis.guardrails_version == GUARDRAILS_VERSION
    assert analysis.model == config.ollama_model


def test_analyzer_stores_metadata_on_model_error(config):
    from tender_bot.ai.ollama import OllamaError

    criteria = "Тестовые критерии"
    analyzer = TenderAnalyzer(
        FakeOllama(error=OllamaError("timeout")),
        config,
        criteria,
    )
    analysis = analyzer.analyze(make_tender())
    assert analysis.error == "timeout"
    assert analysis.criteria_hash == compute_criteria_hash(criteria)
    assert analysis.guardrails_version == GUARDRAILS_VERSION
    assert analysis.model == config.ollama_model
