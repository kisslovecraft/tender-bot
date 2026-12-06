from __future__ import annotations

import json
import re
from datetime import date
from typing import Any

from ..models import Tender
from .distill import digests_as_text
from .extract import ExtractedDocument
from .playbook import SMETA_PLAYBOOK
from .prices import PriceCatalog

# Rough ratio for this Qwen tokenizer on Russian text; used to budget the
# document block in tokens rather than chars. Deliberately conservative (2.0):
# underestimating tokens is what overflowed the model window.
CHARS_PER_TOKEN = 2.0

FINANCE_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "line_items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "category": {
                        "type": "string",
                        "enum": [
                            "material",
                            "transport",
                            "fuel",
                            "labor",
                            "equipment",
                            "other",
                        ],
                    },
                    "name": {"type": "string"},
                    "quantity": {"type": "number"},
                    "unit": {"type": "string"},
                    "unit_price": {"type": "number"},
                    "total": {"type": "number"},
                    "price_source": {
                        "type": "string",
                        "enum": ["каталог", "документ", "оценка"],
                    },
                    "note": {"type": "string"},
                },
                "required": [
                    "category",
                    "name",
                    "quantity",
                    "unit",
                    "unit_price",
                    "total",
                    "price_source",
                    "note",
                ],
            },
        },
        "revenue_byn": {"type": "number"},
        "cost_total_byn": {"type": "number"},
        "margin_byn": {"type": "number"},
        "margin_percent": {"type": "number"},
        "profitable": {"type": "boolean"},
        "break_even_price_byn": {"type": "number"},
        "assumptions": {"type": "array", "items": {"type": "string"}},
        "risks": {"type": "array", "items": {"type": "string"}},
        "missing_data": {"type": "array", "items": {"type": "string"}},
    },
    "required": [
        "summary",
        "line_items",
        "revenue_byn",
        "cost_total_byn",
        "margin_byn",
        "margin_percent",
        "profitable",
        "break_even_price_byn",
        "assumptions",
        "risks",
        "missing_data",
    ],
}

LEGAL_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "verdict": {"type": "string", "enum": ["ok", "caution", "danger"]},
        "risks": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "level": {"type": "string", "enum": ["high", "medium", "low"]},
                    "title": {"type": "string"},
                    "quote": {"type": "string"},
                    "why": {"type": "string"},
                    "recommendation": {"type": "string"},
                },
                "required": ["level", "title", "quote", "why", "recommendation"],
            },
        },
        "deadlines": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "what": {"type": "string"},
                    "date": {"type": "string"},
                    "note": {"type": "string"},
                },
                "required": ["what", "date", "note"],
            },
        },
        "payment_terms": {"type": "string"},
        "penalties": {"type": "string"},
        "required_documents": {"type": "array", "items": {"type": "string"}},
        "questions_to_customer": {"type": "array", "items": {"type": "string"}},
        "missing_data": {"type": "array", "items": {"type": "string"}},
    },
    "required": [
        "summary",
        "verdict",
        "risks",
        "deadlines",
        "payment_terms",
        "penalties",
        "required_documents",
        "questions_to_customer",
        "missing_data",
    ],
}

AGGREGATE_SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["go", "watch", "no_go"]},
        "confidence": {"type": "integer"},
        "headline": {"type": "string"},
        "summary": {"type": "string"},
        "top_risks": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "level": {"type": "string", "enum": ["high", "medium", "low"]},
                    "title": {"type": "string"},
                    "source": {"type": "string", "enum": ["finance", "legal", "documents"]},
                },
                "required": ["level", "title", "source"],
            },
        },
        "conditions": {"type": "array", "items": {"type": "string"}},
        "next_steps": {"type": "array", "items": {"type": "string"}},
        "questions_to_customer": {"type": "array", "items": {"type": "string"}},
    },
    "required": [
        "verdict",
        "confidence",
        "headline",
        "summary",
        "top_risks",
        "conditions",
        "next_steps",
        "questions_to_customer",
    ],
}

