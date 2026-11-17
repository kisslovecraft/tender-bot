"""Merge cross-source duplicates of the same tender.

icetrade is a mirror of the goszakupki registry. Cards that link to
``goszakupki.by/.../view/<id>`` are stored under the goszakupki key, so the
report naturally deduplicates them. Cards collected before that link form was
supported stayed under ``ice<card_id>`` and produced a second report entry.

This tool finds an icetrade row and exactly one goszakupki row with the same
normalized title, customer and deadline, then merges the icetrade row into the
goszakupki keeper. When one source parsed the customer differently, the same
title + deadline + exact price is used as a fallback. Detail fields, documents
and the better analysis are kept.

Examples:
    python tools\\dedupe_cross_source.py --dry-run
    python tools\\dedupe_cross_source.py --dry-run --verbose
    python tools\\dedupe_cross_source.py
"""

from __future__ import annotations

import argparse
import logging
import re
import sys
from collections import defaultdict
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tender_bot.config import Config  # noqa: E402
from tender_bot.db import Database  # noqa: E402
from tender_bot.lock import SingleInstanceLock  # noqa: E402
from tender_bot.textutils import normalize_text, parse_date  # noqa: E402

log = logging.getLogger("dedupe_cross_source")


def _norm(value: str | None) -> str:
    text = normalize_text(value)
    text = re.sub(r"[^a-zа-я0-9]+", " ", text)
    return " ".join(text.split())


def match_key(row) -> tuple[str, str, date] | None:
    title = _norm(row["title"])
    customer = _norm(row["customer"])
    deadline = parse_date(row["deadline"])
    if not (title and customer and deadline):
        return None
    return title, customer, deadline


def find_pairs(db: Database):
    """Return (pairs, ambiguous). A pair is (icetrade_row, goszakupki_row)."""
    rows = db.conn.execute("SELECT * FROM tenders").fetchall()
    index: dict[tuple[str, str, date], list] = defaultdict(list)
    price_index: dict[tuple[str, date, float], list] = defaultdict(list)
    for row in rows:
        if row["source"] != "goszakupki":
            continue
        key = match_key(row)
        if key:
            index[key].append(row)
            title, _customer, deadline = key
            if row["price_byn"]:
                price_index[(title, deadline, round(row["price_byn"], 2))].append(row)

    pairs = []
    ambiguous = []
    for row in rows:
        if row["source"] != "icetrade":
            continue
        key = match_key(row)
        candidates: dict[str, object] = {}
        if key:
            candidates = {c["external_id"]: c for c in index.get(key, [])}
        if key and row["price_byn"] and len(candidates) != 1:
            title, _customer, deadline = key
            by_price = {
                c["external_id"]: c
                for c in price_index.get((title, deadline, round(row["price_byn"], 2)), [])
            }
            if len(by_price) == 1:
                candidates = by_price
            elif not candidates:
                candidates = by_price
        if len(candidates) == 1:
            pairs.append((row, next(iter(candidates.values()))))
        elif len(candidates) > 1:
            ambiguous.append((row, list(candidates.values())))
    pairs.sort(key=lambda pair: pair[0]["external_id"])
    return pairs, ambiguous


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Склеить дубли icetrade/goszakupki одного и того же тендера."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Только показать найденные пары, ничего не менять.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="Максимум пар за прогон (0 — без ограничения).",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Печатать каждую пару, а не только пары с оценкой >= 6.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    config = Config.load()
    lock = SingleInstanceLock(config.data_dir / "bot.lock")
    if not lock.acquire():
        print(f"Бот уже запущен (PID {lock.holder_pid() or '?'}). Дождитесь завершения.")
        return 1
    try:
        return _run(args, config)
    finally:
        lock.release()


def _run(args: argparse.Namespace, config: Config) -> int:
    db = Database(config.db_path)
    db.init()
    try:
        pairs, ambiguous = find_pairs(db)
        if args.limit > 0:
            pairs = pairs[: args.limit]

        print(f"Найдено пар для склейки: {len(pairs)}")
        print(f"Неоднозначных (пропущены): {len(ambiguous)}")
        for ice_row, gz_rows in ambiguous:
            print(f"  ! {ice_row['external_id']} -> {', '.join(r['external_id'] for r in gz_rows)}")

        interesting = [
            (ice_row, gz_row)
            for ice_row, gz_row in pairs
            if args.verbose
            or (ice_row["ai_score"] or 0) >= 6
            or (gz_row["ai_score"] or 0) >= 6
            or ice_row["notified_at"]
            or gz_row["notified_at"]
        ]
        for ice_row, gz_row in interesting:
            print(
                f"  {ice_row['external_id']:>12} s={ice_row['ai_score']} "
                f"-> {gz_row['external_id']:>14} s={gz_row['ai_score']} "
                f"| {ice_row['title'][:70]}"
            )

        if args.dry_run or not pairs:
            return 0

        merged = 0
        for ice_row, gz_row in pairs:
            if db.merge_tender(
                gz_row["source"],
                gz_row["external_id"],
                ice_row["source"],
                ice_row["external_id"],
            ):
                merged += 1
        print(f"Склеено: {merged}")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
