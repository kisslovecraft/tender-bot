from __future__ import annotations

import json
import re
from datetime import date
from typing import Any

from ..models import Tender
from .extract import ExtractedDocument
from .prices import PriceCatalog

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

Правила:
1. Считай только в BYN. Все цены каталога — ориентировочные цены без НДС,
   если в каталоге не сказано иное. В assumptions явно укажи, с НДС или без.
2. Материалы: количество × цена за единицу. Если в документе есть смета,
   спецификация или ведомость — бери количество и цену оттуда, price_source
   = "документ". Если цены в документе нет — бери из каталога, price_source
   = "каталог". Если нет ни того, ни другого — "оценка" и добавь missing_data.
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

Верни строго один JSON-объект по заданной схеме, без markdown и комментариев.
""".strip()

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
4. verdict: ok — явных опасностей нет; caution — есть вопросы, нужна проверка;
   danger — есть стоп-риск.
5. Не давай юридическую консультацию как окончательную: в summary напомни,
   что решение принимает человек.

Верни строго один JSON-объект по заданной схеме, без markdown и комментариев.
""".strip()

AGGREGATE_SYSTEM = """
Ты — руководитель тендерного комитета ООО «АЛДЕН-КОРП».
Тебе дают данные тендера, детерминированный финансовый расчёт и заключение
юриста. Собери из этого короткое решение для собственника.

Правила:
1. Не пересчитывай цифры: используй готовые revenue_byn, cost_total_byn,
   margin_byn, margin_percent.
2. verdict:
   - no_go — убыток, опасный юридический риск или нереалистичные сроки;
   - watch — экономика на грани/ниже цели, не хватает данных или есть
     средние юридические риски;
   - go — прибыль выше цели и нет стоп-рисков.
3. Если финансы и юрист расходятся, выбирай более осторожный вариант.
4. top_risks — не больше 5 самых важных, с source finance/legal/documents.
5. next_steps — конкретные действия: что проверить, у кого уточнить, что
   посчитать. Не пиши общие фразы.
6. confidence — 0–100, насколько ты уверен с учётом полноты документов.
7. conditions — только условия, при которых вердикт может измениться
   (например, «если заказчик продлит срок»). Не дублируй там цифры.
8. Пиши по-русски, коротко и по делу.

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


def build_context(
    tender: Tender,
    documents: list[ExtractedDocument],
    catalog: PriceCatalog,
    *,
    max_chars: int = 24000,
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
        + "\n\nДОКУМЕНТЫ ТЕНДЕРА:\n"
    )
    budget = max(3000, max_chars - len(base) - 500)
    ranked = sorted(
        enumerate(documents),
        key=lambda pair: (-_priority(pair[1].name), pair[0]),
    )
    parts: list[str] = []
    used = 0
    for _, document in ranked:
        if document.text:
            remaining = budget - used
            if remaining <= 300:
                parts.append(f"\n### {document.name}\n[пропущен: исчерпан лимит текста]")
                continue
            text = document.text
            if len(text) > remaining:
                text = text[:remaining].rstrip() + "\n… [фрагмент обрезан]"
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


def build_legal_prompt(context: str) -> str:
    return (
        "Проверь юридические условия этого тендера. Данные и документы ниже.\n\n"
        + context
        + "\n\nНапоминание: верни только JSON по схеме; цитируй только то, что есть "
        "в тексте; спорное помечай как требующее проверки юристом."
    )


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
        + json.dumps(finance, ensure_ascii=False, indent=2)
        + "\n\nЮРИДИЧЕСКОЕ ЗАКЛЮЧЕНИЕ:\n"
        + json.dumps(legal, ensure_ascii=False, indent=2)
        + "\n\nСОСТОЯНИЕ ДОКУМЕНТОВ:\n"
        + ("\n".join(doc_lines) if doc_lines else "(документов нет)")
        + "\n\nСобери решение по схеме. Если данных мало — снижай confidence и выбирай watch."
    )


def compact_json(value: Any, limit: int = 12000) -> str:
    text = json.dumps(value, ensure_ascii=False, indent=2)
    return text[:limit] if len(text) > limit else text


def strip_markdown(value: str) -> str:
    return re.sub(r"^```(?:json)?|```$", "", value.strip(), flags=re.MULTILINE).strip()
