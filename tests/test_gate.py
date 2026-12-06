from __future__ import annotations

import json
from datetime import date

from tender_bot.gate import (
    CHECK,
    GEO_IN,
    GEO_OUT,
    GEO_UNKNOWN,
    PASS,
    REJECT,
    GateRules,
    TenderGate,
    dry_run,
    sync_pass,
)
from tender_bot.models import Tender

TODAY = date(2026, 11, 28)


def make_tender(**overrides) -> Tender:
    values = {
        "source": "goszakupki",
        "external_id": "auc0003880001",
        "url": "https://goszakupki.by/single-source/view/3880001",
        "title": "Текущий ремонт помещений",
        "status": "Подача предложений",
        "deadline": "08.12.2026",
        "price_byn": 50_000.0,
        "region": "Витебская область",
        "delivery_place": "Республика Беларусь, Витебская область, г. Витебск, ул. Ленина, 1",
        "okrb": "43.39.19.100",
        "industry": "Строительство / архитектура > Ремонт / реконструкция",
    }
    values.update(overrides)
    return Tender(**values)


def evaluate(tender: Tender, gate: TenderGate | None = None):
    return (gate or TenderGate()).evaluate(tender, today=TODAY)


def test_active_construction_in_vitebsk_passes():
    decision = evaluate(make_tender())

    assert decision.state == PASS
    assert decision.geo.state == GEO_IN
    assert decision.priority > 0


def test_closed_status_is_rejected():
    for status in ("Завершен", "Отменен", "Подписание договора", "Рассмотрение документов/сведений"):
        decision = evaluate(make_tender(status=status))
        assert decision.state == REJECT, status
        assert "статус" in decision.reason


def test_deadline_too_close_is_rejected():
    decision = evaluate(make_tender(deadline="29.11.2026"))

    assert decision.state == REJECT
    assert "1 дн" in decision.reason


def test_missing_deadline_goes_to_check():
    decision = evaluate(make_tender(deadline=""))

    assert decision.state == CHECK
    assert "срок" in decision.reason


def test_other_profile_is_rejected():
    decision = evaluate(
        make_tender(
            okrb="15.89.10.000",
            industry="Пищевая промышленность",
            title="Поставка хлеба",
        )
    )

    assert decision.state == REJECT
    assert "профиль" in decision.reason


def test_blacklisted_subject_is_rejected_even_with_construction_okrb():
    decision = evaluate(make_tender(title="Поставка продуктов питания в столовую"))

    assert decision.state == REJECT
    assert "исключено" in decision.reason


def test_vitebsk_district_settlements_are_in_area():
    for place in ("Руба", "Лужесно", "Сосновка", "Тулово", "Ольгово"):
        decision = evaluate(
            make_tender(
                delivery_place=f"Республика Беларусь, Витебская область, {place}"
            )
        )
        assert decision.state == PASS, place
        assert decision.geo.state == GEO_IN, place


def test_sosnovka_passes_and_is_not_mistaken_for_novka():
    decision = evaluate(
        make_tender(
            delivery_place="Республика Беларусь, Витебская область, д. Сосновка, ул. Кольцевая"
        )
    )

    assert decision.state == PASS
    assert decision.geo.place.lower() == "сосновка"


def test_only_vitebsk_district_is_in_area():
    for district in ("Витебский",):
        decision = evaluate(
            make_tender(
                delivery_place=f"Республика Беларусь, Витебская область, {district} район, д. Ивановка"
            )
        )
        assert decision.state == PASS, district
        assert decision.geo.state == GEO_IN, district

    for district in ("Лиозненский", "Бешенковичский", "Шумилинский", "Городокский"):
        decision = evaluate(
            make_tender(
                delivery_place=f"Республика Беларусь, Витебская область, {district} район, д. Ивановка"
            )
        )
        assert decision.state == REJECT, district
        assert decision.geo.state == GEO_OUT, district


def test_district_short_form_is_in_area():
    decision = evaluate(
        make_tender(
            delivery_place="Республика Беларусь, Витебская обл., Витебский р-н, аг. Октябрьская"
        )
    )

    assert decision.state == PASS
    assert decision.geo.state == GEO_IN


