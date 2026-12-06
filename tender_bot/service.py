from __future__ import annotations

import html
import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from .ai.analyzer import GUARDRAILS_VERSION, TenderAnalyzer, prefilter
from .ai.errors import LocalAIError
from .ai.local import create_client, create_lifecycle, wait_for_llm
from .config import Config
from .db import Database
from .digest import (
    MORNING_HOUR,
    build_digest_caption,
    build_topic_caption,
    count_urgent,
    report_fingerprint,
    should_send_digest,
)
from .health import HealthMonitor
from .http import HttpClient
from .lock import SingleInstanceLock, wait_for_lock
from .models import Analysis, Tender, TenderResult
from .report import (
    ReportPaths,
    build_reports,
    funnel_lines as _report_funnel_lines,
    open_report,
    write_topic_report,
)
from .topics import (
    TOPIC_CONSTRUCTION,
    TOPIC_EQUIPMENT,
    TOPIC_ORDER,
    TOPIC_RAILWAY,
    assign_topic,
    region_allowed,
    topic_label,
)
from .sources.goszakupki import GoszakupkiSource
from .sources.icetrade import IceTradeError, IceTradeSource
from .sources.icetrade import SOURCE_NAME as ICE_SOURCE_NAME
from .telegram import TelegramError, TelegramNotifier
from .textutils import is_expired, now_iso, parse_date, plural_ru

log = logging.getLogger(__name__)

SOURCE_NAME = "goszakupki"


@dataclass
class RunStats:
    date_from: str = ""
    date_to: str = ""
    collected: int = 0
    known: int = 0
    new_count: int = 0
    candidates: int = 0
    analyzed: int = 0
    analyzed_first: int = 0
    analyzed_first_new: int = 0
    analyzed_first_known: int = 0
    reanalyzed: int = 0
    rechecks: int = 0
    skipped: int = 0
    skipped_status: int = 0
    skipped_expired: int = 0
    skipped_negative: int = 0
    skipped_other: int = 0
    skipped_new: int = 0
    skipped_repeat: int = 0
    deferred: int = 0
    deferred_new: int = 0
    deferred_repeat: int = 0
    skipped_items: list[dict[str, str]] = field(default_factory=list)
    failed: int = 0
    results: int = 0
    telegram_sent: int = 0
    duration_sec: float = 0.0
    model: str = ""
    errors: list[dict[str, str]] = field(default_factory=list)
    report_paths: ReportPaths | None = None
    skipped_reason: str = ""

    def as_report_dict(self) -> dict[str, Any]:
        return {
            "date_from": self.date_from,
            "date_to": self.date_to,
            "collected": self.collected,
            "known": self.known,
            "new_count": self.new_count,
            "candidates": self.candidates,
            "analyzed": self.analyzed,
            "analyzed_first": self.analyzed_first,
            "analyzed_first_new": self.analyzed_first_new,
            "analyzed_first_known": self.analyzed_first_known,
            "reanalyzed": self.reanalyzed,
            "rechecks": self.rechecks,
            "skipped": self.skipped,
            "skipped_status": self.skipped_status,
            "skipped_expired": self.skipped_expired,
            "skipped_negative": self.skipped_negative,
            "skipped_other": self.skipped_other,
            "skipped_new": self.skipped_new,
            "skipped_repeat": self.skipped_repeat,
            "deferred": self.deferred,
            "deferred_new": self.deferred_new,
            "deferred_repeat": self.deferred_repeat,
            "skipped_items": self.skipped_items,
            "failed": self.failed,
            "results": self.results,
            "telegram_sent": self.telegram_sent,
            "duration_sec": self.duration_sec,
            "model": self.model,
            "errors": self.errors,
            "skipped_reason": self.skipped_reason,
        }


def skip_reason_kind(reason: str) -> str:
    """Classify a prefilter skip reason for the funnel counters."""
    if reason.startswith("статус"):
        return "status"
    if reason.startswith("срок подачи"):
        return "expired"
    if reason.startswith("исключено предфильтром"):
        return "negative"
    return "other"


def funnel_lines(stats: RunStats) -> list[str]:
    """Human-readable cycle summary shared with the HTML report."""
    return _report_funnel_lines(stats.as_report_dict())


def _split_message(text: str, limit: int = 3800) -> list[str]:
    """Split a Telegram message into safe chunks on line boundaries.

    The Bot API rejects messages longer than 4096 characters. Breaking at
    newlines keeps the HTML tags (which are per line) balanced; a single
    over-long line is hard-split as a last resort.
    """
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    current = ""
    for line in text.splitlines(keepends=True):
        if len(line) > limit:
            if current:
                chunks.append(current)
                current = ""
            while len(line) > limit:
                chunks.append(line[:limit])
                line = line[limit:]
            current = line
            continue
        if len(current) + len(line) > limit:
            chunks.append(current)
            current = line
        else:
            current += line
    if current:
        chunks.append(current)
    return chunks


def _score_sort_key(result: TenderResult):
    """Order by evaluation score (highest first); closest deadline breaks ties."""
    parsed = parse_date(result.tender.deadline)
    return (-result.analysis.score, parsed is None, parsed or date.max)


