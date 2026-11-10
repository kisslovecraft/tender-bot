"""Evaluate the tender pipeline against a human-labeled goldset CSV.

Run ``tools/make_goldset.py`` first, fill ``my_label`` with 0/1, then:

    python tools/eval_goldset.py --csv data/goldset.csv
    python tools/eval_goldset.py --csv data/goldset.csv --model qwen2.5:7b \
        --criteria criteria.txt

The script uses tenders already stored in SQLite. It does not collect from the
site. Expired deadlines are ignored by default because the goldset is labeled
by relevance, not by the current date.
"""

from __future__ import annotations

import argparse
import csv
import sys
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tender_bot.ai.analyzer import TenderAnalyzer, prefilter
from tender_bot.ai.ollama import OllamaClient, OllamaError
from tender_bot.config import Config
from tender_bot.db import Database
from tender_bot.models import Tender
from tender_bot.textutils import truncate

REQUIRED_COLUMNS = {"id", "my_label"}
PREDICTION_COLUMNS = [
    "id",
    "title",
    "my_label",
    "ai_score",
    "predicted",
    "reason",
    "error",
]


def _detect_delimiter(sample: str) -> str:
    try:
        return csv.Sniffer().sniff(sample, delimiters=";,\t").delimiter
    except csv.Error:
        return ";"


def read_goldset(path: Path) -> list[dict[str, str]]:
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        sample = handle.readline()
        handle.seek(0)
        delimiter = _detect_delimiter(sample)
        reader = csv.DictReader(handle, delimiter=delimiter)
        if not reader.fieldnames:
            raise ValueError("CSV пуст: нет заголовка")
        missing = REQUIRED_COLUMNS - set(reader.fieldnames)
        if missing:
            raise ValueError(
                "В CSV нет обязательных колонок: " + ", ".join(sorted(missing))
            )
        rows: list[dict[str, str]] = []
        for raw in reader:
            if not any((value or "").strip() for value in raw.values()):
                continue
            rows.append(
                {
                    str(key).strip(): (value or "").strip()
                    for key, value in raw.items()
                    if key is not None
                }
            )
        return rows


def parse_label(value: str | None) -> int | None:
    text = (value or "").strip()
    if not text:
        return None
    if text not in {"0", "1"}:
        raise ValueError(f"my_label должен быть 0 или 1, получено: {text!r}")
    return int(text)


def collect_labeled_rows(
    rows: list[dict[str, str]],
) -> tuple[list[tuple[dict[str, str], int]], list[str]]:
    """Return labeled rows and formatting errors, skipping blank my_label."""
    labeled: list[tuple[dict[str, str], int]] = []
    errors: list[str] = []
    for line_number, row in enumerate(rows, start=2):
        try:
            label = parse_label(row.get("my_label"))
        except ValueError as exc:
            errors.append(f"строка {line_number}: {exc}")
            continue
        if label is None:
            continue
        labeled.append((row, label))
    return labeled, errors


def compute_metrics(pairs: list[tuple[int, int]]) -> dict[str, float | int]:
    tp = sum(1 for label, predicted in pairs if label == 1 and predicted == 1)
    fp = sum(1 for label, predicted in pairs if label == 0 and predicted == 1)
    fn = sum(1 for label, predicted in pairs if label == 1 and predicted == 0)
    tn = sum(1 for label, predicted in pairs if label == 0 and predicted == 0)
    total = tp + fp + fn + tn
    precision = tp / (tp + fp) if tp + fp else 0.0
    recall = tp / (tp + fn) if tp + fn else 0.0
    f1 = (
        2 * precision * recall / (precision + recall)
        if precision + recall
        else 0.0
    )
    accuracy = (tp + tn) / total if total else 0.0
    return {
        "total": total,
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "tn": tn,
        "precision": precision,
        "recall": recall,
        "f1": f1,
        "accuracy": accuracy,
    }


def find_tender(
    db: Database,
    source: str,
    external_id: str,
) -> Tender | None:
    tender = db.get_tender(source, external_id)
    if tender is not None:
        return tender
    row = db.conn.execute(
        "SELECT source FROM tenders WHERE external_id = ? LIMIT 1",
        (external_id,),
    ).fetchone()
    if row is None:
        return None
    return db.get_tender(row["source"], external_id)


def predict(
    tender: Tender,
    analyzer: TenderAnalyzer,
    config: Config,
    threshold: int,
    *,
    apply_expiry: bool = False,
) -> tuple[int, int, str, str]:
    """Return (predicted, score, reason, error) for one tender."""
    skip, reason = prefilter(tender, config)
    if skip and not (
        not apply_expiry and reason.startswith("срок подачи истёк")
    ):
        return 0, 0, reason, ""
    analysis = analyzer.analyze(tender, include_detail=tender.detail_loaded)
    predicted = int(not analysis.error and analysis.score >= threshold)
    return predicted, analysis.score, analysis.reason, analysis.error


def write_predictions(path: Path, predictions: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=PREDICTION_COLUMNS,
            delimiter=";",
            extrasaction="ignore",
        )
        writer.writeheader()
        writer.writerows(predictions)
    return path