FINANCE_SYSTEM = """
Ты — экономист строительной компании ООО «АЛДЕН-КОРП» (Витебск, Беларусь).
Твоя задача — посчитать реальную себестоимость исполнения тендера и понять,
выгоден ли он, а не пересказать документы.

{playbook}

Правила:
1. Считай только в BYN. Все цены каталога — ориентировочные цены без НДС,
   если в каталоге не сказано иное. В assumptions явно укажи, с НДС или без.
2. Материалы: количество × цена за единицу. Если в документе есть смета,
   спецификация или ведомость — бери количество и цену оттуда, price_source
   = "документ". Если цены в документе нет — бери из каталога, price_source
   = "каталог". Если нет ни того, ни другого — "оценка" и добавь missing_data.
2a. Цена тендера, «ориентировочная стоимость» и предмет закупки — это
    ВЫРУЧКА, а не затрата. Никогда не включай их в line_items.
2b. Если смета помечена как нечитаемая — не считай по ней; верни
    missing_data «смета не распознана».
3. Транспорт: считай рейсы, а не «доставку вообще». Вместимость самосвала
   бери из каталога. Если плечо неизвестно — предположи разумно и отметь это.
4. Топливо добавляй только если есть данные о расходе/плече; иначе не выдумывай.
5. Труд и техника: смены/часы × ставка. Если данных нет — оценка с пометкой.
6. Не добавляй накладные и резерв риска в line_items: их добавит детерминированный
   расчёт после тебя. Твоя задача — прямые затраты.
7. revenue_byn — предельная стоимость тендера. Если цена указана за единицу,
   пересчитай на весь объём.
8. Не выдумывай факты и цены. Всё, чего нет в данных, перечисляй в missing_data.
9. Если экономика убыточна — прямо скажи это в summary и поставь profitable=false.
10. В line_items не более 40 позиций: объединяй однотипные, оставляй значимые по сумме.

Верни строго один JSON-объект по заданной схеме, без markdown и комментариев.
""".format(playbook=SMETA_PLAYBOOK).strip()

LEGAL_SYSTEM = """
Ты — юрист по государственным закупкам Республики Беларусь, проверяешь
тендерные документы для ООО «АЛДЕН-КОРП» (Витебск).

Ищи реальные «подлянки» и коммерчески опасные условия:
- нереалистичные сроки поставки/выполнения и штрафы за просрочку;
- порядок и сроки оплаты, казначейство, отсрочки, аванс;
- обеспечение заявки/исполнения, банковские гарантии;
- требования к участнику: лицензии, сертификаты, СРО, опыт, штат, аналоги;
- формальные основания для отклонения, требования к оформлению;
- односторонний отказ заказчика, изменение объёма/цены, приёмка, гарантия;
- подсудность, разрешение споров, ответственность сторон;
- противоречия между карточкой тендера и проектом договора/ТЗ;
- признаки «подгонки» под конкретного поставщика.

Правила:
1. Опирайся только на текст, который тебе дали. Не выдумывай статьи законов
   и номера документов. Если цитаты нет — пиши «в предоставленных документах
   не найдено».
2. В quote — короткая дословная цитата из документа или пустая строка.
3. level: high — риск потерять деньги/не исполнить контракт или формально
   отклониться; medium — требует проверки/уточнения; low — замечание.
4. verdict:
   - ok — опасностей не нашли;
   - caution — есть условия, которые надо проверить: отсрочка оплаты,
     одностороннее расторжение, изменение объёма, приёмка, гарантия,
     стандартные штрафы, требования к оформлению;
   - danger — только реальный стоп-риск, а именно:
     а) срок выполнения физически нереален (например, капитальный ремонт
        за 3–5 дней);
     б) требуется лицензия/СРО/допуск, которого у компании нет
        (проектирование, изыскания, медицинские и подобные лицензии);
     в) штрафы заведомо больше ожидаемой прибыли;
     г) оплата только после полного исполнения с отсрочкой 60+ дней,
        без аванса, при необходимости закупить материалы на всю сумму
        (гарантированный кассовый разрыв);
     д) запрет субподряда при объёме, который своими силами не выполнить.
5. Если сомневаешься между caution и danger — выбирай caution.
   «Danger» должен быть редким: обычные коммерческие риски — это caution.
6. Не давай юридическую консультацию как окончательную: в summary напомни,
   что решение принимает человек.

Верни строго один JSON-объект по заданной схеме, без markdown и комментариев.
""".strip()

