"""Fast AI scope classifier for the v2 gate.

The deterministic gate is good at status, deadline, blacklist and geography, but
its profile rule is a keyword/OKRB cut and produces both false positives
(«труба-переезд» as railway work) and false negatives (a no-OKRB roof repair).
This module asks the fast local model one short question: «это наш профиль?».

The answer is cached by title + ОКРБ + отрасль, so a repeated tender never costs
a second call.  In ``shadow`` mode the verdict is stored but does not change the
queue; in ``on`` mode the gate uses it together with the deterministic rules.
"""

from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass

from .client_profile import client_profile
from .models import Tender

log = logging.getLogger(__name__)

SCOPE_YES = "yes"
SCOPE_NO = "no"
SCOPE_BORDERLINE = "borderline"
SCOPE_UNKNOWN = "unknown"

KIND_RAILWAY = "railway"
KIND_CONSTRUCTION = "construction"
KIND_MATERIALS = "materials"
KIND_EQUIPMENT = "equipment"
KIND_OTHER = "other"

VALID_SCOPES = {SCOPE_YES, SCOPE_NO, SCOPE_BORDERLINE}
VALID_KINDS = {
    KIND_RAILWAY,
    KIND_CONSTRUCTION,
    KIND_MATERIALS,
    KIND_EQUIPMENT,
    KIND_OTHER,
}

# Bump when the prompt changes, so old cache rows are not reused.
PROMPT_VERSION = "5"

SCOPE_SCHEMA = {
    "type": "object",
    "properties": {
        "scope": {
            "type": "string",
            "enum": [SCOPE_YES, SCOPE_NO, SCOPE_BORDERLINE],
            "description": "Входит ли закупка в профиль компании",
        },
        "kind": {
            "type": "string",
            "enum": list(VALID_KINDS),
            "description": "Тип работы/закупки",
        },
        "object_place": {
            "type": "string",
            "enum": ["vitebsk_area", "other_region", "unknown"],
            "description": "Где находится объект работ (не адрес заказчика)",
        },
        "reason": {
            "type": "string",
            "maxLength": 180,
            "description": "Одна короткая фраза-обоснование, не более 15 слов",
        },
    },
    "required": ["scope", "kind", "object_place", "reason"],
    "additionalProperties": False,
}

