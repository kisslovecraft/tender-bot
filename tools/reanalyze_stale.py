"""Re-analyze stored tenders whose analysis is stale.

The normal cycle re-analyzes only tenders it collected in the current window.
After a criteria / guardrails / model change, active tenders that are no longer
collected keep their old scores. This tool finds such tenders (and analyses
without the AI topic) and runs the production analyzer over them, including the
detail fetch and recheck that the normal cycle performs for promising tenders.

Examples:
    python tools\\reanalyze_stale.py --dry-run
    python tools\\reanalyze_stale.py --region Витеб
    python tools\\reanalyze_stale.py --min-score 3
    python tools\\reanalyze_stale.py --include-expired --limit 500
"""

from __future__ import annotations

import argparse
import logging
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tender_bot.ai.analyzer import GUARDRAILS_VERSION, TenderAnalyzer, prefilter  # noqa: E402
from tender_bot.ai.errors import LocalAIError  # noqa: E402
from tender_bot.ai.local import wait_for_llm  # noqa: E402
from tender_bot.config import Config  # noqa: E402
from tender_bot.lock import SingleInstanceLock  # noqa: E402
from tender_bot.models import Analysis, Tender  # noqa: E402
from tender_bot.service import TenderBotService  # noqa: E402
from tender_bot.textutils import is_expired, now_iso  # noqa: E402

log = logging.getLogger("reanalyze_stale")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Повторно оценить сохранённые тендеры с устаревшим анализом."
    )
    parser.add_argument(
        "--region",
        default="",
        help="Только тендеры, в регионе которых есть эта подстрока (без учёта регистра).",
    )
    parser.add_argument(
        "--min-score",
        type=int,
        default=None,
        help="Только тендеры со старой оценкой не ниже указанной.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="Максимум тендеров за прогон (0 — без ограничения).",
    )
    parser.add_argument(
        "--include-expired",
        action="store_true",
        help="Включать тендеры с истёкшим сроком подачи.",
    )
    parser.add_argument(
        "--no-details",
        action="store_true",
        help="Не загружать карточки и не делать повторный анализ с деталями.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Только показать, сколько тендеров будет обработано.",
    )
    return parser


def select_stale(
    service: TenderBotService,
    *,
    include_expired: bool,
    region: str,
    min_score: int | None,
) -> list[Tender]:
    analyzer = TenderAnalyzer(
        service.llm, service.config, service.config.criteria_text
    )
    criteria_hash = analyzer.criteria_hash
    rows = service.db.conn.execute(
        "SELECT * FROM tenders WHERE analyzed_at IS NOT NULL "
        "AND (ai_criteria_hash != ? OR ai_guardrails_version != ? OR ai_topic = '' "
        "OR ai_category IN ('railway', 'construction', 'equipment')) "
        "ORDER BY ai_score DESC, deadline",
        (criteria_hash, GUARDRAILS_VERSION),
    ).fetchall()
    selected: list[Tender] = []
    needle = region.strip().lower()
    for row in rows:
        tender = service.db._row_to_tender(row)
        if not include_expired and is_expired(tender):
            continue
        if needle and needle not in (tender.region or "").lower():
            continue
        if min_score is not None and (row["ai_score"] or 0) < min_score:
            continue
        selected.append(tender)
    return selected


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
    service = TenderBotService(config)
    service.db.init()
    tenders = select_stale(
        service,
        include_expired=args.include_expired,
        region=args.region,
        min_score=args.min_score,
    )
    if args.limit > 0:
        tenders = tenders[: args.limit]

    print(f"Устаревших активных тендеров к обработке: {len(tenders)}")
    if args.dry_run or not tenders:
        return 0

    analyzer = TenderAnalyzer(service.llm, config, config.criteria_text)
    criteria_hash = analyzer.criteria_hash
    service.analyzer = analyzer

    analyzed = 0
    prefiltered = 0
    rechecked = 0
    errors = 0
    changed = 0
    started = time.monotonic()

    lifecycle = service.llm_lifecycle
    try:
        if lifecycle is not None:
            lifecycle.ensure_running(service.llm)
        wait_for_llm(
            service.llm,
            timeout=config.ai_wait_seconds,
            interval=config.ai_wait_interval,
        )
        for index, tender in enumerate(tenders, 1):
            old_score = service.db.conn.execute(
                "SELECT ai_score FROM tenders WHERE source = ? AND external_id = ?",
                (tender.source, tender.external_id),
            ).fetchone()
            old = old_score["ai_score"] if old_score else None

            skip, reason = prefilter(tender, config)
            if skip:
                analysis = Analysis(
                    score=0,
                    relevant=False,
                    category="Предфильтр",
                    reason=reason,
                    model="prefilter",
                    criteria_hash=criteria_hash,
                    guardrails_version=GUARDRAILS_VERSION,
                    analyzed_at=now_iso(),
                )
                service.db.save_analysis(tender, analysis)
                prefiltered += 1
            else:
                analysis = analyzer.analyze(tender, include_detail=tender.detail_loaded)
                service.db.save_analysis(tender, analysis)
                analyzed += 1
                if analysis.error:
                    errors += 1
                elif (
                    not args.no_details
                    and config.fetch_details
                    and analysis.score >= config.detail_min_score
                    and not tender.detail_loaded
                ):
                    try:
                        enriched = service.source.fetch_detail(tender)
                        service.db.save_detail(enriched)
                        tender = enriched
                        analysis = analyzer.analyze(tender, include_detail=True)
                        service.db.save_analysis(tender, analysis)
                        tender.detail_rechecked = True
                        service.db.save_detail(tender)
                        rechecked += 1
                    except Exception as exc:  # noqa: BLE001 - best effort
                        log.warning(
                            "Не удалось загрузить детали %s: %s", tender.number, exc
                        )
            if old != analysis.score:
                changed += 1

            if index % 25 == 0 or index == len(tenders):
                elapsed = time.monotonic() - started
                log.info(
                    "[%d/%d] ИИ=%d предфильтр=%d детали=%d ошибок=%d "
                    "изменилось=%d %.1f мин",
                    index,
                    len(tenders),
                    analyzed,
                    prefiltered,
                    rechecked,
                    errors,
                    changed,
                    elapsed / 60,
                )
    except LocalAIError as exc:
        log.error("Локальная модель недоступна: %s", exc)
        return 1
    finally:
        if lifecycle is not None:
            lifecycle.stop()

    print(
        f"Готово: обработано {len(tenders)}, ИИ {analyzed}, "
        f"предфильтр {prefiltered}, с деталями {rechecked}, "
        f"ошибок {errors}, изменили оценку {changed}, "
        f"за {time.monotonic() - started:.0f} с"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