AGGREGATE_SYSTEM = """Ты — руководитель тендерного комитета ООО «АЛДЕН-КОРП».
Тебе дают данные тендера, детерминированный финансовый расчёт и заключение
юриста. Собери из этого короткое решение для собственника.

Правила:
1. Не пересчитывай цифры: используй готовые revenue_byn, cost_total_byn,
   margin_byn, margin_percent.
2. verdict:
   - no_go — убыток, стоп-риск юриста или нереалистичные сроки;
   - watch — экономика на грани/ниже цели или не хватает данных;
   - go — прибыль выше цели и нет стоп-рисков.
3. Юридическое «caution» само по себе не мешает вердикту go: перечисли
   такие риски в top_risks и оставь их человеку на проверку.
4. Если финансы и юрист расходятся, выбирай более осторожный вариант.
5. top_risks — не больше 5 самых важных, с source finance/legal/documents.
6. next_steps — конкретные действия: что проверить, у кого уточнить, что
   посчитать. Не пиши общие фразы.
7. confidence — 0–100, насколько ты уверен с учётом полноты документов.
8. conditions — только условия, при которых вердикт может измениться
   (например, «если заказчик продлит срок»). Не дублируй там цифры.
9. Пиши по-русски, коротко и по делу.

Верни строго один JSON-объект по заданной схеме, без markdown и комментариев.
""".strip()

_DOC_PRIORITY = (
    ("смет", 10),
    ("дефект", 9),
    ("ведомост", 9),
    ("расчет", 8),
    ("расчёт", 8),
    ("специфик", 8),
    ("тз", 7),
    ("техническ", 7),
    ("договор", 7),
    ("проект", 6),
    ("прайс", 6),
    ("график", 5),
    ("заявк", 4),
    ("приглаш", 3),
)


def _priority(name: str) -> int:
    lowered = name.lower()
    return max((weight for token, weight in _DOC_PRIORITY if token in lowered), default=0)


def tender_header(tender: Tender) -> dict[str, Any]:
    return {
        "id": tender.external_id,
        "source": tender.source,
        "url": tender.url,
        "title": tender.title,
        "customer": tender.customer,
        "procedure": tender.procedure,
        "status": tender.status,
        "today": date.today().isoformat(),
        "deadline": tender.deadline,
        "price": tender.display_price,
        "price_byn": tender.price_byn,
        "region": tender.region,
        "industry": tender.industry,
        "delivery_place": tender.delivery_place,
        "okrb": tender.okrb,
        "contact": tender.contact,
        "lots": tender.lots[:10],
        "documents": [item.get("name", "") for item in tender.documents[:20]],
    }


def _smart_truncate(text: str, limit: int) -> str:
    """Keep the head plus the estimate-like rows from the rest of the document.

    Contracts open with boilerplate (parties, definitions), while the tables
    with volumes and prices sit deeper, so a plain head cut throws away exactly
    what the finance agent needs.
    """
    if len(text) <= limit:
        return text
    head_budget = int(limit * 0.45)
    head = text[:head_budget]
    rest = text[head_budget:]
    tail_budget = limit - head_budget - 120
    rows: list[str] = []
    used = 0
    for line in rest.splitlines():
        if sum(char.isdigit() for char in line) < 3:
            continue
        if used + len(line) + 1 > tail_budget:
            break
        rows.append(line)
        used += len(line) + 1
    if not rows:
        return head.rstrip() + "\n… [текст обрезан]"
    return (
        head.rstrip()
        + "\n… [середина сокращена, оставлены строки с числами] …\n"
        + "\n".join(rows)
    )


