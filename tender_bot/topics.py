"""Routing of suitable tenders into Telegram forum topics.

The group "Aldencorp / Тендера" has three forum topics:
- ``railway``  — 🚂 Железка (ЖД-работы, рельсы, шпалы, переезды);
- ``construction`` — 🏗 Стройка и материалы (ремонт, СМР, кровля, снос,
  материалы, бетон) — default for everything else;
- ``equipment`` — 🚜 Аренда техники (своя техника и её аренда: манипулятор,
  самосвал, экскаватор, генераторы, перевозка сыпучих).

Classification is best-effort: it first uses the AI category, then falls back
to keywords in the title. The rules are permissive on purpose — a suitable
tender is never dropped, it just lands in the closest topic.

Regional rules (matching is done on the delivery place / region text):
- ``railway`` works all over Belarus;
- ``construction`` and ``equipment`` only in Vitebsk city + Vitebsk district;
- a tender whose location cannot be determined is kept but flagged as unknown.
"""

import re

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

_RAILWAY_TEXT_KEYWORDS = (
    "железнодорож",
    "рельс",
    "шпал",
    "стрелочн",
    "переезд",
    "тупик",
    "вагон",
    "сцепк",
)

_EQUIPMENT_CATEGORY_KEYWORDS = (
    "техник",
    "аренд",
    "перевоз",
    "сыпуч",
    "материал",
    "песок",
    "щеб",
)

_EQUIPMENT_TITLE_KEYWORDS = (
    # Своя техника и её аренда.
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
    "аренд",
    "кран",
    # Материалы, которые возим/разгружаем своей техникой (манипулятор,
    # самосвал): сыпучие и крупногабаритные.
    "пес",
    "щеб",
    "грави",
    "пгс",
    "грунт",
    "керамз",
    "отсев",
    "инертн",
    "сыпуч",
    "жби",
    "железобетон",
    "плит",
    "перекрыт",
    "бытовк",
    "блок",
    "кирпич",
    "бетон",
    "бордюр",
    "лоток",
    "смесь",
)


def topic_label(topic: str) -> str:
    return TOPIC_LABELS.get(topic, topic)


def assign_topic(result) -> str:
    """Return the topic key for a suitable TenderResult.

    Order matters: railway wins first (a railway materials delivery belongs to
    the railway topic even though we would haul it with our equipment), then
    equipment (own machinery and materials we transport), then construction.
    """
    category = (result.analysis.category or "").strip().lower()
    title = (result.tender.title or "").strip().lower()

    if category.startswith("жд") or "железнодорож" in category:
        return TOPIC_RAILWAY
    if any(keyword in title for keyword in _RAILWAY_TEXT_KEYWORDS):
        return TOPIC_RAILWAY

    if any(keyword in category for keyword in _EQUIPMENT_CATEGORY_KEYWORDS):
        return TOPIC_EQUIPMENT
    if any(keyword in title for keyword in _EQUIPMENT_TITLE_KEYWORDS):
        return TOPIC_EQUIPMENT

    return TOPIC_CONSTRUCTION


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