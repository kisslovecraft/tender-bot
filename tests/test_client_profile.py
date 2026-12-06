from __future__ import annotations

import json

from tender_bot.client_profile import ClientProfile
from tender_bot.digest_v2 import DigestData, render_html
from tender_bot.onboarding import (
    build_client_profile,
    build_gate_rules,
    describe_hardware,
    naive_city_forms,
    write_client_files,
)


def test_default_profile_keeps_current_company():
    profile = ClientProfile()

    assert profile.company == "ООО «АЛДЕН-КОРП»"
    assert profile.localize("Работы в Витебске") == "Работы в Витебске"


def test_profile_localizes_company_and_region_forms():
    profile = ClientProfile(
        company="ООО «Ромашка»",
        city="Минск",
        city_genitive="Минска",
        city_prepositional="Минске",
        district="Минский",
        district_adjective="Минский",
        district_genitive="Минского",
        region="Минская область",
        region_genitive="Минской области",
    )
    text = (
        "Ты — экономист ООО «АЛДЕН-КОРП» (Витебск). "
        "Работы: Витебск и Витебский район, Витебской области, "
        "за пределами Витебска, в Витебске."
    )

    localized = profile.localize(text)

    assert "ООО «Ромашка»" in localized
    assert "Минск и Минский район" in localized
    assert "Минской области" in localized
    assert "за пределами Минска" in localized
    assert "в Минске" in localized
    assert "Витебск" not in localized


def test_price_region_can_differ_from_working_region():
    profile = ClientProfile(
        region="Минская область",
        region_genitive="Минской области",
        price_region="Витебская область",
        price_region_genitive="Витебской области",
    )

    assert "Витебской области" in profile.localize(
        "ориентир — Витебской области", prices=True
    )
    assert "Минская область" in profile.localize(
        "ориентир — Витебская область", prices=False
    )