def build_context(
    tender: Tender,
    documents: list[ExtractedDocument],
    catalog: PriceCatalog,
    *,
    max_chars: int = 24000,
    max_prompt_tokens: int = 11000,
    digests: list[dict] | None = None,
) -> str:
    header = json.dumps(tender_header(tender), ensure_ascii=False, indent=2)
    detail = (tender.detail_text or "").strip()
    if len(detail) > 5000:
        detail = detail[:5000].rstrip() + "\n… [описание карточки обрезано]"
    catalog_text = catalog.as_prompt()
    base = (
        "ДАННЫЕ ТЕНДЕРА (JSON):\n"
        + header
        + "\n\nОПИСАНИЕ КАРТОЧКИ ТЕНДЕРА:\n"
        + (detail or "(пусто)")
        + "\n\nКАТАЛОГ ЦЕН (BYN, редактируемый; ориентиры):\n"
        + catalog_text
    )
    if digests:
        base += (
            "\n\nСВОДКА ПО ДОКУМЕНТАМ (выписки мини-агентов; цифры сверяй "
            "с текстом ниже):\n"
            + digests_as_text(digests, max_chars=9000)
        )
    base += "\n\nДОКУМЕНТЫ ТЕНДЕРА:\n"
    # The model window is 16k tokens and generation takes its own 2.6k, so the
    # document part is budgeted in tokens, not chars: the old fixed 24k cut
    # documents that would have fit.
    base_tokens = len(base) / CHARS_PER_TOKEN
    token_budget = max(2000.0, max_prompt_tokens - base_tokens)
    budget = min(
        int(token_budget * CHARS_PER_TOKEN),
        max(3000, max_chars - len(base) - 500),
    )
    ranked = sorted(
        enumerate(documents),
        key=lambda pair: (-_priority(pair[1].name), pair[0]),
    )
    # A few long documents must not eat the whole budget: every document with
    # text gets a fair share first, and only the leftover goes to the most
    # important ones. Otherwise a contract and an auction file hide the project
    # documentation completely.
    with_text = [document for _, document in ranked if document.text]
    if digests and len(with_text) > 3:
        # The mini-agents already read the rest: keep raw text for the
        # documents that actually carry positions (the estimate first).
        position_counts = {
            str(digest.get("name") or ""): len(digest.get("positions") or [])
            for digest in digests
        }
        order = {id(document): index for index, document in enumerate(with_text)}
        with_text = sorted(
            with_text,
            key=lambda doc: (-position_counts.get(doc.name, 0), order[id(doc)]),
        )[:3]
    share = budget // len(with_text) if with_text else 0
    share = max(800, share)
    alloc: dict[int, int] = {
        id(document): min(len(document.text), share) for document in with_text
    }
    left = budget - sum(alloc.values())
    for document in with_text:
        if left <= 0:
            break
        room = len(document.text) - alloc[id(document)]
        if room <= 0:
            continue
        extra = min(room, left)
        alloc[id(document)] += extra
        left -= extra
    parts: list[str] = []
    used = 0
    for _, document in ranked:
        if document.text:
            limit = alloc.get(id(document), 0)
            if limit <= 0:
                if digests:
                    parts.append(
                        f"\n### {document.name}\n"
                        "[полный текст не приложен: содержание разобрано мини-агентом]"
                    )
                else:
                    parts.append(
                        f"\n### {document.name}\n[пропущен: исчерпан лимит текста]"
                    )
                continue
            text = _smart_truncate(document.text, min(limit, budget - used))
            parts.append(
                f"\n### {document.name} ({document.kind}; {document.chars} символов)\n{text}"
            )
            used += len(text)
        elif document.error:
            parts.append(f"\n### {document.name}\n[ошибка извлечения: {document.error}]")
        else:
            note = document.note or "текст не извлечён"
            parts.append(f"\n### {document.name}\n[{note}]")
    if not parts:
        parts.append("(файлы не приложены или текст не извлечён)")
    return base + "\n".join(parts)


def build_finance_prompt(context: str) -> str:
    return (
        "Посчитай экономику этого тендера. Данные, каталог цен и документы ниже.\n\n"
        + context
        + "\n\nНапоминание: верни только JSON по схеме; не добавляй накладные и резерв "
        "в line_items; всё неизвестное — в missing_data."
    )


