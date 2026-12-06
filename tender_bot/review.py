"""V2 review runner: turn queued tenders into a three-state decision.

The deep pipeline (documents, OCR, finance, legal, aggregator) already produces
a verdict. This module maps it to the business decision and enforces the rule
that "участвовать" needs numeric grounds: a price, a computed cost and a
non-negative margin.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Callable

from .config import Config
from .db import Database
from .deep.pipeline import DeepAnalyzer, DeepResult
from .deep.playbook import digest_is_unreadable
from .deep.qwen import QwenLifecycle
from .lock import SingleInstanceLock, wait_for_lock
from .textutils import now_iso

log = logging.getLogger(__name__)

PARTICIPATE = "participate"
CHECK = "check"
DECLINE = "decline"

STATE_LABELS = {
    PARTICIPATE: "участвовать",
    CHECK: "проверить",
    DECLINE: "не участвовать",
}

TOTAL_MARKERS = ("итого", "всего по смете", "всего")
MIN_TEXT_CHARS = 100
# Construction margins above this almost always mean missing cost positions
# (no materials, no transport), not a great deal.
MAX_PLAUSIBLE_MARGIN_PERCENT = 60.0
# A cost several times the contract price is a broken estimate, not a loss.
MAX_PLAUSIBLE_COST_RATIO = 3.0


@dataclass
class ReviewOutcome:
    state: str
    reason: str = ""
    raw_verdict: str = ""
    confidence: int = 0
    price_byn: float | None = None
    cost_byn: float | None = None
    margin_byn: float | None = None
    margin_percent: float | None = None
    evidence: list[dict] = field(default_factory=list)
    report_path: str = ""
    error: str = ""

    @property
    def label(self) -> str:
        return STATE_LABELS.get(self.state, self.state)


SMETA_MARKERS = (
    "смет",
    "smet",
    "ведомост",
    "vedomost",
    "spec",
    "расчет",
    "расчёт",
    "raschet",
    "объем",
    "объём",
)


def _num(value) -> float | None:
    """Model output may arrive as a string with spaces or not as a number."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _int(value) -> int:
    number = _num(value)
    return int(number) if number is not None else 0


def _cost_reason(data: dict) -> str:
    """Explain why the cost could not be computed, without guessing."""
    extraction = [
        item for item in (data.get("extraction") or []) if isinstance(item, dict)
    ]
    named = [
        item
        for item in extraction
        if any(
            marker in str(item.get("name") or "").lower()
            for marker in SMETA_MARKERS
        )
    ]
    if named and all(_int(item.get("chars")) == 0 for item in named):
        return "смета есть, но не распознана"
    if not named:
        return "в документах нет сметы"
    return "в смете нет цен и объёмов"


def _quote_totals(extraction: list[dict], limit: int = 3) -> list[dict]:
    """Collect «ИТОГО …» lines as evidence from the extracted documents."""
    quotes: list[dict] = []
    for document in extraction:
        text = str(document.get("text") or "")
        for line in text.splitlines():
            low = line.lower()
            if any(marker in low for marker in TOTAL_MARKERS) and any(
                ch.isdigit() for ch in line
            ):
                quotes.append(
                    {
                        "type": "quote",
                        "doc": str(document.get("name") or ""),
                        "text": line.strip()[:200],
                    }
                )
                break
        if len(quotes) >= limit:
            break
    return quotes


