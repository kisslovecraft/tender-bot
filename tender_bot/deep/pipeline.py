from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any, Callable

from ..config import Config
from ..db import Database
from ..http import HttpClient
from ..models import Tender
from ..sources.goszakupki import GoszakupkiSource
from ..textutils import is_expired, now_iso
from .agents import DeepAgents
from .extract import ExtractedDocument, extract_all, total_chars
from .llm import DeepLLM
from .ocr import OCRSettings
from .prices import PriceCatalog
from .prompts import build_context, tender_header
from .report import DeepReportPaths, write_deep_report
from .storage import DocumentStore, StoredDocument

log = logging.getLogger(__name__)


class DeepError(RuntimeError):
    pass


# Called as progress(percent, stage) while the analysis runs.
ProgressCallback = Callable[[int, str], None]


@dataclass
class DeepResult:
    tender: Tender
    data: dict
    paths: DeepReportPaths | None = None
    sent: bool = False
    error: str = ""

    @property
    def verdict(self) -> str:
        final = self.data.get("final") if isinstance(self.data.get("final"), dict) else {}
        return str(final.get("verdict") or "unknown")


@dataclass
class DeepAnalyzer:
    config: Config
    db: Database
    http: HttpClient | None = None
    llm: DeepLLM | None = None
    store: DocumentStore | None = None
    catalog: PriceCatalog | None = None
    notifier: Any | None = None
    fetch_detail: bool = True
    _owns_http: bool = field(default=False, init=False, repr=False)

    def __post_init__(self) -> None:
        if self.http is None:
            self.http = HttpClient(
                self.config.base_url,
                timeout=self.config.request_timeout,
                retries=self.config.max_retries,
                delay=self.config.request_delay,
            )
            self._owns_http = True
        if self.llm is None:
            self.llm = DeepLLM(self.config)
        if self.store is None:
            self.store = DocumentStore(
                getattr(self.config, "deep_dir", self.config.data_dir / "deep"),
                ttl_days=getattr(self.config, "deep_ttl_days", 7),
                max_file_bytes=getattr(self.config, "deep_max_file_mb", 25) * 1024 * 1024,
                max_documents=getattr(self.config, "deep_max_documents", 12),
            )
        if self.catalog is None:
            self.catalog = PriceCatalog.load(
                getattr(self.config, "deep_prices_path", None),
                self.config.root / "config" / "prices.example.json",
            )
        self.agents = DeepAgents(self.llm, self.catalog)

    def check(self) -> list[str]:
        assert self.llm is not None
        return self.llm.check()

    def _ensure_detail(self, tender: Tender) -> Tender:
        if not self.fetch_detail or tender.source != "goszakupki":
            return tender
        if tender.detail_loaded and tender.documents:
            return tender
        assert self.http is not None
        log.info("Глубокий анализ: догружаю карточку %s", tender.external_id)
        try:
            source = GoszakupkiSource(self.http, self.config)
            tender = source.fetch_detail(tender)
            self.db.save_detail(tender)
        except Exception as exc:  # noqa: BLE001 - stored data is still usable
            log.warning(
                "Не удалось догрузить карточку %s: %s. Использую сохранённые данные.",
                tender.external_id,
                exc,
            )
        return tender

    def _vision(self):
        if not getattr(self.config, "deep_vision", True):
            return None
        assert self.llm is not None
        return self.llm.vision

    def _analyze_tender(
        self,
        tender: Tender,
        *,
        refresh_docs: bool = False,
        progress: ProgressCallback | None = None,
    ) -> DeepResult:
        assert self.http is not None
        assert self.llm is not None
        assert self.store is not None
        assert self.catalog is not None

        def report(percent: int, stage: str) -> None:
            if progress is None:
                return
            try:
                progress(percent, stage)
            except Exception:  # noqa: BLE001 - progress must never break analysis
                log.exception("Не удалось обновить прогресс глубокого разбора")

        tender = self._ensure_detail(tender)
        report(5, "Карточка")
        stored: list[StoredDocument] = self.store.store_documents(
            self.http,
            tender.source,
            tender.external_id,
            tender.documents,
            force=refresh_docs,
        )
        report(15, "Документы")
        extracted: list[ExtractedDocument] = extract_all(
            [document.to_dict() for document in stored],
            vision=self._vision(),
            max_chars_per_doc=getattr(self.config, "deep_max_chars_per_doc", 12000),
            max_total_chars=getattr(self.config, "deep_max_total_chars", 24000),
            ocr=OCRSettings(
                enabled=bool(getattr(self.config, "deep_ocr", True)),
                engine=str(getattr(self.config, "deep_ocr_engine", "auto")),
                max_pages=int(getattr(self.config, "deep_ocr_max_pages", 12)),
                dpi=int(getattr(self.config, "deep_ocr_dpi", 300)),
                languages=tuple(
                    getattr(self.config, "deep_ocr_languages", ("ru", "en-US"))
                ),
                psm=int(getattr(self.config, "deep_ocr_psm", 3)),
                tesseract_exe=str(
                    getattr(self.config, "deep_tesseract_exe", "")
                ),
                tessdata_dir=getattr(
                    self.config, "deep_tessdata_dir", None
                ),
            ),
        )
        context = build_context(
            tender,
            extracted,
            self.catalog,
            max_chars=getattr(self.config, "deep_max_total_chars", 24000),
        )
        report(30, "Текст")
        report(40, "Финансы")
        finance = self.agents.finance(context, tender)
        report(65, "Право")
        legal = self.agents.legal(context)
        report(85, "Вердикт")
        final = self.agents.aggregate(tender, finance, legal, extracted)
        analysis = self.db.get_analysis(tender.source, tender.external_id)
        data = {
            "tender": tender_header(tender),
            "analysis_score": analysis.score if analysis else None,
            "analysis_reason": analysis.reason if analysis else "",
            "documents": [document.to_dict() for document in stored],
            "extraction": [document.to_dict() for document in extracted],
            "finance": finance,
            "legal": legal,
            "final": final,
            "model": self.llm.model_name,
            "created_at": now_iso(),
            "error": "",
        }
        report(95, "Отчёт")
        paths = write_deep_report(
            getattr(self.config, "deep_reports_dir", self.config.report_dir / "deep"),
            tender.external_id,
            data,
        )
        self.db.save_deep_analysis(
            tender.source,
            tender.external_id,
            model=data["model"],
            verdict=final.get("verdict", "unknown"),
            confidence=int(final.get("confidence") or 0),
            revenue_byn=finance.get("revenue_byn") or 0,
            cost_byn=finance.get("cost_total_byn") or 0,
            margin_byn=finance.get("margin_byn") or 0,
            margin_percent=finance.get("margin_percent") or 0,
            documents_count=len(stored),
            extracted_chars=total_chars(extracted),
            report_path=str(paths.html),
            result_json=json.dumps(data, ensure_ascii=False),
            error="",
        )
        report(100, "Готово")
        return DeepResult(tender=tender, data=data, paths=paths)

    def analyze(
        self,
        external_id: str,
        *,
        source: str = "goszakupki",
        refresh_docs: bool = False,
        send: bool = False,
        include_expired: bool = False,
        progress: ProgressCallback | None = None,
    ) -> DeepResult:
        tender = self.db.get_tender(source, external_id)
        if tender is None:
            raise DeepError(f"Тендер {source}:{external_id} не найден в базе")
        if is_expired(tender.deadline) and not include_expired:
            log.warning(
                "Тендер %s просрочен (%s), но разбираю по явному запросу",
                external_id,
                tender.deadline,
            )
        try:
            result = self._analyze_tender(
                tender, refresh_docs=refresh_docs, progress=progress
            )
        except Exception as exc:
            log.exception("Глубокий анализ %s не удался", external_id)
            data = {
                "tender": tender_header(tender),
                "documents": [],
                "extraction": [],
                "finance": {},
                "legal": {},
                "final": {},
                "model": self.llm.model_name if self.llm else "",
                "created_at": now_iso(),
                "error": f"{type(exc).__name__}: {exc}",
            }
            paths = write_deep_report(
                getattr(self.config, "deep_reports_dir", self.config.report_dir / "deep"),
                tender.external_id,
                data,
            )
            self.db.save_deep_analysis(
                tender.source,
                tender.external_id,
                model=data["model"],
                verdict="unknown",
                confidence=0,
                revenue_byn=0,
                cost_byn=0,
                margin_byn=0,
                margin_percent=0,
                documents_count=0,
                extracted_chars=0,
                report_path=str(paths.html),
                result_json=json.dumps(data, ensure_ascii=False),
                error=data["error"],
            )
            return DeepResult(tender=tender, data=data, paths=paths, error=data["error"])
        if send:
            self.send(result)
        return result

    def send(self, result: DeepResult, *, thread_id: int | None = None) -> None:
        """Send a deep report.

        ``thread_id=None`` keeps the manual/CLI behaviour (ALERT thread).
        ``thread_id=0`` deliberately sends to the chat's general thread; any
        positive value targets a forum topic, e.g. the one where the button
        was pressed.
        """
        if self.notifier is None:
            raise DeepError("Telegram не настроен: нет notifier")
        if thread_id is None:
            thread = getattr(self.config, "deep_alert_thread_id", 0) or getattr(
                self.config, "telegram_alert_thread_id", 0
            )
        else:
            thread = max(0, int(thread_id))
        from .notify import send_deep_result

        send_deep_result(self.notifier, result, thread_id=thread)
        result.sent = True

    def pending(self, *, limit: int = 0, include_expired: bool = False) -> list[Tender]:
        candidates = self.db.deep_candidates(
            getattr(self.config, "deep_min_score", 6),
            include_expired=include_expired,
            only_pending=True,
        )
        if limit and limit > 0:
            candidates = candidates[:limit]
        return candidates

    def run_pending(
        self,
        *,
        limit: int = 0,
        include_expired: bool = False,
        send: bool = False,
        refresh_docs: bool = False,
    ) -> list[DeepResult]:
        results: list[DeepResult] = []
        for tender in self.pending(limit=limit, include_expired=include_expired):
            log.info("Глубокий анализ: %s — %s", tender.external_id, tender.title[:100])
            results.append(
                self.analyze(
                    tender.external_id,
                    source=tender.source,
                    refresh_docs=refresh_docs,
                    send=send,
                    include_expired=True,
                )
            )
        return results

    def cleanup(self) -> int:
        assert self.store is not None
        removed = self.store.cleanup()
        if removed:
            log.info("Глубокий анализ: удалено старых папок документов: %d", removed)
        return removed

    def close(self) -> None:
        if self.llm is not None:
            self.llm.close()
        if self._owns_http and self.http is not None:
            self.http.close()
