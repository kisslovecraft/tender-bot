from __future__ import annotations

import logging
import re
from typing import Any

from ..client_profile import client_profile
from .extract import ExtractedDocument
from .llm import DeepLLM
from .prices import PriceCatalog
from .prompts import (
    AGGREGATE_SCHEMA,
    AGGREGATE_SYSTEM,
    FINANCE_SCHEMA,
    FINANCE_SYSTEM,
    LEGAL_SCHEMA,
    LEGAL_SYSTEM,
    MEASURABLE_UNITS,
    SMETA_SCHEMA,
    SMETA_SYSTEM,
    build_aggregate_prompt,
    build_finance_prompt,
    build_finance_retry_prompt,
    build_legal_prompt,
    build_smeta_prompt,
    _normalize_unit,
)

log = logging.getLogger(__name__)

_VERDICT_RANK = {"no_go": 0, "watch": 1, "go": 2}
_CATEGORIES = {"material", "transport", "fuel", "labor", "equipment", "other"}
_LEVELS = {"high", "medium", "low"}
_SOURCES = {"finance", "legal", "documents"}


def _text(value: Any, limit: int = 4000) -> str:
    return str(value or "").strip()[:limit]


def _number(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value or "").replace("\u00a0", "").replace(" ", "").replace(",", ".")
    text = re.sub(r"[^0-9.\-]", "", text)
    try:
        return float(text)
    except ValueError:
        return default


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(round(_number(value, default)))
    except (TypeError, ValueError):
        return default


def _bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in {"1", "true", "yes", "да"}


def _str_list(value: Any, limit: int = 20) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    result: list[str] = []
    for item in value[:limit]:
        text = _text(item, 1200)
        if text:
            result.append(text)
    return result


def _category(value: Any) -> str:
    text = str(value or "").strip().lower()
    mapping = {
        "материалы": "material",
        "материал": "material",
        "materials": "material",
        "транспорт": "transport",
        "доставка": "transport",
        "перевозка": "transport",
        "топливо": "fuel",
        "гсм": "fuel",
        "работы": "labor",
        "оплата труда": "labor",
        "зарплата": "labor",
        "техника": "equipment",
        "аренда техники": "equipment",
        "прочее": "other",
    }
    text = mapping.get(text, text)
    return text if text in _CATEGORIES else "other"


def _price_source(value: Any) -> str:
    text = str(value or "").strip().lower()
    if text in {"документ", "document", "смета", "спецификация"}:
        return "документ"
    if text in {"каталог", "catalog", "справочник"}:
        return "каталог"
    return "оценка"


def normalize_finance(data: dict) -> dict:
    raw_items = data.get("line_items") if isinstance(data, dict) else None
    items: list[dict] = []
    for raw in raw_items if isinstance(raw_items, list) else []:
        if not isinstance(raw, dict):
            continue
        name = _text(raw.get("name"), 300)
        if not name:
            continue
        items.append(
            {
                "category": _category(raw.get("category")),
                "name": name,
                "quantity": round(_number(raw.get("quantity")), 3),
                "unit": _text(raw.get("unit"), 40),
                "unit_price": round(_number(raw.get("unit_price")), 2),
                "total": round(_number(raw.get("total")), 2),
                "price_source": _price_source(raw.get("price_source")),
                "note": _text(raw.get("note"), 600),
            }
        )
    return {
        "summary": _text(data.get("summary") if isinstance(data, dict) else ""),
        "line_items": items,
        "revenue_byn": round(_number(data.get("revenue_byn") if isinstance(data, dict) else 0), 2),
        "cost_total_byn": round(
            _number(data.get("cost_total_byn") if isinstance(data, dict) else 0), 2
        ),
        "margin_byn": round(_number(data.get("margin_byn") if isinstance(data, dict) else 0), 2),
        "margin_percent": round(
            _number(data.get("margin_percent") if isinstance(data, dict) else 0), 1
        ),
        "profitable": _bool(data.get("profitable") if isinstance(data, dict) else False),
        "break_even_price_byn": round(
            _number(data.get("break_even_price_byn") if isinstance(data, dict) else 0), 2
        ),
        "assumptions": _str_list(data.get("assumptions") if isinstance(data, dict) else []),
        "risks": _str_list(data.get("risks") if isinstance(data, dict) else []),
        "missing_data": _str_list(data.get("missing_data") if isinstance(data, dict) else []),
    }


