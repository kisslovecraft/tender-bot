"""Dataset export for future models: asked price -> closed price.

The digest shows the result of a procedure, but the useful training signal is
the pair «сколько запросил заказчик» and «за сколько закрылся тендер» plus the
bids in between. The SQL view ``tender_outcomes`` keeps it queryable inside the
bot database; this module writes it to a file a model can consume.
"""

from __future__ import annotations

import csv
import json
from pathlib import Path

from .db import Database

CSV_COLUMNS = (
    "source",
    "external_id",
    "number",
    "title",
    "customer",
    "okrb",
    "industry",
    "region",
    "delivery_place",
    "published",
    "deadline",
    "status",
    "asked_price_byn",
    "lot_id",
    "lot_count",
    "participants",
    "min_price_byn",
    "max_price_byn",
    "closed_price_byn",
    "discount_pct",
    "winner_reg",
    "winner_name",
    "bids_json",
    "checked_at",
)


def outcome_rows(db: Database) -> list[dict]:
    """Every published lot result joined with the tender's starting price."""
    rows = db.conn.execute(
        "SELECT * FROM tender_outcomes ORDER BY checked_at, external_id, lot_id"
    ).fetchall()
    return [dict(row) for row in rows]


def export_outcomes(db: Database, path: Path, fmt: str = "") -> int:
    """Write the outcomes dataset; format from ``fmt`` or the file suffix."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = outcome_rows(db)
    kind = (fmt or path.suffix.lstrip(".") or "jsonl").lower()
    if kind == "csv":
        with path.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=CSV_COLUMNS, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(rows)
        return len(rows)
    with path.open("w", encoding="utf-8") as handle:
        for row in rows:
            record = dict(row)
            try:
                record["bids"] = json.loads(record.pop("bids_json") or "[]")
            except (TypeError, ValueError):
                record["bids"] = []
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    return len(rows)
