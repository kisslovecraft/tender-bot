from __future__ import annotations

from types import SimpleNamespace

from tender_bot.deep.agents import DeepAgents
from tender_bot.deep.prices import PriceCatalog, default_catalog


class FakeLLM:
    config = SimpleNamespace(deep_num_predict=100)

    def __init__(self, payload):
        self.payload = payload
        self.calls = []

    def json(self, system, user, schema, *, schema_name="", max_tokens=None):
        self.calls.append(schema_name)
        return self.payload


def test_synthesized_smeta_keeps_only_valid_positions():
    llm = FakeLLM(
        {
            "items": [
                {
                    "name": "Демонтаж покрытия",
                    "quantity": 120,
                    "unit": "м2",
                    "category": "labor",
                    "basis": "площадь 120 м2",
                },
                {
                    "name": "Позиция без объёма",
                    "quantity": 0,
                    "unit": "м3",
                    "category": "material",
                    "basis": "не указано",
                },
                {
                    "name": "Прокладка кабеля",
                    "quantity": 1,
                    "unit": "комплекс",
                    "category": "labor",
                    "basis": "весь объём работ",
                },
                {
                    "name": "",
                    "quantity": 5,
                    "unit": "шт",
                    "category": "other",
                    "basis": "",
                },
            ],
            "assumptions": ["толщина стяжки принята 50 мм"],
            "confidence": 55,
            "reason": "объёмы из дефектного акта",
        }
    )
    agents = DeepAgents(llm, PriceCatalog(default_catalog()))

    result = agents.synthesize_smeta("контекст")

    assert [item["name"] for item in result["items"]] == ["Демонтаж покрытия"]
    assert result["items"][0]["unit_price"] == 0
    assert result["assumptions"] == ["толщина стяжки принята 50 мм"]
    assert result["confidence"] == 55
    assert llm.calls == ["deep_smeta"]


def test_empty_synthesis_returns_no_items():
    llm = FakeLLM({"items": [], "assumptions": [], "confidence": 0, "reason": ""})
    agents = DeepAgents(llm, PriceCatalog(default_catalog()))

    assert agents.synthesize_smeta("контекст")["items"] == []
