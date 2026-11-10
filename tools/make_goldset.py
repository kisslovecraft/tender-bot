"""Build a human-labeled goldset from already analyzed tenders in SQLite.

The script does not collect anything from the site and does not call AI. It
selects a deterministic sample from the existing database, writes an unlabeled
CSV, and stops. Fill ``my_label`` with 1 (подходит) or 0 (не подходит), then
run ``tools/eval_goldset.py``.
"""

from __future__ import annotations

import argparse
import csv
import random
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tender_bot.config import Config
from tender_bot.textutils import normalize_text

CSV_COLUMNS = [
    "id",
    "title",
    "customer",
    "region",
    "price",
    "ai_score",
    "ai_reason",
    "my_label",
]
HIGH_MIN_SCORE = 6
MID_MIN_SCORE = 3
MID_MAX_SCORE = 5


def profile_keywords(config: Config) -> tuple[str, ...]:
    """Profile activity keywords, including the site search keywords."""
    return tuple(dict.fromkeys(config.positive_keywords + config.extra_keywords))


def matches_profile(title: str, keywords: tuple[str, ...] | list[str]) -> bool:
    haystack = normalize_text(title)
    return any(normalize_text(keyword) in haystack for keyword in keywords)


def fetch_rows(db_path: Path) -> list[sqlite3.Row]:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(
            """
            SELECT source, external_id, title, customer, region, price_raw,
                   ai_score, ai_reason
            FROM tenders
            WHERE ai_error = ''
              AND analyzed_at IS NOT NULL
              AND ai_score IS NOT NULL
            """
        ).fetchall()
    finally:
        conn.close()


def select_rows(
    rows: list,
    keywords: tuple[str, ...] | list[str],
    *,
    random_zero: int = 80,
    seed: int = 42,
) -> tuple[list, dict[str, int]]:
    """Select high, mid, random-zero and keyword-zero rows without duplicates."""
    high = [row for row in rows if int(row["ai_score"]) >= HIGH_MIN_SCORE]
    mid = [
        row
        for row in rows
        if MID_MIN_SCORE <= int(row["ai_score"]) <= MID_MAX_SCORE
    ]
    zeros = [row for row in rows if int(row["ai_score"]) == 0]
    keyword_zeros = [
        row for row in zeros if matches_profile(str(row["title"]), keywords)
    ]

    rng = random.Random(seed)
    random_zeros = rng.sample(zeros, min(random_zero, len(zeros)))

    selected: dict[str, object] = {}
    for group in (high, mid, random_zeros, keyword_zeros):
        for row in group:
            selected.setdefault(str(row["external_id"]), row)

    ordered = sorted(
        selected.values(),
        key=lambda row: (-int(row["ai_score"]), str(row["external_id"])),
    )
    stats = {
        "high": len(high),
        "mid": len(mid),
        "zero_random": len(random_zeros),
        "zero_keywords": len(keyword_zeros),
        "zero_total": len(
            {str(row["external_id"]) for row in random_zeros + keyword_zeros}
        ),
        "zero_available": len(zeros),
        "total": len(ordered),
    }
    return ordered, stats


def write_csv(path: Path, rows: list) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=CSV_COLUMNS,
            delimiter=";",
            extrasaction="ignore",
        )
        writer.writeheader()
        for row in rows:
            writer.writerow(
                {
                    "id": row["external_id"],
                    "title": row["title"],
                    "customer": row["customer"],
                    "region": row["region"],
                    "price": row["price_raw"],
                    "ai_score": row["ai_score"],
                    "ai_reason": row["ai_reason"],
                    "my_label": "",
                }
            )
    return path


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Собрать неразмеченный goldset из уже проанализированной базы.",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=None,
        help="путь к SQLite (по умолчанию DB_PATH из config.env)",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=ROOT / "data" / "goldset.csv",
        help="куда записать CSV (по умолчанию data/goldset.csv)",
    )
    parser.add_argument(
        "--random-zero",
        type=int,
        default=80,
        help="сколько случайных тендеров с оценкой 0 добавить (по умолчанию 80)",
    )
    parser.add_argument("--seed", type=int, default=42, help="зерно выборки")
    return parser


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    args = build_parser().parse_args(argv)
    if args.random_zero < 0:
        print("--random-zero должен быть >= 0", file=sys.stderr)
        return 2

    config = Config.load()
    db_path = args.db or config.db_path
    if not Path(db_path).exists():
        print(f"База не найдена: {db_path}", file=sys.stderr)
        return 1

    rows = fetch_rows(Path(db_path))
    if not rows:
        print("В базе нет проанализированных тендеров без ошибок.", file=sys.stderr)
        return 1

    selected, stats = select_rows(
        rows,
        profile_keywords(config),
        random_zero=args.random_zero,
        seed=args.seed,
    )
    path = write_csv(args.out, selected)

    print(f"Голдсет: {stats['total']} тендеров")
    print(f"  оценки {HIGH_MIN_SCORE}+: {stats['high']}")
    print(f"  оценки {MID_MIN_SCORE}–{MID_MAX_SCORE}: {stats['mid']}")
    print(
        f"  оценка 0, случайные: {stats['zero_random']} "
        f"(доступно {stats['zero_available']})"
    )
    print(
        f"  оценка 0, совпадения с профилем: {stats['zero_keywords']} "
        f"(всего нулей в наборе: {stats['zero_total']})"
    )
    print(f"CSV: {path}")
    print("Заполните my_label: 1 — подходит, 0 — не подходит. Пустые строки пропускаются.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