def _print_group(title: str, rows: list[dict]) -> None:
    print(f"\n{title}: {len(rows)}")
    for item in rows:
        print(
            f"  [{item['id']}] оценка {item['ai_score']}/10, "
            f"my_label={item['my_label']} — {truncate(item['title'], 120)}"
        )
        if item.get("reason"):
            print(f"      {truncate(item['reason'], 300)}")
        if item.get("error"):
            print(f"      ОШИБКА: {truncate(item['error'], 300)}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Оценить пайплайн на размеченном goldset CSV.",
    )
    parser.add_argument(
        "--csv",
        type=Path,
        default=ROOT / "data" / "goldset.csv",
        help="размеченный CSV (по умолчанию data/goldset.csv)",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=None,
        help="путь к SQLite (по умолчанию DB_PATH из config.env)",
    )
    parser.add_argument(
        "--source",
        default="goszakupki",
        help="источник тендера (по умолчанию goszakupki)",
    )
    parser.add_argument(
        "--model",
        default=None,
        help="переопределить OLLAMA_MODEL на время оценки",
    )
    parser.add_argument(
        "--criteria",
        type=Path,
        default=None,
        help="путь к criteria.txt (по умолчанию CRITERIA_PATH)",
    )
    parser.add_argument(
        "--threshold",
        type=int,
        default=None,
        help="порог релевантности (по умолчанию AI_MIN_SCORE)",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="оценить только первые N размеченных строк",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="необязательный CSV с предсказаниями",
    )
    parser.add_argument(
        "--apply-expiry",
        action="store_true",
        help="учитывать истёкший срок подачи как в рабочем пайплайне",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    args = build_parser().parse_args(argv)
    if args.limit is not None and args.limit < 1:
        print("--limit должен быть >= 1", file=sys.stderr)
        return 2

    config = Config.load()
    if args.model:
        config = replace(config, ollama_model=args.model)
    threshold = args.threshold if args.threshold is not None else config.ai_min_score
    if not 0 <= threshold <= 10:
        print("--threshold должен быть от 0 до 10", file=sys.stderr)
        return 2

    csv_path = args.csv
    if not csv_path.exists():
        print(f"Goldset не найден: {csv_path}", file=sys.stderr)
        print("Сначала запустите: python tools/make_goldset.py", file=sys.stderr)
        return 1
    try:
        rows = read_goldset(csv_path)
    except (OSError, ValueError) as exc:
        print(f"Не удалось прочитать CSV: {exc}", file=sys.stderr)
        return 1

    labeled, label_errors = collect_labeled_rows(rows)

    if label_errors:
        print("Ошибки разметки:", file=sys.stderr)
        for error in label_errors:
            print(f"  {error}", file=sys.stderr)
        return 2
    if not labeled:
        print(
            "В CSV нет заполненных my_label. Заполните 0/1 и повторите.",
            file=sys.stderr,
        )
        return 2
    if args.limit is not None:
        labeled = labeled[: args.limit]

    criteria_path = args.criteria or config.criteria_path
    if not criteria_path.exists():
        print(f"Файл критериев не найден: {criteria_path}", file=sys.stderr)
        return 1
    criteria = criteria_path.read_text(encoding="utf-8")

    db_path = args.db or config.db_path
    if not Path(db_path).exists():
        print(f"База не найдена: {db_path}", file=sys.stderr)
        return 1

    db = Database(Path(db_path))
    db.init()
    try:
        ollama = OllamaClient(config)
        try:
            ollama.check_model()
        except OllamaError as exc:
            print(f"Ollama недоступна: {exc}", file=sys.stderr)
            return 1

        analyzer = TenderAnalyzer(ollama, config, criteria)
        print(
            f"Goldset: {len(labeled)} размеченных строк, "
            f"модель {config.ollama_model}, порог {threshold}/10",
            flush=True,
        )
        print(f"Критерии: {criteria_path}", flush=True)
        print(f"База: {db_path}", flush=True)
        if not args.apply_expiry:
            print(
                "Истёкший срок подачи игнорируется (оценка по релевантности).",
                flush=True,
            )

        predictions: list[dict] = []
        pairs: list[tuple[int, int]] = []
        missing: list[str] = []
        for index, (row, label) in enumerate(labeled, start=1):
            external_id = row.get("id", "")
            tender = find_tender(db, args.source, external_id)
            if tender is None:
                missing.append(external_id)
                print(
                    f"[{index}/{len(labeled)}] {external_id}: нет в базе, пропуск",
                    file=sys.stderr,
                )
                continue
            predicted, score, reason, error = predict(
                tender,
                analyzer,
                config,
                threshold,
                apply_expiry=args.apply_expiry,
            )
            pairs.append((label, predicted))
            predictions.append(
                {
                    "id": external_id,
                    "title": row.get("title") or tender.title,
                    "my_label": label,
                    "ai_score": score,
                    "predicted": predicted,
                    "reason": reason,
                    "error": error,
                }
            )
            print(
                f"[{index}/{len(labeled)}] {external_id}: "
                f"{score}/10 -> {predicted}, my_label={label}",
                file=sys.stderr,
            )

        metrics = compute_metrics(pairs)
        print("\nРезультат")
        print("=" * 64)
        print(
            f"TP={metrics['tp']}  FP={metrics['fp']}  "
            f"FN={metrics['fn']}  TN={metrics['tn']}  "
            f"всего={metrics['total']}"
        )
        print(f"Precision: {metrics['precision']:.3f}")
        print(f"Recall:    {metrics['recall']:.3f}")
        print(f"F1:        {metrics['f1']:.3f}")
        print(f"Accuracy:  {metrics['accuracy']:.3f}")
        if missing:
            print(f"Пропущено (нет в базе): {len(missing)} — {', '.join(missing)}")

        false_negatives = [
            item
            for item in predictions
            if item["my_label"] == 1 and item["predicted"] == 0
        ]
        false_positives = [
            item
            for item in predictions
            if item["my_label"] == 0 and item["predicted"] == 1
        ]
        _print_group("Ложные отрицания (подходит, но пропущен)", false_negatives)
        _print_group("Ложные срабатывания (не подходит, но взят)", false_positives)

        errors = [item for item in predictions if item["error"]]
        if errors:
            print(f"\nОшибки AI: {len(errors)}")

        if args.out:
            path = write_predictions(args.out, predictions)
            print(f"\nПредсказания: {path}")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
