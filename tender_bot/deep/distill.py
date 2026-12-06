"""Mini-agents: one focused pass per document before the main agents.

A tender can carry dozens of files (сметы, разделы проекта, договор, ТЗ), and
no single request fits them all. Instead of cramming a part of every file into
one prompt, each document (or each chunk of a long one) is read by its own
small agent that extracts positions and contract terms. The main finance,
legal and aggregate agents then work from these extracts plus the full text of
the most important document.

Quality is the goal here: extra calls are fine, missing positions are not.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from ..models import Tender
from .extract import ExtractedDocument
from .playbook import (
    SMETA_PLAYBOOK,
    digest_is_unreadable,
    looks_like_tender_subject,
)

log = logging.getLogger(__name__)

DIGEST_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {
            "type": "string",
            "description": "2-4 предложения: что это за документ и что в нём главное",
        },
        "positions": {
            "type": "array",
            "description": "Работы и материалы с объёмами и ценами из документа",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "kind": {
                        "type": "string",
                        "enum": ["work", "material", "equipment", "transport", "other"],
                    },
                    "quantity": {"type": "number"},
                    "unit": {"type": "string"},
                    "unit_price": {"type": "number"},
                    "total": {"type": "number"},
                },
                "required": [
                    "name",
                    "kind",
                    "quantity",
                    "unit",
                    "unit_price",
                    "total",
                ],
                "additionalProperties": False,
            },
        },
        "terms": {
            "type": "array",
            "description": "Условия договора, сроки, оплата, штрафы, требования",
            "items": {
                "type": "object",
                "properties": {
                    "topic": {"type": "string"},
                    "quote": {"type": "string"},
                    "risk": {
                        "type": "string",
                        "enum": ["high", "medium", "low", "none"],
                    },
                },
                "required": ["topic", "quote", "risk"],
                "additionalProperties": False,
            },
        },
        "readable": {
            "type": "boolean",
            "description": "false, если таблица распознана с искажениями",
        },
        "document_total": {
            "type": "number",
            "description": "Итог документа («Итого», «Всего по смете»); 0, если нет",
        },
    },
    "required": ["summary", "positions", "terms", "readable", "document_total"],
    "additionalProperties": False,
}

DIGEST_SYSTEM = """
Ты — инженер-сметчик и юрист по государственным закупкам Республики Беларусь.
Тебе дают фрагмент документа тендера. Твоя задача — выписать из него факты,
которые нужны для расчёта себестоимости и оценки рисков.

{playbook}

Правила:
1. positions — только то, что есть в тексте: наименование, количество,
   единица, цена за единицу, сумма. Ничего не додумывай и не пересчитывай
   в другие единицы. Если цены нет — unit_price=0.
2. Если в документе таблица сметы — перенеси строки как есть, включая
   материалы отдельными позициями (кабель, трубы, смеси, крепёж).
3. terms — условия: сроки выполнения, порядок и срок оплаты, обеспечение,
   штрафы, требования к участнику, приёмка, гарантия. В quote — короткая
   дословная формулировка.
4. terms: в quote — короткая дословная формулировка, не более 200 символов.
5. risk: high — можно потерять деньги или формально отклониться; medium —
   нужно уточнить; low — замечание; none — обычное условие.
6. Если позиций в документе больше 60 — перечисли 60 самых значимых по сумме,
   остальные не перечисляй. Если условий больше 15 — оставь 15 самых важных.
7. Не выдумывай позиции и условия. Пустые списки допустимы.
8. Пиши по-русски, коротко: без пояснений и повторов.
9. readable=false и positions=[] — если таблица распознана с искажениями:
   обрывки слов, съехавшие колонки, цифры без разделителей, «невозможно
   выделить наименования». Лучше пусто, чем выдуманные объёмы.
10. document_total — итоговая сумма документа («Итого», «Всего по смете»);
    если итога нет — 0.