def classify(result: DeepResult) -> ReviewOutcome:
    """Map the deep result to participate / check / decline."""
    data = result.data or {}
    final = data.get("final") if isinstance(data.get("final"), dict) else {}
    finance = data.get("finance") if isinstance(data.get("finance"), dict) else {}
    extraction = (
        data.get("extraction") if isinstance(data.get("extraction"), list) else []
    )

    raw = str(final.get("verdict") or "unknown")
    price = finance.get("revenue_byn")
    cost = finance.get("cost_total_byn")
    margin = finance.get("margin_byn")

    outcome = ReviewOutcome(
        state=CHECK,
        raw_verdict=raw,
        confidence=_int(final.get("confidence")),
        price_byn=_num(price),
        cost_byn=_num(cost),
        margin_byn=_num(margin),
        margin_percent=_num(finance.get("margin_percent")),
        evidence=_quote_totals(extraction),
        report_path=str(result.paths.html) if result.paths is not None else "",
    )

    if result.error:
        outcome.reason = f"разбор не выполнен: {result.error[:160]}"
        return outcome

    text_chars = sum(_int(document.get("chars")) for document in extraction)
    if not extraction or text_chars < MIN_TEXT_CHARS:
        outcome.reason = "нет извлечённого текста документов"
        return outcome

    # If the model itself says the estimate table could not be read, its
    # numbers are guesses. Never let that become a confident decline.
    digests = data.get("digests") if isinstance(data.get("digests"), list) else []
    unreadable_smeta = [
        digest
        for digest in digests
        if isinstance(digest, dict)
        and digest_is_unreadable(digest)
        and not (digest.get("positions") or [])
        and any(
            marker in str(digest.get("name") or "").lower()
            for marker in SMETA_MARKERS
        )
    ]
    if unreadable_smeta:
        outcome.state = CHECK
        outcome.reason = "смета не распознана — расчёт себестоимости ненадёжен"
        return outcome

    # A cost several times the contract price is not a loss to decline on: it
    # means the estimate is broken (a tariff table read as a ведомость, wrong
    # units). A −300% margin would otherwise look like a confident verdict.
    if (
        outcome.price_byn
        and outcome.cost_byn
        and outcome.cost_byn > outcome.price_byn * MAX_PLAUSIBLE_COST_RATIO
    ):
        outcome.state = CHECK
        ratio = f"{outcome.cost_byn / outcome.price_byn:.1f}".replace(".", ",")
        outcome.reason = (
            f"себестоимость в {ratio} раза "
            "выше цены — расчёт похож на ошибку, нужна проверка"
        )
        return outcome

    estimates = _int(finance.get("model_estimates"))
    ai_estimate = str(finance.get("estimate_source") or "").lower() == "ai"
    if estimates:
        outcome.state = CHECK
        outcome.reason = (
            f"цены по {estimates} позициям — оценка модели, нужна проверка"
        )
        return outcome

    # No cost means no economics: that is "проверить", never "не участвовать".
    # A model verdict of no_go built on "экономику не удалось посчитать" is not
    # a decision, it is a missing input.
    missing: list[str] = []
    if not outcome.price_byn:
        missing.append("цены")
    if not outcome.cost_byn or outcome.cost_byn <= 0:
        missing.append("себестоимости")
    if missing:
        outcome.state = CHECK
        outcome.reason = (
            f"нет {' и '.join(missing)} — нужна ручная проверка"
            f" ({_cost_reason(data)})"
        )
        return outcome

    if raw == "no_go":
        finance_verdict = str(finance.get("verdict") or "").lower()
        # The decline has a legal basis only when the economics themselves are
        # fine. A profitable tender with legal risks is a human decision.
        legal_only = finance_verdict in {"go", "watch"}
        if (
            legal_only
            and outcome.margin_byn is not None
            and outcome.margin_byn >= 0
        ):
            outcome.state = CHECK
            outcome.reason = (
                "экономика положительная, но есть юридические риски — "
                "решение за вами"
            )
            return outcome
        outcome.state = DECLINE
        outcome.reason = str(final.get("headline") or "разбор против участия")
        return outcome

    if raw != "go":
        outcome.state = CHECK
        outcome.reason = str(final.get("headline") or "нужна ручная проверка")
        return outcome

    # raw == "go": numbers are mandatory, otherwise it is only a "check".
    if not outcome.price_byn or outcome.cost_byn is None or outcome.margin_byn is None:
        outcome.state = CHECK
        outcome.reason = "нет цены или себестоимости — не с чем сравнивать"
        return outcome
    if outcome.margin_byn < 0:
        outcome.state = CHECK
        outcome.reason = f"отрицательная маржа {outcome.margin_byn:+.2f} BYN"
        return outcome

    if ai_estimate:
        unpriced = _int(finance.get("unpriced_items"))
        if unpriced >= 2:
            outcome.state = CHECK
            outcome.reason = (
                f"смета ИИ неполная: {unpriced} позиций без цены — нужна проверка"
            )
            return outcome
        share = finance.get("materials_share_percent")
        if share is not None and float(share) < 10.0:
            outcome.state = CHECK
            outcome.reason = (
                f"смета ИИ неполная: материалы — {float(share):.0f}% затрат "
                "(вероятно, не учтены) — нужна проверка"
            )
            return outcome

    if (
        outcome.margin_percent is not None
        and outcome.margin_percent > MAX_PLAUSIBLE_MARGIN_PERCENT
    ):
        outcome.state = CHECK
        outcome.reason = (
            f"маржа {outcome.margin_percent:+.1f}% выглядит завышенной — "
            "проверьте полноту затрат"
        )
        if ai_estimate:
            outcome.reason += " (смета ИИ)"
        return outcome

    outcome.state = PARTICIPATE
    outcome.reason = (
        f"маржа {outcome.margin_byn:+.2f} BYN"
        f" (цена {outcome.price_byn:.2f}, себестоимость {outcome.cost_byn:.2f})"
    )
    if ai_estimate:
        confidence = _int(finance.get("estimate_confidence"))
        outcome.reason += (
            " · смета составлена ИИ, цифры приблизительные"
            f" (уверенность {confidence})"
        )
    return outcome