class TenderBotService:
    def __init__(self, config: Config):
        self.config = config
        config.validate()
        self.db = Database(config.db_path)
        self.http = HttpClient(
            base_url=config.base_url,
            timeout=config.request_timeout,
            retries=config.max_retries,
            delay=config.request_delay,
        )
        self.source = GoszakupkiSource(self.http, config)
        self._icetrade_init_error = ""
        if config.icetrade_enabled:
            try:
                self.ice = IceTradeSource(config, db=self.db)
            except Exception as exc:
                self.ice = None
                self._icetrade_init_error = str(exc)
                log.error("icetrade: источник отключен из-за ошибки инициализации: %s", exc)
        else:
            self.ice = None
        self.llm = create_client(config)
        self.llm_lifecycle = create_lifecycle(config)
        self.notifier = (
            TelegramNotifier(config.telegram_bot_token, config.telegram_chat_id)
            if config.telegram_enabled
            else None
        )
        self.health = HealthMonitor(self.db, self.config, self.notifier)
        self.analyzer: TenderAnalyzer | None = None
        self._stop = threading.Event()

    def check(self) -> bool:
        ok = True
        print(f"Проект: {self.config.root}")
        print(f"База данных: {self.config.db_path}")

        self.db.init()
        stats = self.db.get_stats()
        print(
            "БД: всего {total}, проанализировано {analyzed}, "
            "с высоким баллом {high_score}, отправлено {notified}".format(**stats)
        )

        lifecycle = getattr(self, "llm_lifecycle", None)
        try:
            if lifecycle is not None:
                lifecycle.ensure_running(self.llm)
            self.llm.check_model()
            print(f"ИИ: OK, бэкенд {self.config.ai_backend}, модель {self.config.ai_model_name}")
        except LocalAIError as exc:
            print(f"ИИ: ОШИБКА — {exc}")
            ok = False
        finally:
            if lifecycle is not None:
                lifecycle.stop()

        try:
            access = self.source.check_access()
            print(
                f"goszakupki.by: OK, регион {self.config.region_name}: "
                f"{access.get('total', 0)} тендеров"
            )
            if access.get("detail_ok"):
                print("goszakupki.by: карточка тендера читается")
            elif access.get("detail_error"):
                print(f"goszakupki.by: карточка тендера — ошибка: {access['detail_error']}")
                ok = False
        except Exception as exc:
            print(f"goszakupki.by: ОШИБКА — {exc}")
            ok = False

        if self.notifier is not None:
            try:
                me = self.notifier.get_me()
                username = me.get("username") or me.get("first_name") or "bot"
                print(f"Telegram: OK, @{username}")
            except TelegramError as exc:
                print(f"Telegram: ОШИБКА — {exc}")
                ok = False
        else:
            print("Telegram: отключен")

        print("Проверка завершена: " + ("OK" if ok else "есть ошибки"))
        return ok

    def _will_recheck(self, tender: Tender, analysis: Analysis) -> bool:
        if not self.config.ai_detail_recheck or tender.detail_rechecked:
            return False
        if tender.detail_loaded:
            return True
        return (
            self.config.fetch_details
            and analysis.score >= self.config.detail_min_score
        )

    def _load_suitable_results(
        self, *, new_ids: set[str], min_score: int
    ) -> list[TenderResult]:
        """Load all active suitable tenders from the DB, not just this window.

        The collection window can change between cycles: a tender may still be
        active and suitable even if the site no longer returns it in the current
        listing. Such tenders must stay in the report and digest.
        """
        results: list[TenderResult] = []
        sources = [SOURCE_NAME]
        if self.config.icetrade_enabled:
            sources.append(ICE_SOURCE_NAME)
        for source in sources:
            for tender in self.db.suitable_tenders(min_score, source=source):
                analysis = self.db.get_analysis(tender.source, tender.external_id)
                if analysis is None or analysis.error:
                    continue
                if is_expired(tender.deadline):
                    continue
                result = TenderResult(
                    tender=tender,
                    analysis=analysis,
                    is_new=tender.external_id in new_ids,
                )
                # Regional scope: construction/equipment only in Vitebsk city +
                # Vitebsk district (unknown kept, others dropped); railway is RB-wide.
                if not region_allowed(result):
                    continue
                results.append(result)
        results.sort(key=_score_sort_key)
        return results

    def _notify_result(
        self,
        tender: Tender,
        analysis: Analysis,
        no_telegram: bool,
        stats: RunStats,
    ) -> bool:
        if no_telegram or self.notifier is None:
            return False
        if analysis.error or analysis.score < self.config.telegram_min_score:
            return False
        if is_expired(tender.deadline):
            return False
        if self.db.is_notified(tender.source, tender.external_id):
            return False
        result = TenderResult(tender=tender, analysis=analysis)
        if not region_allowed(result):
            return False
        sent = self.notifier.send_results(
            [result], message_thread_id=self._topic_thread(assign_topic(result))
        )
        if not sent:
            return False
        self.db.mark_notified([tender])
        stats.telegram_sent += 1
        return True

    def _topic_thread(self, topic: str) -> int | None:
        threads = {
            TOPIC_RAILWAY: self.config.telegram_thread_railway,
            TOPIC_CONSTRUCTION: self.config.telegram_thread_construction,
            TOPIC_EQUIPMENT: self.config.telegram_thread_equipment,
        }
        value = threads.get(topic) or 0
        return value if value > 0 else None

    def _send_digest(
        self,
        stats: RunStats,
        report_results: list[TenderResult],
        no_telegram: bool,
    ) -> None:
        """Send HTML digests per TELEGRAM_SEND_REPORT rules.

        With forum topics enabled each topic receives its own per-topic HTML
        file and caption. Otherwise the whole list goes as one file to the
        chat. Any failure is logged but never crashes the cycle.
        """
        if no_telegram or self.notifier is None:
            return
        try:
            if self.config.telegram_topics_enabled:
                self._send_topic_digests(stats, report_results)
            else:
                self._send_single_digest(stats, report_results)
        except Exception as exc:
            log.warning("Не удалось отправить HTML-дайджест: %s", exc)

    def _send_single_digest(
        self,
        stats: RunStats,
        report_results: list[TenderResult],
    ) -> None:
        """Send reports/latest.html as one file to the chat."""
        if stats.report_paths is None:
            return
        html_path = stats.report_paths.latest_html
        data_path = stats.report_paths.json
        if not html_path.exists() or not data_path.exists():
            log.warning("Дайджест не отправлен: нет файла %s", html_path)
            return
        # Hash only the tender data: the HTML header and funnel change every
        # cycle and must not trigger a new digest on their own.
        current_hash = report_fingerprint(data_path)
        now = datetime.now()
        send, reason = should_send_digest(
            mode=self.config.telegram_send_report,
            last_sent_at=self.db.get_state("digest_sent_at"),
            last_morning_at=self.db.get_state("digest_morning_at"),
            last_hash=self.db.get_state("digest_hash"),
            current_hash=current_hash,
            now=now,
        )
        if not send:
            log.info("Дайджест не отправлен: %s", reason)
            return
        caption = build_digest_caption(
            stats.as_report_dict(),
            report_results,
            urgent_count=count_urgent(report_results),
        )
        self.notifier.send_document(html_path, caption)
        self.db.set_state("digest_sent_at", now.isoformat(timespec="seconds"))
        self.db.set_state("digest_hash", current_hash)
        if self.config.telegram_send_report == "changes" and now.hour >= MORNING_HOUR:
            self.db.set_state(
                "digest_morning_at", now.isoformat(timespec="seconds")
            )
        log.info(
            "Telegram: отправлен HTML-дайджест (%d %s, причина: %s)",
            len(report_results),
            plural_ru(len(report_results), "тендер", "тендера", "тендеров"),
            reason,
        )

    def _send_topic_digests(
        self,
        stats: RunStats,
        report_results: list[TenderResult],
        *,
        now: datetime | None = None,
    ) -> None:
        """Send the full report into each forum topic with a preset filter.

        Every topic gets the same full, self-contained HTML (all suitable
        tenders) so nobody misses anything, but its file opens with the topic
        filter already applied. Send decisions ("changes"/"daily"/"always")
        are based on the full report content, so all topics stay in sync.
        The morning rule is tracked per topic (``digest_morning_at:<topic>``),
        otherwise the first topic that sends in the morning suppresses the
        others for the rest of the day.
        """
        if stats.report_paths is None or not stats.report_paths.json.exists():
            log.warning("Топиковый дайджест не отправлен: нет данных отчёта")
            return
        current_hash = report_fingerprint(stats.report_paths.json)

        by_topic: dict[str, list[TenderResult]] = {
            topic: [] for topic in TOPIC_ORDER
        }
        for result in report_results:
            by_topic[assign_topic(result)].append(result)

        now = now or datetime.now()
        for topic in TOPIC_ORDER:
            results = by_topic[topic]
            if not results:
                continue
            thread = self._topic_thread(topic)
            if thread is None:
                log.debug(
                    "Тема %s не задана в config, её дайджест не отправляю", topic
                )
                continue

            html_path, _ = write_topic_report(
                report_results,
                stats.as_report_dict(),
                self.config,
                tag=topic,
                topic_label=topic_label(topic),
            )
            send, reason = should_send_digest(
                mode=self.config.telegram_send_report,
                last_sent_at=self.db.get_state(f"digest_sent_at:{topic}"),
                last_morning_at=self.db.get_state(f"digest_morning_at:{topic}"),
                last_hash=self.db.get_state(f"digest_hash:{topic}"),
                current_hash=current_hash,
                now=now,
            )
            if not send:
                log.info("Дайджест темы %s не отправлен: %s", topic, reason)
                continue

            caption = build_topic_caption(
                topic_label(topic), results, urgent_count=count_urgent(results)
            )
            self.notifier.send_document(
                html_path, caption, message_thread_id=thread
            )
            self.db.set_state(f"digest_hash:{topic}", current_hash)
            self.db.set_state(f"digest_sent_at:{topic}", now.isoformat(timespec="seconds"))
            self.db.set_state("digest_sent_at", now.isoformat(timespec="seconds"))
            if self.config.telegram_send_report == "changes" and now.hour >= MORNING_HOUR:
                self.db.set_state(
                    f"digest_morning_at:{topic}", now.isoformat(timespec="seconds")
                )
            log.info(
                "Telegram: отправлен HTML-дайджест %s (%d %s, thread_id=%s, причина: %s)",
                topic_label(topic),
                len(results),
                plural_ru(len(results), "тендер", "тендера", "тендеров"),
                thread,
                reason,
            )

    def _wait_for_ai(self, *, reason: str) -> SingleInstanceLock | None:
        """Take the shared AI lock, waiting for a running deep analysis.

        The regular cycle must not interrupt a deep job. It waits up to
        ``AI_LOCK_WAIT_SECONDS`` (60 minutes by default) and skips the cycle
        when the lock is still busy.
        """
        lock = SingleInstanceLock(self.config.data_dir / "ai.lock")
        last_log = {"at": 0.0}

        def on_wait(waited: float) -> None:
            if waited - last_log["at"] >= 60:
                last_log["at"] = waited
                log.info(
                    "%s: ИИ занят, жду %.0f мин", reason, waited / 60
                )

        if wait_for_lock(
            lock,
            timeout=self.config.ai_lock_wait_seconds,
            interval=self.config.ai_lock_poll_seconds,
            on_wait=on_wait,
        ):
            return lock

        waited_min = self.config.ai_lock_wait_seconds / 60
        log.warning(
            "%s: ИИ занят дольше %.0f мин, цикл пропущен", reason, waited_min
        )
        self._alert_ai_busy(reason, waited_min)
        return None

    def _alert_ai_busy(self, reason: str, waited_min: float) -> None:
        if self.notifier is None:
            return
        text = (
            "⏳ <b>Анализ пропущен: ИИ занят</b>\n\n"
            f"Причина: {html.escape(reason)}\n"
            "Глубокий разбор по кнопке не был прерван. "
            f"Ожидание {waited_min:.0f} мин истекло, цикл перенесён "
            "на следующее расписание."
        )
        thread = self.config.telegram_alert_thread_id or None
        try:
            self.notifier.send_message(text, message_thread_id=thread)
        except TelegramError as exc:
            log.error("Не удалось отправить алерт о занятом ИИ: %s", exc)

    def run_once(
        self,
        force: bool = False,
        no_telegram: bool = False,
        limit: int | None = None,
        open_report_after: bool = False,
    ) -> RunStats:
        lock = self._wait_for_ai(reason="Общий анализ")
        if lock is None:
            return RunStats(
                skipped_reason=(
                    "ИИ занят глубоким разбором дольше "
                    f"{self.config.ai_lock_wait_seconds / 60:.0f} мин"
                )
            )
        try:
            return self._run_once(
                force=force,
                no_telegram=no_telegram,
                limit=limit,
                open_report_after=open_report_after,
            )
        except Exception as exc:
            self._alert_cycle_exception(exc)
            raise
        finally:
            # Stop only the local LLM process this cycle started. A server that
            # was already running belongs to the user and stays untouched.
            lifecycle = getattr(self, "llm_lifecycle", None)
            if lifecycle is not None:
                lifecycle.stop()
            lock.release()

    def repass_no_prefilter(
        self,
        alert_to_telegram: bool = False,
        limit: int | None = None,
    ) -> tuple[int, list[dict[str, object]]]:
        lock = self._wait_for_ai(reason="Прогон без предфильтра")
        if lock is None:
            return 0, []
        try:
            return self._repass_no_prefilter(
                alert_to_telegram=alert_to_telegram,
                limit=limit,
            )
        finally:
            # Same as run_once: stop the LLM process this pass started. The
            # weekly repass otherwise leaves llama-server running after exit.
            lifecycle = getattr(self, "llm_lifecycle", None)
            if lifecycle is not None:
                lifecycle.stop()
            lock.release()

    def _repass_no_prefilter(
        self,
        alert_to_telegram: bool = False,
        limit: int | None = None,
    ) -> tuple[int, list[dict[str, object]]]:
        """Run the AI over every tender the scripted funnel previously hid.

        This is a deliberate second pass WITHOUT the negative-keyword / status /
        expiry prefilter. It picks every tender that was either rejected by the
        prefilter (``ai_model='prefilter'``) or never analyzed, runs the real
        model, stores the result, and reports the "we would have missed these"
        list (prefilter-skipped tenders that scored >= AI_MIN_SCORE). When
        ``alert_to_telegram`` is set the report is also sent to the ALERT topic.

        It does not touch the normal cycle: no collection, no digest, no
        per-topic pages.
        """
        self.config.validate()
        self.db.init()
        started = time.monotonic()
        try:
            lifecycle = getattr(self, "llm_lifecycle", None)
            if lifecycle is not None:
                lifecycle.ensure_running(self.llm)
            wait_for_llm(
                self.llm,
                timeout=self.config.ai_wait_seconds,
                interval=self.config.ai_wait_interval,
            )
        except LocalAIError as exc:
            self.health.alert_once(
                "llm", "❌ <b>Локальная модель недоступна</b>\n"
                f"<code>{html.escape(str(exc)[:1000])}</code>\n"
                "Прогон без предфильтра не выполнен."
            )
            raise
        self.health.resolve("llm")

        if self.analyzer is None:
            self.analyzer = TenderAnalyzer(
                self.llm, self.config, self.config.criteria_text
            )
        min_score = self.config.ai_min_score

        rows = self.db.conn.execute(
            "SELECT * FROM tenders WHERE ai_model = 'prefilter' OR analyzed_at IS NULL "
            "ORDER BY source, first_seen_at"
        ).fetchall()
        if limit is not None and limit > 0:
            rows = rows[:limit]

        missed: list[dict[str, object]] = []
        analyzed = 0
        errors = 0
        log.info(
            "Прогон без предфильтра: %d тендеров, модель %s, порог ИИ %d",
            len(rows),
            self.config.ai_model_name,
            min_score,
        )
        for idx, row in enumerate(rows, 1):
            tender = self.db._row_to_tender(row)
            was_prefilter = row["ai_model"] == "prefilter"
            analysis = self.analyzer.analyze(tender, include_detail=tender.detail_loaded)
            self.db.save_analysis(tender, analysis)
            analyzed += 1
            if analysis.error:
                errors += 1
                continue
            if was_prefilter and (analysis.score or 0) >= min_score:
                missed.append(
                    {
                        "tender": tender,
                        "analysis": analysis,
                        "old_reason": row["ai_reason"] or "",
                    }
                )
            if idx % 100 == 0 or idx == len(rows):
                log.info("[%d/%d] проанализировано=%d ошибок=%d", idx, len(rows), analyzed, errors)

        missed.sort(key=lambda item: -int(item["analysis"].score))  # type: ignore[arg-type]
        self._send_repass_report(missed, analyzed=analyzed, errors=errors,
                                 alert_to_telegram=alert_to_telegram,
                                 elapsed=time.monotonic() - started)
        # Keep a lightweight record for status.json / observability.
        self.db.set_state("last_repass_at", now_iso())
        self.db.set_state("last_repass_analyzed", str(analyzed))
        self.db.set_state("last_repass_missed", str(len(missed)))
        log.info(
            "Прогон без предфильтра завершён: %d обработано, %d ошибок, %d упущенных",
            analyzed, errors, len(missed),
        )
        return analyzed, missed

    def _send_repass_report(
        self,
        missed: list[dict[str, object]],
        *,
        analyzed: int,
        errors: int,
        alert_to_telegram: bool,
        elapsed: float,
    ) -> None:
        """Print (and optionally send to ALERT) the repass findings."""
        minutes = elapsed / 60

        def line(item: dict[str, object]) -> str:
            t = item["tender"]
            a = item["analysis"]
            region = f", {t.region}" if t.region else ""
            return (
                f"• <b>{a.score}/10</b> — {html.escape(t.title)}"
                f"{html.escape(region)}\n"
                f"  отсеяно предфильтром: {html.escape(str(item['old_reason']))}\n"
                f"  ИИ: {html.escape(str(a.reason))}"
            )

        header = (
            f"🔎 <b>Недельный ИИ-обход без предфильтра</b>\n"
            f"Проанализировано: {analyzed}, ошибок: {errors}, "
            f"затрачено {minutes:.1f} мин."
        )
        if not missed:
            body = "\nУпущенных нет — воронка ничего важного не прячет."
        else:
            head = f"\n\n<b>Упущено потенциально интересного: {len(missed)}</b>"
            tail = "\n".join(line(item) for item in missed[:20])
            if len(missed) > 20:
                tail += f"\n… ещё {len(missed) - 20}"
            body = head + "\n" + tail
        full = header + "\n" + body
        print(full.replace("<b>", "").replace("</b>", "").replace("<code>", "").replace("</code>", ""))
        if alert_to_telegram and self.notifier is not None:
            try:
                thread = self.config.telegram_alert_thread_id or 0
                for chunk in _split_message(full):
                    if thread > 0:
                        self.notifier.send_message(chunk, message_thread_id=thread)
                    else:
                        self.notifier.send_message(chunk)
            except TelegramError as exc:
                log.error("Не удалось отправить отчёт репасса в Telegram: %s", exc)

    def _alert_cycle_exception(self, exc: Exception) -> None:
        try:
            self.db.init()
            if isinstance(exc, LocalAIError) and self.db.get_state("alert:llm"):
                self.health.write_status(self.config.data_dir / "status.json")
                return
            message = f"{type(exc).__name__}: {exc}"
            self.health.alert_once(
                "cycle_exception",
                "❌ <b>Цикл упал с исключением</b>\n"
                f"<code>{html.escape(message[:1000])}</code>\n"
                "Подробности в логе.",
            )
            self.health.write_status(self.config.data_dir / "status.json")
        except Exception:
            log.exception("Не удалось обработать падение цикла")

    def _collect_sources(
        self, date_from: date, today: date, stats: RunStats
    ):
        """Collect from every enabled source and deduplicate the result."""
        tenders = self.source.collect(date_from, today)
        collection = self.source.last_collection
        if getattr(self, "ice", None) is not None:
            try:
                ice_tenders = self.ice.collect(
                    date_from, today, max_pages=self.config.icetrade_max_pages
                )
                self.health.resolve("icetrade")
                self.health.resolve("icetrade_error")
                if self.ice.capped:
                    self.health.alert_once(
                        "icetrade_cap",
                        "⚙️ <b>icetrade</b>: достигнут потолок страниц сбора "
                        f"({self.config.icetrade_max_pages}). Данные неполные — "
                        "проверьте источник/знак.",
                    )
                else:
                    self.health.resolve("icetrade_cap")
            except IceTradeError as exc:
                self.health.alert_once(
                    "icetrade",
                    "❌ <b>icetrade недоступна</b>\n"
                    f"<code>{html.escape(str(exc)[:500])}</code>",
                )
                ice_tenders = []
            except Exception as exc:
                log.warning("icetrade: ошибка сбора: %s", exc)
                self.health.alert_once(
                    "icetrade_error",
                    "❌ <b>icetrade: ошибка сбора</b>\n"
                    f"<code>{html.escape(str(exc)[:500])}</code>",
                )
                ice_tenders = []
        elif self._icetrade_init_error:
            self.health.alert_once(
                "icetrade",
                "❌ <b>icetrade отключена</b>: ошибка инициализации\n"
                f"<code>{html.escape(self._icetrade_init_error[:500])}</code>",
            )
            ice_tenders = []
        else:
            ice_tenders = []
        tenders = list(tenders) + list(ice_tenders)
        # Deduplicate across the merged sources by (source, external_id).
        seen: set[tuple[str, str]] = set()
        deduped: list[Tender] = []
        for tender in tenders:
            key = (tender.source, tender.external_id)
            if key in seen:
                continue
            seen.add(key)
            deduped.append(tender)
        stats.collected = len(deduped)
        log.info("Собрано уникальных тендеров: %d", stats.collected)
        return deduped, collection

    def collect_only(self) -> RunStats:
        """Collect and store tenders without any AI analysis (v2 cycle).

        This is the cheap part of the old cycle: collection never needed the
        GPU. Deep review and pricing happen later, in ``--review``.
        """
        started = time.monotonic()
        self.config.validate()
        self.db.init()
        self.health.check_heartbeat()

        today = date.today()
        date_from = today - timedelta(days=self.config.lookback_days)
        stats = RunStats(
            date_from=date_from.strftime("%d.%m.%Y"),
            date_to=today.strftime("%d.%m.%Y"),
            model="сбор без ИИ",
        )
        log.info("Сбор (без ИИ): %s — %s", stats.date_from, stats.date_to)

        tenders, collection = self._collect_sources(date_from, today, stats)
        self.health.check_zero_tenders(stats.collected, collection.listing_total)
        if stats.collected > 0:
            self.health.check_collection_drop(
                stats.collected,
                collection.pages,
                collection.listing_total,
                listing_collected=collection.listing_collected,
                truncated=collection.truncated,
            )

        new = 0
        by_source: dict[str, list[str]] = {}
        for tender in tenders:
            by_source.setdefault(tender.source, []).append(tender.external_id)
        known: set[tuple[str, str]] = set()
        for source, ids in by_source.items():
            known.update(
                (source, eid) for eid in self.db.known_external_ids(source, ids)
            )
        for tender in tenders:
            if (tender.source, tender.external_id) not in known:
                new += 1
            self.db.upsert_tender(tender)
        stats.new_count = new
        stats.known = len(known)

        stats.duration_sec = time.monotonic() - started
        if collection.page_errors and collection.pages == 0:
            log.error(
                "Сбор не выполнен: ни одна страница не получена (ошибок: %d)",
                collection.page_errors,
            )
        else:
            self.health.record_success(
                collected=stats.collected,
                pages=collection.pages,
                listing_total=collection.listing_total,
                listing_collected=collection.listing_collected,
                analyzed=0,
                failed=0,
            )
        self.health.resolve("cycle_exception")
        self.health.write_status(self.config.data_dir / "status.json")
        log.info(
            "Сбор завершён за %.1f мин: всего %d, новых %d",
            stats.duration_sec / 60,
            stats.collected,
            stats.new_count,
        )
        return stats

    def _run_once(
        self,
        force: bool = False,
        no_telegram: bool = False,
        limit: int | None = None,
        open_report_after: bool = False,
    ) -> RunStats:
        started = time.monotonic()
        self.config.validate()
        self.db.init()
        self.health.check_heartbeat()
        try:
            lifecycle = getattr(self, "llm_lifecycle", None)
            if lifecycle is not None:
                lifecycle.ensure_running(self.llm)
            wait_for_llm(
                self.llm,
                timeout=self.config.ai_wait_seconds,
                interval=self.config.ai_wait_interval,
            )
        except LocalAIError as exc:
            self.health.alert_once(
                "llm",
                "❌ <b>Локальная модель недоступна</b>\n"
                f"<code>{html.escape(str(exc)[:1000])}</code>\n"
                "Цикл остановлен, анализ ИИ не выполнялся.",
            )
            raise
        self.health.resolve("llm")

        self.analyzer = TenderAnalyzer(self.llm, self.config, self.config.criteria_text)

        today = date.today()
        date_from = today - timedelta(days=self.config.lookback_days)
        stats = RunStats(
            date_from=date_from.strftime("%d.%m.%Y"),
            date_to=today.strftime("%d.%m.%Y"),
            model=self.config.ai_model_name,
        )
        log.info("Запуск сбора: %s — %s", stats.date_from, stats.date_to)

        tenders, collection = self._collect_sources(date_from, today, stats)

        # Known/new per source (icetrade may store non-mirrored tenders under
        # its own source).
        known_pairs: set[tuple[str, str]] = set()
        by_source: dict[str, list[str]] = {}
        for tender in tenders:
            by_source.setdefault(tender.source, []).append(tender.external_id)
        for source, ids in by_source.items():
            known_pairs.update(
                (source, eid) for eid in self.db.known_external_ids(source, ids)
            )
        new_ids = {
            tender.external_id
            for tender in tenders
            if (tender.source, tender.external_id) not in known_pairs
        }
        stats.known = len(known_pairs)
        stats.new_count = len(new_ids)
        log.info(
            "Из них уже видели раньше: %d, новых: %d",
            stats.known,
            stats.new_count,
        )

        self.health.check_zero_tenders(stats.collected, collection.listing_total)
        if stats.collected > 0:
            self.health.check_collection_drop(
                stats.collected,
                collection.pages,
                collection.listing_total,
                listing_collected=collection.listing_collected,
                truncated=collection.truncated,
            )

        if not tenders:
            stats.duration_sec = time.monotonic() - started
            # Even when the site returns nothing, the digest must still contain
            # all active suitable tenders already known from previous cycles.
            results = self._load_suitable_results(
                new_ids=set(), min_score=self.config.ai_min_score
            )
            stats.results = len(results)
            stats.report_paths = build_reports(
                results, self.config, stats.as_report_dict()
            )
            self._send_digest(stats, results, no_telegram)
            if collection.page_errors and collection.pages == 0:
                # The source was unreachable (e.g. no network right after boot):
                # this is not a successful cycle and must not refresh the
                # heartbeat, otherwise a total outage looks healthy.
                log.error(
                    "Сбор не выполнен: ни одна страница не получена (ошибок: %d)",
                    collection.page_errors,
                )
            else:
                self.health.record_success(
                    collected=0,
                    pages=collection.pages,
                    listing_total=collection.listing_total,
                    listing_collected=collection.listing_collected,
                    analyzed=0,
                    failed=0,
                )
            self.health.resolve("cycle_exception")
            self.health.write_status(self.config.data_dir / "status.json")
            return stats

        stored: list[Tender] = []
        for tender in tenders:
            stored.append(self.db.upsert_tender(tender))

        assert self.analyzer is not None
        criteria_hash = self.analyzer.criteria_hash
        candidates: list[Tender] = []
        previously_analyzed: set[tuple[str, str]] = set()
        for source, ids in by_source.items():
            previously_analyzed.update(
                (source, eid)
                for eid in self.db.analyzed_external_ids(source, ids)
            )
        skip_kind_counter = {
            "status": "skipped_status",
            "expired": "skipped_expired",
            "negative": "skipped_negative",
            "other": "skipped_other",
        }
        for tender in stored:
            if not force and not self.db.needs_analysis(
                tender.source,
                tender.external_id,
                criteria_hash=criteria_hash,
                guardrails_version=GUARDRAILS_VERSION,
                model=self.config.ai_model_name,
            ):
                continue
            is_new_tender = tender.external_id in new_ids
            skip, reason = prefilter(tender, self.config)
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
                self.db.save_analysis(tender, analysis)
                stats.skipped += 1
                if is_new_tender:
                    stats.skipped_new += 1
                else:
                    stats.skipped_repeat += 1
                kind = skip_reason_kind(reason)
                setattr(stats, skip_kind_counter.get(kind, "skipped_other"), getattr(stats, skip_kind_counter.get(kind, "skipped_other")) + 1)
                if len(stats.skipped_items) < 300:
                    stats.skipped_items.append(
                        {"title": tender.title, "reason": reason}
                    )
                continue
            candidates.append(tender)

        all_candidates = list(candidates)
        if limit is not None and limit > 0:
            candidates = candidates[:limit]
        if self.config.ai_max_candidates > 0:
            candidates = candidates[: self.config.ai_max_candidates]

        stats.candidates = len(candidates)
        log.info(
            "К анализу ИИ: %d (пропущено предфильтром: %d)",
            stats.candidates,
            stats.skipped,
        )

        for index, tender in enumerate(candidates, 1):
            if self._stop.is_set():
                log.info("Остановка по запросу пользователя")
                break

            analysis = self.analyzer.analyze(tender, include_detail=tender.detail_loaded)
            self.db.save_analysis(tender, analysis)
            stats.analyzed += 1
            if (tender.source, tender.external_id) in previously_analyzed:
                stats.reanalyzed += 1
            else:
                stats.analyzed_first += 1
                if tender.external_id in new_ids:
                    stats.analyzed_first_new += 1
                else:
                    stats.analyzed_first_known += 1

            if analysis.error:
                stats.failed += 1
                if len(stats.errors) < 50:
                    stats.errors.append({"title": tender.title, "error": analysis.error})
                log.error(
                    "[%d/%d] %s — ошибка: %s",
                    index,
                    stats.candidates,
                    tender.external_id,
                    analysis.error,
                )
            elif analysis.score >= self.config.ai_min_score or index % 10 == 0:
                log.info(
                    "[%d/%d] %s | %s/10 | %s | %s",
                    index,
                    stats.candidates,
                    tender.external_id,
                    analysis.score,
                    analysis.category,
                    tender.title[:90],
                )

            if (
                not analysis.error
                and analysis.score >= self.config.telegram_min_score
                and not self._will_recheck(tender, analysis)
            ):
                self._notify_result(tender, analysis, no_telegram, stats)

        # Candidates skipped by --limit, AI_MAX_CANDIDATES or a stop request
        # remain unprocessed until the next cycle. Split them by new/repeat so
        # the funnel arithmetic is exact.
        processed_candidates = stats.analyzed_first + stats.reanalyzed
        unprocessed_candidates = all_candidates[processed_candidates:]
        stats.deferred = len(unprocessed_candidates)
        stats.deferred_new = sum(
            1 for tender in unprocessed_candidates if tender.external_id in new_ids
        )
        stats.deferred_repeat = stats.deferred - stats.deferred_new

        preliminary = self._load_suitable_results(
            new_ids=new_ids, min_score=self.config.ai_min_score
        )
        log.info("Подходящих тендеров в базе: %d", len(preliminary))

        if self.config.fetch_details and preliminary:
            for index, result in enumerate(preliminary, 1):
                if self._stop.is_set():
                    break
                if result.analysis.score < self.config.detail_min_score:
                    continue
                if result.tender.detail_loaded:
                    continue
                try:
                    enriched = self.source.fetch_detail(result.tender)
                    self.db.save_detail(enriched)
                    result.tender = enriched
                except Exception as exc:
                    log.warning("Не удалось загрузить детали %s: %s", result.tender.url, exc)
                if index % 10 == 0:
                    log.info("Загрузка деталей: %d/%d", index, len(preliminary))

        if self.config.ai_detail_recheck and self.analyzer is not None:
            for result in preliminary:
                if self._stop.is_set():
                    break
                if not result.tender.detail_loaded or result.tender.detail_rechecked:
                    continue
                new_analysis = self.analyzer.analyze(result.tender, include_detail=True)
                self.db.save_analysis(result.tender, new_analysis)
                stats.analyzed += 1
                stats.rechecks += 1
                if new_analysis.error:
                    stats.failed += 1
                    if len(stats.errors) < 50:
                        stats.errors.append(
                            {"title": result.tender.title, "error": new_analysis.error}
                        )
                else:
                    result.analysis = new_analysis
                    result.tender.detail_rechecked = True
                    self.db.save_detail(result.tender)
                    self._notify_result(
                        result.tender,
                        result.analysis,
                        no_telegram,
                        stats,
                    )

        self.health.check_ai_errors(stats.analyzed, stats.failed)

        final_results = [
            result
            for result in preliminary
            if not result.analysis.error
            and result.analysis.score >= self.config.ai_min_score
            and not is_expired(result.tender.deadline)
            # The detail recheck above may change the AI topic. Re-apply the
            # regional scope so a construction/equipment tender outside
            # Vitebsk city + district cannot slip into the report.
            and region_allowed(result)
        ]
        # По убыванию оценки (главная градация); при равном балле быстрее тот,