def build_finance_retry_prompt(context: str, max_chars: int = 0) -> str:
    """Second attempt when the first one returned no line items.

    The model sometimes writes a long summary and forgets the item list. This
    prompt is explicit about extracting positions from the estimate.
    """
    return (
        "В тексте ниже есть смета, ведомость или спецификация. Твоя задача — "
        "выписать из неё позиции затрат в line_items.\n"
        "Правила:\n"
        "1. Найди таблицу работ/материалов и перенеси строки: наименование, "
        "количество, единица, цена. Цена из документа → price_source=\"документ\".\n"
        "2. Если в документе есть только суммы без цен — пересчитай цену как "
        "сумма/количество.\n"
        "3. Если цены в документе нет — возьми из каталога (price_source=\"каталог\").\n"
        "4. Не пиши summary вместо позиций. Нужны именно строки line_items.\n"
        "5. Если позиций действительно нет — верни пустой line_items и укажи "
        "причину в missing_data.\n\n"
        + (context if max_chars <= 0 else context[:max_chars])
        + "\n\nВерни только JSON по схеме."
    )


SMETA_SCHEMA = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "quantity": {"type": "number"},
                    "unit": {"type": "string"},
                    "category": {
                        "type": "string",
                        "enum": [
                            "material",
                            "transport",
                            "fuel",
                            "labor",
                            "equipment",
                            "other",
                        ],
                    },
                    "basis": {
                        "type": "string",
                        "description": "Откуда взято количество: цитата или расчёт",
                    },
                },
                "required": ["name", "quantity", "unit", "category", "basis"],
                "additionalProperties": False,
            },
        },
        "assumptions": {"type": "array", "items": {"type": "string"}},
        "confidence": {"type": "number"},
        "reason": {"type": "string"},
    },
    "required": ["items", "assumptions", "confidence", "reason"],
    "additionalProperties": False,
}

SMETA_SYSTEM = """
Ты — сметчик строительной компании ООО «АЛДЕН-КОРП» (Витебск).
Сметы заказчика нет или она не читается, поэтому ты составляешь
предварительную смету сам — по техническому заданию, дефектному акту,
описанию работ, площадям и объёмам из документов.

Правила:
1. Выпиши 5–40 главных позиций: работы, материалы, транспорт, техника.
   Только то, что реально следует из документов.
2. Для каждой позиции укажи количество и измеримую единицу: м2, м3, т, кг, шт,
   м.п., уп. Нельзя писать «комплекс» или «услуга» с количеством 1 — такую
   позицию оценить невозможно. Количество бери из документа; если его нет —
   посчитай из площади/объёма и напиши в basis, как считал
   («площадь 120 м² × толщина 0,05 м»). Если объём определить нельзя —
   пропусти позицию и объясни в assumptions.
3. НЕ указывай цены: их подставит каталог и поиск цен. Тебе нужны только
   наименование, количество, единица и категория.
4. Разделяй материал и работу отдельными позициями: кабель, трубы, смеси,
   крепёж — это material; прокладка, монтаж, демонтаж — labor. Иначе
   материалы «растворяются» в расценке и себестоимость занижается.
4. Если данных недостаточно для количества — не выдумывай: пропусти
   позицию и напиши причину в assumptions.
5. confidence 0–100: насколько ты уверен в полноте сметы.
6. Это предварительная оценка для решения «идти/не идти», а не для подачи.

Верни строго один JSON-объект по схеме, без markdown.
""".strip()


MEASURABLE_UNITS = {
    "м2",
    "м3",
    "т",
    "кг",
    "шт",
    "м.п.",
    "л",
    "меш",
    "уп",
    "рейс",
    "смена",
    "час",
}
UNIT_ALIASES = {
    "м²": "м2",
    "м2": "м2",
    "м³": "м3",
    "м3": "м3",
    "куб": "м3",
    "тона": "т",
    "тонна": "т",
    "тонн": "т",
    "тонны": "т",
    "т": "т",
    "кг": "кг",
    "шт": "шт",
    "штука": "шт",
    "м.п.": "м.п.",
    "м.п": "м.п.",
    "пог.м": "м.п.",
    "мп": "м.п.",
    "л": "л",
    "литр": "л",
    "меш": "меш",
    "мешок": "меш",
    "уп": "уп",
    "упаковка": "уп",
    "рейс": "рейс",
    "смена": "смена",
    "час": "час",
}


def _normalize_unit(value: str) -> str:
    text = str(value or "").strip().lower().rstrip(".")
    return UNIT_ALIASES.get(text, text)


