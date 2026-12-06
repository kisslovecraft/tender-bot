from __future__ import annotations

from tender_bot.gate import GEO_IN, GEO_OUT, GEO_UNKNOWN
from tender_bot.geo_agent import GeoAgent
from tender_bot.models import Tender


def make_tender(**overrides) -> Tender:
    values = {
        "source": "goszakupki",
        "external_id": "auc0003880001",
        "url": "https://goszakupki.by/single-source/view/3880001",
        "title": "Текущий ремонт помещений",
        "delivery_place": "Республика Беларусь, Витебская область, д. Заречье",
        "region": "Витебская область",
    }
    values.update(overrides)
    return Tender(**values)


class FakeLLM:
    def __init__(self, response=None, error=None):
        self.response = response
        self.error = error
        self.calls = []

    def chat_json_schema(self, system, user, schema, *, schema_name="", max_tokens=None):
        self.calls.append({"system": system, "user": user, "schema_name": schema_name})
        if self.error is not None:
            raise self.error
        return self.response


def test_agent_returns_in_area():
    llm = FakeLLM(
        {
            "place": "д. Заречье",
            "district": "Витебский район",
            "in_area": True,
            "confidence": 0.9,
            "reason": "Витебский район",
        }
    )

    decision = GeoAgent(llm).resolve(make_tender())

    assert decision.state == GEO_IN
    assert decision.source == "agent"
    assert decision.place == "д. Заречье"
    assert decision.district == "Витебский район"
    assert llm.calls[0]["schema_name"] == "tender_geography"


def test_agent_returns_out_of_area():
    llm = FakeLLM(
        {
            "place": "г. Полоцк",
            "district": "Полоцкий район",
            "in_area": False,
            "confidence": 0.95,
            "reason": "другой район",
        }
    )

    decision = GeoAgent(llm).resolve(make_tender())

    assert decision.state == GEO_OUT


def test_low_confidence_becomes_unknown():
    llm = FakeLLM(
        {
            "place": "—",
            "district": "—",
            "in_area": True,
            "confidence": 0.2,
            "reason": "нет адреса",
        }
    )

    decision = GeoAgent(llm).resolve(make_tender())

    assert decision.state == GEO_UNKNOWN
    assert "уверенность" in decision.reason


def test_broken_answer_becomes_unknown():
    llm = FakeLLM(
        {"place": "", "district": "", "in_area": "да", "confidence": 1, "reason": ""}
    )

    assert GeoAgent(llm).resolve(make_tender()).state == GEO_UNKNOWN


def test_llm_failure_degrades_to_unknown():
    llm = FakeLLM(error=RuntimeError("сервер не отвечает"))

    decision = GeoAgent(llm).resolve(make_tender())

    assert decision.state == GEO_UNKNOWN
    assert "недоступен" in decision.reason


def test_prompt_contains_geography_and_tender_data():
    llm = FakeLLM(
        {
            "place": "—",
            "district": "—",
            "in_area": False,
            "confidence": 0.1,
            "reason": "нет данных",
        }
    )

    GeoAgent(llm).resolve(make_tender(title="Снос дома"))

    call = llm.calls[0]
    assert "Только Витебск и Витебский район" in call["system"]
    assert "Витебская область" in call["system"]
    assert "Снос дома" in call["user"]
    assert "д. Заречье" in call["user"]
