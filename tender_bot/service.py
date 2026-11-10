from __future__ import annotations

import html
import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from .ai.analyzer import GUARDRAILS_VERSION, TenderAnalyzer, prefilter
from .ai.ollama import OllamaClient, OllamaError
from .config import Config
from .db import Database
from .health import HealthMonitor
from .http import HttpClient
from .models import Analysis, Tender, TenderResult
from .report import ReportPaths, build_reports, open_report
from .sources.goszakupki import GoszakupkiSource
from .telegram import TelegramError, TelegramNotifier
from .textutils import is_expired, now_iso

log = logging.getLogger(__name__)


@dataclass
class RunStats:
    date_from: str = ""
    date_to: str = ""
    collected: int = 0
    candidates: int = 0
    analyzed: int = 0
    skipped: int = 0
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
            "candidates": self.candidates,
            "analyzed": self.analyzed,
            "skipped": self.skipped,
            "failed": self.failed,
            "results": self.results,
            "telegram_sent": self.telegram_sent,
            "duration_sec": self.duration_sec,
            "model": self.model,
            "errors": self.errors,
        }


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
        for tender in stored:
            if not force and not self.db.needs_analysis(
                tender.source,
                tender.external_id,
                criteria_hash=criteria_hash,
                guardrails_version=GUARDRAILS_VERSION,
                model=self.config.ollama_model,
            ):
                continue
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
                continue
            candidates.append(tender)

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

        preliminary: list[TenderResult] = []
        for tender in stored:
            analysis = self.db.get_analysis(tender.source, tender.external_id)
            if analysis is None or analysis.error:
                continue
            if analysis.score < self.config.ai_min_score:
                continue
            if is_expired(tender.deadline):
                continue
            preliminary.append(TenderResult(tender=tender, analysis=analysis))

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
        final_results.sort(
            key=lambda item: (-item.analysis.score, item.tender.deadline or "99.99.9999")
        )
        report_results = final_results[: self.config.report_top_n]
        stats.results = len(final_results)

        for result in preliminary:
            self._notify_result(result.tender, result.analysis, no_telegram, stats)

        stats.duration_sec = time.monotonic() - started
        stats.report_paths = build_reports(report_results, self.config, stats.as_report_dict())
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