def test_village_berezka_is_not_the_city_bereza():
    decision = evaluate(
        make_tender(
            delivery_place="Республика Беларусь, Витебская область, д. Березка"
        )
    )

    assert decision.geo.state == GEO_UNKNOWN
    assert decision.state == CHECK


def test_far_district_is_rejected_by_rules():
    decision = evaluate(
        make_tender(
            delivery_place="Республика Беларусь, Витебская область, Поставский район, г.п. Воропаево"
        )
    )

    assert decision.state == REJECT
    assert decision.geo.state == GEO_OUT


def test_vitebsk_district_is_in_area():
    decision = evaluate(
        make_tender(
            delivery_place="Республика Беларусь, Витебская область, Витебский район, аг. Октябрьская"
        )
    )

    assert decision.state == PASS
    assert decision.geo.state == GEO_IN


def test_street_named_oktyabrskaya_in_polotsk_is_outside():
    decision = evaluate(
        make_tender(
            delivery_place="Республика Беларусь, Витебская область, г. Полоцк, ул. Октябрьская, 5"
        )
    )

    assert decision.state == REJECT
    assert decision.geo.state == GEO_OUT
    assert "полоцк" in decision.geo.place.lower()


def test_railway_work_passes_anywhere_in_belarus():
    decision = evaluate(
        make_tender(
            title="Рихтовка железнодорожного пути на станции",
            delivery_place="Республика Беларусь, Минская область, г. Минск",
            okrb="42.12.20.000",
            industry="Транспорт > Железнодорожные работы",
        )
    )

    assert decision.state == PASS
    assert decision.geo.state == GEO_IN


def test_vague_address_goes_to_check():
    decision = evaluate(make_tender(delivery_place="Согласно условиям договора"))

    assert decision.state == CHECK
    assert decision.geo.state == GEO_UNKNOWN


def test_geo_agent_resolves_unknown_place():
    calls = []

    def resolver(tender):
        from tender_bot.gate import GeoDecision

        calls.append(tender.external_id)
        return GeoDecision(
            GEO_IN,
            place="Новка",
            district="Витебский район",
            reason="деревня Витебского района",
            source="agent",
        )

    gate = TenderGate(geo_resolver=resolver)
    decision = evaluate(
        make_tender(delivery_place="Республика Беларусь, Витебская область, д. Заречье"),
        gate,
    )

    assert calls == ["auc0003880001"]
    assert decision.state == PASS
    assert decision.geo.source == "agent+rules"


def test_agent_hint_is_overridden_by_district_rules():
    """Агент может ошибиться, но район решает исход."""

    def resolver(_tender):
        from tender_bot.gate import GeoDecision

        return GeoDecision(
            GEO_IN,
            place="Воропаево",
            district="Поставский район",
            reason="ошибочная подсказка модели",
            source="agent",
        )

    decision = evaluate(
        make_tender(delivery_place="Республика Беларусь, Витебская область, г.п. Воропаево"),
        TenderGate(geo_resolver=resolver),
    )

    assert decision.state == REJECT
    assert decision.geo.state == GEO_OUT
    assert "Поставский" in decision.geo.reason


def test_geo_agent_is_not_called_when_rules_decide():
    calls = []

    def resolver(tender):
        calls.append(tender.external_id)
        raise AssertionError("агент не должен вызываться")

    gate = TenderGate(geo_resolver=resolver)
    assert evaluate(make_tender(), gate).state == PASS
    assert evaluate(make_tender(delivery_place="г. Полоцк"), gate).state == REJECT
    assert calls == []


def test_materials_with_construction_wording_are_rejected_by_okrb():
    decision = evaluate(
        make_tender(
            title="Комплект опор освещения с кронштейнами",
            okrb="25.11.23.600",
            industry="Строительство / архитектура > Прочие строительные материалы",
        )
    )

    assert decision.state == REJECT
    assert "ОКРБ" in decision.reason