@dataclass
class ReviewRunner:
    config: Config
    db: Database
    analyzer_factory: Callable[[], DeepAnalyzer] | None = None
    qwen: QwenLifecycle | None = None
    on_done: Callable[[dict, ReviewOutcome], None] | None = None
    _owns_qwen: bool = field(default=False, init=False, repr=False)

    def __post_init__(self) -> None:
        if self.qwen is None:
            self.qwen = QwenLifecycle(self.config)
            self._owns_qwen = True

    def _default_analyzer(self) -> DeepAnalyzer:
        return DeepAnalyzer(self.config, self.db)

    def _process(self, job: dict) -> ReviewOutcome:
        factory = self.analyzer_factory or self._default_analyzer
        analyzer = factory()
        try:
            analyzer.check()
            result = analyzer.analyze(
                job["external_id"],
                source=job["source"],
                send=False,
                include_expired=True,
            )
            outcome = classify(result)
        finally:
            analyzer.close()

        if outcome.error:
            # A failed analysis is not a verdict: keep it retryable and out of
            # the digest until it actually produces a decision.
            self.db.finish_review_job(
                int(job["id"]),
                "error",
                error=outcome.error[:500],
                note=outcome.reason,
            )
            return outcome

        self.db.finish_review_job(
            int(job["id"]),
            "done",
            verdict=outcome.state,
            report_path=outcome.report_path,
            evidence=outcome.evidence,
            note=outcome.reason,
        )
        return outcome

    def run(
        self,
        limit: int = 0,
        *,
        stop_when=None,
    ) -> list[tuple[dict, ReviewOutcome]]:
        """Process the queue from the highest priority down."""
        self.db.init()
        removed = self.db.recover_stale_review_jobs(self.config.deep_job_stale_hours)
        if removed:
            log.warning("Очередь: помечено прерванных разборов: %d", removed)

        if self.db.next_review_job() is None:
            # An empty queue must not cost a 35B model load: the nightly pass
            # often has nothing to do.
            log.info("Разбор: очередь пуста — модель не запускаю")
            return []

        assert self.qwen is not None
        qwen_started = self.qwen.ensure_running()
        ai_lock = SingleInstanceLock(self.config.data_dir / "ai.lock")
        deep_lock = SingleInstanceLock(self.config.data_dir / "deep.lock")
        processed: list[tuple[dict, ReviewOutcome]] = []
        try:
            while limit <= 0 or len(processed) < limit:
                if stop_when is not None and stop_when():
                    break
                job = self.db.next_review_job()
                if job is None:
                    break
                if not self.db.claim_review_job(int(job["id"])):
                    continue

                if not wait_for_lock(
                    ai_lock,
                    timeout=self.config.deep_lock_wait_seconds,
                    interval=self.config.ai_lock_poll_seconds,
                ):
                    self.db.requeue_review_job(int(job["id"]))
                    log.warning("Очередь: ИИ занят, разбор отложен")
                    break
                try:
                    if not wait_for_lock(deep_lock, timeout=60.0, interval=2.0):
                        self.db.requeue_review_job(int(job["id"]))
                        log.warning("Очередь: другой разбор не завершился за 60 с")
                        break
                    try:
                        log.info(
                            "Очередь: разбор %s (приоритет %.1f)",
                            job["external_id"],
                            float(job.get("priority") or 0),
                        )
                        outcome = self._process(job)
                    finally:
                        deep_lock.release()
                except Exception as exc:  # noqa: BLE001 - one job must not stop the pass
                    log.exception("Очередь: разбор %s не удался", job["external_id"])
                    self.db.finish_review_job(
                        int(job["id"]), "error", error=f"{type(exc).__name__}: {exc}"
                    )
                    outcome = ReviewOutcome(
                        state=CHECK,
                        reason=f"ошибка разбора: {type(exc).__name__}",
                        error=str(exc),
                    )
                finally:
                    ai_lock.release()

                processed.append((job, outcome))
                if self.on_done is not None:
                    try:
                        self.on_done(job, outcome)
                    except Exception:  # noqa: BLE001
                        log.exception("Очередь: ошибка обработчика результата")
        finally:
            if qwen_started:
                assert self.qwen is not None
                self.qwen.stop()
        if processed:
            self.db.set_state("pass_review_at", now_iso())
            self.db.set_state("pass_review_processed", str(len(processed)))
        return processed

    def close(self) -> None:
        if self._owns_qwen and self.qwen is not None:
            self.qwen.stop()
        self.db.close()
