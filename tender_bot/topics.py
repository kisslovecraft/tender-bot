"""Routing of suitable tenders into Telegram forum topics.

The group "Aldencorp / Тендера" has three forum topics:
- ``railway``  — 🚂 Железка (ЖД-работы, рельсы, шпалы, переезды);
- ``construction`` — 🏗 Стройка и материалы (ремонт, СМР, кровля, снос,
  материалы, бетон) — default for everything else;
- ``equipment`` — 🚜 Аренда техники (своя техника и её аренда: манипулятор,
  самосвал, экскаватор, генераторы, перевозка сыпучих).

Classification is done by the AI: the analysis stores one of the three topic
keys. Keyword rules remain only as a fallback for old analyses and AI errors, so
a suitable tender is never dropped just because its topic is missing.

Regional rules (matching is done on the delivery place / region text):
- ``railway`` works all over Belarus;
- ``construction`` and ``equipment`` only in Vitebsk city + Vitebsk district;
- a tender whose location cannot be determined is kept but flagged as unknown.
"""

import re

from .railway import is_railway_work

TOPIC_RAILWAY = "railway"
TOPIC_CONSTRUCTION = "construction"
TOPIC_EQUIPMENT = "equipment"

REGION_VITEBSK = "vitebsk"
REGION_OTHER = "other"
REGION_UNKNOWN = "unknown"
REGION_ORDER = (REGION_VITEBSK, REGION_OTHER, REGION_UNKNOWN)

REGION_LABELS = {
    REGION_VITEBSK: "📍 Витебск и район",
    REGION_OTHER: "📍 Другой регион",
    REGION_UNKNOWN: "📍 Неизвестно",
}

TOPIC_ORDER = (TOPIC_RAILWAY, TOPIC_CONSTRUCTION, TOPIC_EQUIPMENT)

TOPIC_LABELS = {
    TOPIC_RAILWAY: "🚂 Железка",
    TOPIC_CONSTRUCTION: "🏗 Стройка и материалы",
    TOPIC_EQUIPMENT: "🚜 Аренда техники",
}

_TOPIC_ALIASES = {
    "railway": TOPIC_RAILWAY,
    "rail": TOPIC_RAILWAY,
    "жд": TOPIC_RAILWAY,
    "железка": TOPIC_RAILWAY,
    "железнодорожные работы": TOPIC_RAILWAY,
    "железнодорожное": TOPIC_RAILWAY,
    "construction": TOPIC_CONSTRUCTION,
    "стройка": TOPIC_CONSTRUCTION,
    "строительство": TOPIC_CONSTRUCTION,
    "смр": TOPIC_CONSTRUCTION,
    "общестроительные работы": TOPIC_CONSTRUCTION,
    "equipment": TOPIC_EQUIPMENT,
    "техника": TOPIC_EQUIPMENT,
    "аренда техники": TOPIC_EQUIPMENT,
    "аренда": TOPIC_EQUIPMENT,
}

_EQUIPMENT_CATEGORY_KEYWORDS = (
    "техник",
    "аренд",
    "перевоз",
    "грузоперевоз",
    "сыпуч",
    "инертн",
)

# Unambiguous signals that the tender is about our equipment or hauling.
# Bare material words are deliberately not here: «утеплитель» contains
# «плит», «пищеблок» contains «щеб», and «оконный блок» is a repair, not a
# material we haul. Those used to route building repairs into the equipment
# topic.
_EQUIPMENT_STRONG_KEYWORDS = (
    "аренд",
    "техник",
    "перевоз",
    "манипулятор",
    "экскаватор",
    "погрузчик",
    "самосвал",
    "автокран",
    "бульдозер",
    "трактор",
    "генератор",
    "виброплит",
    "отбойн",
    "сыпуч",
    "инертн",
)