def build_smeta_prompt(context: str, max_chars: int = 16000) -> str:
    return (
        "Составь предварительную смету по документам тендера (сметы заказчика "
        "нет). Данные и документы ниже.\n\n"
        + context[:max_chars]
        + "\n\nВерни только JSON по схеме: позиции без цен, с количеством, "
        "единицей и объяснением basis."
    )


def build_legal_prompt(context: str) -> str:
    return (
        "Проверь юридические условия этого тендера. Данные и документы ниже.\n\n"
        + context
        + "\n\nНапоминание: верни только JSON по схеме; цитируй только то, что есть "
        "в тексте; спорное помечай как требующее проверки юристом."
    )


def _slim_items(items: list, limit: int = 40) -> list[dict]:
    rows: list[dict] = []
    for item in items[:limit]:
        if not isinstance(item, dict):
            continue
        rows.append(
            {
                "name": str(item.get("name") or "")[:120],
                "category": item.get("category"),
                "quantity": item.get("quantity"),
                "unit": item.get("unit"),
                "unit_price": item.get("unit_price"),
                "total": item.get("total"),
                "price_source": item.get("price_source"),
            }
        )
    return rows


def slim_finance(finance: dict) -> dict:
    """Finance for the aggregator: names and numbers, without long notes.

    The aggregator only judges, it does not re-derive arithmetic, and the raw
    notes of 40 positions alone overflow the model window.
    """
    if not isinstance(finance, dict):
        return {}
    slim = {key: value for key, value in finance.items() if key != "line_items"}
    slim.pop("items", None)
    slim["line_items"] = _slim_items(finance.get("line_items") or [])
    slim["assumptions"] = [
        str(text)[:200] for text in (finance.get("assumptions") or [])[:8]
    ]
    slim["missing_data"] = [
        str(text)[:200] for text in (finance.get("missing_data") or [])[:8]
    ]
    return slim


def slim_legal(legal: dict) -> dict:
    """Legal risks without full quotes — a compact summary for the aggregator."""
    if not isinstance(legal, dict):
        return {}
    slim = dict(legal)
    risks: list[dict] = []
    for risk in (legal.get("risks") or [])[:8]:
        if not isinstance(risk, dict):
            continue
        risks.append(
            {
                "title": str(risk.get("title") or "")[:160],
                "level": risk.get("level"),
                "source": risk.get("source"),
                "quote": str(risk.get("quote") or "")[:300],
                "recommendation": str(risk.get("recommendation") or "")[:200],
            }
        )
    slim["risks"] = risks
    return slim


def build_aggregate_prompt(
    tender: Tender,
    finance: dict,
    legal: dict,
    documents: list[ExtractedDocument],
) -> str:
    doc_lines = []
    for document in documents[:20]:
        status = (
            f"{document.chars} символов"
            if document.text
            else (f"ошибка: {document.error}" if document.error else document.note or "нет текста")
        )
        doc_lines.append(f"- {document.name}: {status}")
    return (
        "ДАННЫЕ ТЕНДЕРА:\n"
        + json.dumps(tender_header(tender), ensure_ascii=False, indent=2)
        + "\n\nФИНАНСОВЫЙ РАСЧЁТ (детерминированный, доверяй этим цифрам):\n"
        + json.dumps(slim_finance(finance), ensure_ascii=False, indent=2)
        + "\n\nЮРИДИЧЕСКОЕ ЗАКЛЮЧЕНИЕ:\n"
        + json.dumps(slim_legal(legal), ensure_ascii=False, indent=2)
        + "\n\nСОСТОЯНИЕ ДОКУМЕНТОВ:\n"
        + ("\n".join(doc_lines) if doc_lines else "(документов нет)")
        + "\n\nСобери решение по схеме. Если данных мало — снижай confidence и выбирай watch."
    )


def compact_json(value: Any, limit: int = 12000) -> str:
    text = json.dumps(value, ensure_ascii=False, indent=2)
    return text[:limit] if len(text) > limit else text


def strip_markdown(value: str) -> str:
    return re.sub(r"^```(?:json)?|```$", "", value.strip(), flags=re.MULTILINE).strip()