def normalize_legal(data: dict) -> dict:
    raw_risks = data.get("risks") if isinstance(data, dict) else None
    risks: list[dict] = []
    for raw in raw_risks if isinstance(raw_risks, list) else []:
        if not isinstance(raw, dict):
            continue
        level = str(raw.get("level") or "").strip().lower()
        if level not in _LEVELS:
            level = "medium"
        risks.append(
            {
                "level": level,
                "title": _text(raw.get("title"), 300),
                "quote": _text(raw.get("quote"), 1200),
                "why": _text(raw.get("why"), 1500),
                "recommendation": _text(raw.get("recommendation"), 1200),
            }
        )
    raw_deadlines = data.get("deadlines") if isinstance(data, dict) else None
    deadlines: list[dict] = []
    for raw in raw_deadlines if isinstance(raw_deadlines, list) else []:
        if not isinstance(raw, dict):
            continue
        deadlines.append(
            {
                "what": _text(raw.get("what"), 300),
                "date": _text(raw.get("date"), 80),
                "note": _text(raw.get("note"), 600),
            }
        )
    verdict = str(data.get("verdict") if isinstance(data, dict) else "").strip().lower()
    verdict_map = {
        "опасно": "danger",
        "риск": "danger",
        "стоп": "danger",
        "осторожно": "caution",
        "проверить": "caution",
        "ок": "ok",
        "okay": "ok",
        "нет": "ok",
    }
    verdict = verdict_map.get(verdict, verdict)
    if verdict not in {"ok", "caution", "danger"}:
        verdict = "caution"
    return {
        "summary": _text(data.get("summary") if isinstance(data, dict) else ""),
        "verdict": verdict,
        "risks": risks,
        "deadlines": deadlines,
        "payment_terms": _text(
            data.get("payment_terms") if isinstance(data, dict) else "", 1500
        ),
        "penalties": _text(data.get("penalties") if isinstance(data, dict) else "", 1500),
        "required_documents": _str_list(
            data.get("required_documents") if isinstance(data, dict) else []
        ),
        "questions_to_customer": _str_list(
            data.get("questions_to_customer") if isinstance(data, dict) else []
        ),
        "missing_data": _str_list(
            data.get("missing_data") if isinstance(data, dict) else []
        ),
    }


def normalize_aggregate(data: dict) -> dict:
    verdict = str(data.get("verdict") if isinstance(data, dict) else "").strip().lower()
    verdict_map = {
        "идти": "go",
        "можно": "go",
        "go": "go",
        "смотреть": "watch",
        "проверить": "watch",
        "watch": "watch",
        "не идти": "no_go",
        "нет": "no_go",
        "no-go": "no_go",
        "no_go": "no_go",
        "nogo": "no_go",
    }
    verdict = verdict_map.get(verdict, verdict)
    if verdict not in _VERDICT_RANK:
        verdict = "watch"
    raw_risks = data.get("top_risks") if isinstance(data, dict) else None
    top_risks: list[dict] = []
    for raw in raw_risks if isinstance(raw_risks, list) else []:
        if not isinstance(raw, dict):
            continue
        level = str(raw.get("level") or "").strip().lower()
        if level not in _LEVELS:
            level = "medium"
        source = str(raw.get("source") or "").strip().lower()
        if source not in _SOURCES:
            source = "documents"
        top_risks.append(
            {
                "level": level,
                "title": _text(raw.get("title"), 400),
                "source": source,
            }
        )
    return {
        "verdict": verdict,
        "confidence": max(0, min(100, _int(data.get("confidence") if isinstance(data, dict) else 0))),
        "headline": _text(data.get("headline") if isinstance(data, dict) else "", 500),
        "summary": _text(data.get("summary") if isinstance(data, dict) else ""),
        "top_risks": top_risks[:5],
        "conditions": _str_list(data.get("conditions") if isinstance(data, dict) else []),
        "next_steps": _str_list(data.get("next_steps") if isinstance(data, dict) else []),
        "questions_to_customer": _str_list(
            data.get("questions_to_customer") if isinstance(data, dict) else []
        ),
    }


def _worse(left: str, right: str) -> str:
    return left if _VERDICT_RANK.get(left, 1) <= _VERDICT_RANK.get(right, 1) else right


def final_verdict(ai_verdict: str, rule: str, finance: dict) -> str:
    """Combine the aggregator's opinion with the deterministic bound.

    The bound can only worsen the verdict. One exception: when the economics
    are above target and the deterministic rules found no blocking risk, the
    aggregator's extra caution must not turn a profitable tender into "check".
    The risks stay visible in ``top_risks`` for the human.
    """
    bound = _worse(ai_verdict, rule)
    if (
        bound == "watch"
        and ai_verdict == "watch"
        and rule == "go"
        and str(finance.get("verdict") or "") == "go"
    ):
        return "go"
    return bound


