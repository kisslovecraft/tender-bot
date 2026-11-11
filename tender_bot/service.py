from __future__ import annotations

import html
import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from .ai.analyzer import GUARDRAILS_VERSION, TenderAnalyzer, prefilter
from .ai.ollama import OllamaClient, OllamaError
from .config import Config
from .db import Database
from .digest import (
    MORNING_HOUR,
    build_digest_caption,
    count_urgent,
    report_fingerprint,
    should_send_digest,
)
from .health import HealthMonitor
from .http import HttpClient
from .models import Analysis, Tender, TenderResult
from .report import ReportPaths, build_reports, open_report
from .sources.goszakupki import GoszakupkiSource
from .telegram import TelegramError, TelegramNotifier
from .textutils import is_expired, now_iso, parse_date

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
    skipped_items: list[dict[str, str]] = field(default_factory=list)
    failed: int = 0
    results: int = 0
    telegram_sent: int = 0
    duration_sec: float = 0.0
    model: str = ""
    errors: list[dict[str, str]] = field(default_factory=list)
    report_paths: ReportPaths | None = None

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
            "skipped_items": self.skipped_items,
            "failed": self.failed,
            "results": self.results,
            "telegram_sent": self.telegram_sent,
            "duration_sec": self.duration_sec,
            "model": self.model,
            "errors": self.errors,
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
    """Human-readable cycle summary, arithmetic-friendly."""
    sentences: list[str] = []
    if stats.collected > 0:
        sentences.append(
            f"Собрано за окно: {stats.collected} — из них уже видели раньше: "
            f"{stats.known}, новых: {stats.new_count}."
        )
    else:
        sentences.append("Собрано за окно: 0 — новых тендеров нет.")
    skip_parts: list[str] = []
    if stats.skipped_status:
        skip_parts.append(f"статус/отмена: {stats.skipped_status}")
    if stats.skipped_expired:
        skip_parts.append(f"истёк срок: {stats.skipped_expired}")
    if stats.skipped_negative:
        skip_parts.append(f"не наша тема: {stats.skipped_negative}")
    if stats.skipped_other:
        skip_parts.append(f"прочее: {stats.skipped_other}")
    if stats.skipped:
        detail = f" ({', '.join(skip_parts)})" if skip_parts else ""
        sentences.append(
            "Отсеяно без ИИ: "
            f"{stats.skipped}{detail} — это нормально: очевидно неподходящие "
            "закупки (продукты, мебель, канцелярия и т.п.) и закупки с "
            "истёкшим сроком подачи. Они не теряются — остаются в базе."
        )
    if stats.new_count:
        sentences.append(
            f"Новые: {stats.new_count} — отсеяно без ИИ: {stats.skipped_new}, "
            f"оценено ИИ впервые: {stats.analyzed_first}."
        )
    if stats.skipped_repeat or stats.reanalyzed:
        sentences.append(
            f"Повторно проверено из базы: "
            f"{stats.skipped_repeat + stats.reanalyzed} — отсеяно без ИИ: "
            f"{stats.skipped_repeat}, переоценено ИИ: {stats.reanalyzed}."
        )
    if stats.deferred:
        sentences.append(
            f"Отложено на следующий цикл: {stats.deferred} "
            "(лимит или остановка)."
        )
    if stats.analyzed:
        sentences.append(
            f"Оценено ИИ: {stats.analyzed} (впервые: {stats.analyzed_first}, "
            f"повторно: {stats.rechecks + stats.reanalyzed})."
        )
    if stats.failed:
        sentences.append(f"Ошибок анализа ИИ: {stats.failed}.")
    sentences.append(
        f"Подходящих сейчас: {stats.results} · Отправлено в Telegram: "
        f"{stats.telegram_sent} · Времени: "
        f"{stats.duration_sec / 60:.1f} мин."
    )
    return sentences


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
        self.ollama = OllamaClient(config)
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

        try:
            self.ollama.check_model()
            print(f"Ollama: OK, модель {self.config.ollama_model}")
        except OllamaError as exc:
            print(f"Ollama: ОШИБКА — {exc}")
            ok = False

        try:
            access = self.source.check_access()
            print(
                f"goszakupki.by: OK, сегодня в Витебской области "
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
        sent = self.notifier.send_results(
            [TenderResult(tender=tender, analysis=analysis)]
        )
        if not sent:
            return False
        self.db.mark_notified([tender])
        stats.telegram_sent += 1
        return True

    def _send_digest(
        self,
        stats: RunStats,
        report_results: list[TenderResult],
        no_telegram: bool,
    ) -> None:
        """Send reports/latest.html per TELEGRAM_SEND_REPORT rules.

        Any failure is logged but never crashes the cycle.
        """
        if no_telegram or self.notifier is None:
            return
        try:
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
                "Telegram: отправлен HTML-дайджест (%d тендеров, причина: %s)",
                len(report_results),
                reason,
            )
        except Exception as exc:
            log.warning("Не удалось отправить HTML-дайджест: %s", exc)

    def run_once(
        self,
        force: bool = False,
        no_telegram: bool = False,
        limit: int | None = None,
        open_report_after: bool = False,
    ) -> RunStats:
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

    def _alert_cycle_exception(self, exc: Exception) -> None:
        try:
            self.db.init()
            if isinstance(exc, OllamaError) and self.db.get_state("alert:ollama"):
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
            self.ollama.check_model()
        except OllamaError as exc:
            self.health.alert_once(
                "ollama",
                "❌ <b>Ollama недоступна</b>\n"
                f"<code>{html.escape(str(exc)[:1000])}</code>\n"
                "Цикл остановлен, анализ ИИ не выполнялся.",
            )
            raise
        self.health.resolve("ollama")

        self.analyzer = TenderAnalyzer(self.ollama, self.config, self.config.criteria_text)

        today = date.today()
        date_from = today - timedelta(days=self.config.lookback_days)
        stats = RunStats(
            date_from=date_from.strftime("%d.%m.%Y"),
            date_to=today.strftime("%d.%m.%Y"),
            model=self.config.ollama_model,
        )
        log.info("Запуск сбора: %s — %s", stats.date_from, stats.date_to)

        tenders = self.source.collect(date_from, today)
        collection = self.source.last_collection
        stats.collected = len(tenders)
        log.info("Собрано уникальных тендеров: %d", stats.collected)

        collected_ids = {tender.external_id for tender in tenders}
        known_ids = self.db.known_external_ids(SOURCE_NAME, collected_ids)
        new_ids = collected_ids - known_ids
        stats.known = len(known_ids)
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
            stats.report_paths = build_reports([], self.config, stats.as_report_dict())
            self._send_digest(stats, [], no_telegram)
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
        previously_analyzed = self.db.analyzed_external_ids(
            SOURCE_NAME, collected_ids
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
                model=self.config.ollama_model,
            ):
                continue
            is_repeat = tender.external_id in previously_analyzed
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
                if is_repeat:
                    stats.skipped_repeat += 1
                else:
                    stats.skipped_new += 1
                kind = skip_reason_kind(reason)
                setattr(stats, skip_kind_counter.get(kind, "skipped_other"), getattr(stats, skip_kind_counter.get(kind, "skipped_other")) + 1)
                if len(stats.skipped_items) < 300:
                    stats.skipped_items.append(
                        {"title": tender.title, "reason": reason}
                    )
                continue
            candidates.append(tender)

        candidates_before_limit = len(candidates)
        if limit is not None and limit > 0:
            candidates = candidates[:limit]
        if self.config.ai_max_candidates > 0:
            candidates = candidates[: self.config.ai_max_candidates]
        stats.deferred = max(0, candidates_before_limit - len(candidates))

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
            if tender.external_id in previously_analyzed:
                stats.reanalyzed += 1
            else:
                stats.analyzed_first += 1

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
        # remain unprocessed until the next cycle.
        processed_candidates = stats.analyzed_first + stats.reanalyzed
        stats.deferred += max(0, stats.candidates - processed_candidates)

        preliminary: list[TenderResult] = []
        for tender in stored:
            analysis = self.db.get_analysis(tender.source, tender.external_id)
            if analysis is None or analysis.error:
                continue
            if analysis.score < self.config.ai_min_score:
                continue
            if is_expired(tender.deadline):
                continue
            preliminary.append(
                TenderResult(
                    tender=tender,
                    analysis=analysis,
                    is_new=tender.external_id in new_ids,
                )
            )

        preliminary.sort(
            key=lambda item: (-item.analysis.score, item.tender.deadline or "99.99.9999")
        )
        log.info("Подходящих тендеров до загрузки деталей: %d", len(preliminary))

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
        ]
        # Срочные сверху: ближайший срок подачи первым, негарантированные —
        # в конец. При равных сроках выше оценка.
        def _deadline_sort_key(result: TenderResult):
            parsed = parse_date(result.tender.deadline)
            return (parsed is None, parsed or date.max, -result.analysis.score)

        final_results.sort(key=_deadline_sort_key)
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
        self.ollama.close()
        if self.notifier is not None:
            self.notifier.close()