# у кого ближе срок подачи.
        final_results.sort(key=_score_sort_key)
        # The digest and latest.html contain ALL currently suitable tenders.
        # REPORT_TOP_N is kept for backward compatibility but no longer caps
        # the report: the client must see the full list.
        report_results = final_results
        stats.results = len(final_results)

        for result in preliminary:
            self._notify_result(result.tender, result.analysis, no_telegram, stats)

        stats.duration_sec = time.monotonic() - started
        stats.report_paths = build_reports(report_results, self.config, stats.as_report_dict())
        self._send_digest(stats, report_results, no_telegram)
        if open_report_after or self.config.open_report:
            open_report(stats.report_paths.html)

        try:
            removed = self.db.cleanup(self.config.log_retention_days)
            if removed:
                log.info("Очищено старых записей БД: %d", removed)
        except Exception as exc:
            log.warning("Не удалось очистить старую БД: %s", exc)

        self.health.record_success(
            collected=stats.collected,
            pages=collection.pages,
            listing_total=collection.listing_total,
            listing_collected=collection.listing_collected,
            analyzed=stats.analyzed,
            failed=stats.failed,
        )
        self.health.resolve("cycle_exception")
        self.health.write_status(self.config.data_dir / "status.json")

        log.info(
            "Готово за %.1f мин. Подходящих: %d, Telegram: %d",
            stats.duration_sec / 60,
            stats.results,
            stats.telegram_sent,
        )
        return stats

    def run_forever(self) -> None:
        interval = self.config.schedule_interval_minutes * 60
        log.info(
            "Планировщик запущен, интервал %d мин",
            self.config.schedule_interval_minutes,
        )
        while not self._stop.is_set():
            started = time.monotonic()
            try:
                self.run_once()
            except Exception:
                log.exception("Ошибка в цикле сбора")
            elapsed = time.monotonic() - started
            wait = max(60.0, interval - elapsed)
            log.info("Следующий запуск через %.0f мин", wait / 60)
            if self._stop.wait(wait):
                break
        log.info("Планировщик остановлен")

    def stop(self) -> None:
        self._stop.set()

    def close(self) -> None:
        self.db.close()
        self.http.close()
        ice = getattr(self, "ice", None)
        if ice is not None:
            ice.close()
        self.llm.close()
        if self.notifier is not None:
            self.notifier.close()