SYSTEM_PROMPT = """Ты — диспетчер ООО «АЛДЕН-КОРП» (Витебск, Беларусь).
Реши по данным закупки, входит ли она в наш профиль. Оценивай СМЫСЛ, а не
отдельные слова.

НАШ ПРОФИЛЬ:
- Аренда/услуги НАШЕЙ техники с экипажем: манипулятор (стрела до 3 т, кузов
  до 13 т), самосвал 20 т, мини-экскаватор (ковш, гидробур), мелкая техника
  (отбойный молоток, генератор). Аренда чужой или крупной техники
  (полноповоротный экскаватор, башенный кран, автокран, подъёмник) — это НЕ
  наш профиль, даже если техника нужна для ЖД-стройки.
- Перевозка и доставка нашей техникой: песок, щебень, гравий, ПГС, грунт,
  керамзит, отсев, инертные материалы, ЖБИ и железобетон.
- ЖЕЛЕЗНОДОРОЖНЫЕ РАБОТЫ — главное исключение из географии: ремонт,
  строительство и содержание путей (включая подъездные пути и пути необщего
  пользования), замена шпал и рельсов, рихтовка, выправка, перешивка,
  стрелочные переводы, крановые и подкрановые пути, верхнее строение пути,
  настил переезда как монтаж. Если это ЖД-работа — scope=yes и kind=railway
  ВСЕГДА, даже если объект в Минске, Могилёве, Речице, Солигорске и т. д.
  Не пиши «вне зоны» и не ставь no для ЖД-работ.
- ЭЛЕКТРОМОНТАЖ — это construction и yes: ВЛ/КЛ 0,4–10 кВ, КТП/ТП,
  электроснабжение, наружное освещение, замена и монтаж электрооборудования,
  реконструкция электрических сетей.
- Строительные и монтажные РАБОТЫ (кровля, фасад, отделка, кладка, монолит,
  сваи, фундаменты, земляные работы, демонтаж, снос, благоустройство, выкос,
  посев травы/газона, вывоз мусора/снега, ремонт металлоконструкций),
  электромонтаж и сантехника — ТОЛЬКО Витебск и Витебский район. Не требуй
  дословного совпадения со списком: обычный ремонт здания или помещения
  (замена окон, дверей, полов, ремонт пищеблока, стены) — это construction.

НЕ НАШ ПРОФИЛЬ:
- Поставка любых материалов без работ, кроме песка, щебня, гравия, ПГС,
  грунта, керамзита, отсева и ЖБИ. Теплоизоляция, кирпич, кабель, трубы,
  смеси, крепёж — no, даже если написано «для строительства» или «для объекта».
- Покупка техники, ремонт/обслуживание техники и автомобилей.
- Проектирование, изыскания, геодезия, экспертиза, технический/авторский
  надзор, обследование, освидетельствование, обслуживание лифтов и инженерных
  систем, инженерные услуги, гидрогеология.
- Аренда/услуги чужой техники (башенный кран, автокран, подъёмник), если это
  не наша техника из списка выше.
- Транспортно-экспедиционные услуги, логистика, пассажирские перевозки,
  подвоз детей.
- Продукты, медикаменты, канцелярия, мебель, одежда, топливо, оргтехника,
  связь, охрана, обучение, страхование.
- Поставка ЖД-материалов и запчастей без работ.
- Стройка/техника/материалы за пределами Витебска и Витебского района.
  Это правило НЕ относится к ЖД-работам: они выполняются по всей Беларуси.

КАК РЕШАТЬ (по порядку):
1. Это аренда/услуга техники с экипажем? → yes только если техника наша
   (манипулятор, самосвал, мини-экскаватор, мелкая). Чужая/крупная — no.
   Упоминание ЖД-объекта в названии аренды не делает аренду ЖД-работой.
2. Это ЖД-работа (пути, шпалы, рельсы, стрелки, подкрановые пути)? → yes,
   kind=railway, место объекта не важно.
3. Это электромонтаж, сантехника, строительство или ремонт здания? → смотри
   место ОБЪЕКТА: Витебск/Витебский район → yes, иначе no.
4. Это обслуживание, надзор, освидетельствование, проектирование или поставка
   без работ? → no.
5. Реальная стройработа в зоне, но не названа в примерах? → yes.

ЛОВУШКИ:
- Аренда техники для ЖД/стройки — это аренда, а не ЖД-работа и не СМР.
- Поставка материалов «для строительства» — это поставка, а не работы.
  Yes только для песка, щебня, гравия, ПГС, грунта, керамзита, отсева, ЖБИ.
- «Железнодорожный район», «ул. Железнодорожная», «до железнодорожной
  станции», «железнодорожный вокзал» — это НЕ ЖД-работы.
- «Шпалерные столбы» — не шпалы.
- «Вагон-бытовка», «автобус-вагон» — не ЖД.
- «Труба-переезд» (под дорогой) — не железнодорожный переезд.
- «В связи с переездом» — переезд людей/организации, не ЖД.
- «Настил переезда» — ЖД-работа только если это монтаж/устройство настила.

object_place — место ОБЪЕКТА работ, а не адрес заказчика. Если в названии
указан другой город/район, ставь other_region, даже если заказчик в Витебске.
scope=borderline — только при реальной неопределённости; если факты уже
показывают несовпадение, ставь no. Если предмет — обычный ремонт/строительство
здания в зоне, ставь yes, даже если работа не названа в примерах.
Причина — одна короткая фраза (до 15 слов), без рассуждений и пересказа.
Отвечай только JSON по схеме."""


CUSTOM_SYSTEM_TEMPLATE = """Ты — диспетчер {company} ({city}, Беларусь).
Реши по данным закупки, входит ли она в наш профиль. Оценивай СМЫСЛ, а не
отдельные слова.

НАШ ПРОФИЛЬ:
{profile}

НЕ НАШ ПРОФИЛЬ:
{exclusions}
- Поставка материалов без работ, если она не указана в профиле.
- Проектирование, изыскания, геодезия, экспертиза, технический/авторский
  надзор, обследование, обслуживание лифтов и инженерных систем.
- Продукты, медикаменты, канцелярия, мебель, одежда, топливо, оргтехника,
  связь, охрана, обучение, страхование.
{railway_rule}
- Профильные работы за пределами {city} и {district_adjective} района.

КАК РЕШАТЬ (по порядку):
1. Это техника, услуга или поставка из профиля? → yes.
2. Это ЖД-работа? → {railway_decision}
3. Это работа из профиля в зоне {city}/{district_adjective} район? → yes.
4. Это обслуживание, надзор, проектирование или поставка без работ? → no.
5. Реальная работа в зоне, близкая к профилю? → yes.

ЛОВУШКИ:
- Аренда чужой или крупной техники — no, если её нет в профиле.
- Упоминание ЖД-объекта в названии аренды не делает аренду ЖД-работой.
- Не требуй дословного совпадения: обычный ремонт или монтаж из профиля — yes.
scope=borderline — только при реальной неопределённости.
Причина — одна короткая фраза (до 15 слов), без рассуждений.
Отвечай только JSON по схеме."""


