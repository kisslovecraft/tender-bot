from __future__ import annotations

import html
import json
import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable

from .config import Config
from .db import Database

log = logging.getLogger(__name__)

ALERT_PREFIX = "alert:"
LAST_SUCCESS_KEY = "last_success_at"
HEARTBEAT_WARNED_KEY = "heartbeat_warned_for"


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def _int_or_none(value: str | None) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


@dataclass
class HealthStatus:
    last_success_at: str = ""
    age_hours: float | None = None
    stale: bool = False
    last_collected: int | None = None
    last_pages: int | None = None
    last_listing_total: int | None = None
    last_listing_collected: int | None = None
    last_ai_analyzed: int | None = None
    last_ai_failed: int | None = None
    active_incidents: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "last_success_at": self.last_success_at,
            "age_hours": round(self.age_hours, 2) if self.age_hours is not None else None,
            "stale": self.stale,
            "last_collected": self.last_collected,
            "last_pages": self.last_pages,
            "last_listing_total": self.last_listing_total,
            "last_listing_collected": self.last_listing_collected,
            "last_ai_analyzed": self.last_ai_analyzed,
            "last_ai_failed": self.last_ai_failed,
            "active_incidents": self.active_incidents,
        }


class HealthMonitor:
    """Tracks cycle health and sends each Telegram alert at most once per incident."""

    def __init__(
        self,
        db: Database,
        config: Config,
        notifier=None,
        now_fn: Callable[[], datetime] | None = None,
    ):
        self.db = db
        self.config = config
        self.notifier = notifier
        self._now_fn = now_fn or datetime.now

    def _now(self) -> datetime:
        return self._now_fn()

    def _send(self, text: str) -> bool:
        if self.notifier is None:
            log.info("Telegram отключен, алерт не отправлен: %s", text[:200])
            return False
        try:
            thread = getattr(self.config, "telegram_alert_thread_id", 0) or 0
            if thread > 0:
                self.notifier.send_message(text, message_thread_id=thread)
            else:
                self.notifier.send_message(text)
            return True
        except Exception as exc:
            log.error("Не удалось отправить алерт в Telegram: %s", exc)
            return False

    def alert_once(self, key: str, text: str) -> bool:
        state_key = ALERT_PREFIX + key
        if self.db.get_state(state_key):
            log.debug("Инцидент %s уже отмечен, повторный алерт не нужен", key)
            return False
        if not self._send(text):
            return False
        self.db.set_state(state_key, self._now().isoformat(timespec="seconds"))
        log.warning("Отправлен алерт по инциденту: %s", key)
        return True

    def resolve(self, key: str) -> None:
        self.db.delete_state(ALERT_PREFIX + key)

    def active_incidents(self) -> list[str]:
        return sorted(
            name[len(ALERT_PREFIX) :]
            for name in self.db.get_states(ALERT_PREFIX)
        )

    def check_heartbeat(self, now: datetime | None = None) -> bool:
        raw = self.db.get_state(LAST_SUCCESS_KEY)
        last = _parse_iso(raw)
        if last is None:
            return False
        now = now or self._now()
        age = now - last
        if age <= timedelta(hours=self.config.heartbeat_stale_hours):
            return False
        if self.db.get_state(HEARTBEAT_WARNED_KEY) == raw:
            return False
        hours = age.total_seconds() / 3600
        text = (
            "⚠️ <b>Heartbeat</b>: нет успешного цикла дольше "
            f"{self.config.heartbeat_stale_hours} ч.\n"
            f"Последний успешный цикл: {last:%d.%m.%Y %H:%M} ({hours:.1f} ч назад).\n"
            "Проверьте планировщик, локальную модель и логи."
        )
        if self._send(text):
            self.db.set_state(HEARTBEAT_WARNED_KEY, raw)
            log.warning("Отправлено предупреждение heartbeat: %.1f ч без успешного цикла", hours)
            return True
        return False

    def record_success(
        self,
        *,
        collected: int,
        pages: int,
        listing_total: int | None,
        listing_collected: int | None = None,
        analyzed: int,
        failed: int,
        now: datetime | None = None,
    ) -> None:
        now = now or self._now()
        timestamp = now.isoformat(timespec="seconds")
        self.db.set_state(LAST_SUCCESS_KEY, timestamp)
        self.db.set_state("last_collected", str(collected))
        self.db.set_state("last_pages", str(pages))
        if listing_total is None:
            self.db.delete_state("last_listing_total")
        else:
            self.db.set_state("last_listing_total", str(listing_total))
        if listing_collected is None:
            self.db.delete_state("last_listing_collected")
        else:
            self.db.set_state("last_listing_collected", str(listing_collected))
        self.db.set_state("last_ai_analyzed", str(analyzed))
        self.db.set_state("last_ai_failed", str(failed))
        self.db.delete_state(HEARTBEAT_WARNED_KEY)
        if collected > 0:
            self.db.set_state("baseline_collected", str(collected))
            self.db.set_state("baseline_pages", str(pages))
            self.db.set_state("baseline_at", timestamp)

    def check_zero_tenders(
        self,
        collected: int,
        listing_total: int | None = None,
        today: date | None = None,
    ) -> bool:
        if collected > 0:
            self.resolve("zero_tenders")
            return False
        today = today or date.today()
        if self.config.zero_tenders_weekdays_only and today.weekday() >= 5:
            log.info("Собрано 0 тендеров в выходной день, алерт не отправляю")
            return False
        if listing_total == 0:
            log.info("Сайт сообщает 0 тендеров, алерт не отправляю")
            return False
        baseline = _int_or_none(self.db.get_state("baseline_collected"))
        baseline_text = str(baseline) if baseline is not None else "нет данных"
        total_text = (
            f"\nСайт сообщает всего: {listing_total}." if listing_total is not None else ""
        )
        text = (
            "⚠️ <b>0 тендеров за цикл</b>\n"
            f"Дата: {today:%d.%m.%Y}. Предыдущий обычный сбор: {baseline_text}."
            f"{total_text}\n"
            "Проверьте доступность сайта и парсер листинга."
        )
        return self.alert_once("zero_tenders", text)

    def check_ai_errors(self, analyzed: int, failed: int) -> bool:
        if analyzed <= 0:
            return False
        rate = failed / analyzed
        if failed == 0 or rate <= self.config.ai_error_alert_rate:
            self.resolve("ai_errors")
            return False
        if analyzed < self.config.ai_error_alert_min_sample:
            log.info(
                "Доля ошибок ИИ %.1f%%, но выборка %d < %d — алерт не отправляю",
                rate * 100,
                analyzed,
                self.config.ai_error_alert_min_sample,
            )
            return False
        text = (
            "⚠️ <b>Много ошибок ИИ</b>\n"
            f"Ошибок: {failed} из {analyzed} ({rate * 100:.1f}%).\n"
            f"Порог: {self.config.ai_error_alert_rate * 100:.0f}%.\n"
            "Проверьте локальную модель и лог."
        )
        return self.alert_once("ai_errors", text)

    def check_collection_drop(
        self,
        collected: int,
        pages: int,
        listing_total: int | None = None,
        *,
        listing_collected: int | None = None,
        truncated: bool = False,
    ) -> bool:
        if collected <= 0:
            return False
        baseline = _int_or_none(self.db.get_state("baseline_collected")) or 0
        baseline_pages = _int_or_none(self.db.get_state("baseline_pages")) or 0
        ratio = self.config.listing_drop_ratio
        min_baseline = self.config.listing_drop_min_baseline
        reasons: list[str] = []
        if baseline >= min_baseline and collected < baseline * ratio:
            reasons.append(f"собрано {collected} против {baseline} в прошлый раз")
        if baseline_pages >= 5 and pages < baseline_pages * ratio:
            reasons.append(f"страниц {pages} против {baseline_pages} в прошлый раз")
        comparison_collected = (
            collected if listing_collected is None else listing_collected
        )
        if truncated:
            log.info(
                "Сбор урезан лимитом страниц, сравнение с total сайта не выполняется"
            )
        elif (
            listing_total is not None
            and listing_total >= min_baseline
            and comparison_collected < listing_total * ratio
        ):
            reasons.append(
                f"сайт сообщает {listing_total}, собрано {comparison_collected}"
            )
        if not reasons:
            self.resolve("listing_drop")
            return False
        text = (
            "⚠️ <b>Подозрительно мало данных</b>\n"
            + "\n".join(f"• {html.escape(reason)}" for reason in reasons)
            + "\nПроверьте пагинацию и доступность сайта."
        )
        return self.alert_once("listing_drop", text)

    def status(self, now: datetime | None = None) -> HealthStatus:
        now = now or self._now()
        last_raw = self.db.get_state(LAST_SUCCESS_KEY)
        last = _parse_iso(last_raw)
        age_hours = None
        if last is not None:
            age_hours = (now - last).total_seconds() / 3600
        return HealthStatus(
            last_success_at=last_raw or "",
            age_hours=age_hours,
            stale=(
                age_hours is not None
                and age_hours > self.config.heartbeat_stale_hours
            ),
            last_collected=_int_or_none(self.db.get_state("last_collected")),
            last_pages=_int_or_none(self.db.get_state("last_pages")),
            last_listing_total=_int_or_none(self.db.get_state("last_listing_total")),
            last_listing_collected=_int_or_none(
                self.db.get_state("last_listing_collected")
            ),
            last_ai_analyzed=_int_or_none(self.db.get_state("last_ai_analyzed")),
            last_ai_failed=_int_or_none(self.db.get_state("last_ai_failed")),
            active_incidents=self.active_incidents(),
        )

    def write_status(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(self.status().as_dict(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return path


def format_status(status: HealthStatus, config: Config, status_path: Path | None = None) -> str:
    lines = ["Состояние tender_bot", "=" * 64]
    if status.last_success_at:
        last = _parse_iso(status.last_success_at)
        when = last.strftime("%d.%m.%Y %H:%M") if last else status.last_success_at
        age = f"{status.age_hours:.1f} ч назад" if status.age_hours is not None else ""
        state = "ПРОСРОЧЕН" if status.stale else "OK"
        lines.append(f"Последний успешный цикл: {when} ({age}) — {state}")
    else:
        lines.append("Последний успешный цикл: нет данных")

    if status.last_collected is not None:
        listing_collected = (
            f", собрано по запросу: {status.last_listing_collected}"
            if status.last_listing_collected is not None
            else ""
        )
        lines.append(
            f"Последний сбор: {status.last_collected} тендеров, "
            f"{status.last_pages if status.last_pages is not None else '?'} страниц, "
            f"сайт сообщил: {status.last_listing_total if status.last_listing_total is not None else '?'}"
            f"{listing_collected}"
        )
    if status.last_ai_analyzed is not None:
        analyzed = status.last_ai_analyzed
        failed = status.last_ai_failed or 0
        rate = (failed / analyzed * 100) if analyzed else 0.0
        lines.append(f"Последний анализ ИИ: {analyzed}, ошибок: {failed} ({rate:.1f}%)")
    incidents = ", ".join(status.active_incidents) if status.active_incidents else "нет"
    lines.append(f"Активные инциденты: {incidents}")
    lines.append(f"Порог heartbeat: {config.heartbeat_stale_hours} ч")
    if status_path is not None:
        lines.append(f"Файл статуса: {status_path}")
    return "\n".join(lines)