def test_profile_falls_back_to_industry_when_okrb_missing():
    decision = evaluate(make_tender(okrb=""))

    assert decision.state == PASS


def test_other_region_is_outside():
    decision = evaluate(
        make_tender(
            delivery_place="Республика Беларусь, Гомельская область, г. Речица, ул. Ленина"
        )
    )

    assert decision.state == REJECT
    assert decision.geo.state == GEO_OUT
    assert "регион" in decision.reason


def test_equipment_purchase_is_not_matched_by_keyword_alone():
    decision = evaluate(
        make_tender(
            title="Погрузчик вилочный электрический",
            okrb="",
            industry="Транспорт > Погрузчики",
        )
    )

    assert decision.state == REJECT
    assert "профиль" in decision.reason


def test_keyword_with_work_context_passes():
    decision = evaluate(
        make_tender(
            title="Доставка песка и щебня на объект",
            okrb="",
            industry="",
        )
    )

    assert decision.state == PASS


def test_priority_prefers_closer_deadline_and_higher_price():
    near = make_tender(external_id="a", deadline="01.12.2026", price_byn=100_000)
    far = make_tender(external_id="b", deadline="20.12.2026", price_byn=1_000)

    assert evaluate(near).priority > evaluate(far).priority


def test_rules_load_from_json(tmp_path):
    path = tmp_path / "gate.json"
    path.write_text(
        json.dumps({"min_days_left": 5, "places": ["Витебск", "Тестовый"]}),
        encoding="utf-8",
    )

    rules = GateRules.load(path)

    assert rules.min_days_left == 5
    assert rules.places == ("Витебск", "Тестовый")
    assert rules.okrb_prefixes == GateRules().okrb_prefixes


def test_rules_file_missing_uses_defaults(tmp_path):
    rules = GateRules.load(tmp_path / "missing.json")

    assert rules.min_days_left == 3
    assert "Витебск" in rules.places


def test_dry_run_counts_states(db):
    good = db.upsert_tender(make_tender(external_id="good"))
    db.conn.execute(
        "UPDATE tenders SET last_seen_at = '2026-11-28T10:00:00' WHERE external_id = ?",
        (good.external_id,),
    )
    bad = db.upsert_tender(make_tender(external_id="bad", status="Завершен"))
    db.conn.execute(
        "UPDATE tenders SET last_seen_at = '2026-11-28T10:00:00' WHERE external_id = ?",
        (bad.external_id,),
    )
    db.conn.commit()

    result = dry_run(db, gate=TenderGate(), window_days=2, today=TODAY)

    assert result.total == 2
    assert [t.external_id for t, _ in result.passed] == ["good"]
    assert [t.external_id for t, _ in result.rejected] == ["bad"]


def test_sync_pass_persists_verdicts_and_fills_queue(db):
    good = db.upsert_tender(make_tender(external_id="good"))
    bad = db.upsert_tender(make_tender(external_id="bad", status="Завершен"))
    db.conn.execute(
        "UPDATE tenders SET last_seen_at = '2026-11-28T10:00:00' WHERE external_id IN (?, ?)",
        (good.external_id, bad.external_id),
    )
    db.conn.commit()

    result = sync_pass(db, gate=TenderGate(), window_days=2, today=TODAY)

    assert result.total == 2
    assert result.passed == 1
    assert result.queued == 1
    assert result.rejected == 1

    states = {
        row["external_id"]: row["gate_state"]
        for row in db.conn.execute(
            "SELECT external_id, gate_state FROM tenders WHERE external_id IN (?, ?)",
            (good.external_id, bad.external_id),
        )
    }
    assert states == {"good": PASS, "bad": REJECT}
    assert db.review_queue_stats()["pending"] == 1
    assert db.next_review_job()["external_id"] == "good"