def rule_verdict(
    finance: dict, legal: dict, has_text: bool = True
) -> tuple[str, list[str]]:
    """Conservative deterministic verdict used to bound the AI aggregator."""
    notes: list[str] = []
    verdict = "go"
    finance_verdict = str(finance.get("verdict") or "unknown")
    if finance_verdict == "no_go":
        verdict = _worse(verdict, "no_go")
        notes.append("финансовый расчёт показывает убыток")
    elif finance_verdict in {"watch", "unknown"}:
        verdict = _worse(verdict, "watch")
        notes.append(
            "экономика ниже цели" if finance_verdict == "watch" else "экономику не удалось посчитать"
        )
    legal_verdict = str(legal.get("verdict") or "caution")
    if legal_verdict == "danger":
        verdict = _worse(verdict, "no_go")
        notes.append("юрист нашёл стоп-риск")
    elif legal_verdict == "caution":
        # «Проверьте условия» — не повод отказываться от прибыльного тендера;
        # такие риски показываются человеку, вердикт они не понижают.
        notes.append("юридические условия требуют проверки")
    if not has_text:
        verdict = _worse(verdict, "watch")
        notes.append("нет извлечённого текста документов")
    return verdict, notes


class DeepAgents:
    def __init__(self, llm: DeepLLM, catalog: PriceCatalog):
        self.llm = llm
        self.catalog = catalog

    def synthesize_smeta(self, context: str) -> dict:
        """Build a preliminary estimate when the customer's one is missing.

        Only quantities come from the model; prices are filled later by the
        catalog/web estimator, so the numbers stay grounded.
        """
        log.info("Глубокий анализ: сметчик строит предварительную смету")
        raw = self.llm.json(
            client_profile().localize(SMETA_SYSTEM),
            build_smeta_prompt(context),
            SMETA_SCHEMA,
            schema_name="deep_smeta",
            max_tokens=getattr(self.llm.config, "deep_num_predict", 3600),
        )
        items: list[dict] = []
        for item in raw.get("items") or []:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            unit = _normalize_unit(str(item.get("unit") or ""))
            basis = str(item.get("basis") or "").strip()
            try:
                quantity = float(item.get("quantity") or 0)
            except (TypeError, ValueError):
                quantity = 0.0
            # «1 комплекс» невозможно оценить: нужна измеримая единица и
            # объяснение, откуда взято количество.
            if not name or quantity <= 0:
                continue
            if unit not in MEASURABLE_UNITS:
                continue
            if len(basis) < 5:
                continue
            items.append(
                {
                    "category": str(item.get("category") or "other"),
                    "name": name,
                    "quantity": quantity,
                    "unit": unit,
                    "unit_price": 0,
                    "note": basis[:200],
                }
            )
        try:
            confidence = int(raw.get("confidence") or 0)
        except (TypeError, ValueError):
            confidence = 0
        return {
            "items": items,
            "assumptions": [
                str(item) for item in (raw.get("assumptions") or []) if item
            ],
            "confidence": confidence,
            "reason": str(raw.get("reason") or ""),
        }

    def finance(self, context: str, tender) -> dict:
        log.info("Глубокий анализ: финансовый агент")
        max_tokens = getattr(self.llm.config, "deep_num_predict", 2600)
        raw = self.llm.json(
            client_profile().localize(FINANCE_SYSTEM),
            build_finance_prompt(context),
            FINANCE_SCHEMA,
            schema_name="deep_finance",
            max_tokens=max_tokens,
        )
        normalized = normalize_finance(raw)
        if not normalized.get("line_items"):
            # The model often writes a summary and forgets the items. One
            # explicit retry is much cheaper than a manual review.
            log.info("Финансовый агент: нет позиций — повтор с явным указанием")
            try:
                raw = self.llm.json(
                    client_profile().localize(FINANCE_SYSTEM),
                    build_finance_retry_prompt(context),
                    FINANCE_SCHEMA,
                    schema_name="deep_finance_retry",
                    max_tokens=max_tokens,
                )
                retry = normalize_finance(raw)
                if retry.get("line_items"):
                    normalized = retry
            except Exception as exc:  # noqa: BLE001 - keep the first answer
                log.warning("Повторный финансовый запрос не удался: %s", exc)

        if not normalized.get("line_items"):
            try:
                synth = self.synthesize_smeta(context)
            except Exception as exc:  # noqa: BLE001 - estimate is best effort
                log.warning("Сметчик не смог составить смету: %s", exc)
                synth = {"items": []}
            if len(synth.get("items") or []) >= 3:
                normalized["line_items"] = synth["items"]
                normalized["assumptions"] = list(
                    normalized.get("assumptions") or []
                ) + list(synth.get("assumptions") or [])
                normalized["missing_data"] = list(
                    normalized.get("missing_data") or []
                ) + ["смета заказчика отсутствует — составлена предварительная смета ИИ"]
                normalized["estimate_source"] = "ai"
                normalized["estimate_confidence"] = synth.get("confidence", 0)
                log.info(
                    "Сметчик: смета ИИ на %d позиций (уверенность %s)",
                    len(synth["items"]),
                    synth.get("confidence"),
                )
            else:
                normalized["missing_data"] = list(
                    normalized.get("missing_data") or []
                ) + [
                    "смету ИИ составить не удалось: в документах нет измеримых объёмов"
                ]
                log.info("Сметчик: измеримых объёмов нет — смета не построена")
        calculated = self.catalog.calculate(normalized, revenue_byn=tender.price_byn)
        result = {**normalized, **calculated}
        result["summary"] = normalized["summary"]
        result["risks"] = normalized["risks"]
        result["assumptions"] = list(
            dict.fromkeys(normalized["assumptions"] + calculated["assumptions"])
        )
        return result

    def legal(self, context: str) -> dict:
        log.info("Глубокий анализ: юридический агент")
        raw = self.llm.json(
            client_profile().localize(LEGAL_SYSTEM),
            build_legal_prompt(context),
            LEGAL_SCHEMA,
            schema_name="deep_legal",
            max_tokens=getattr(self.llm.config, "deep_num_predict", 2600),
        )
        return normalize_legal(raw)

    def aggregate(self, tender, finance: dict, legal: dict, documents: list[ExtractedDocument]) -> dict:
        log.info("Глубокий анализ: агрегатор")
        raw = self.llm.json(
            client_profile().localize(AGGREGATE_SYSTEM),
            build_aggregate_prompt(tender, finance, legal, documents),
            AGGREGATE_SCHEMA,
            schema_name="deep_aggregate",
            max_tokens=1200,
        )
        result = normalize_aggregate(raw)
        has_text = any(document.text for document in documents)
        rule, notes = rule_verdict(finance, legal, has_text=has_text)
        result["ai_verdict"] = result["verdict"]
        result["rule_verdict"] = rule
        result["verdict"] = final_verdict(result["ai_verdict"], rule, finance)
        result["rule_notes"] = notes
        result["key_numbers"] = {
            "revenue_byn": finance.get("revenue_byn", 0),
            "cost_total_byn": finance.get("cost_total_byn", 0),
            "margin_byn": finance.get("margin_byn", 0),
            "margin_percent": finance.get("margin_percent", 0),
            "recommended_price_byn": finance.get("recommended_price_byn", 0),
        }
        if not result["headline"]:
            labels = {"go": "Можно участвовать", "watch": "Нужна проверка", "no_go": "Не участвовать"}
            result["headline"] = labels.get(result["verdict"], "Нужна проверка")
        if not result["top_risks"]:
            result["top_risks"] = _synthesize_risks(finance, legal)
        if not result["next_steps"]:
            result["next_steps"] = _default_next_steps(result["verdict"])
        if result["verdict"] == "no_go" and not result["conditions"]:
            result["conditions"] = [
                "Не подавать заявку в текущих условиях.",
                "Если заказчик готов изменить цену/сроки — пересчитать после изменений.",
            ]
        return result


def _synthesize_risks(finance: dict, legal: dict) -> list[dict]:
    risks: list[dict] = []
    if finance.get("verdict") == "no_go":
        risks.append(
            {
                "level": "high",
                "title": "Отрицательная маржа: цена ниже расчётной себестоимости",
                "source": "finance",
            }
        )
    for item in legal.get("risks", [])[:3]:
        if isinstance(item, dict) and item.get("level") == "high":
            risks.append(
                {
                    "level": "high",
                    "title": _text(item.get("title"), 400),
                    "source": "legal",
                }
            )
    for item in finance.get("risks", [])[:2]:
        risks.append({"level": "medium", "title": _text(item, 400), "source": "finance"})
    return risks[:5]


def _default_next_steps(verdict: str) -> list[str]:
    if verdict == "no_go":
        return [
            "Проверить расчёт себестоимости у поставщика/карьера.",
            "Не подавать заявку, пока цена или условия не изменятся.",
        ]
    if verdict == "watch":
        return [
            "Уточнить недостающие данные у заказчика.",
            "Пересчитать себестоимость после уточнения цен и плеча доставки.",
        ]
    return [
        "Проверить документы и сроки перед подачей.",
        "Подготовить заявку и подтвердить наличие техники/материалов.",
    ]
