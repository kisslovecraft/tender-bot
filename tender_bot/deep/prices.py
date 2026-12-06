from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .playbook import looks_like_tender_subject

log = logging.getLogger(__name__)

CATEGORY_LABELS = {
    "material": "материалы",
    "transport": "транспорт",
    "fuel": "топливо",
    "labor": "оплата труда",
    "equipment": "техника",
    "other": "прочее",
}
CATEGORY_ALIASES = {
    "material": "material",
    "materials": "material",
    "материал": "material",
    "материалы": "material",
    "транспорт": "transport",
    "transport": "transport",
    "доставка": "transport",
    "перевозка": "transport",
    "топливо": "fuel",
    "fuel": "fuel",
    "гсм": "fuel",
    "работы": "labor",
    "labor": "labor",
    "оплата труда": "labor",
    "зарплата": "labor",
    "техника": "equipment",
    "equipment": "equipment",
    "аренда техники": "equipment",
    "прочее": "other",
    "other": "other",
}
_CATEGORY_KEYS = ("materials", "transport", "fuel", "labor", "equipment")


def _norm(value: str) -> str:
    text = str(value or "").lower().replace("ё", "е")
    text = re.sub(r"[^0-9a-zа-я]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _tokens(value: str) -> set[str]:
    return {token for token in _norm(value).split() if len(token) >= 4}


def _shared_root(candidate: str, normalized: str) -> bool:
    """Words with the same first six letters («разнорабочий/разнорабочего»)."""
    for word in candidate.split():
        if len(word) < 6:
            continue
        for other in normalized.split():
            if len(other) >= 6 and other[:6] == word[:6]:
                return True
    return False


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


def _money(value: float) -> float:
    return round(float(value), 2)


def default_catalog() -> dict:
    return {
        "currency": "BYN",
        "updated": "2026-11-19",
        "vat_rate": 0.20,
        "overheads_percent": 12.0,
        "risk_reserve_percent": 5.0,
        "min_profit_percent": 15.0,
        "materials": {
            "песок строительный": {
                "unit": "м3",
                "price": 16.0,
                "note": "карьер + погрузка, без доставки; ориентир",
            },
            "щебень гранитный": {
                "unit": "м3",
                "price": 55.0,
                "note": "фракция 5–20, без доставки; ориентир",
            },
            "пгс": {"unit": "м3", "price": 18.0, "note": "без доставки"},
            "гравий": {"unit": "м3", "price": 25.0, "note": "без доставки"},
            "отсев": {"unit": "м3", "price": 12.0, "note": "без доставки"},
            "грунт": {"unit": "м3", "price": 8.0, "note": "без доставки"},
            "керамзит": {"unit": "м3", "price": 70.0, "note": "без доставки"},
        },
        "transport": {
            "самосвал 20 т": {
                "unit": "рейс",
                "price": 180.0,
                "capacity_m3": 13.0,
                "note": "рейс по Витебску/району; дальше — доплата за км",
            },
            "доставка по области": {
                "unit": "км",
                "price": 2.2,
                "note": "доплата за км сверх базового плеча",
            },
            "манипулятор": {
                "unit": "смена",
                "price": 450.0,
                "note": "смена с экипажем, ориентир",
            },
        },
        "fuel": {
            "дизельное топливо": {"unit": "л", "price": 2.55, "note": "розничный ориентир"},
        },
        "labor": {
            "разнорабочий": {"unit": "час", "price": 12.0, "note": "с начислениями — уточнить"},
            "водитель": {"unit": "час", "price": 16.0, "note": "с начислениями — уточнить"},
        },
        "equipment": {
            "мини-экскаватор": {"unit": "смена", "price": 320.0, "note": "с экипажем"},
        },
        "notes": [
            "Цены — ориентировочные, редактируются в data/prices.json.",
            "Перед подачей заявки проверьте цены у своих поставщиков и плечо доставки.",
        ],
    }


@dataclass
class PriceCatalog:
    data: dict
    path: Path | None = None

    @classmethod
    def load(cls, path: Path | str | None, example_path: Path | str | None = None) -> "PriceCatalog":
        candidates = [Path(path)] if path else []
        if example_path:
            candidates.append(Path(example_path))
        for candidate in candidates:
            if candidate and candidate.exists():
                try:
                    data = json.loads(candidate.read_text(encoding="utf-8"))
                    if isinstance(data, dict):
                        return cls(data=data, path=candidate)
                    log.warning("Каталог цен %s: ожидался JSON-объект", candidate)
                except (OSError, ValueError, json.JSONDecodeError) as exc:
                    log.warning("Не удалось прочитать каталог цен %s: %s", candidate, exc)
        return cls(data=default_catalog(), path=None)

    @property
    def overheads_percent(self) -> float:
        return max(0.0, _number(self.data.get("overheads_percent"), 12.0))

    @property
    def risk_reserve_percent(self) -> float:
        return max(0.0, _number(self.data.get("risk_reserve_percent"), 5.0))

    @property
    def min_profit_percent(self) -> float:
        return max(0.0, _number(self.data.get("min_profit_percent"), 15.0))

    def _entries(self, category: str) -> dict:
        key = {
            "material": "materials",
            "transport": "transport",
            "fuel": "fuel",
            "labor": "labor",
            "equipment": "equipment",
        }.get(category, "")
        value = self.data.get(key) if key else None
        return value if isinstance(value, dict) else {}

    def match(self, category: str, name: str) -> tuple[str, dict] | tuple[None, None]:
        entries = self._entries(category)
        if not entries:
            return None, None
        normalized = _norm(name)
        if not normalized:
            return None, None
        best_key = ""
        best_score = 0.0
        query_tokens = _tokens(name)
        for key, raw in entries.items():
            if not isinstance(raw, dict):
                continue
            key_norm = _norm(key)
            keywords = raw.get("keywords") if isinstance(raw.get("keywords"), list) else []
            candidates = [key_norm] + [_norm(str(item)) for item in keywords]
            score = 0.0
            for candidate in candidates:
                if not candidate:
                    continue
                if candidate == normalized:
                    score = max(score, 10.0 + len(candidate))
                elif candidate in normalized or normalized in candidate:
                    score = max(score, 6.0 + len(candidate) / 100)
                elif _shared_root(candidate, normalized):
                    # «разнорабочего» ↔ «разнорабочий»: тот же корень
                    score = max(score, 5.0)
                else:
                    overlap = len(_tokens(candidate) & query_tokens)
                    if overlap:
                        score = max(score, float(overlap))
            if score > best_score:
                best_score = score
                best_key = key
        if not best_key:
            return None, None
        entry = entries[best_key]
        return best_key, entry if isinstance(entry, dict) else {}

    def price_for(self, category: str, name: str) -> tuple[float | None, str, str]:
        key, entry = self.match(category, name)
        if not key or not entry:
            return None, "", ""
        return (
            _number(entry.get("price")) or None,
            str(entry.get("unit") or ""),
            str(entry.get("note") or ""),
        )

    def as_prompt(self, max_entries_per_category: int = 30) -> str:
        payload: dict[str, Any] = {
            "currency": self.data.get("currency", "BYN"),
            "updated": self.data.get("updated", ""),
            "overheads_percent": self.overheads_percent,
            "risk_reserve_percent": self.risk_reserve_percent,
            "min_profit_percent": self.min_profit_percent,
        }
        for category in _CATEGORY_KEYS:
            entries = self.data.get(category)
            if not isinstance(entries, dict):
                continue
            compact: dict[str, dict] = {}
            for index, (name, value) in enumerate(entries.items()):
                if index >= max_entries_per_category:
                    break
                if not isinstance(value, dict):
                    continue
                compact[name] = {
                    "unit": value.get("unit", ""),
                    "price": value.get("price"),
                    "note": value.get("note", ""),
                }
            payload[category] = compact
        return json.dumps(payload, ensure_ascii=False, indent=2)

    def calculate(
        self,
        finance: dict,
        *,
        revenue_byn: float | None = None,
    ) -> dict:
        """Recalculate finance deterministically, overriding AI arithmetic.

        Catalog prices win over AI guesses unless the AI explicitly says the
        price came from a tender document (``price_source == "документ"``).
        """
        raw_items = finance.get("line_items") if isinstance(finance, dict) else None
        items: list[dict] = []
        missing: list[str] = list(finance.get("missing_data") or []) if isinstance(finance, dict) else []
        revenue = _number(revenue_byn)
        if revenue <= 0 and isinstance(finance, dict):
            revenue = _number(finance.get("revenue_byn"))
        dropped: list[str] = []
        for raw in raw_items if isinstance(raw_items, list) else []:
            if not isinstance(raw, dict):
                continue
            name = str(raw.get("name") or "").strip()
            if not name:
                continue
            category = CATEGORY_ALIASES.get(_norm(raw.get("category")), "other")
            quantity = _number(raw.get("quantity"))
            unit = str(raw.get("unit") or "").strip()
            price = _number(raw.get("unit_price"))
            source = str(raw.get("price_source") or "").strip().lower()
            catalog_key, catalog_entry = self.match(category, name)
            catalog_price = _number(catalog_entry.get("price")) if catalog_entry else 0.0
            catalog_unit = str(catalog_entry.get("unit") or "") if catalog_entry else ""
            # Price priority: document > catalog > web (already set by the
            # estimator) > AI guess.
            if source in {"документ", "document"}:
                pass
            elif catalog_price > 0:
                price = catalog_price
                unit = unit or catalog_unit
                source = "каталог"
            if quantity <= 0:
                missing.append(f"не указано количество: {name}")
            if price <= 0:
                missing.append(f"не указана цена: {name}")
            total = quantity * price if quantity > 0 and price > 0 else 0.0
            # The procurement subject is sometimes copied from the ТЗ as a
            # "position" priced at the tender price. Revenue is not a cost:
            # counting it turns a normal tender into a fake -100%.
            if (
                revenue > 0
                and source in {"документ", "document"}
                and quantity == 1
                and total > 0
                and abs(total - revenue) <= max(1.0, revenue * 0.02)
                and looks_like_tender_subject(name)
            ):
                dropped.append(f"{name} — цена тендера, а не затрата")
                continue
            # A single line cannot cost several times the whole tender. Such
            # rows come from misread tables (a tariff sheet, a merged cell) and
            # would turn the margin into a meaningless minus billions.
            if revenue > 0 and total > revenue * 3:
                dropped.append(f"{name} ({_money(total)})")
                continue
            items.append(
                {
                    "category": category,
                    "category_label": CATEGORY_LABELS.get(category, category),
                    "name": name,
                    "quantity": round(quantity, 3),
                    "unit": unit,
                    "unit_price": _money(price),
                    "total": _money(total),
                    "price_source": source or "оценка",
                    "catalog_key": catalog_key or "",
                    "note": str(raw.get("note") or ""),
                }
            )

        if dropped:
            log.warning(
                "Финансы: отброшено неправдоподобных строк: %d",
                len(dropped),
            )
            missing.append(
                "отброшены строки с неправдоподобной суммой: "
                + "; ".join(dropped[:5])
            )

        direct = sum(item["total"] for item in items)
        material_cost = sum(
            item["total"] for item in items if item["category"] == "material"
        )
        materials_share = (
            round(material_cost / direct * 100.0, 1) if direct > 0 else 0.0
        )
        used_ai_total = False
        if direct <= 0 and isinstance(finance, dict):
            ai_total = _number(finance.get("cost_total_byn"))
            if ai_total > 0:
                direct = ai_total
                used_ai_total = True
                missing.append("детализация затрат не получена — использована общая оценка ИИ")
        overheads = direct * self.overheads_percent / 100.0
        risk = (direct + overheads) * self.risk_reserve_percent / 100.0
        cost_total = direct + overheads + risk

        revenue = _number(revenue_byn)
        if revenue <= 0 and isinstance(finance, dict):
            revenue = _number(finance.get("revenue_byn"))
        margin = revenue - cost_total if revenue > 0 else 0.0
        margin_percent = (margin / revenue * 100.0) if revenue > 0 else 0.0
        profitable: bool | None
        if revenue <= 0 or cost_total <= 0:
            profitable = None
            verdict = "unknown"
        elif margin < 0:
            profitable = False
            verdict = "no_go"
        elif margin_percent < self.min_profit_percent:
            profitable = True
            verdict = "watch"
        else:
            profitable = True
            verdict = "go"

        recommended = cost_total * (1.0 + self.min_profit_percent / 100.0) if cost_total > 0 else 0.0
        model_estimates = sum(
            1 for item in items if item["price_source"] == "оценка модели"
        )
        unpriced = sum(1 for item in items if item["unit_price"] <= 0)
        assumptions = []
        if isinstance(finance, dict):
            assumptions.extend(str(item) for item in (finance.get("assumptions") or []) if item)
        assumptions.append(
            f"Наценка: накладные {self.overheads_percent:.0f}%, резерв риска "
            f"{self.risk_reserve_percent:.0f}%, целевая прибыль {self.min_profit_percent:.0f}%."
        )
        if used_ai_total:
            assumptions.append("Итоговая себестоимость взята из оценки ИИ без построчной детализации.")
        return {
            "items": items,
            "direct_cost_byn": _money(direct),
            "material_cost_byn": _money(material_cost),
            "materials_share_percent": materials_share,
            "overheads_byn": _money(overheads),
            "risk_reserve_byn": _money(risk),
            "cost_total_byn": _money(cost_total),
            "revenue_byn": _money(revenue),
            "margin_byn": _money(margin),
            "margin_percent": round(margin_percent, 1),
            "profitable": profitable,
            "meets_target": (margin_percent >= self.min_profit_percent) if revenue > 0 else None,
            "break_even_byn": _money(cost_total),
            "recommended_price_byn": _money(recommended),
            "verdict": verdict,
            "model_estimates": model_estimates,
            "unpriced_items": unpriced,
            "missing_data": list(dict.fromkeys(missing)),
            "assumptions": assumptions,
            "catalog_path": str(self.path) if self.path else "встроенный каталог",
        }


def finance_verdict(finance: dict) -> str:
    """Return a conservative verdict from deterministic finance numbers."""
    verdict = str(finance.get("verdict") or "").lower()
    if verdict in {"go", "watch", "no_go", "unknown"}:
        return verdict
    revenue = _number(finance.get("revenue_byn"))
    margin = _number(finance.get("margin_byn"))
    if revenue > 0 and margin < 0:
        return "no_go"
    return "unknown"
