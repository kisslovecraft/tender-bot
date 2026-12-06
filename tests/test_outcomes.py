from __future__ import annotations

import csv
import json

from tender_bot.models import Tender
from tender_bot.outcomes import export_outcomes, outcome_rows


def make_tender(external_id: str, price: float) -> Tender:
    return Tender(
        source="goszakupki",
        external_id=external_id,
        url=f"https://goszakupki.by/single-source/view/{external_id}",
        title="Светильники",
        customer="Заказчик",
        deadline="01.12.2026",
        price_byn=price,
        okrb="27.40.25.560",
        industry="Электротехника",
        region="Витебская область",
    )


def add_winner(db, external_id: str, *, lots: list[tuple[int, float]]) -> None:
    for lot_id, price in lots:
        db.save_tender_proposals(
            "goszakupki",
            external_id,
            lot_id=lot_id,
            state="winner",
            participants=3,
            min_price_byn=price,
            max_price_byn=price + 30,
            winner_price_byn=price,
            winner_name="ООО Свет",
            bids=[
                {"reg": "1", "name": "ООО Свет", "price": price},
                {"reg": "2", "name": "ООО Второй", "price": price + 30},
            ],
            checked_at="2026-12-05T00:00:00",
        )


def test_outcomes_view_joins_asked_and_closed_price(db):
    db.upsert_tender(make_tender("auc1", 1452.59))
    add_winner(db, "auc1", lots=[(1, 300.06), (2, 985.44)])

    rows = [
        dict(row)
        for row in db.conn.execute(
            "SELECT * FROM tender_outcomes ORDER BY lot_id"
        )
    ]

    assert len(rows) == 2
    assert rows[0]["asked_price_byn"] == 1452.59
    assert rows[0]["closed_price_byn"] == 300.06
    assert rows[0]["lot_count"] == 2
    # Per-lot percentage against the whole tender price is meaningless.
    assert rows[0]["discount_pct"] is None


def test_outcomes_view_computes_discount_for_a_single_lot(db):
    db.upsert_tender(make_tender("auc2", 100_000.0))
    add_winner(db, "auc2", lots=[(1, 95_000.0)])

    row = dict(db.conn.execute("SELECT * FROM tender_outcomes").fetchone())

    assert row["closed_price_byn"] == 95_000.0
    assert row["discount_pct"] == -5.0
    assert row["winner_name"] == "ООО Свет"


def test_export_outcomes_jsonl_has_structured_bids(db, tmp_path):
    db.upsert_tender(make_tender("auc3", 100_000.0))
    add_winner(db, "auc3", lots=[(1, 95_000.0)])

    path = tmp_path / "outcomes.jsonl"
    count = export_outcomes(db, path)

    assert count == 1
    record = json.loads(path.read_text(encoding="utf-8").strip())
    assert record["asked_price_byn"] == 100_000.0
    assert record["closed_price_byn"] == 95_000.0
    assert record["bids"][0]["price"] == 95_000.0
    assert "bids_json" not in record


def test_export_outcomes_csv_is_excel_friendly(db, tmp_path):
    db.upsert_tender(make_tender("auc4", 100_000.0))
    add_winner(db, "auc4", lots=[(1, 95_000.0)])

    path = tmp_path / "outcomes.csv"
    count = export_outcomes(db, path)

    assert count == 1
    with path.open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert rows[0]["external_id"] == "auc4"
    assert rows[0]["asked_price_byn"] == "100000.0"
    assert "closed_price_byn" in rows[0]


def test_outcome_rows_only_include_published_winners(db):
    db.upsert_tender(make_tender("auc5", 100_000.0))
    db.save_tender_proposals(
        "goszakupki", "auc5", lot_id=1, state="pending", participants=None
    )

    assert outcome_rows(db) == []