def test_tube_pereezd_does_not_open_railway_geography():
    decision = evaluate(
        make_tender(
            title=(
                "Устройство ступеней и пандусов на объекте «Реконструкция улицы "
                "с переустройством трубы-переезда через канал»"
            ),
            delivery_place="Республика Беларусь, Брестская область, г. Брест",
            okrb="41.00.30.200",
        )
    )

    assert decision.state == REJECT
    assert decision.geo.state == GEO_OUT
    assert "брестская" in decision.geo.reason


def test_railway_district_is_not_railway_work():
    decision = evaluate(
        make_tender(
            title="Текущий ремонт ограждения ГУО «Железнодорожного района г. Витебска»",
            delivery_place="Республика Беларусь, Витебская область, г. Витебск",
        )
    )

    assert decision.state == PASS
    assert decision.geo.state == GEO_IN


def test_far_object_in_title_beats_customer_address():
    decision = evaluate(
        make_tender(
            title="Ремонт Новополоцкой ТЭЦ",
            delivery_place="Республика Беларусь, Витебская область, г. Витебск, ул. Правды, 30",
            okrb="41.00.40.100",
        )
    )

    assert decision.state == REJECT
    assert decision.geo.state == GEO_OUT
    assert "новополоцк" in decision.geo.place.lower()


def test_vitebsk_oblast_case_forms_do_not_match_vitebsk_city():
    decision = evaluate(
        make_tender(
            title="Ремонт",
            delivery_place=(
                "Витебская область, Верхнедвинский район, Сарьянский сельский совет"
            ),
            okrb="43.39.19.100",
        )
    )

    assert decision.state == REJECT
    assert decision.geo.state == GEO_OUT
    assert "верхнедвинск" in decision.geo.place.lower()


def test_railway_maintenance_okrb_passes_with_real_work():
    decision = evaluate(
        make_tender(
            title="Текущее содержание подъездного железнодорожного пути необщего пользования",
            delivery_place="Республика Беларусь, Гомельская область, г. Жлобин",
            okrb="52.21.19.900",
            industry="Транспорт / логистика",
        )
    )

    assert decision.state == PASS
    assert decision.geo.state == GEO_IN
    assert "железнодорожные" in decision.reason


def test_railway_okrb_without_railway_work_is_rejected():
    decision = evaluate(
        make_tender(
            title="Оказание транспортных услуг по перевозке грузов",
            delivery_place="Республика Беларусь, Витебская область, г. Витебск",
            okrb="52.21.19.900",
        )
    )

    assert decision.state == REJECT
    assert "профиль" in decision.reason


def test_material_okrb_passes_for_material_we_haul():
    decision = evaluate(
        make_tender(
            title="Закупка щебня гранитного",
            delivery_place="Республика Беларусь, Витебская область, г. Витебск",
            okrb="08.12.12.300",
        )
    )

    assert decision.state == PASS
    assert decision.geo.state == GEO_IN


def test_material_okrb_does_not_pass_unrelated_goods():
    decision = evaluate(
        make_tender(
            title="Закупка кирпича",
            delivery_place="Республика Беларусь, Витебская область, г. Витебск",
            okrb="23.61.12.900",
        )
    )

    assert decision.state == REJECT
    assert "профиль" in decision.reason


def test_material_okrb_is_still_limited_by_geography():
    decision = evaluate(
        make_tender(
            title="Закупка железобетонных изделий",
            delivery_place=(
                "Витебская область, Докшицкий район, аг. Порплище"
            ),
            okrb="23.61.12.900",
        )
    )

    assert decision.state == REJECT
    assert decision.geo.state == GEO_OUT


def test_sync_pass_does_not_duplicate_queue_entries(db):
    tender = db.upsert_tender(make_tender(external_id="good"))
    db.conn.execute(
        "UPDATE tenders SET last_seen_at = '2026-11-28T10:00:00' WHERE external_id = ?",
        (tender.external_id,),
    )
    db.conn.commit()

    first = sync_pass(db, gate=TenderGate(), window_days=2, today=TODAY)
    second = sync_pass(db, gate=TenderGate(), window_days=2, today=TODAY)

    assert first.queued == 1
    assert second.queued == 0
    assert second.already_queued == 1
    assert db.review_queue_stats()["pending"] == 1
