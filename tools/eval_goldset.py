"""Evaluate the tender pipeline against a human-labeled goldset CSV.

Run ``tools/make_goldset.py`` first, fill ``my_label`` with 0/1/?, then:

    python tools/eval_goldset.py --csv data/goldset.csv
    python tools/eval_goldset.py --csv data/goldset.csv --json data/eval_baseline.json
    python tools/eval_goldset.py --csv data/goldset.csv --model qwen2.5:7b \
        --criteria criteria.txt

The script uses tenders already stored in SQLite. It does not collect from the
site by default. Status and expiry are ignored for relevance evaluation because
the goldset is labeled by relevance, not by the current date. Negative keywords
from the prefilter are always applied. Pass ``--apply-expiry`` to use status and
expiry exactly as the production pipeline does.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import logging
import sys
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tender_bot.ai.analyzer import (
    GUARDRAILS_VERSION,
    TenderAnalyzer,
    prefilter,
)
from tender_bot.ai.ollama import OllamaClient, OllamaError
from tender_bot.config import Config
from tender_bot.db import Database
from tender_bot.http import HttpClient
from tender_bot.lock import SingleInstanceLock
from tender_bot.models import Tender
from tender_bot.sources.goszakupki import GoszakupkiSource
from tender_bot.textutils import now_iso, truncate
from tools.make_goldset import matches_profile, profile_keywords

log = logging.getLogger(__name__)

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
THRESHOLDS = (5, 6, 7, 8)
GROUP_LABELS = {
    "high": "оценки 6+ в БД",
    "mid": "оценки 3–5",
    "zero_keywords": "нули с профильными словами",
    "zero_random": "случайные нули",
}
DETAILS_MODES = {
    "auto": "как в боевом пайплайне",
    "fetch": "докачать все карточки",
    "none": "только данные листинга",
}


def _detect_delimiter(header: str) -> str:
    """Detect the CSV delimiter from the header line only."""
    counts = {delimiter: header.count(delimiter) for delimiter in (";", ",", "\t")}
    delimiter = max(counts, key=counts.get)
    return delimiter if counts[delimiter] > 0 else ";"


def _read_text(path: Path) -> str:
    """Read UTF-8 (with or without BOM), falling back to Windows cp1251."""
    raw = path.read_bytes()
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("cp1251")


def read_goldset(path: Path) -> list[dict[str, str]]:
    text = _read_text(path)
    if not text.strip():
        raise ValueError("CSV пуст: нет заголовка")

    header = text.splitlines()[0]
    delimiter = _detect_delimiter(header)
    reader = csv.DictReader(io.StringIO(text, newline=""), delimiter=delimiter)
    if not reader.fieldnames:
        raise ValueError("CSV пуст: нет заголовка")
    missing = REQUIRED_COLUMNS - set(reader.fieldnames)
    if missing:
        raise ValueError(
            "В CSV нет обязательных колонок: " + ", ".join(sorted(missing))
        )
    rows: list[dict[str, str]] = []
    for raw in reader:
        if not any(
            isinstance(value, str) and value.strip() for value in raw.values()
        ):
            continue
        rows.append(
            {
                str(key).strip(): (value or "").strip()
                for key, value in raw.items()
                if key is not None
            }
        )
    return rows


def parse_label(value: str | None) -> int | str | None:
    """Return 0/1, ``?`` for uncertain rows, or None for a blank cell."""
    text = (value or "").strip()
    if not text:
        return None
    if text == "?":
        return "?"
    if text in {"0", "1"}:
        return int(text)
    raise ValueError(
        "my_label должен быть 0 или 1, либо ? для сомнительных; "
        f"получено: {text!r}"
    )


def collect_labeled_rows(
    rows: list[dict[str, str]],
) -> tuple[list[tuple[dict[str, str], int]], list[str]]:
    """Return labeled rows and formatting errors, skipping blank and ``?``."""
    labeled: list[tuple[dict[str, str], int]] = []
    errors: list[str] = []
    for line_number, row in enumerate(rows, start=2):
        try:
            label = parse_label(row.get("my_label"))
        except ValueError as exc:
            errors.append(f"строка {line_number}: {exc}")
            continue
        if label is None or label == "?":
            continue
        labeled.append((row, int(label)))
    return labeled, errors


def count_uncertain(rows: list[dict[str, str]]) -> int:
    return sum(1 for row in rows if (row.get("my_label") or "").strip() == "?")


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


def _predicted_at(item: dict, threshold: int) -> int:
    if item.get("error"):
        return 0
    try:
        score = int(item.get("ai_score") or 0)
    except (TypeError, ValueError):
        score = 0
    return int(score >= threshold)


def compute_threshold_metrics(
    predictions: list[dict],
    thresholds: tuple[int, ...] = THRESHOLDS,
) -> dict[int, dict[str, float | int]]:
    """Compute TP/FP/FN/TN and precision/recall/F1 for several thresholds."""
    return {
        threshold: compute_metrics(
            [
                (int(item["my_label"]), _predicted_at(item, threshold))
                for item in predictions
            ]
        )
        for threshold in thresholds
    }


def compute_selected_metrics(predictions: list[dict]) -> dict[str, float | int]:
    return compute_metrics(
        [
            (int(item["my_label"]), int(item["predicted"]))
            for item in predictions
        ]
    )


def classify_group(
    baseline_score: int | None,
    title: str,
    keywords: tuple[str, ...] | list[str],
) -> str:
    """Classify a goldset row by its stored database score and title."""
    if baseline_score is None:
        return ""
    if baseline_score >= 6:
        return "high"
    if 3 <= baseline_score <= 5:
        return "mid"
    if baseline_score == 0:
        return "zero_keywords" if matches_profile(title, keywords) else "zero_random"
    return ""


def compute_group_metrics(predictions: list[dict]) -> dict[str, dict]:
    """Compute recall inside each goldset stratum."""
    result: dict[str, dict] = {}
    for group in GROUP_LABELS:
        rows = [item for item in predictions if item.get("group") == group]
        positives = [item for item in rows if int(item["my_label"]) == 1]
        tp = sum(1 for item in positives if int(item["predicted"]) == 1)
        result[group] = {
            "total": len(rows),
            "positives": len(positives),
            "tp": tp,
            "fn": len(positives) - tp,
            "recall": tp / len(positives) if positives else None,
        }
    return result


def estimate_random_zero_missed(
    predictions: list[dict],
    zero_counts: dict[str, int],
) -> dict[str, float | int | None]:
    """Estimate missed relevant tenders among zero-score DB rows.

    The FN rate is computed only on the sampled random zeros WITHOUT profile
    keywords and extrapolated to the zero-score tenders without profile
    keywords that are outside the evaluated sample.
    """
    group = compute_group_metrics(predictions)["zero_random"]
    zeros_in_sample = sum(
        1
        for item in predictions
        if item.get("group") == "zero_random"
    )
    zeros_in_db_without_keywords = int(zero_counts.get("without_keywords") or 0)
    zeros_outside = max(0, zeros_in_db_without_keywords - zeros_in_sample)
    fn_rate = (
        group["fn"] / group["positives"] if group["positives"] else None
    )
    estimated = fn_rate * zeros_outside if fn_rate is not None else None
    return {
        "positives_in_sample": group["positives"],
        "missed_in_sample": group["fn"],
        "fn_rate": fn_rate,
        "zeros_in_db_without_keywords": zeros_in_db_without_keywords,
        "zeros_in_sample_without_keywords": zeros_in_sample,
        "zeros_outside_sample": zeros_outside,
        "estimated_missed": estimated,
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


def baseline_score_for(
    db: Database,
    tender: Tender,
    row: dict[str, str],
) -> int | None:
    """Use the score stored in the DB, falling back to the CSV column."""
    analysis = db.get_analysis(tender.source, tender.external_id)
    if analysis is not None and not analysis.error:
        return analysis.score
    try:
        return int(row.get("ai_score", ""))
    except (TypeError, ValueError):
        return None


def zero_counts_in_db(
    db: Database,
    keywords: tuple[str, ...] | list[str],
) -> dict[str, int]:
    """Count zero-score DB rows, separating rows without profile keywords.

    Only error-free, already analyzed rows are counted, matching how the
    goldset was sampled.
    """
    rows = db.conn.execute(
        """
        SELECT external_id, title FROM tenders
        WHERE ai_error = ''
          AND analyzed_at IS NOT NULL
          AND ai_score IS NOT NULL
          AND ai_score = 0
        """
    ).fetchall()
    total = len(rows)
    without_keywords = sum(
        1
        for row in rows
        if not matches_profile(str(row["title"]), keywords)
    )
    return {"total": total, "without_keywords": without_keywords}


def predict(
    tender: Tender,
    analyzer: TenderAnalyzer,
    config: Config,
    threshold: int,
    *,
    apply_expiry: bool = False,
    include_detail: bool | None = None,
) -> tuple[int, int, str, str]:
    """Return (predicted, score, reason, error) for one tender.

    Status and expiry are ignored by default so the evaluation measures
    relevance. Negative keywords are still applied by ``prefilter``.
    """
    skip, reason = prefilter(
        tender,
        config,
        check_status=apply_expiry,
        check_expiry=apply_expiry,
    )
    if skip:
        return 0, 0, reason, ""
    use_detail = tender.detail_loaded if include_detail is None else include_detail
    analysis = analyzer.analyze(tender, include_detail=use_detail)
    predicted = int(not analysis.error and analysis.score >= threshold)
    return predicted, analysis.score, analysis.reason, analysis.error


def prefetch_details(
    source: GoszakupkiSource,
    db: Database,
    tenders: list[Tender],
) -> tuple[int, int]:
    """Download and store missing detail cards. Return (fetched, failed)."""
    fetched = 0
    failed = 0
    for tender in tenders:
        if tender.detail_loaded:
            continue
        try:
            source.fetch_detail(tender)
            db.save_detail(tender)
            fetched += 1
        except Exception as exc:
            failed += 1
            log.warning(
                "Не удалось загрузить детали %s: %s", tender.url, exc
            )
    return fetched, failed


def evaluate_tender(
    tender: Tender,
    analyzer: TenderAnalyzer,
    config: Config,
    threshold: int,
    *,
    apply_expiry: bool = False,
    details_mode: str = "auto",
    source: GoszakupkiSource | None = None,
    db: Database | None = None,
) -> tuple[int, int, str, str, bool]:
    """Evaluate one tender and optionally fetch its card like production.

    Returns (predicted, score, reason, error, detail_fetched).
    """
    include_detail = details_mode != "none" and tender.detail_loaded
    predicted, score, reason, error = predict(
        tender,
        analyzer,
        config,
        threshold,
        apply_expiry=apply_expiry,
        include_detail=include_detail,
    )

    fetched = False
    if (
        details_mode == "auto"
        and source is not None
        and db is not None
        and not error
        and not tender.detail_loaded
        and config.fetch_details
        and score >= config.ai_min_score
        and score >= config.detail_min_score
    ):
        try:
            source.fetch_detail(tender)
            db.save_detail(tender)
            fetched = True
            if config.ai_detail_recheck:
                predicted, score, reason, error = predict(
                    tender,
                    analyzer,
                    config,
                    threshold,
                    apply_expiry=apply_expiry,
                    include_detail=True,
                )
        except Exception as exc:
            log.warning("Не удалось загрузить детали %s: %s", tender.url, exc)

    return predicted, score, reason, error, fetched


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


def write_json_report(path: Path, payload: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return path


def build_json_payload(
    *,
    args: argparse.Namespace,
    config: Config,
    criteria_path: Path,
    criteria_hash: str,
    guardrails_version: str,
    details_mode: str,
    predictions: list[dict],
    missing: list[str],
    uncertain: int,
    threshold_metrics: dict[int, dict],
    selected_metrics: dict,
    group_metrics: dict[str, dict],
    zero_estimate: dict,
    details_fetched: int,
    details_failed: int,
) -> dict:
    false_negatives = [
        item
        for item in predictions
        if int(item["my_label"]) == 1 and int(item["predicted"]) == 0
    ]
    false_positives = [
        item
        for item in predictions
        if int(item["my_label"]) == 0 and int(item["predicted"]) == 1
    ]
    return {
        "generated_at": now_iso(),
        "csv": str(getattr(args, "csv", "")),
        "params": {
            "model": config.ollama_model,
            "criteria_path": str(criteria_path),
            "criteria_hash": criteria_hash,
            "guardrails_version": guardrails_version,
            "threshold": getattr(args, "threshold", None),
            "apply_expiry": bool(getattr(args, "apply_expiry", False)),
            "details_mode": details_mode,
            "fetch_details": bool(getattr(args, "fetch_details", False)),
            "no_details": bool(getattr(args, "no_details", False)),
            "limit": getattr(args, "limit", None),
            "source": getattr(args, "source", ""),
            "request_delay": config.request_delay,
            "detail_min_score": config.detail_min_score,
            "ai_detail_recheck": config.ai_detail_recheck,
        },
        "counts": {
            "evaluated": len(predictions),
            "uncertain": uncertain,
            "missing": len(missing),
            "details_fetched": details_fetched,
            "details_failed": details_failed,
        },
        "metrics": {
            "thresholds": {
                str(threshold): metrics
                for threshold, metrics in threshold_metrics.items()
            },
            "selected": selected_metrics,
            "groups": group_metrics,
            "random_zero_estimate": zero_estimate,
        },
        "false_negatives": false_negatives,
        "false_positives": false_positives,
        "missing_ids": missing,
    }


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


def _print_threshold_table(metrics: dict[int, dict], selected: int) -> None:
    print("\nПороги 5–8")
    print("Порог   TP   FP   FN   TN   Precision   Recall      F1")
    for threshold in THRESHOLDS:
        item = metrics[threshold]
        mark = "*" if threshold == selected else " "
        print(
            f"{threshold:>5}{mark} {item['tp']:>3}  {item['fp']:>3}  "
            f"{item['fn']:>3}  {item['tn']:>3}   "
            f"{item['precision']:>8.3f}  {item['recall']:>6.3f}  "
            f"{item['f1']:>6.3f}"
        )


def _print_group_recall(
    groups: dict[str, dict],
    zero_estimate: dict,
    threshold: int,
) -> None:
    print(f"\nRecall по группам (порог {threshold})")
    for group, label in GROUP_LABELS.items():
        item = groups[group]
        if not item["positives"]:
            value = "— (нет положительных)"
        else:
            value = f"{item['tp']}/{item['positives']} = {item['recall']:.3f}"
        print(f"  {label}: {value} (всего {item['total']})")

    if zero_estimate["fn_rate"] is None:
        print(
            "  Пропущено среди случайных нулей без профильных слов: "
            "— (нет положительных в выборке)"
        )
    else:
        print(
            "  Пропущено среди случайных нулей без профильных слов: "
            f"{zero_estimate['missed_in_sample']} из "
            f"{zero_estimate['positives_in_sample']} "
            f"(доля {zero_estimate['fn_rate']:.3f}), ориентировочно "
            f"~{zero_estimate['estimated_missed']:.0f} пропущено на базе "
            f"(нулей без профильных слов в БД: "
            f"{zero_estimate['zeros_in_db_without_keywords']})"
        )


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
        "--json",
        type=Path,
        default=None,
        help="сохранить метрики, параметры и FN/FP в JSON",
    )
    parser.add_argument(
        "--apply-expiry",
        action="store_true",
        help="учитывать статус и истёкший срок подачи как в рабочем пайплайне",
    )
    details = parser.add_mutually_exclusive_group()
    details.add_argument(
        "--fetch-details",
        action="store_true",
        help="докачать карточки всех тендеров goldset с detail_loaded=false",
    )
    details.add_argument(
        "--no-details",
        action="store_true",
        help="оценивать только по данным листинга",
    )
    return parser


def _details_mode(args: argparse.Namespace) -> str:
    if args.no_details:
        return "none"
    if args.fetch_details:
        return "fetch"
    return "auto"


def _run(args: argparse.Namespace, config: Config, threshold: int) -> int:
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
    uncertain = count_uncertain(rows)

    if label_errors:
        print("Ошибки разметки:", file=sys.stderr)
        for error in label_errors:
            print(f"  {error}", file=sys.stderr)
        return 2
    if not labeled:
        print(
            "В CSV нет заполненных my_label (0/1). "
            f"Отмечено «?»: {uncertain}. Заполните 0/1 и повторите.",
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
    http: HttpClient | None = None
    try:
        ollama = OllamaClient(config)
        try:
            ollama.check_model()
        except OllamaError as exc:
            print(f"Ollama недоступна: {exc}", file=sys.stderr)
            return 1

        analyzer = TenderAnalyzer(ollama, config, criteria)
        details_mode = _details_mode(args)
        print(
            f"Goldset: {len(labeled)} размеченных строк (0/1), "
            f"«?»: {uncertain}, модель {config.ollama_model}, "
            f"порог {threshold}/10",
            flush=True,
        )
        print(f"Критерии: {criteria_path}", flush=True)
        print(f"База: {db_path}", flush=True)
        print(f"Детали: {DETAILS_MODES[details_mode]}", flush=True)
        if not args.apply_expiry:
            print(
                "Статус и истёкший срок подачи игнорируются "
                "(оценка по релевантности); негативные слова применяются.",
                flush=True,
            )

        need_source = details_mode == "fetch" or (
            details_mode == "auto" and config.fetch_details
        )
        source: GoszakupkiSource | None = None
        if need_source:
            http = HttpClient(
                base_url=config.base_url,
                timeout=config.request_timeout,
                retries=config.max_retries,
                delay=config.request_delay,
            )
            source = GoszakupkiSource(http, config)

        resolved: list[tuple[dict[str, str], int, Tender]] = []
        missing: list[str] = []
        for row, label in labeled:
            external_id = row.get("id", "")
            tender = find_tender(db, args.source, external_id)
            if tender is None:
                missing.append(external_id)
                print(
                    f"{external_id}: нет в базе, пропуск",
                    file=sys.stderr,
                )
                continue
            resolved.append((row, label, tender))

        details_fetched = 0
        details_failed = 0
        if details_mode == "fetch" and source is not None:
            print(
                f"Докачиваю карточки: {sum(1 for _, _, t in resolved if not t.detail_loaded)}",
                flush=True,
            )
            details_fetched, details_failed = prefetch_details(
                source,
                db,
                [tender for _, _, tender in resolved],
            )

        predictions: list[dict] = []
        keywords = profile_keywords(config)
        for index, (row, label, tender) in enumerate(resolved, start=1):
            baseline_score = baseline_score_for(db, tender, row)
            predicted, score, reason, error, fetched = evaluate_tender(
                tender,
                analyzer,
                config,
                threshold,
                apply_expiry=args.apply_expiry,
                details_mode=details_mode,
                source=source,
                db=db,
            )
            if fetched:
                details_fetched += 1
            predictions.append(
                {
                    "id": tender.external_id,
                    "title": row.get("title") or tender.title,
                    "my_label": label,
                    "ai_score": score,
                    "predicted": predicted,
                    "reason": reason,
                    "error": error,
                    "baseline_score": baseline_score,
                    "group": classify_group(
                        baseline_score,
                        row.get("title") or tender.title,
                        keywords,
                    ),
                }
            )
            print(
                f"[{index}/{len(resolved)}] {tender.external_id}: "
                f"{score}/10 -> {predicted}, my_label={label}",
                file=sys.stderr,
            )

        threshold_metrics = compute_threshold_metrics(predictions)
        selected_metrics = compute_selected_metrics(predictions)
        groups = compute_group_metrics(predictions)
        zero_estimate = estimate_random_zero_missed(
            predictions,
            zero_counts_in_db(db, keywords),
        )

        print("\nРезультат")
        print("=" * 64)
        print(
            f"Оценено: {len(predictions)} · «?»: {uncertain} · "
            f"нет в базе: {len(missing)}"
        )
        _print_threshold_table(threshold_metrics, threshold)
        if threshold not in THRESHOLDS:
            print(
                f"\nВыбранный порог {threshold}: "
                f"TP={selected_metrics['tp']} FP={selected_metrics['fp']} "
                f"FN={selected_metrics['fn']} TN={selected_metrics['tn']} · "
                f"P={selected_metrics['precision']:.3f} "
                f"R={selected_metrics['recall']:.3f} "
                f"F1={selected_metrics['f1']:.3f}"
            )
        _print_group_recall(groups, zero_estimate, threshold)
        print(f"\nДокачано карточек: {details_fetched}")
        if details_failed:
            print(f"Ошибок загрузки карточек: {details_failed}")
        if missing:
            print(f"Пропущено (нет в базе): {len(missing)} — {', '.join(missing)}")

        false_negatives = [
            item
            for item in predictions
            if int(item["my_label"]) == 1 and int(item["predicted"]) == 0
        ]
        false_positives = [
            item
            for item in predictions
            if int(item["my_label"]) == 0 and int(item["predicted"]) == 1
        ]
        _print_group(
            "Ложные отрицания (подходит, но пропущен)",
            false_negatives,
        )
        _print_group(
            "Ложные срабатывания (не подходит, но взят)",
            false_positives,
        )

        errors = [item for item in predictions if item["error"]]
        if errors:
            print(f"\nОшибки AI: {len(errors)}")

        if args.out:
            path = write_predictions(args.out, predictions)
            print(f"\nПредсказания: {path}")

        if args.json:
            payload = build_json_payload(
                args=args,
                config=config,
                criteria_path=criteria_path,
                criteria_hash=analyzer.criteria_hash,
                guardrails_version=GUARDRAILS_VERSION,
                details_mode=details_mode,
                predictions=predictions,
                missing=missing,
                uncertain=uncertain,
                threshold_metrics=threshold_metrics,
                selected_metrics=selected_metrics,
                group_metrics=groups,
                zero_estimate=zero_estimate,
                details_fetched=details_fetched,
                details_failed=details_failed,
            )
            path = write_json_report(args.json, payload)
            print(f"JSON: {path}")
        return 0
    finally:
        if http is not None:
            http.close()
        db.close()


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
    args.threshold = threshold

    lock = SingleInstanceLock(config.data_dir / "bot.lock")
    if not lock.acquire():
        pid = lock.holder_pid() or "?"
        print(
            f"Бот уже запущен (PID {pid}). "
            "Дождитесь завершения планового запуска и повторите оценку."
        )
        return 2
    try:
        return _run(args, config, threshold)
    finally:
        lock.release()


if __name__ == "__main__":
    raise SystemExit(main())
