from __future__ import annotations

from tender_bot.ai.prompts import build_system_prompt, build_user_prompt
from tender_bot.models import Tender


def make_tender(**overrides) -> Tender:
    values = {
        "source": "goszakupki",
        "external_id": "auc1",
        "url": "https://goszakupki.by/single-source/view/1",
        "title": "Доставка песка",
        "customer": "Заказчик",
        "procedure": "Закупка из одного источника на ЭТП",
        "status": "Подача документов/сведений",
        "deadline": "31.12.2027",
    }
    values.update(overrides)
    return Tender(**values)


def test_user_prompt_contains_tender_data():
    prompt = build_user_prompt(make_tender(), include_detail=False)
    assert "Доставка песка" in prompt
    assert "Заказчик" in prompt
    assert "region" in prompt


def test_user_prompt_warns_about_unknown_geography():
    prompt = build_user_prompt(make_tender(), include_detail=False)
    assert "география не подтверждена" in prompt
    assert "score не выше 6" in prompt


def test_user_prompt_has_no_geography_warning_when_region_known():
    prompt = build_user_prompt(
        make_tender(region="Витебская область", delivery_place="г. Витебск"),
        include_detail=False,
    )
    assert "география не подтверждена" not in prompt


def test_user_prompt_includes_lots_only_when_detail_requested():
    tender = make_tender(lots=[{"Лот": "1", "Предмет": "Песок"}])
    without_detail = build_user_prompt(tender, include_detail=False)
    with_detail = build_user_prompt(tender, include_detail=True)
    assert "Песок" not in without_detail
    assert "Песок" in with_detail


def test_system_prompt_asks_for_ai_topic():
    prompt = build_system_prompt("Критерии компании")
    assert '"topic": "construction"' in prompt
    assert '"railway"' in prompt
    assert '"equipment"' in prompt
    assert "монтаж металлокаркаса" in prompt
    assert "это construction" in prompt
