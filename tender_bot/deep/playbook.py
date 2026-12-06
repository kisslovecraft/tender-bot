"""Domain rules the local model cannot look up.

The local model has no web access and a small context window. These are the
facts a Belarusian estimator knows by heart: how a С-2а estimate is laid out,
what «100 МЗ» means, and that the tender price is revenue, not a cost. The
same rules are repeated as deterministic guards in ``prices.py`` and
``distill.py``, because a prompt alone cannot guarantee arithmetic.
"""

from __future__ import annotations

# Injected into the mini-agent prompt (document reading) and the finance prompt.
SMETA_PLAYBOOK = """
ПАМЯТКА ПО БЕЛОРУССКИМ СМЕТАМ (форма С-2а, НРР-2022):
- Колонки сметы: обоснование, единица измерения, объём, трудозатраты,
  зарплата, эксплуатация машин, материалы, транспорт, общая стоимость.
- «100 МЗ», «100 м2», «1000 шт» — это размер единицы измерения, а не
  количество. Количество — число в колонке «Объём» (0,21; 0,045; 1,5).
  Если делитель не вынесен отдельно, количество = объём × делитель.
- «Общая стоимость» — сумма по строке. Не превращай её в цену за единицу
  делением на 100: цена = общая стоимость / фактический объём.
- Строки «Итого», «Всего по смете», «Итого к оплате» — итог документа
  (document_total), а не позиция затрат.
- «Ориентировочная стоимость», «цена тендера» и предмет закупки из задания —
  это ВЫРУЧКА, а не затрата. Никогда не добавляй их в positions/line_items.
- Цены материалов бери только из документа. Нет цены — 0 и missing_data,
  не придумывай рыночную цену.
""".strip()

# A line named like this and priced exactly at the tender price is the
# procurement subject copied from the ТЗ, not a cost row.
SUBJECT_PREFIXES = (
    "работы по ",
    "выполнение работ",
    "оказание услуг",
    "оказание комплекса услуг",
    "поставка ",
    "закупка ",
    "строительно-монтажные работы",
    "смр ",
    "услуги по ",
)

# The model sometimes says the scan is unreadable in its own summary and then
# still emits positions from it. Those positions are guesses, not facts.
UNREADABLE_MARKERS = (
    "нечитаем",
    "неразборчив",
    "невозможно выделить",
    "не удалось распознать",
    "не удалось выделить",
    "текст не распознан",
    "ocr-ошибк",
    "искажением шрифтов",
    "съехавшие колонки",
)


def looks_like_tender_subject(name: str) -> bool:
    normalized = " ".join(str(name or "").lower().replace("ё", "е").split())
    return normalized.startswith(SUBJECT_PREFIXES)


def digest_is_unreadable(digest: dict) -> bool:
    """True when the model itself admitted the table could not be read."""
    if not isinstance(digest, dict):
        return False
    if digest.get("readable") is False:
        return True
    summary = " ".join(str(digest.get("summary") or "").lower().split())
    return any(marker in summary for marker in UNREADABLE_MARKERS)
