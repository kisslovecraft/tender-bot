"""HTML digest for Telegram: when to send reports/latest.html and how to caption it.

The digest is self-contained HTML (reports/latest.html) sent as a document after
each cycle. Rules:

- ``always``: send after every cycle that produces a report.
- ``changes`` (default): send when the report content changed since the last
  digest, plus at least once per day in the morning (from 08:00) regardless.
- ``daily``: send at most once per day.
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import date, datetime, time
from pathlib import Path

from .textutils import parse_date, truncate

log = logging.getLogger(__name__)

MORNING_HOUR = 8
URGENT_DAYS = 3


def report_fingerprint(path: Path) -> str:
    """Stable content hash of the report data (JSON).

    The JSON report contains only tender data and has no generated timestamps,
    funnel counters or ``НОВЫЙ``/``СРОЧНО`` badges. ``last_seen_at`` is scan
    metadata that changes on every cycle, so it is excluded: otherwise the
    digest would be sent every time even when the tender list is unchanged.
    """
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, list):
        normalized = [
            {key: value for key, value in item.items() if key != "last_seen_at"}
            if isinstance(item, dict)
            else item
            for item in data
        ]
    else:
        normalized = data
    payload = json.dumps(
        normalized,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _parse_sent_at(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value).date()
    except (TypeError, ValueError):
        return None


def should_send_digest(
    *,
    mode: str,
    last_sent_at: str | None,
    last_morning_at: str | None,
    last_hash: str | None,
    current_hash: str,
    now: datetime | None = None,
) -> tuple[bool, str]:
    """Decide whether to send the digest. Returns (send, reason).

    ``changes`` sends on any content change and additionally guarantees one
    morning delivery per day (from 08:00), even if a change-triggered report
    was already sent earlier that night.
    """
    now = now or datetime.now()
    if mode == "always":
        return True, "always"
    sent_date = _parse_sent_at(last_sent_at)
    if mode == "daily":
        if sent_date is None or sent_date < now.date():
            return True, "ежедневная отправка"
        return False, "сегодня уже отправлено"
    # mode == "changes"
    if last_hash != current_hash:
        return True, "отчёт изменился"
    morning_date = _parse_sent_at(last_morning_at)
    if morning_date is not None and morning_date >= now.date():
        return False, "без изменений"
    if now.time() >= time(MORNING_HOUR):
        return True, "ежедневная отправка (утро)"
    return False, "изменений нет, ежедневная отправка ещё не наступила"


def count_urgent(
    results: list,
    *,
    urgent_days: int = URGENT_DAYS,
    today: date | None = None,
) -> int:
    """Count results with a deadline within urgent_days from today."""
    today = today or date.today()
    count = 0
    for result in results:
        parsed = parse_date(getattr(result.tender, "deadline", ""))
        if parsed is None:
            continue
        days = (parsed - today).days
        if 0 <= days <= urgent_days:
            count += 1
    return count


def build_digest_caption(stats: dict, results: list, urgent_count: int | None = None) -> str:
    """2-3 line caption for the digest document."""
    results_count = int(stats.get("results") or 0)
    # Count only tenders that are actually in the digest and marked new.
    new_count = sum(1 for result in results if getattr(result, "is_new", False))
    skipped = int(stats.get("skipped") or 0)
    telegram_sent = int(stats.get("telegram_sent") or 0)
    if urgent_count is None:
        urgent_count = count_urgent(results)

    lines = [
        f"📋 <b>{results_count}</b> подходящих тендеров — из них новых: {new_count}",
        f"⏳ Срочных (до {URGENT_DAYS} дн.): {urgent_count} · "
        f"📨 немедленных уведомлений: {telegram_sent}",
        f"Отсеяно без ИИ: {skipped} (очевидно неподходящие, не теряются) — "
        "подробности в файле.",
    ]
    return "\n".join(lines)


def build_topic_caption(
    label: str,
    results: list,
    urgent_count: int | None = None,
) -> str:
    """Short per-topic caption for a topic digest document."""
    if urgent_count is None:
        urgent_count = count_urgent(results)
    new_count = sum(1 for result in results if getattr(result, "is_new", False))
    return "\n".join(
        [
            f"{label}: <b>{len(results)}</b> подходящих тендеров — новых: {new_count}",
            f"⏳ Срочных (до {URGENT_DAYS} дн.): {urgent_count}",
        ]
    )


def trim_caption(caption: str, limit: int = 1024) -> str:
    text = (caption or "").strip()
    if len(text) <= limit:
        return text
    return truncate(text, limit)