# Works: if the title is a repair/build job, it belongs to construction even
# when a material word is present («замена утеплителя на кровле»).
_WORK_MARKERS = (
    "ремонт",
    "замен",
    "монтаж",
    "устройств",
    "строительн",
    "возведен",
    "реконструкц",
    "отделк",
    "укладк",
    "демонтаж",
    "снос",
    "кровл",
    "фасад",
    "отоплен",
    "водоснабж",
    "канализац",
    "электромонтаж",
    "благоустройств",
    "утеплен",
    "остеклен",
    "штукатур",
    "покрас",
    "надзор",
    "обследован",
    "проектирован",
    "изыскан",
)

# Bulk materials our own trucks haul. Word boundaries matter: «щебень» is a
# material, «пищеблок» is a school canteen; «плиты» are slabs, «утеплитель»
# is insulation. Only used when no work marker was found.
_MATERIAL_PATTERNS = (
    r"\bпес(?:ок|ка|ку|ком|ке|чан\w*)?",
    r"\bщеб(?:ень|ня|ню|нем|не)?",
    r"\bграви\w*",
    r"\bпгс\b",
    r"\bгрунт(?:а|у|ом|е)?\b",
    r"\bкерамзит\w*",
    r"\bотсев\w*",
    r"\bжби\b",
    r"\bжелезобетон\w*",
    r"\bплит(?!к)\w*",
    r"\bперекрыти\w*",
    r"\bкирпич\w*",
    r"\bбетон\w*",
    r"\bбордюр\w*",
    r"\bлотк(?:а|и|ов|ам)?\b",
    r"\bсмес(?:ь|и|ью|ей)\b",
    r"\bбытовк\w*",
)


def topic_label(topic: str) -> str:
    return TOPIC_LABELS.get(topic, topic)


def normalize_topic(value: str | None) -> str:
    """Return a valid topic key from an AI value, or "" when it is unknown.

    The model is asked for one of ``railway`` / ``construction`` / ``equipment``;
    the aliases keep old or slightly different answers usable.
    """
    text = (value or "").strip().lower().replace("ё", "е")
    if not text:
        return ""
    if text in _TOPIC_ALIASES:
        return _TOPIC_ALIASES[text]
    if text.startswith("жд") and (len(text) == 2 or not text[2].isalpha()):
        return TOPIC_RAILWAY
    if text.startswith("железнодорож"):
        return TOPIC_RAILWAY
    if text.startswith("строит"):
        return TOPIC_CONSTRUCTION
    if text.startswith("техник"):
        return TOPIC_EQUIPMENT
    return ""


def topic_for_text(title: str | None, category: str = "") -> str:
    """Keyword routing for analyses without an AI topic (v2 deep review).

    Same permissive rules as the legacy fallback: a suitable tender is never
    dropped, it just lands in the closest topic.
    """
    text = (title or "").strip().lower().replace("ё", "е")
    cat = (category or "").strip().lower().replace("ё", "е")

    if is_railway_work(text, cat):
        return TOPIC_RAILWAY

    if any(
        re.search(rf"\b{keyword}", cat)
        for keyword in _EQUIPMENT_CATEGORY_KEYWORDS
    ):
        return TOPIC_EQUIPMENT
    if any(
        re.search(rf"\b{keyword}", text)
        for keyword in _EQUIPMENT_STRONG_KEYWORDS
    ):
        return TOPIC_EQUIPMENT
    if any(marker in text for marker in _WORK_MARKERS):
        return TOPIC_CONSTRUCTION
    if any(re.search(pattern, text) for pattern in _MATERIAL_PATTERNS):
        return TOPIC_EQUIPMENT

    return TOPIC_CONSTRUCTION


def _assign_topic_by_keywords(result) -> str:
    """Fallback routing for analyses without an AI topic.

    Used for old stored analyses, prefilter rows and AI errors. The rules are
    permissive on purpose — a suitable tender is never dropped, it just lands
    in the closest topic.
    """
    return topic_for_text(
        result.tender.title, getattr(result.analysis, "category", "") or ""
    )


