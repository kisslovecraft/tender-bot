"""Narrow mini-agent that resolves geography for ambiguous tender cards.

Only called by the gate when the deterministic rules cannot decide: a village
or microdistrict not in the list, or a vague delivery address. One short
question, strict JSON, no free-form reasoning.
"""

from __future__ import annotations

import logging

from .client_profile import client_profile
from .models import Tender

log = logging.getLogger(__name__)

GEO_SCHEMA = {
    "type": "object",
    "properties": {
        "place": {
            "type": "string",
            "description": "Населённый пункт из данных закупки или '—'",
        },
        "district": {
            "type": "string",
            "description": "Административный район населённого пункта; '—' если неизвестно",
        },
        "in_area": {
            "type": "boolean",
            "description": "Подсказка: относится ли пункт к зоне заказчика",
        },
        "confidence": {
            "type": "number",
            "description": "Уверенность от 0 до 1",
        },
        "reason": {
            "type": "string",
            "description": "Одна короткая фраза-обоснование",
        },
    },
    "required": ["place", "district", "in_area", "confidence", "reason"],
    "additionalProperties": False,
}

def system_prompt() -> str:
    from .gate import geography_description

    profile = client_profile()
    return (
        "Ты извлекаешь географические факты из данных закупки. Решение о зоне "
        "принимается правилами, поэтому важны факты, а не догадки.\n"
        f"Зона заказчика: {geography_description(profile)}\n"
        "Правила:\n"
        "1. Определи населённый пункт (place) и административный район (district).\n"
        f"2. {profile.region} — это НЕ зона. Населённый пункт в "
        f"{profile.district_adjective} районе — в зоне; в другом районе области "
        "— вне зоны.\n"
        "3. Если населённый пункт не указан явно и район не определяется — "
        "place='—', district='—', in_area=false, confidence не выше 0.3.\n"
        "4. Железнодорожные работы выполняются по всей Беларуси — in_area=true.\n"
        "Не придумывай адреса. Отвечай только JSON по схеме."
    )


class GeoAgent:
    """Wraps a local LLM client with a single, narrow classification task."""

    def __init__(self, llm, *, confidence_threshold: float = 0.5):
        self.llm = llm
        self.confidence_threshold = confidence_threshold

    def _user_prompt(self, tender: Tender) -> str:
        return (
            f"Название: {tender.title}\n"
            f"Заказчик: {tender.customer or '—'}\n"
            f"Регион: {tender.region or '—'}\n"
            f"Место поставки: {tender.delivery_place or '—'}\n"
            f"Контакты/адрес заказчика: {tender.contact or '—'}"
        )

    def resolve(self, tender: Tender):
        from .gate import GEO_UNKNOWN, GeoDecision

        try:
            data = self.llm.chat_json_schema(
                system_prompt(),
                self._user_prompt(tender),
                GEO_SCHEMA,
                schema_name="tender_geography",
                max_tokens=200,
            )
        except Exception as exc:  # noqa: BLE001 - degrade, never crash the gate
            log.warning("Гео-агент недоступен для %s: %s", tender.external_id, exc)
            return GeoDecision(
                GEO_UNKNOWN, reason=f"агент недоступен: {exc}", source="agent"
            )

        return self._parse(data, tender)

    def _parse(self, data: dict, tender: Tender):
        from .gate import GEO_IN, GEO_OUT, GEO_UNKNOWN, GeoDecision

        in_area = data.get("in_area")
        if not isinstance(in_area, bool):
            return GeoDecision(
                GEO_UNKNOWN, reason="агент вернул неверный ответ", source="agent"
            )
        try:
            confidence = float(data.get("confidence") or 0.0)
        except (TypeError, ValueError):
            confidence = 0.0
        place = str(data.get("place") or "").strip()
        district = str(data.get("district") or "").strip()
        reason = str(data.get("reason") or "").strip()
        if confidence < self.confidence_threshold:
            return GeoDecision(
                GEO_UNKNOWN,
                place=place,
                district=district,
                reason=f"низкая уверенность ({confidence:.2f}): {reason}",
                source="agent",
            )
        state = GEO_IN if in_area else GEO_OUT
        log.info(
            "Гео-агент: %s → %s (%s, %s, %.2f)",
            tender.external_id,
            state,
            place or "—",
            district or "—",
            confidence,
        )
        return GeoDecision(
            state, place=place, reason=reason, source="agent", district=district
        )
