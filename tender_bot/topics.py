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
"""

TOPIC_RAILWAY = "railway"
TOPIC_CONSTRUCTION = "construction"
TOPIC_EQUIPMENT = "equipment"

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