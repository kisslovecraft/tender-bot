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
from .distill import merge_line_items, positions_to_line_items
from .tables import parse_resource_rows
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
    estimator: Any | None = field(default=None, init=False, repr=False)
    web_prices: Any | None = field(default=None, init=False, repr=False)
    search_prices: Any | None = field(default=None, init=False, repr=False)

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
        self._init_estimator()

    def _init_estimator(self) -> None:
        """Wire the estimator: web sources first, model range as the fallback."""
        from .estimator import Estimator
        from .price_web import WebPriceService, load_sources
        from .search_api import SearchPriceService, build_search_client

        web_enabled = bool(getattr(self.config, "deep_price_web", True))
        llm_enabled = bool(
            getattr(self.config, "deep_price_llm_estimate", True)
        )
        if not web_enabled and not llm_enabled:
            return

        sources: list = []
        interval = 3.0
        if web_enabled:
            sources, interval = load_sources(
                getattr(self.config, "deep_price_sources_path", None)
            )
        if sources:
            self.web_prices = WebPriceService(
                sources,
                db=self.db,
                min_interval=interval,
                ttl_hours=float(
                    getattr(self.config, "deep_price_cache_hours", 24.0)
                ),
            )
        self.search_prices = None
        client = None
        if getattr(self.config, "search_web", True):
            client = build_search_client(self.config)
            if client is not None:
                self.search_prices = SearchPriceService(
                    client,
                    db=self.db,
                    ttl_hours=float(
                        getattr(self.config, "search_web_cache_hours", 168.0)
                    ),
                    max_results=int(
                        getattr(self.config, "search_web_max_results", 3)
                    ),
                )
        if (
            self.web_prices is None
            and self.search_prices is None
            and not llm_enabled
        ):
            return
        self.estimator = Estimator(
            self.catalog,
            self.web_prices,
            llm=self.llm if llm_enabled else None,
            search_prices=self.search_prices,
        )
        log.info(
            "Сметчик: источников цен %d, интернет-поиск %s, оценка модели %s",
            len(sources),
            getattr(client, "name", "вкл") if self.search_prices is not None else "выкл",
            "вкл" if llm_enabled else "выкл",
        )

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
        if total_chars(extracted) == 0:
            # No text at all: the agents would only produce noise (and waste
            # six minutes of GPU). Record an honest "check" result instead.
            log.warning(
                "Глубокий анализ %s: нет извлечённого текста — агенты не вызываются",
                tender.external_id,
            )
            data = {
                "tender": tender_header(tender),
                "documents": [document.to_dict() for document in stored],
                "extraction": [document.to_dict() for document in extracted],
                "finance": {},
                "legal": {},
                "final": {
                    "verdict": "watch",
                    "confidence": 0,
                    "headline": "Нет извлечённого текста документов",
                    "rule_notes": ["нет извлечённого текста документов"],
                    "top_risks": [],
                    "next_steps": ["Запросить документы у заказчика или проверить их вручную"],
                },
                "model": self.llm.model_name,
                "created_at": now_iso(),
                "error": "",
            }
            paths = write_deep_report(
                getattr(
                    self.config, "deep_reports_dir", self.config.report_dir / "deep"
                ),
                tender.external_id,
                data,
            )
            self.db.save_deep_analysis(
                tender.source,
                tender.external_id,
                model=data["model"],
                verdict="watch",
                confidence=0,
                revenue_byn=tender.price_byn or 0,
                cost_byn=0,
                margin_byn=0,
                margin_percent=0,
                documents_count=len(stored),
                extracted_chars=0,
                report_path=str(paths.html),
                result_json=json.dumps(data, ensure_ascii=False),
                error="",
            )
            report(100, "Готово")
            return DeepResult(tender=tender, data=data, paths=paths)

        digests: list[dict] = []
        other_docs: list[ExtractedDocument] = []
        for document in extracted:
            if document.text:
                rows = parse_resource_rows(document.text)
                if len(rows) >= 5:
                    digests.append(
                        {
                            "name": document.name,
                            "summary": f"таблица ресурсов: {len(rows)} строк",
                            "positions": rows,
                            "terms": [],
                            "chars": document.chars,
                            "chunks": 0,
                        }
                    )
                    log.info(
                        "Таблица ресурсов: %s — %d строк прочитано напрямую",
                        document.name[:40],
                        len(rows),
                    )
                    continue
            other_docs.append(document)
        if getattr(self.config, "deep_distill", True) and other_docs:
            report(25, "Мини-агенты")
            from .distill import Distiller
            from .extract import document_priority

            table_positions = sum(
                len(digest.get("positions") or [])
                for digest in digests
                if not digest.get("chunks")
            )
            if table_positions >= 20:
                # The estimate table already gave the numbers: project
                # documentation would only repeat them and cost an hour of GPU.
                other_docs = [
                    document
                    for document in other_docs
                    if document_priority({"name": document.name}) <= 4
                ]
            distiller = Distiller(
                self.llm,
                max_documents=int(
                    getattr(self.config, "deep_max_documents", 12)
                ),
            )
            try:
                digests += distiller.run(tender, other_docs)
            except Exception:  # noqa: BLE001 - distillation is an enhancement
                log.exception("Мини-агенты: документы не удалось разобрать")

        context = build_context(
            tender,
            extracted,
            self.catalog,
            max_chars=getattr(self.config, "deep_max_total_chars", 200000),
            max_prompt_tokens=getattr(self.config, "deep_max_prompt_tokens", 9000),
            digests=digests,
        )
        report(60, "Текст")
        report(65, "Финансы")
        finance = self.agents.finance(context, tender)
        document_items = positions_to_line_items(
            digests, revenue_byn=tender.price_byn or 0.0
        )
        if document_items:
            finance["line_items"] = merge_line_items(
                document_items, finance.get("line_items") or []
            )
            finance["document_items"] = len(document_items)
            result = self.agents.catalog.calculate(
                finance, revenue_byn=tender.price_byn
            )
            finance.update(result)
            if result.get("items"):
                # calculate() returns recomputed rows with totals; line_items is
                # what the report and the digest read.
                finance["line_items"] = result["items"]
            log.info(
                "Финансы: позиций из документов %d, всего строк %d",
                len(document_items),
                len(finance["line_items"]),
            )
        if self.estimator is not None:
            stats = self.estimator.enrich(finance)
            finance["price_web_stats"] = stats
            if stats.get("web") or stats.get("search") or stats.get("model"):
                # Prices were added to line_items after the first calculation:
                # recalculate so they actually reach the cost and the margin.
                result = self.agents.catalog.calculate(
                    finance, revenue_byn=tender.price_byn
                )
                finance.update(result)
                if result.get("items"):
                    finance["line_items"] = result["items"]
        report(75, "Право")
        legal = self.agents.legal(context)
        report(90, "Вердикт")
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
            "digests": digests,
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