Верни строго один JSON-объект по схеме.
""".format(playbook=SMETA_PLAYBOOK).strip()

CHUNK_CHARS = 5000
CHUNK_OVERLAP = 300


def chunk_text(text: str, size: int = CHUNK_CHARS) -> list[str]:
    """Split a document on line boundaries, keeping a small overlap."""
    text = text or ""
    if len(text) <= size:
        return [text] if text.strip() else []
    chunks: list[str] = []
    start = 0
    while start < len(text):
        end = min(len(text), start + size)
        if end < len(text):
            cut = text.rfind("\n", start + size // 2, end)
            if cut > 0:
                end = cut
        chunks.append(text[start:end])
        if end >= len(text):
            break
        start = max(end - CHUNK_OVERLAP, start + 1)
    return [chunk for chunk in chunks if chunk.strip()]


def _norm(value: str) -> str:
    return " ".join(str(value or "").lower().replace("ё", "е").split())


def merge_digests(parts: list[dict], name: str = "") -> dict:
    """Combine chunk digests into one document digest without duplicates."""
    summary = " ".join(
        str(part.get("summary") or "").strip()
        for part in parts
        if str(part.get("summary") or "").strip()
    )[:1200]
    positions: dict[tuple, dict] = {}
    terms: dict[tuple, dict] = {}
    totals: list[float] = []
    for part in parts:
        if isinstance(part, dict):
            try:
                total = float(part.get("document_total") or 0)
            except (TypeError, ValueError):
                total = 0.0
            if total > 0:
                totals.append(total)
        for term in part.get("terms") or []:
            if not isinstance(term, dict):
                continue
            key = (
                _norm(term.get("topic"))[:60],
                _norm(term.get("quote"))[:60],
            )
            if key not in terms:
                terms[key] = term
        # A garbled chunk must not contribute invented quantities to the
        # merged document, but its contract terms are still useful.
        if digest_is_unreadable(part):
            continue
        for position in part.get("positions") or []:
            if not isinstance(position, dict):
                continue
            key = (
                _norm(position.get("name"))[:60],
                round(float(position.get("quantity") or 0), 3),
                _norm(position.get("unit"))[:12],
            )
            if key not in positions:
                positions[key] = position
    return {
        "name": name,
        "summary": summary,
        "positions": list(positions.values()),
        "terms": list(terms.values()),
        "readable": not any(digest_is_unreadable(part) for part in parts),
        "document_total": max(totals) if totals else 0.0,
    }


@dataclass
class Distiller:
    """Reads every document with its own mini-agent."""

    llm: object
    chunk_chars: int = CHUNK_CHARS
    max_documents: int = 20
    max_tokens: int = 3200
    digests: list[dict] = field(default_factory=list)

    def _ask(self, tender: Tender, name: str, text: str, part: int, total: int) -> dict:
        header = (
            f"Тендер: {tender.title[:200]}\n"
            f"Документ: {name}"
            + (f" (фрагмент {part} из {total})" if total > 1 else "")
            + "\n\n"
        )
        try:
            result = self.llm.json(
                DIGEST_SYSTEM,
                header + text,
                DIGEST_SCHEMA,
                schema_name="document_digest",
                max_tokens=self.max_tokens,
            )
        except Exception as exc:  # noqa: BLE001 - one document must not stop the pass
            log.warning("Мини-агент: документ %s не разобран: %s", name, exc)
            return {}
        return result if isinstance(result, dict) else {}

    def run(self, tender: Tender, documents: list[ExtractedDocument]) -> list[dict]:
        readable = [doc for doc in documents if doc.text][: self.max_documents]
        skipped = len([doc for doc in documents if doc.text]) - len(readable)
        if skipped > 0:
            log.info("Мини-агенты: документов сверх лимита пропущено: %d", skipped)
        digests: list[dict] = []
        for document in readable:
            chunks = chunk_text(document.text, self.chunk_chars)
            if not chunks:
                continue
            parts = [
                self._ask(tender, document.name, chunk, index + 1, len(chunks))
                for index, chunk in enumerate(chunks)
            ]
            digest = merge_digests(parts, name=document.name)
            digest["chars"] = document.chars
            digest["chunks"] = len(chunks)
            digests.append(digest)
            log.info(
                "Мини-агент: %s — фрагментов %d, позиций %d, условий %d",
                document.name[:40],
                len(chunks),
                len(digest["positions"]),
                len(digest["terms"]),
            )
        self.digests = digests
        return digests


def digests_as_text(digests: list[dict], *, max_chars: int = 12000) -> str:
    """Compact textual summary of mini-agent extracts for the main agents."""
    lines: list[str] = []
    used = 0
    for digest in digests:
        block = [f"\n### {digest.get('name')}"]
        summary = str(digest.get("summary") or "").strip()
        if summary:
            block.append(summary)
        positions = digest.get("positions") or []
        if positions:
            block.append("Позиции:")
            for position in positions:
                quantity = position.get("quantity")
                unit = position.get("unit") or ""
                price = position.get("unit_price")
                total = position.get("total")
                block.append(
                    f"- {position.get('name')} [{position.get('kind')}] — "
                    f"{quantity} {unit} × {price} = {total}"
                )
        terms = digest.get("terms") or []
        if terms:
            block.append("Условия:")
            for term in terms:
                block.append(
                    f"- ({term.get('risk')}) {term.get('topic')}: {term.get('quote')}"
                )
        text = "\n".join(block)
        if used + len(text) > max_chars:
            lines.append("\n[часть сводки не поместилась]")
            break
        lines.append(text)
        used += len(text)
    return "\n".join(lines) if lines else "(сводок нет)"


_CATEGORY = {
    "work": "labor",
    "material": "material",
    "equipment": "equipment",
    "transport": "transport",
    "other": "other",
}


def positions_to_line_items(
    digests: list[dict], *, revenue_byn: float = 0.0, max_items: int = 400
) -> list[dict]:
    """Turn mini-agent positions into finance line items.

    The estimate and the resource list already contain quantities and prices,
    so copying them by the model is pointless: they become line items with
    ``price_source="документ"`` and only the gaps are left to the finance agent.
    Non-measurable rows (no quantity, no unit) are dropped — they cannot be
    priced and would only inflate the margin.

    Three rows are also dropped, because they turn a normal tender into a fake
    loss: positions from a document the model itself called unreadable, a
    document whose positions sum to more than its own «Итого», and the
    procurement subject copied from the ТЗ with the tender price as its cost
    (that is revenue, not a cost).
    """
    items: list[dict] = []
    seen: set[tuple] = set()
    for digest in digests:
        # merge_digests() already dropped positions of garbled chunks; a
        # partially readable document still has valid rows and must keep them.
        # The whole-digest skip is only for manually built digests without
        # chunk information (a single unreadable table).
        if digest_is_unreadable(digest) and not digest.get("chunks"):
            log.info(
                "Мини-агент: позиции нечитаемого документа %s отброшены",
                str(digest.get("name") or "")[:40],
            )
            continue
        positions = [p for p in (digest.get("positions") or []) if isinstance(p, dict)]
        try:
            document_total = float(digest.get("document_total") or 0)
        except (TypeError, ValueError):
            document_total = 0.0
        measured_total = 0.0
        for position in positions:
            try:
                measured_total += float(position.get("total") or 0)
            except (TypeError, ValueError):
                continue
        if document_total > 0 and measured_total > document_total * 1.3:
            log.warning(
                "Мини-агент: позиции %s на %.2f больше итога документа %.2f — "
                "таблица прочитана неверно",
                str(digest.get("name") or "")[:40],
                measured_total,
                document_total,
            )
            continue
        for position in positions:
            name = " ".join(str(position.get("name") or "").split())[:200]
            unit = str(position.get("unit") or "").strip()[:20]
            try:
                quantity = float(position.get("quantity") or 0)
            except (TypeError, ValueError):
                quantity = 0.0
            if not name or quantity <= 0 or not unit:
                continue
            key = (_norm(name)[:80], _norm(unit))
            if key in seen:
                continue
            seen.add(key)
            try:
                price = float(position.get("unit_price") or 0)
            except (TypeError, ValueError):
                price = 0.0
            try:
                total = float(position.get("total") or 0)
            except (TypeError, ValueError):
                total = 0.0
            if price <= 0 and total > 0:
                price = round(total / quantity, 2)
            # The ТЗ often states «ориентировочная стоимость» as one line. The
            # model copies it as a work position priced at the tender price;
            # counting it as a cost doubles the estimate.
            if (
                revenue_byn > 0
                and total > 0
                and abs(total - revenue_byn) <= max(1.0, revenue_byn * 0.02)
                and looks_like_tender_subject(name)
            ):
                log.info(
                    "Мини-агент: строка «%s» — цена тендера, не затрата",
                    name[:60],
                )
                continue
            kind = str(position.get("kind") or "other").strip().lower()
            items.append(
                {
                    "category": _CATEGORY.get(kind, "other"),
                    "name": name,
                    "quantity": round(quantity, 3),
                    "unit": unit,
                    "unit_price": round(price, 2) if price > 0 else None,
                    "price_source": "документ" if price > 0 else "оценка",
                    "note": f"из «{digest.get('name')}»",
                }
            )
            if len(items) >= max_items:
                return items
    return items


def merge_line_items(
    document_items: list[dict], agent_items: list[dict], *, max_items: int = 400
) -> list[dict]:
    """Document positions win; the agent adds only what the documents missed."""
    if not document_items:
        return list(agent_items)[:max_items]
    positions: dict[tuple, dict] = {}
    measured: set[tuple] = set()
    for item in document_items:
        key = (_norm(item.get("name"))[:80], _norm(item.get("unit")))
        positions[key] = item
        measured.add(
            (_norm(item.get("unit")), round(float(item.get("quantity") or 0), 3))
        )
    for item in agent_items:
        if not isinstance(item, dict):
            continue
        key = (_norm(item.get("name"))[:80], _norm(item.get("unit")))
        if key in positions:
            continue
        name = _norm(item.get("name"))
        if any(
            name and (name in _norm(existing) or _norm(existing) in name)
            for existing in (doc.get("name") for doc in positions.values())
        ):
            continue
        # Same unit and the same volume is the same resource — the document
        # row stays, the agent's guess is dropped.
        if (
            _norm(item.get("unit")),
            round(float(item.get("quantity") or 0), 3),
        ) in measured:
            continue
        positions[key] = item
        if len(positions) >= max_items:
            break
    return list(positions.values())