def test_profile_loads_json_and_env_override(tmp_path, monkeypatch):
    path = tmp_path / "client.json"
    path.write_text(
        json.dumps(
            {
                "company": "ООО «Из файла»",
                "city": "Полоцк",
                "product_name": "TenderBot Pro",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    profile = ClientProfile.load(path)
    assert profile.company == "ООО «Из файла»"
    assert profile.city == "Полоцк"
    assert profile.product_name == "TenderBot Pro"

    monkeypatch.setenv("CLIENT_PROFILE", str(path))
    monkeypatch.setenv("CLIENT_CITY", "Орша")
    assert ClientProfile.load().city == "Орша"


def test_naive_city_forms_cover_common_endings():
    assert naive_city_forms("Минск") == ("Минска", "Минске")
    assert naive_city_forms("Гомель") == ("Гомеля", "Гомеле")
    assert naive_city_forms("Орша") == ("Орши", "Орше")


def test_build_client_profile_fills_inflections():
    profile = build_client_profile(
        company="ООО «Ромашка»",
        city="Минск",
        district="Минский",
        region="Минская область",
    )

    assert profile.city_genitive == "Минска"
    assert profile.city_prepositional == "Минске"
    assert profile.district_genitive == "Минского"
    assert profile.region_genitive == "Минской области"


def test_build_gate_rules_are_not_bound_to_vitebsk():
    profile = build_client_profile(
        company="ООО «Ромашка»",
        city="Минск",
        district="Минский",
        region="Минская область",
    )

    rules = build_gate_rules(profile, places=["Минск", "Заславль"])

    assert rules["places"] == ["Минск", "Заславль"]
    assert rules["allowed_district_stems"] == ["Минский"]
    assert "Витебская область" in rules["other_regions"]
    assert "Минская область" not in rules["other_regions"]
    assert rules["okrb_prefixes"] == ["41", "42", "43", "49.41"]


def test_digest_branding_comes_from_client_profile(tmp_path, monkeypatch):
    from datetime import datetime

    path = tmp_path / "client.json"
    path.write_text(
        json.dumps(
            {"company": "ООО «Ромашка»", "product_name": "TenderBot Pro"},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("CLIENT_PROFILE", str(path))

    html = render_html(DigestData(created_at=datetime(2026, 12, 6, 10, 0)))

    assert "TenderBot Pro" in html
    assert "TenderBot Pro · Тендеры" in html


def test_geo_agent_prompt_uses_client_profile(tmp_path, monkeypatch):
    path = tmp_path / "client.json"
    path.write_text(
        json.dumps(
            {
                "city": "Минск",
                "city_genitive": "Минска",
                "city_prepositional": "Минске",
                "district": "Минский",
                "district_adjective": "Минский",
                "district_genitive": "Минского",
                "region": "Минская область",
                "region_genitive": "Минской области",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("CLIENT_PROFILE", str(path))

    from tender_bot.geo_agent import system_prompt

    prompt = system_prompt()

    assert "Минск" in prompt
    assert "Минский район" in prompt
    assert "Витебск" not in prompt


def test_init_client_command_writes_customer_files(config, monkeypatch):
    import argparse

    from run import _run_init_client

    answers = iter(
        [
            "ООО «Ромашка»",
            "Минск",
            "Минский",
            "Минская область",
            "2",
            "TenderBot",
            "y",
            "",
            "",
            "",
            "",
            "41,42,43",
            "3",
        ]
    )
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    (config.root / "config.env").write_text(
        "TELEGRAM_ENABLED=false\nREGION_ID=2\n", encoding="utf-8"
    )

    code = _run_init_client(config, argparse.Namespace())

    assert code == 0
    client = json.loads(
        (config.root / "config" / "client.json").read_text(encoding="utf-8")
    )
    gate = json.loads(
        (config.root / "config" / "gate.json").read_text(encoding="utf-8")
    )
    assert client["company"] == "ООО «Ромашка»"
    assert client["city"] == "Минск"
    assert client["scope_profile"]
    assert client["railway_works"] is True
    env_text = (config.root / "config.env").read_text(encoding="utf-8")
    assert "REGION_NAME=Минская область" in env_text
    assert "REGION_ID=2" in env_text
    assert gate["places"] == ["Минск"]
    assert gate["allowed_district_stems"] == ["Минский"]


def test_gate_works_for_a_non_vitebsk_client(tmp_path, monkeypatch):
    from datetime import date

    from tender_bot.gate import GEO_IN, GEO_OUT, PASS, REJECT, GateRules, TenderGate
    from tender_bot.models import Tender

    path = tmp_path / "client.json"
    path.write_text(
        json.dumps(
            {
                "city": "Минск",
                "district": "Минский",
                "district_adjective": "Минский",
                "region": "Минская область",
                "region_genitive": "Минской области",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("CLIENT_PROFILE", str(path))
    gate = TenderGate(
        GateRules(
            places=("Минск",),
            allowed_district_stems=("Минск",),
            far_places=("Борисов",),
            other_regions=("Витебская область",),
            okrb_prefixes=("43",),
            industry_stems=("ремонт",),
            profile_keywords=("ремонт",),
        )
    )

    def tender(place: str) -> Tender:
        return Tender(
            source="goszakupki",
            external_id="auc1",
            url="https://goszakupki.by/request/view/1",
            title="Текущий ремонт помещений",
            status="Подача предложений",
            deadline="20.12.2026",
            price_byn=50_000.0,
            region="Минская область",
            delivery_place=place,
            okrb="43.39.19.100",
            industry="Строительство / архитектура > Ремонт",
        )

    near = gate.evaluate(
        tender("Минская область, Минский район, аг. Колодищи"),
        today=date(2026, 12, 6),
    )
    far = gate.evaluate(
        tender("Минская область, г. Борисов, ул. Ленина, 1"),
        today=date(2026, 12, 6),
    )

    assert near.state == PASS
    assert near.geo.state == GEO_IN
    assert far.state == REJECT
    assert far.geo.state == GEO_OUT


def test_custom_scope_prompt_uses_client_business_profile():
    from tender_bot.scope import system_prompt

    profile = build_client_profile(
        company="ООО «Металл»",
        city="Минск",
        district="Минский",
        region="Минская область",
        scope_profile="Металлообработка и монтаж металлоконструкций.",
        scope_exclusions="Аренда чужой техники.",
        railway_works=False,
    )

    prompt = system_prompt(profile)

    assert "ООО «Металл»" in prompt
    assert "Металлообработка и монтаж металлоконструкций" in prompt
    assert "Аренда чужой техники" in prompt
    assert "не входят в профиль" in prompt
    assert "Витебск" not in prompt
    assert "манипулятор" not in prompt.lower()


def test_default_scope_prompt_is_localized_without_custom_profile():
    from tender_bot.scope import system_prompt

    profile = build_client_profile(
        company="ООО «Ромашка»",
        city="Минск",
        district="Минский",
        region="Минская область",
    )

    prompt = system_prompt(profile)

    assert "ООО «Ромашка»" in prompt
    assert "Витебск" not in prompt
    assert "манипулятор" in prompt.lower()


def test_describe_hardware_recommends_qwen_on_a_capable_machine():
    lines = describe_hardware(32.0, "RTX 4060", 8.0)

    assert any("Qwen4" in line for line in lines)
    assert not any("нужно 8+" in line for line in lines)


def test_describe_hardware_warns_on_a_weak_machine():
    lines = describe_hardware(8.0, "", 0.0)

    assert any("нужно 8+" in line for line in lines)


def test_write_client_files(tmp_path):
    profile = build_client_profile(
        company="ООО «Ромашка»",
        city="Минск",
        district="Минский",
        region="Минская область",
    )
    rules = build_gate_rules(profile)

    client_path, gate_path = write_client_files(
        profile, rules, config_dir=tmp_path / "config"
    )

    client = json.loads(client_path.read_text(encoding="utf-8"))
    gate = json.loads(gate_path.read_text(encoding="utf-8"))
    assert client["company"] == "ООО «Ромашка»"
    assert client["city"] == "Минск"
    assert gate["places"] == ["Минск"]
    assert gate["allowed_district_stems"] == ["Минский"]
