from __future__ import annotations

from datetime import date

from tender_bot.gate import PASS, REJECT, TenderGate, sync_pass
from tender_bot.models import Tender
from tender_bot.scope import ScopeJudge, cache_key

TODAY = date(2026, 11, 28)
VITEBSK = "Республика Беларусь, Витебская область, г. Витебск, ул. Ленина, 1"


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
        "delivery_place": VITEBSK,
        "okrb": "43.39.19.100",
        "industry": "Строительство / архитектура > Ремонт / реконструкция",
    }
    values.update(overrides)
    return Tender(**values)


class FakeLLM:
    def __init__(self, response=None, error: Exception | None = None):
        self.response = response or {
            "scope": "yes",
            "kind": "construction",
            "object_place": "vitebsk_area",
            "reason": "строительные работы",
        }
        self.error = error
        self.calls = 0

    def chat_json_schema(self, *_args, **_kwargs):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return dict(self.response)


def test_prompt_names_railway_and_electrical_as_our_work():
    from tender_bot.scope import SYSTEM_PROMPT

    assert "ЖЕЛЕЗНОДОРОЖНЫЕ РАБОТЫ" in SYSTEM_PROMPT
    assert "scope=yes и kind=railway" in SYSTEM_PROMPT
    assert "ВСЕГДА, даже если объект в Минске" in SYSTEM_PROMPT
    assert "ЭЛЕКТРОМОНТАЖ — это construction и yes" in SYSTEM_PROMPT
    assert "ВЛ/КЛ 0,4–10 кВ" in SYSTEM_PROMPT
    assert "Аренда техники для ЖД/стройки — это аренда" in SYSTEM_PROMPT
    assert "Поставка материалов «для строительства» — это поставка" in SYSTEM_PROMPT


def test_cache_key_includes_delivery_place():
    first = make_tender(delivery_place=VITEBSK)
    second = make_tender(
        delivery_place="Республика Беларусь, Витебская область, г. Полоцк"
    )

    assert cache_key(first) != cache_key(second)


def test_scope_cache_avoids_second_call(db):
    fake = FakeLLM()
    judge = ScopeJudge(fake, cache=db)
    tender = make_tender()

    first = judge.judge(tender)
    second = judge.judge(tender)

    assert first.scope == "yes"
    assert second.source == "cache"
    assert fake.calls == 1


def test_shadow_mode_keeps_rules_decision_but_stores_scope():
    fake = FakeLLM(
        {
            "scope": "no",
            "kind": "other",
            "object_place": "vitebsk_area",
            "reason": "техосвидетельствование лифтов не наша работа",
        }
    )
    gate = TenderGate(scope_judge=ScopeJudge(fake), scope_mode="shadow")
    decision = gate.evaluate(
        make_tender(
            title="Техосвидетельствование лифтов",
            okrb="43.29.19.100",
        ),
        today=TODAY,
    )

    assert decision.state == PASS
    assert decision.scope == "no"
    assert decision.scope_source == "ai"


def test_on_mode_lets_ai_veto_a_profile_false_positive():
    fake = FakeLLM(
        {
            "scope": "no",
            "kind": "other",
            "object_place": "vitebsk_area",
            "reason": "техосвидетельствование лифтов не наша работа",
        }
    )
    gate = TenderGate(scope_judge=ScopeJudge(fake), scope_mode="on")
    decision = gate.evaluate(
        make_tender(
            title="Техосвидетельствование лифтов",
            okrb="43.29.19.100",
        ),
        today=TODAY,
    )

    assert decision.state == REJECT
    assert "ИИ" in decision.reason


def test_on_mode_rescues_no_okrb_case():
    fake = FakeLLM()
    tender = make_tender(
        title="Устройство полиуретановых полов",
        okrb="",
        industry="",
    )

    rules = TenderGate().evaluate(tender, today=TODAY)
    assert rules.state == REJECT

    decision = TenderGate(
        scope_judge=ScopeJudge(fake), scope_mode="on"
    ).evaluate(tender, today=TODAY)

    assert decision.state == PASS
    assert "ИИ" in decision.reason


def test_ai_cannot_override_a_foreign_okrb():
    fake = FakeLLM()
    decision = TenderGate(
        scope_judge=ScopeJudge(fake), scope_mode="on"
    ).evaluate(
        make_tender(
            title="Поставка хлеба",
            okrb="15.89.10.000",
            industry="Пищевая промышленность",
        ),
        today=TODAY,
    )

    assert decision.state == REJECT
    assert "профиль" in decision.reason


def test_ai_railway_kind_opens_all_belarus_geography():
    fake = FakeLLM(
        {
            "scope": "yes",
            "kind": "railway",
            "object_place": "other_region",
            "reason": "ремонт пути",
        }
    )
    tender = make_tender(
        title="Ремонт пути на территории комбината",
        okrb="42.12.20.400",
        delivery_place="Республика Беларусь, Гомельская область, г. Гомель",
    )

    rules = TenderGate().evaluate(tender, today=TODAY)
    assert rules.state == REJECT

    decision = TenderGate(
        scope_judge=ScopeJudge(fake), scope_mode="on"
    ).evaluate(tender, today=TODAY)

    assert decision.state == PASS
    assert decision.geo.state == "in"


def test_scope_is_not_called_for_clear_foreign_or_closed_tenders():
    fake = FakeLLM()
    gate = TenderGate(scope_judge=ScopeJudge(fake), scope_mode="shadow")

    gate.evaluate(
        make_tender(
            title="Поставка хлеба",
            okrb="15.89.10.000",
            industry="Пищевая промышленность",
        ),
        today=TODAY,
    )
    gate.evaluate(
        make_tender(title="Текущий ремонт помещений", deadline="29.11.2026"),
        today=TODAY,
    )
    gate.evaluate(
        make_tender(title="Поставка кирпича", okrb="23.32.11.000"),
        today=TODAY,
    )

    assert fake.calls == 0


def test_scope_is_called_for_gate_survivors():
    fake = FakeLLM()
    gate = TenderGate(scope_judge=ScopeJudge(fake), scope_mode="shadow")

    decision = gate.evaluate(make_tender(), today=TODAY)

    assert decision.state == PASS
    assert decision.scope == "yes"
    assert fake.calls == 1


def test_scope_error_falls_back_to_rules():
    fake = FakeLLM(error=RuntimeError("model down"))
    decision = TenderGate(
        scope_judge=ScopeJudge(fake), scope_mode="on"
    ).evaluate(make_tender(), today=TODAY)

    assert decision.state == PASS
    assert decision.scope == "unknown"


def test_sync_pass_stores_scope_verdict(db):
    fake = FakeLLM(
        {
            "scope": "no",
            "kind": "other",
            "object_place": "vitebsk_area",
            "reason": "не наша работа",
        }
    )
    tender = db.upsert_tender(
        make_tender(title="Техосвидетельствование лифтов", okrb="43.29.19.100")
    )
    db.conn.execute(
        "UPDATE tenders SET last_seen_at = '2026-11-28T10:00:00' WHERE external_id = ?",
        (tender.external_id,),
    )
    db.conn.commit()

    sync_pass(
        db,
        gate=TenderGate(scope_judge=ScopeJudge(fake), scope_mode="shadow"),
        window_days=2,
        today=TODAY,
    )

    row = db.conn.execute(
        "SELECT scope_state, scope_kind, scope_reason FROM tenders "
        "WHERE external_id = ?",
        (tender.external_id,),
    ).fetchone()
    assert row["scope_state"] == "no"
    assert row["scope_kind"] == "other"
    assert row["scope_reason"] == "не наша работа"
