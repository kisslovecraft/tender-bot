from __future__ import annotations

import json

from ..models import Tender

OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "score": {"type": "integer"},
        "relevant": {"type": "boolean"},
        "category": {"type": "string"},
        "topic": {
            "type": "string",
            "enum": ["railway", "construction", "equipment"],
        },
        "reason": {"type": "string"},
        "signals": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["score", "relevant", "category", "topic", "reason", "signals"],
}


def build_system_prompt(criteria: str) -> str:
    return (
        criteria.strip()
        + "\n\n"
        + "ФОРМАТ ОТВЕТА:\n"
        + "Верни строго один JSON-объект без markdown, без комментариев и без текста вокруг:\n"
        + '{"score": 0, "relevant": false, "category": "", "topic": "construction", '
        + '"reason": "", "signals": []}\n'
        + "Правила: score — целое число от 0 до 10; relevant — true, если тендер стоит рассмотреть; "
        + "category — короткая категория работ или товара на русском языке (например, "
        + "«Монтаж металлоконструкций», «Аренда экскаватора»), не повторяй значение topic; "
        + "reason — 1–2 предложения; "
        + "signals — 1–5 ключевых слов или фраз из тендера.\n"
        + "topic — тема для распределения по чатам, строго одно из значений:\n"
        + '- "railway" — только работы или обслуживание железнодорожного пути: '
        + "рельсы, шпалы, стрелочные переводы, переезды, крановые пути, рихтовка, "
        + "верхнее строение пути, ремонт ЖД-инфраструктуры. Поставка ЖД-материалов "
        + "без работ — не railway.\n"
        + '- "equipment" — аренда или услуги нашей техники с экипажем (манипулятор, '
        + "самосвал, экскаватор, погрузчик, автокран) либо перевозка сыпучих и "
        + "крупногабаритных материалов.\n"
        + '- "construction" — всё остальное: строительство, ремонт зданий и сооружений, '
        + "монтаж металлоконструкций, каркасов, профлиста, кровля, отделка, материалы, "
        + "снос, благоустройство.\n"
        + "Важно: монтаж металлокаркаса, металлоконструкций, профлиста или стали на "
        + "здании — это construction, даже если в тексте есть слова «сталь», «каркас», "
        + "«плита», «блок», «кран». Не относи к railway по отдельным словам «металл», "
        + "«сталь», «кран», «плита»: railway только при явных ЖД-работах. Если "
        + "сомневаешься между railway и construction и явных ЖД-работ нет — выбирай "
        + "construction.\n"
        + "Если данных мало, оцени по названию, заказчику и процедуре и укажи это в reason.\n"
        + "Не придумывай факты, которых нет в данных тендера.\n"
    )


def build_user_prompt(tender: Tender, include_detail: bool = True) -> str:
    payload = tender.ai_payload(include_detail=include_detail)
    geography_note = ""
    if not tender.region and not tender.delivery_place:
        geography_note = (
            "\n\nВАЖНО: поля region и delivery_place пусты, география не подтверждена. "
            "Не угадывай регион по названию заказчика. Для любых тендеров, кроме "
            "железнодорожных работ, поставь score не выше 6 и укажи в reason, "
            "что регион нужно проверить."
        )
    return (
        "Оцени тендер по критериям компании. Данные тендера (JSON):\n"
        + json.dumps(payload, ensure_ascii=False, indent=2)
        + geography_note
    )
