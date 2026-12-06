"""Deterministic parsing of resource tables from spreadsheets.

Сметы и ведомости ресурсов приходят из 1С готовыми таблицами: наименование,
единица, количество, цена, сумма. Пересказывать их моделью — это и потеря
времени, и риск исказить цифры, поэтому такие строки читаются напрямую.
"""

from __future__ import annotations

import re

_NUMBER = re.compile(r"^-?\d+(?:[.,]\d+)?$")

_LABOR_UNITS = {"чел.ч", "чел.-ч", "чел-ч", "чел.час", "чел.-час"}
_MACHINE_UNITS = {"маш.ч", "маш.-ч", "маш-ч", "маш.час", "маш.-час"}


def _number(value: str) -> float | None:
    text = str(value or "").strip().replace("\u00a0", "").replace(" ", "")
    if not text or not _NUMBER.match(text):
        return None
    return float(text.replace(",", "."))


def _has_letters(value: str) -> bool:
    return any(char.isalpha() for char in value)


def _kind(unit: str) -> str:
    unit = unit.strip().lower()
    if unit in _LABOR_UNITS:
        return "work"
    if unit in _MACHINE_UNITS:
        return "equipment"
    return "material"


def parse_resource_rows(text: str) -> list[dict]:
    """Rows like ``1 | 1-1 | Наименование | ЕД | 12.5 | 3.40 | 42,50``."""
    rows: list[dict] = []
    for line in (text or "").splitlines():
        cells = [cell.strip() for cell in line.split("|")]
        if len(cells) < 6:
            continue
        if not cells[0].isdigit():
            continue
        name = cells[2]
        if len(name) < 3 or not _has_letters(name):
            continue
        unit = cells[3]
        # Tariff tables ("плечо возки | тариф | объём | стоимость") have the
        # same pipe shape as a resource list, but their third column is a
        # number. Requiring a real unit keeps them out of the estimate.
        if not unit or not _has_letters(unit):
            continue
        quantity = _number(cells[4])
        if quantity is None or quantity <= 0:
            continue
        price = _number(cells[5]) or 0.0
        total = _number(cells[6]) if len(cells) > 6 else 0.0
        if price <= 0 and total and total > 0:
            price = round(total / quantity, 4)
        if price <= 0:
            continue
        rows.append(
            {
                "name": name[:200],
                "kind": _kind(unit),
                "quantity": quantity,
                "unit": unit[:20],
                "unit_price": price,
                "total": total or round(quantity * price, 2),
            }
        )
    return rows