def system_prompt(profile=None) -> str:
    """The scope prompt for this customer, built from its profile."""
    profile = profile or client_profile()
    if not profile.scope_profile.strip():
        return profile.localize(SYSTEM_PROMPT)
    if profile.railway_works:
        railway_rule = (
            "- Железнодорожные работы выполняются по всей Беларуси, даже вне зоны."
        )
        railway_decision = "yes, kind=railway; место объекта не важно."
    else:
        railway_rule = (
            "- Железнодорожные работы не входят в профиль, если не указаны выше."
        )
        railway_decision = "no, если ЖД-работ нет в профиле."
    return CUSTOM_SYSTEM_TEMPLATE.format(
        company=profile.company,
        city=profile.city,
        district_adjective=profile.district_adjective,
        profile=profile.scope_profile.strip(),
        exclusions=profile.scope_exclusions.strip(),
        railway_rule=railway_rule,
        railway_decision=railway_decision,
    )


@dataclass(frozen=True)
class ScopeVerdict:
    scope: str
    kind: str = KIND_OTHER
    object_place: str = "unknown"
    reason: str = ""
    source: str = "ai"
    error: str = ""


def cache_key(tender: Tender) -> str:
    raw = "|".join(
        (
            PROMPT_VERSION,
            (tender.title or "").strip().lower().replace("ё", "е"),
            (tender.okrb or "").strip(),
            (tender.industry or "").strip().lower().replace("ё", "е"),
            (tender.delivery_place or "").strip().lower().replace("ё", "е"),
        )
    )
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


class ScopeJudge:
    """Wraps a local LLM client with one narrow classification task."""

    def __init__(self, llm, cache=None):
        self.llm = llm
        self.cache = cache

    def _user_prompt(self, tender: Tender) -> str:
        return (
            f"Название: {tender.title}\n"
            f"ОКРБ: {tender.okrb or '—'}\n"
            f"Отрасль: {tender.industry or '—'}\n"
            f"Заказчик: {tender.customer or '—'}\n"
            f"Регион: {tender.region or '—'}\n"
            f"Место поставки: {tender.delivery_place or '—'}"
        )

    def judge(self, tender: Tender) -> ScopeVerdict:
        key = cache_key(tender)
        if self.cache is not None:
            cached = self.cache.get_scope_cache(key)
            if cached is not None:
                return ScopeVerdict(
                    scope=cached["scope"],
                    kind=cached["kind"],
                    object_place=cached["object_place"],
                    reason=cached["reason"],
                    source="cache",
                )

        try:
            data = self.llm.chat_json_schema(
                system_prompt(),
                self._user_prompt(tender),
                SCOPE_SCHEMA,
                schema_name="tender_scope",
                max_tokens=400,
            )
        except Exception as exc:  # noqa: BLE001 - degrade, never crash the gate
            log.warning(
                "ИИ-классификатор профиля недоступен для %s: %s",
                tender.external_id,
                exc,
            )
            return ScopeVerdict(
                SCOPE_UNKNOWN,
                reason=f"ИИ недоступен: {exc}",
                source="error",
                error=str(exc),
            )

        verdict = self._parse(data)
        log.info(
            "ИИ-профиль: %s → %s / %s / %s (%s)",
            tender.external_id,
            verdict.scope,
            verdict.kind,
            verdict.object_place,
            verdict.reason,
        )
        if (
            self.cache is not None
            and verdict.scope in VALID_SCOPES
            and not verdict.error
        ):
            self.cache.save_scope_cache(
                key,
                scope=verdict.scope,
                kind=verdict.kind,
                object_place=verdict.object_place,
                reason=verdict.reason,
            )
        return verdict

    @staticmethod
    def _parse(data: dict) -> ScopeVerdict:
        scope = str(data.get("scope") or "").strip().lower()
        kind = str(data.get("kind") or "").strip().lower()
        object_place = str(data.get("object_place") or "").strip().lower()
        reason = str(data.get("reason") or "").strip()
        if scope not in VALID_SCOPES:
            return ScopeVerdict(
                SCOPE_UNKNOWN,
                reason=f"неверный scope: {scope or '—'}",
                source="ai",
                error="invalid scope",
            )
        if kind not in VALID_KINDS:
            kind = KIND_OTHER
        if object_place not in {"vitebsk_area", "other_region", "unknown"}:
            object_place = "unknown"
        reason = re.sub(r"\s+", " ", reason)[:240]
        return ScopeVerdict(
            scope=scope,
            kind=kind,
            object_place=object_place,
            reason=reason,
            source="ai",
        )