def assign_topic(result) -> str:
    """Return the topic key for a suitable TenderResult.

    The AI's ``topic`` field wins. Keyword routing is only a fallback for old
    analyses (stored before the topic field existed) and for AI errors. This
    avoids false routing such as a building metal-frame job landing in the
    railway topic because of the word «сталь» or «блок».
    """
    ai_topic = normalize_topic(getattr(result.analysis, "topic", ""))
    if ai_topic:
        return ai_topic
    return _assign_topic_by_keywords(result)


# --- Regional scope -----------------------------------------------------

# Phrases that mean "no concrete place yet" in the delivery place field.
# (административные префиксы "Витебская область" / "Республика Беларусь"
#  здесь НЕ считаются неуказанным местом — они встречаются в любом адресе.)
_GENERIC_PLACE_MARKERS = (
    "в соответствии с документаци",
    "согласно документаци",
    "согласно техническому",
    "прилагает",
    "указан в документаци",
    "см. документаци",
    "место поставки не указан",
)

# Railway/other districts and cities in the Vitebsk oblast plus other
# regions of Belarus. Anything matching these is clearly outside Vitebsk
# city + Vitebsk district.
_OTHER_REGION_MARKERS = (
    "орша",
    "полоцк",
    "новополоцк",
    "лепел",
    "докшиц",
    "браслав",
    "глубок",
    "верхнедвин",
    "дубров",
    "чашник",
    "сеннен",
    "бешенкович",
    "ушач",
    "шарковщин",
    "миор",
    "постав",
    "толочин",
    "лиозн",
    "росон",
    "подсвиль",
    "крулевщизн",
    "янино",
    "фариново",
    "лужки",
    "баран",
    "минск",
    "могил",
    "гомел",
    "брест",
    "гродн",
    "вилей",  # Минская область
    "солигорск",
)


def classify_region_text(text: str | None) -> str:
    """Classify a location string into vitebsk / other / unknown.

    ``vitebsk``: Vitebsk city or the Vitebsk district (район) around it.
    ``other``: clearly another city/district/region.
    ``unknown``: no concrete place could be determined.
    """
    raw = (text or "").lower().replace("ё", "е")
    if not raw.strip():
        return REGION_UNKNOWN

    # Vitebsk district (район) — "Витебский район", "Витебский р-н".
    if re.search(r"витебск\w*\s+(?:район|р\s*[-\s]\s*н)", raw):
        return REGION_VITEBSK

    # Vitebsk city: "г. Витебск", "город Витебск", "Витебск, ул...",
    # or Vitebsk postcodes 210000-210999.
    if re.search(
        r"\b(?:г\s*\.\s*|город\s*\.?\s*|гор\.\s*)?витебск\b|210\d{3}", raw
    ):
        return REGION_VITEBSK

    # "No concrete place yet" boilerplate (checked after a real address so
    # "г. Витебск, согласно ТЗ" still counts as Vitebsk).
    if any(marker in raw for marker in _GENERIC_PLACE_MARKERS):
        return REGION_UNKNOWN

    if any(marker in raw for marker in _OTHER_REGION_MARKERS):
        return REGION_OTHER

    return REGION_UNKNOWN


def tender_region(tender) -> str:
    """Region class for a tender, based on delivery place (fallback: region)."""
    text = " ".join(
        part for part in (tender.delivery_place, tender.region) if part
    )
    return classify_region_text(text)


def region_allowed(result) -> bool:
    """Whether a suitable tender may be shown for its topic by region rules.

    Railway works all over Belarus. Construction and equipment are limited to
    Vitebsk city + Vitebsk district; tenders with an unknown location are kept
    (flagged as "Неизвестно") — only clearly-other locations are dropped.
    """
    if assign_topic(result) == TOPIC_RAILWAY:
        return True
    return tender_region(result.tender) in (REGION_VITEBSK, REGION_UNKNOWN)