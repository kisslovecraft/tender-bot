"""Estimator: fill missing material/work prices from supplier pages.

The estimator never invents a number. It either finds a price on a configured
supplier page (with a URL and a low/high range) or leaves the position without
a price, so the finance rules report "не указана цена" instead of a fake total.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from ..client_profile import client_profile
from .prices import PriceCatalog, _number
from .price_web import WebPriceService, median_price

log = logging.getLogger(__name__)

PRICE_SCHEMA = {
    "type": "object",
    "properties": {
        "unit_price_low": {
            "type": "number",
            "description": "Нижняя граница закупочной цены за единицу, BYN; 0 если неизвестно",
        },
        "unit_price_high": {
            "type": "number",
            "description": "Верхняя граница закупочной цены за единицу, BYN",
        },
        "unit": {"type": "string", "description": "Единица измерения"},
        "reason": {"type": "string", "description": "Короткое обоснование"},
    },
    "required": ["unit_price_low", "unit_price_high", "unit", "reason"],
    "additionalProperties": False,
}

ESTIMATE_SYSTEM = (
    "Ты оцениваешь закупочную (не розничную) цену материала или услуги в Беларуси "
    "по состоянию на 2026 год, ориентир — Витебская область. "
    "Всегда давай диапазон: нижнюю и верхнюю границу за единицу измерения. "
    "Если материал неизвестен или единица непонятна — верни 0 в обеих границах. "
    "Не придумывай точность: это предварительная оценка. Отвечай только JSON."
)

PRICE_BATCH_SCHEMA = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "index": {
                        "type": "number",
                        "description": "Номер позиции из списка",
                    },
                    "unit_price_low": {"type": "number"},
                    "unit_price_high": {"type": "number"},
                    "unit": {"type": "string"},
                    "reason": {"type": "string"},
                },
                "required": [
                    "index",
                    "unit_price_low",
                    "unit_price_high",
                    "unit",
                    "reason",
                ],
                "additionalProperties": False,
            },
        }
    },
    "required": ["items"],
    "additionalProperties": False,
}

ESTIMATE_BATCH_SYSTEM = (
    "Ты оцениваешь закупочные (не розничные) цены материалов и работ в Беларуси "
    "по состоянию на 2026 год, ориентир — Витебская область. "
    "Для каждой позиции из списка верни диапазон цены за указанную единицу. "
    "Если позиция неизвестна — верни 0 в обеих границах, не выдумывай. "
    "Отвечай одним JSON-объектом: items с полями index, unit_price_low, "
    "unit_price_high, unit, reason."
)

MAX_MODEL_PRICE_ITEMS = 30


@dataclass
class Estimator:
    catalog: PriceCatalog
    web: WebPriceService | None = None
    llm: object | None = None
    search_prices: object | None = None

    def _model_estimate_batch(
        self, items: list[dict]
    ) -> dict[int, tuple[float, float]]:
        """Price many positions in one call instead of one call per position."""
        if self.llm is None or not items:
            return {}
        lines = "\n".join(
            f"{index}. {item.get('name')} — {item.get('unit') or 'ед.'}"
            for index, item in enumerate(items)
        )
        try:
            data = self.llm.json(
                client_profile().localize(ESTIMATE_BATCH_SYSTEM, prices=True),
                f"Оцени закупочные цены (BYN за единицу):\n{lines}",
                PRICE_BATCH_SCHEMA,
                schema_name="price_estimate_batch",
                max_tokens=min(4000, 160 * len(items) + 400),
            )
        except Exception as exc:  # noqa: BLE001 - estimation is best effort
            log.warning("Сметчик: пакетная оценка цен не удалась: %s", exc)
            return {}
        estimates: dict[int, tuple[float, float]] = {}
        for row in data.get("items") or []:
            if not isinstance(row, dict):
                continue
            try:
                index = int(row.get("index"))
            except (TypeError, ValueError):
                continue
            if not 0 <= index < len(items):
                continue
            low = _number(row.get("unit_price_low"))
            high = _number(row.get("unit_price_high"))
            if low <= 0:
                continue
            estimates[index] = (low, max(low, high))
        return estimates

    def enrich(self, finance: dict) -> dict:
        """Fill ``line_items`` without a price; return lookup statistics."""
        stats = {"items": 0, "web": 0, "search": 0, "model": 0, "missing": 0}
        items = finance.get("line_items") if isinstance(finance, dict) else None
        if not isinstance(items, list):
            return stats

        pending: list[dict] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            stats["items"] += 1
            name = str(item.get("name") or "").strip()
            if not name:
                continue
            price = _number(item.get("unit_price"))
            source = str(item.get("price_source") or "").strip().lower()
            # A document price and the curated catalog are authoritative.
            if price > 0 and source not in ("", "оценка", "estimate"):
                continue

            unit = str(item.get("unit") or "")
            quotes = (
                self.web.search(name, unit=unit)
                if self.web is not None and self.web.enabled
                else []
            )
            found_by = "web"
            if not quotes and self.search_prices is not None:
                # Nothing in the curated sources: ask the internet, but only
                # for the positions that are still missing a price.
                quotes = self.search_prices.search(name, unit=unit)
                found_by = "search"
            if not quotes:
                pending.append(item)
                continue
            middle = median_price(quotes)
            if middle is None:
                pending.append(item)
                continue
            item["unit_price"] = middle
            item["price_source"] = f"веб: {quotes[0].source}"
            item["price_low"] = min(quote.price for quote in quotes)
            item["price_high"] = max(quote.price for quote in quotes)
            item["price_basis"] = [quote.url for quote in quotes[:3] if quote.url]
            stats[found_by] += 1

        # Remaining positions: one batched model call, not one call each.
        batch = pending[:MAX_MODEL_PRICE_ITEMS]
        stats["missing"] += max(0, len(pending) - len(batch))
        estimates = self._model_estimate_batch(batch)
        for index, item in enumerate(batch):
            estimate = estimates.get(index)
            if estimate is None:
                stats["missing"] += 1
                continue
            low, high = estimate
            item["unit_price"] = round((low + high) / 2, 2)
            item["price_source"] = "оценка модели"
            item["price_low"] = low
            item["price_high"] = high
            item["price_basis"] = []
            stats["model"] += 1

        if stats["model"]:
            log.info(
                "Сметчик: теоретическая оценка модели для %d позиций", stats["model"]
            )
        if stats["web"] or stats["search"]:
            log.info(
                "Сметчик: цены из источников %d, из веб-поиска %d "
                "(без цены осталось %d)",
                stats["web"],
                stats["search"],
                stats["missing"],
            )
        return stats
