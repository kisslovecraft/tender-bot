from __future__ import annotations

import json
import logging
import re
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterable

from .documents import normalize_documents
from .models import Analysis, Tender
from .textutils import is_expired, now_iso

log = logging.getLogger(__name__)

CREATE_TABLE = """
CREATE TABLE IF NOT EXISTS tenders (
    source TEXT NOT NULL,
    external_id TEXT NOT NULL,
    number TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    customer TEXT NOT NULL DEFAULT '',
    procedure TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT '',
    deadline TEXT NOT NULL DEFAULT '',
    price_raw TEXT NOT NULL DEFAULT '',
    price_byn REAL,
    region TEXT NOT NULL DEFAULT '',
    industry TEXT NOT NULL DEFAULT '',
    published TEXT NOT NULL DEFAULT '',
    delivery_place TEXT NOT NULL DEFAULT '',
    okrb TEXT NOT NULL DEFAULT '',
    contact TEXT NOT NULL DEFAULT '',
    detail_loaded INTEGER NOT NULL DEFAULT 0,
    detail_rechecked INTEGER NOT NULL DEFAULT 0,
    lots_json TEXT NOT NULL DEFAULT '[]',
    documents_json TEXT NOT NULL DEFAULT '[]',
    detail_text TEXT NOT NULL DEFAULT '',
    search_query TEXT NOT NULL DEFAULT '',
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    ai_score INTEGER,
    ai_relevant INTEGER,
    ai_category TEXT NOT NULL DEFAULT '',
    ai_topic TEXT NOT NULL DEFAULT '',
    ai_reason TEXT NOT NULL DEFAULT '',
    ai_signals_json TEXT NOT NULL DEFAULT '[]',
    ai_model TEXT NOT NULL DEFAULT '',
    ai_criteria_hash TEXT NOT NULL DEFAULT '',
    ai_guardrails_version TEXT NOT NULL DEFAULT '',
    ai_error TEXT NOT NULL DEFAULT '',
    ai_attempts INTEGER NOT NULL DEFAULT 0,
    analyzed_at TEXT,
    notified_at TEXT,
    gate_state TEXT NOT NULL DEFAULT '',
    gate_reason TEXT NOT NULL DEFAULT '',
    gate_priority REAL NOT NULL DEFAULT 0,
    gate_checked_at TEXT,
    scope_state TEXT NOT NULL DEFAULT '',
    scope_kind TEXT NOT NULL DEFAULT '',
    scope_reason TEXT NOT NULL DEFAULT '',
    scope_source TEXT NOT NULL DEFAULT '',
    scope_checked_at TEXT,
    PRIMARY KEY (source, external_id)
);
"""

CREATE_STATE_TABLE = """
CREATE TABLE IF NOT EXISTS bot_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT ''
);
"""

CREATE_ICETRADE_CARDS = """
CREATE TABLE IF NOT EXISTS icetrade_cards (
    card_id TEXT PRIMARY KEY,
    source TEXT NOT NULL DEFAULT '',
    external_id TEXT NOT NULL DEFAULT ''
);
"""

CREATE_DEEP_TABLE = """
CREATE TABLE IF NOT EXISTS deep_analyses (
    source TEXT NOT NULL,
    external_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    model TEXT NOT NULL DEFAULT '',
    verdict TEXT NOT NULL DEFAULT '',
    confidence INTEGER NOT NULL DEFAULT 0,
    revenue_byn REAL,
    cost_byn REAL,
    margin_byn REAL,
    margin_percent REAL,
    documents_count INTEGER NOT NULL DEFAULT 0,
    extracted_chars INTEGER NOT NULL DEFAULT 0,
    report_path TEXT NOT NULL DEFAULT '',
    result_json TEXT NOT NULL DEFAULT '{}',
    error TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (source, external_id)
);
"""

CREATE_DEEP_QUEUE = """
CREATE TABLE IF NOT EXISTS deep_queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    external_id TEXT NOT NULL,
    chat_id TEXT NOT NULL DEFAULT '',
    message_id INTEGER NOT NULL DEFAULT 0,
    thread_id INTEGER NOT NULL DEFAULT 0,
    callback_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '',
    verdict TEXT NOT NULL DEFAULT '',
    report_path TEXT NOT NULL DEFAULT '',
    progress INTEGER NOT NULL DEFAULT 0,
    stage TEXT NOT NULL DEFAULT ''
);
"""

CREATE_TELEGRAM_CALLBACKS = """
CREATE TABLE IF NOT EXISTS telegram_callbacks (
    callback_id TEXT PRIMARY KEY,
    received_at TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT '',
    external_id TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL DEFAULT ''
);
"""

CREATE_REVIEW_QUEUE = """
CREATE TABLE IF NOT EXISTS review_queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    external_id TEXT NOT NULL,
    priority REAL NOT NULL DEFAULT 0,
    state TEXT NOT NULL DEFAULT 'pending',
    reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    verdict TEXT NOT NULL DEFAULT '',
    report_path TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    evidence_json TEXT NOT NULL DEFAULT '[]',
    note TEXT NOT NULL DEFAULT ''
);
"""

CREATE_PRICE_CACHE = """
CREATE TABLE IF NOT EXISTS price_web_cache (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    url TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL,
    price REAL NOT NULL,
    unit TEXT NOT NULL DEFAULT '',
    currency TEXT NOT NULL DEFAULT 'BYN',
    fetched_at TEXT NOT NULL
);
"""

CREATE_SEARCH_CACHE = """
CREATE TABLE IF NOT EXISTS search_cache (
    query_key TEXT PRIMARY KEY,
    query_text TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '[]',
    fetched_at TEXT NOT NULL
);
"""

CREATE_SCOPE_CACHE = """
CREATE TABLE IF NOT EXISTS scope_cache (
    cache_key TEXT PRIMARY KEY,
    scope TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT '',
    object_place TEXT NOT NULL DEFAULT 'unknown',
    reason TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
"""

CREATE_TENDER_PROPOSALS = """
CREATE TABLE IF NOT EXISTS tender_proposals (
    source TEXT NOT NULL,
    external_id TEXT NOT NULL,
    lot_id INTEGER NOT NULL DEFAULT 1,
    url TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT '',
    participants INTEGER,
    min_price_byn REAL,
    max_price_byn REAL,
    winner_price_byn REAL,
    winner_reg TEXT NOT NULL DEFAULT '',
    winner_name TEXT NOT NULL DEFAULT '',
    bids_json TEXT NOT NULL DEFAULT '[]',
    checked_at TEXT NOT NULL,
    PRIMARY KEY (source, external_id, lot_id)
);
"""

# One row per lot with a published winner: the customer's starting price and
# the price the procedure closed at. This is the dataset future models learn
# from («сколько просили — за сколько закрылось»), so keep it SQL-queryable.
OUTCOMES_VIEW = """
CREATE VIEW IF NOT EXISTS tender_outcomes AS
SELECT
    t.source,
    t.external_id,
    t.number,
    t.title,
    t.customer,
    t.okrb,
    t.industry,
    t.region,
    t.delivery_place,
    t.published,
    t.deadline,
    t.status,
    t.price_byn AS asked_price_byn,
    p.lot_id,
    (
        SELECT COUNT(*) FROM tender_proposals q
        WHERE q.source = t.source AND q.external_id = t.external_id
    ) AS lot_count,
    p.participants,
    p.min_price_byn,
    p.max_price_byn,
    p.winner_price_byn AS closed_price_byn,
    CASE
        WHEN t.price_byn > 0
         AND p.winner_price_byn IS NOT NULL
         AND (
            SELECT COUNT(*) FROM tender_proposals q
            WHERE q.source = t.source AND q.external_id = t.external_id
         ) = 1
        THEN ROUND(
            (p.winner_price_byn - t.price_byn) * 100.0 / t.price_byn, 2
        )
    END AS discount_pct,
    p.winner_reg,
    p.winner_name,
    p.bids_json,
    p.checked_at
FROM tenders t
JOIN tender_proposals p
  ON p.source = t.source AND p.external_id = t.external_id
WHERE p.winner_price_byn IS NOT NULL;
"""

INDEXES = """
CREATE INDEX IF NOT EXISTS idx_tenders_analyzed ON tenders(analyzed_at);
CREATE INDEX IF NOT EXISTS idx_tenders_score ON tenders(ai_score);
CREATE INDEX IF NOT EXISTS idx_tenders_notified ON tenders(notified_at);
CREATE INDEX IF NOT EXISTS idx_tenders_last_seen ON tenders(last_seen_at);
CREATE INDEX IF NOT EXISTS idx_deep_queue_status ON deep_queue(status, id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_deep_queue_active
    ON deep_queue(source, external_id) WHERE status IN ('pending', 'running');
CREATE INDEX IF NOT EXISTS idx_review_queue_state
    ON review_queue(state, priority DESC, id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_review_queue_active
    ON review_queue(source, external_id) WHERE state IN ('pending', 'running');
CREATE INDEX IF NOT EXISTS idx_price_web_cache_source
    ON price_web_cache(source);
CREATE INDEX IF NOT EXISTS idx_tender_proposals_checked
    ON tender_proposals(checked_at);
CREATE INDEX IF NOT EXISTS idx_telegram_callbacks_received
    ON telegram_callbacks(received_at);
CREATE INDEX IF NOT EXISTS idx_scope_cache_created
    ON scope_cache(created_at);
CREATE INDEX IF NOT EXISTS idx_search_cache_fetched
    ON search_cache(fetched_at);
"""

REQUIRED_COLUMNS: dict[str, str] = {
    "number": "TEXT NOT NULL DEFAULT ''",
    "customer": "TEXT NOT NULL DEFAULT ''",
    "procedure": "TEXT NOT NULL DEFAULT ''",
    "status": "TEXT NOT NULL DEFAULT ''",
    "deadline": "TEXT NOT NULL DEFAULT ''",
    "price_raw": "TEXT NOT NULL DEFAULT ''",
    "price_byn": "REAL",
    "region": "TEXT NOT NULL DEFAULT ''",
    "industry": "TEXT NOT NULL DEFAULT ''",
    "published": "TEXT NOT NULL DEFAULT ''",
    "delivery_place": "TEXT NOT NULL DEFAULT ''",
    "okrb": "TEXT NOT NULL DEFAULT ''",
    "contact": "TEXT NOT NULL DEFAULT ''",
    "detail_loaded": "INTEGER NOT NULL DEFAULT 0",
    "detail_rechecked": "INTEGER NOT NULL DEFAULT 0",
    "lots_json": "TEXT NOT NULL DEFAULT '[]'",
    "documents_json": "TEXT NOT NULL DEFAULT '[]'",
    "detail_text": "TEXT NOT NULL DEFAULT ''",
    "search_query": "TEXT NOT NULL DEFAULT ''",
    "first_seen_at": "TEXT NOT NULL DEFAULT ''",
    "last_seen_at": "TEXT NOT NULL DEFAULT ''",
    "ai_score": "INTEGER",
    "ai_relevant": "INTEGER",
    "ai_category": "TEXT NOT NULL DEFAULT ''",
    "ai_topic": "TEXT NOT NULL DEFAULT ''",
    "ai_reason": "TEXT NOT NULL DEFAULT ''",
    "ai_signals_json": "TEXT NOT NULL DEFAULT '[]'",
    "ai_model": "TEXT NOT NULL DEFAULT ''",
    "ai_criteria_hash": "TEXT NOT NULL DEFAULT ''",
    "ai_guardrails_version": "TEXT NOT NULL DEFAULT ''",
    "ai_error": "TEXT NOT NULL DEFAULT ''",
    "ai_attempts": "INTEGER NOT NULL DEFAULT 0",
    "analyzed_at": "TEXT",
    "notified_at": "TEXT",
    "gate_state": "TEXT NOT NULL DEFAULT ''",
    "gate_reason": "TEXT NOT NULL DEFAULT ''",
    "gate_priority": "REAL NOT NULL DEFAULT 0",
    "gate_checked_at": "TEXT",
    "scope_state": "TEXT NOT NULL DEFAULT ''",
    "scope_kind": "TEXT NOT NULL DEFAULT ''",
    "scope_reason": "TEXT NOT NULL DEFAULT ''",
    "scope_source": "TEXT NOT NULL DEFAULT ''",
    "scope_checked_at": "TEXT",
}

# Columns added to deep_queue after the first release. CREATE_DEEP_QUEUE
# already contains them for new databases; this mapping migrates old ones.
REQUIRED_DEEP_QUEUE_COLUMNS: dict[str, str] = {
    "progress": "INTEGER NOT NULL DEFAULT 0",
    "stage": "TEXT NOT NULL DEFAULT ''",
}

REQUIRED_REVIEW_QUEUE_COLUMNS: dict[str, str] = {
    "evidence_json": "TEXT NOT NULL DEFAULT '[]'",
    "note": "TEXT NOT NULL DEFAULT ''",
}

REQUIRED_TENDER_PROPOSALS_COLUMNS: dict[str, str] = {
    "winner_reg": "TEXT NOT NULL DEFAULT ''",
    "winner_name": "TEXT NOT NULL DEFAULT ''",
}


def _load_json(value: str | None, default):
    if not value:
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError, json.JSONDecodeError):
        return default


class Database:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._conn: sqlite3.Connection | None = None

    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(self.path, timeout=30)
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
        return self._conn

    def init(self) -> None:
        self.conn.executescript(CREATE_TABLE)
        self.conn.executescript(CREATE_STATE_TABLE)
        self.conn.executescript(CREATE_ICETRADE_CARDS)
        self.conn.executescript(CREATE_DEEP_TABLE)
        self.conn.executescript(CREATE_DEEP_QUEUE)
        self.conn.executescript(CREATE_TELEGRAM_CALLBACKS)
        self.conn.executescript(CREATE_REVIEW_QUEUE)
        self.conn.executescript(CREATE_PRICE_CACHE)
        self.conn.executescript(CREATE_SEARCH_CACHE)
        self.conn.executescript(CREATE_SCOPE_CACHE)
        self.conn.executescript(CREATE_TENDER_PROPOSALS)
        self._ensure_columns()
        self.conn.executescript(OUTCOMES_VIEW)
        self.conn.executescript(INDEXES)
        self.conn.commit()

    def _ensure_columns(self) -> None:
        for table, required in (
            ("tenders", REQUIRED_COLUMNS),
            ("deep_queue", REQUIRED_DEEP_QUEUE_COLUMNS),
            ("review_queue", REQUIRED_REVIEW_QUEUE_COLUMNS),
            ("tender_proposals", REQUIRED_TENDER_PROPOSALS_COLUMNS),
        ):
            existing = {
                row["name"]
                for row in self.conn.execute(f"PRAGMA table_info({table})")
            }
            for name, declaration in required.items():
                if name not in existing:
                    log.info("Добавляю отсутствующую колонку %s.%s", table, name)
                    self.conn.execute(
                        f"ALTER TABLE {table} ADD COLUMN {name} {declaration}"
                    )
        self.conn.commit()

    def _upsert_tender_row(
        self, tender: Tender, first_seen: str, now: str
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO tenders (
                source, external_id, number, url, title, customer, procedure,
                status, deadline, price_raw, price_byn, region, industry,
                published, delivery_place, okrb, search_query,
                first_seen_at, last_seen_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(source, external_id) DO UPDATE SET
                number = excluded.number,
                url = excluded.url,
                title = CASE
                    WHEN tenders.detail_loaded = 1 THEN tenders.title
                    ELSE COALESCE(NULLIF(excluded.title, ''), tenders.title)
                END,
                customer = CASE
                    WHEN tenders.detail_loaded = 1 THEN tenders.customer
                    ELSE COALESCE(NULLIF(excluded.customer, ''), tenders.customer)
                END,
                procedure = CASE
                    WHEN tenders.detail_loaded = 1 THEN tenders.procedure
                    ELSE COALESCE(NULLIF(excluded.procedure, ''), tenders.procedure)
                END,
                status = COALESCE(NULLIF(excluded.status, ''), tenders.status),
                deadline = COALESCE(NULLIF(excluded.deadline, ''), tenders.deadline),
                price_raw = CASE
                    WHEN tenders.detail_loaded = 1 THEN tenders.price_raw
                    ELSE COALESCE(NULLIF(excluded.price_raw, ''), tenders.price_raw)
                END,
                price_byn = CASE
                    WHEN tenders.detail_loaded = 1 THEN tenders.price_byn
                    ELSE COALESCE(excluded.price_byn, tenders.price_byn)
                END,
                region = COALESCE(NULLIF(excluded.region, ''), tenders.region),
                industry = COALESCE(NULLIF(excluded.industry, ''), tenders.industry),
                published = COALESCE(NULLIF(excluded.published, ''), tenders.published),
                delivery_place = COALESCE(NULLIF(excluded.delivery_place, ''), tenders.delivery_place),
                okrb = COALESCE(NULLIF(excluded.okrb, ''), tenders.okrb),
                search_query = COALESCE(NULLIF(excluded.search_query, ''), tenders.search_query),
                last_seen_at = excluded.last_seen_at
            """,
            (
                tender.source,
                tender.external_id,
                tender.number,
                tender.url,
                tender.title,
                tender.customer,
                tender.procedure,
                tender.status,
                tender.deadline,
                tender.price_raw,
                tender.price_byn,
                tender.region,
                tender.industry,
                tender.published,
                tender.delivery_place,
                tender.okrb,
                tender.search_query,
                first_seen,
                now,
            ),
        )

    def upsert_tender(self, tender: Tender) -> Tender:
        now = now_iso()
        row = self.conn.execute(
            "SELECT first_seen_at FROM tenders WHERE source = ? AND external_id = ?",
            (tender.source, tender.external_id),
        ).fetchone()
        first_seen = row["first_seen_at"] if row and row["first_seen_at"] else now
        self._upsert_tender_row(tender, first_seen, now)
        self.conn.commit()
        stored = self.get_tender(tender.source, tender.external_id)
        return stored or tender

    def get_tender(self, source: str, external_id: str) -> Tender | None:
        row = self.conn.execute(
            "SELECT * FROM tenders WHERE source = ? AND external_id = ?",
            (source, external_id),
        ).fetchone()
        return self._row_to_tender(row) if row else None

    def known_external_ids(
        self,
        source: str,
        external_ids: Iterable[str],
    ) -> set[str]:
        """Return the subset of ids that already exist in the DB."""
        ids = [str(external_id) for external_id in external_ids if external_id]
        if not ids:
            return set()
        placeholders = ",".join("?" for _ in ids)
        rows = self.conn.execute(
            f"SELECT external_id FROM tenders "
            f"WHERE source = ? AND external_id IN ({placeholders})",
            (source, *ids),
        ).fetchall()
        return {row["external_id"] for row in rows}

    def analyzed_external_ids(
        self,
        source: str,
        external_ids: Iterable[str],
    ) -> set[str]:
        """Return ids among the given ones that already have an analysis."""
        ids = [str(external_id) for external_id in external_ids if external_id]
        if not ids:
            return set()
        placeholders = ",".join("?" for _ in ids)
        rows = self.conn.execute(
            f"SELECT external_id FROM tenders "
            f"WHERE source = ? AND external_id IN ({placeholders}) "
            f"AND analyzed_at IS NOT NULL",
            (source, *ids),
        ).fetchall()
        return {row["external_id"] for row in rows}

    def suitable_tenders(
        self,
        min_score: int,
        source: str | None = None,
    ) -> list[Tender]:
        """Return all tenders with a successful analysis at or above min_score.

        Used for the report and digest: they must include every currently
        suitable tender, including ones that are no longer returned by the
        current site listing.
        """
        query = (
            "SELECT * FROM tenders "
            "WHERE ai_score >= ? AND analyzed_at IS NOT NULL "
            "AND (ai_error IS NULL OR ai_error = '')"
        )
        params: list[object] = [min_score]
        if source:
            query += " AND source = ?"
            params.append(source)
        query += " ORDER BY deadline, ai_score DESC"
        rows = self.conn.execute(query, params).fetchall()
        return [self._row_to_tender(row) for row in rows]

    def _row_to_tender(self, row: sqlite3.Row) -> Tender:
        return Tender(
            source=row["source"],
            external_id=row["external_id"],
            number=row["number"] or "",
            url=row["url"] or "",
            title=row["title"] or "",
            customer=row["customer"] or "",
            procedure=row["procedure"] or "",
            status=row["status"] or "",
            deadline=row["deadline"] or "",
            price_raw=row["price_raw"] or "",
            price_byn=row["price_byn"],
            region=row["region"] or "",
            industry=row["industry"] or "",
            published=row["published"] or "",
            delivery_place=row["delivery_place"] or "",
            okrb=row["okrb"] or "",
            contact=row["contact"] or "",
            detail_loaded=bool(row["detail_loaded"]),
            detail_rechecked=bool(row["detail_rechecked"]),
            lots=_load_json(row["lots_json"], []),
            documents=normalize_documents(_load_json(row["documents_json"], [])),
            detail_text=row["detail_text"] or "",
            search_query=row["search_query"] or "",
            first_seen_at=row["first_seen_at"] or "",
            last_seen_at=row["last_seen_at"] or "",
        )

    def save_detail(self, tender: Tender) -> None:
        self.conn.execute(
            """
            UPDATE tenders SET
                title = COALESCE(NULLIF(?, ''), title),
                customer = COALESCE(NULLIF(?, ''), customer),
                procedure = COALESCE(NULLIF(?, ''), procedure),
                status = COALESCE(NULLIF(?, ''), status),
                deadline = COALESCE(NULLIF(?, ''), deadline),
                price_raw = COALESCE(NULLIF(?, ''), price_raw),
                price_byn = COALESCE(?, price_byn),
                region = COALESCE(NULLIF(?, ''), region),
                industry = COALESCE(NULLIF(?, ''), industry),
                published = COALESCE(NULLIF(?, ''), published),
                delivery_place = COALESCE(NULLIF(?, ''), delivery_place),
                okrb = COALESCE(NULLIF(?, ''), okrb),
                contact = COALESCE(NULLIF(?, ''), contact),
                detail_loaded = CASE WHEN ? THEN 1 ELSE detail_loaded END,
                detail_rechecked = CASE WHEN ? THEN 1 ELSE detail_rechecked END,
                lots_json = ?,
                documents_json = ?,
                detail_text = ?
            WHERE source = ? AND external_id = ?
            """,
            (
                tender.title,
                tender.customer,
                tender.procedure,
                tender.status,
                tender.deadline,
                tender.price_raw,
                tender.price_byn,
                tender.region,
                tender.industry,
                tender.published,
                tender.delivery_place,
                tender.okrb,
                tender.contact,
                1 if tender.detail_loaded else 0,
                1 if tender.detail_rechecked else 0,
                json.dumps(tender.lots, ensure_ascii=False),
                json.dumps(tender.documents, ensure_ascii=False),
                tender.detail_text,
                tender.source,
                tender.external_id,
            ),
        )
        self.conn.commit()

    def save_analysis(self, tender: Tender, analysis: Analysis) -> None:
        analyzed_at = analysis.analyzed_at or now_iso()
        params = (
            analysis.score,
            1 if analysis.relevant else 0,
            analysis.category,
            analysis.topic,
            analysis.reason,
            json.dumps(analysis.signals, ensure_ascii=False),
            analysis.model,
            analysis.criteria_hash,
            analysis.guardrails_version,
            analysis.error,
            analyzed_at,
            tender.source,
            tender.external_id,
        )
        cursor = self.conn.execute(
            """
            UPDATE tenders SET
                ai_score = ?,
                ai_relevant = ?,
                ai_category = ?,
                ai_topic = ?,
                ai_reason = ?,
                ai_signals_json = ?,
                ai_model = ?,
                ai_criteria_hash = ?,
                ai_guardrails_version = ?,
                ai_error = ?,
                ai_attempts = ai_attempts + 1,
                analyzed_at = ?
            WHERE source = ? AND external_id = ?
            """,
            params,
        )
        if cursor.rowcount == 0:
            self.upsert_tender(tender)
            self.conn.execute(
                """
                UPDATE tenders SET
                    ai_score = ?,
                    ai_relevant = ?,
                    ai_category = ?,
                    ai_topic = ?,
                    ai_reason = ?,
                    ai_signals_json = ?,
                    ai_model = ?,
                    ai_criteria_hash = ?,
                    ai_guardrails_version = ?,
                    ai_error = ?,
                    ai_attempts = ai_attempts + 1,
                    analyzed_at = ?
                WHERE source = ? AND external_id = ?
                """,
                params,
            )
        self.conn.commit()

    def get_analysis(self, source: str, external_id: str) -> Analysis | None:
        row = self.conn.execute(
            """
            SELECT ai_score, ai_relevant, ai_category, ai_topic, ai_reason,
                   ai_signals_json, ai_model, ai_criteria_hash, ai_guardrails_version,
                   ai_error, ai_attempts, analyzed_at
            FROM tenders WHERE source = ? AND external_id = ?
            """,
            (source, external_id),
        ).fetchone()
        if not row or not row["analyzed_at"]:
            return None
        return Analysis(
            score=row["ai_score"] or 0,
            relevant=bool(row["ai_relevant"]),
            category=row["ai_category"] or "",
            topic=row["ai_topic"] or "",
            reason=row["ai_reason"] or "",
            signals=_load_json(row["ai_signals_json"], []),
            model=row["ai_model"] or "",
            criteria_hash=row["ai_criteria_hash"] or "",
            guardrails_version=row["ai_guardrails_version"] or "",
            error=row["ai_error"] or "",
            analyzed_at=row["analyzed_at"] or "",
            attempts=row["ai_attempts"] or 0,
        )

    def needs_analysis(
        self,
        source: str,
        external_id: str,
        *,
        criteria_hash: str | None = None,
        guardrails_version: str | None = None,
        model: str | None = None,
    ) -> bool:
        row = self.conn.execute(
            "SELECT ai_score, ai_error, ai_attempts, analyzed_at, ai_model, "
            "ai_criteria_hash, ai_guardrails_version FROM tenders "
            "WHERE source = ? AND external_id = ?",
            (source, external_id),
        ).fetchone()
        if row is None or not row["analyzed_at"]:
            return True
        if row["ai_score"] is None and not row["ai_error"]:
            return True
        if row["ai_error"] and (row["ai_attempts"] or 0) < 3:
            return True
        # Prefilter decisions do not depend on criteria, guardrails or model.
        # Re-running them every cycle would only add noise.
        if row["ai_model"] == "prefilter":
            return False
        if criteria_hash is not None and row["ai_criteria_hash"] != criteria_hash:
            return True
        if (
            guardrails_version is not None
            and row["ai_guardrails_version"] != guardrails_version
        ):
            return True
        if model is not None and row["ai_model"] != model:
            return True
        return False

    def is_notified(self, source: str, external_id: str) -> bool:
        row = self.conn.execute(
            "SELECT notified_at FROM tenders WHERE source = ? AND external_id = ?",
            (source, external_id),
        ).fetchone()
        return bool(row and row["notified_at"])

    def mark_notified(self, tenders: Iterable[Tender]) -> None:
        now = now_iso()
        rows = [(now, tender.source, tender.external_id) for tender in tenders]
        if not rows:
            return
        self.conn.executemany(
            "UPDATE tenders SET notified_at = ? WHERE source = ? AND external_id = ?",
            rows,
        )
        self.conn.commit()

    # -- deep analysis -------------------------------------------------------
    def save_deep_analysis(
        self,
        source: str,
        external_id: str,
        *,
        model: str,
        verdict: str,
        confidence: int,
        revenue_byn: float,
        cost_byn: float,
        margin_byn: float,
        margin_percent: float,
        documents_count: int,
        extracted_chars: int,
        report_path: str,
        result_json: str,
        error: str = "",
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO deep_analyses (
                source, external_id, created_at, model, verdict, confidence,
                revenue_byn, cost_byn, margin_byn, margin_percent,
                documents_count, extracted_chars, report_path, result_json, error
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(source, external_id) DO UPDATE SET
                created_at = excluded.created_at,
                model = excluded.model,
                verdict = excluded.verdict,
                confidence = excluded.confidence,
                revenue_byn = excluded.revenue_byn,
                cost_byn = excluded.cost_byn,
                margin_byn = excluded.margin_byn,
                margin_percent = excluded.margin_percent,
                documents_count = excluded.documents_count,
                extracted_chars = excluded.extracted_chars,
                report_path = excluded.report_path,
                result_json = excluded.result_json,
                error = excluded.error
            """,
            (
                source,
                external_id,
                now_iso(),
                model,
                verdict,
                int(confidence),
                revenue_byn,
                cost_byn,
                margin_byn,
                margin_percent,
                int(documents_count),
                int(extracted_chars),
                report_path,
                result_json,
                error,
            ),
        )
        self.conn.commit()

    def get_deep_analysis(self, source: str, external_id: str) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM deep_analyses WHERE source = ? AND external_id = ?",
            (source, external_id),
        ).fetchone()
        if row is None:
            return None
        result = dict(row)
        result["result"] = _load_json(result.get("result_json"), {})
        return result

    def deep_candidates(
        self,
        min_score: int,
        *,
        include_expired: bool = False,
        only_pending: bool = True,
    ) -> list[Tender]:
        query = (
            "SELECT t.* FROM tenders t "
            "WHERE t.ai_score >= ? AND t.analyzed_at IS NOT NULL "
            "AND (t.ai_error IS NULL OR t.ai_error = '')"
        )
        if only_pending:
            query += (
                " AND NOT EXISTS ("
                "SELECT 1 FROM deep_analyses d "
                "WHERE d.source = t.source AND d.external_id = t.external_id "
                "AND (d.error IS NULL OR d.error = '')"
                ")"
            )
        query += " ORDER BY t.ai_score DESC, t.deadline, t.external_id"
        rows = self.conn.execute(query, (min_score,)).fetchall()
        candidates = [self._row_to_tender(row) for row in rows]
        if not include_expired:
            candidates = [tender for tender in candidates if not is_expired(tender.deadline)]
        return candidates

    def deep_stats(self) -> dict[str, int | str | None]:
        def scalar(sql: str, params: tuple = ()):
            row = self.conn.execute(sql, params).fetchone()
            return row[0] if row else 0

        return {
            "deep_total": scalar("SELECT COUNT(*) FROM deep_analyses"),
            "deep_ok": scalar("SELECT COUNT(*) FROM deep_analyses WHERE error = ''"),
            "deep_errors": scalar("SELECT COUNT(*) FROM deep_analyses WHERE error != ''"),
            "deep_last_at": scalar("SELECT MAX(created_at) FROM deep_analyses"),
            "deep_queued": scalar(
                "SELECT COUNT(*) FROM deep_queue WHERE status = 'pending'"
            ),
            "deep_running": scalar(
                "SELECT COUNT(*) FROM deep_queue WHERE status = 'running'"
            ),
        }

    # -- Telegram button queue -----------------------------------------------
    def enqueue_deep_callback(
        self,
        *,
        callback_id: str,
        source: str,
        external_id: str,
        chat_id: str,
        message_id: int,
        thread_id: int,
        cooldown_minutes: int = 60,
    ) -> tuple[str, int | None]:
        """Register a button click and enqueue a deep job atomically.

        Returns ``(status, job_id)`` where status is one of ``queued``,
        ``duplicate``, ``active`` or ``cooldown``. The callback id is stored
        even when the click is rejected, so a Telegram retry cannot create a
        second job.
        """
        now = now_iso()
        # Never leave an implicit transaction open before BEGIN IMMEDIATE.
        self.conn.commit()
        try:
            self.conn.execute("BEGIN IMMEDIATE")
            cursor = self.conn.execute(
                """
                INSERT OR IGNORE INTO telegram_callbacks (
                    callback_id, received_at, source, external_id, action
                ) VALUES (?, ?, ?, ?, 'deep')
                """,
                (callback_id, now, source, external_id),
            )
            if cursor.rowcount == 0:
                self.conn.rollback()
                return "duplicate", None

            active = self.conn.execute(
                """
                SELECT id FROM deep_queue
                WHERE source = ? AND external_id = ?
                  AND status IN ('pending', 'running')
                ORDER BY id LIMIT 1
                """,
                (source, external_id),
            ).fetchone()
            if active is not None:
                self.conn.commit()
                return "active", int(active["id"])

            if cooldown_minutes > 0:
                cutoff = (
                    datetime.now() - timedelta(minutes=cooldown_minutes)
                ).isoformat(timespec="seconds")
                recent = self.conn.execute(
                    """
                    SELECT id FROM deep_queue
                    WHERE source = ? AND external_id = ? AND status = 'done'
                      AND finished_at IS NOT NULL AND finished_at >= ?
                    ORDER BY id DESC LIMIT 1
                    """,
                    (source, external_id, cutoff),
                ).fetchone()
                if recent is None:
                    recent = self.conn.execute(
                        """
                        SELECT 1 FROM deep_analyses
                        WHERE source = ? AND external_id = ?
                          AND (error IS NULL OR error = '')
                          AND created_at >= ?
                        LIMIT 1
                        """,
                        (source, external_id, cutoff),
                    ).fetchone()
                if recent is not None:
                    self.conn.commit()
                    return "cooldown", None

            cursor = self.conn.execute(
                """
                INSERT INTO deep_queue (
                    source, external_id, chat_id, message_id, thread_id,
                    callback_id, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)
                """,
                (
                    source,
                    external_id,
                    str(chat_id),
                    int(message_id),
                    int(thread_id),
                    callback_id,
                    now,
                ),
            )
            self.conn.commit()
            return "queued", int(cursor.lastrowid)
        except Exception:
            self.conn.rollback()
            raise

    def next_deep_job(self) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM deep_queue WHERE status = 'pending' ORDER BY id LIMIT 1"
        ).fetchone()
        return dict(row) if row else None

    def claim_deep_job(self, job_id: int) -> bool:
        cursor = self.conn.execute(
            """
            UPDATE deep_queue
            SET status = 'running', started_at = ?, attempts = attempts + 1
            WHERE id = ? AND status = 'pending'
            """,
            (now_iso(), int(job_id)),
        )
        self.conn.commit()
        return cursor.rowcount > 0

    def requeue_deep_job(self, job_id: int) -> None:
        """Return a claimed job to the queue after a clean worker shutdown."""
        self.conn.execute(
            """
            UPDATE deep_queue
            SET status = 'pending', started_at = NULL
            WHERE id = ? AND status = 'running'
            """,
            (int(job_id),),
        )
        self.conn.commit()

    def update_deep_progress(
        self, job_id: int, progress: int, stage: str = ""
    ) -> None:
        self.conn.execute(
            "UPDATE deep_queue SET progress = ?, stage = ? WHERE id = ?",
            (max(0, min(100, int(progress))), str(stage), int(job_id)),
        )
        self.conn.commit()

    def finish_deep_job(
        self,
        job_id: int,
        status: str,
        *,
        error: str = "",
        verdict: str = "",
        report_path: str = "",
    ) -> None:
        self.conn.execute(
            """
            UPDATE deep_queue
            SET status = ?, finished_at = ?, error = ?, verdict = ?, report_path = ?
            WHERE id = ?
            """,
            (
                status,
                now_iso(),
                error,
                verdict,
                report_path,
                int(job_id),
            ),
        )
        self.conn.commit()

    def get_deep_job(self, job_id: int) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM deep_queue WHERE id = ?", (int(job_id),)
        ).fetchone()
        return dict(row) if row else None

    def active_deep_job(self, source: str, external_id: str) -> dict | None:
        row = self.conn.execute(
            """
            SELECT * FROM deep_queue
            WHERE source = ? AND external_id = ?
              AND status IN ('pending', 'running')
            ORDER BY id LIMIT 1
            """,
            (source, external_id),
        ).fetchone()
        return dict(row) if row else None

    def latest_deep_job(self, source: str, external_id: str) -> dict | None:
        row = self.conn.execute(
            """
            SELECT * FROM deep_queue
            WHERE source = ? AND external_id = ?
            ORDER BY id DESC LIMIT 1
            """,
            (source, external_id),
        ).fetchone()
        return dict(row) if row else None

    def deep_queue_position(self, job_id: int) -> int:
        row = self.conn.execute(
            """
            SELECT COUNT(*) FROM deep_queue
            WHERE status = 'pending' AND id <= ?
            """,
            (int(job_id),),
        ).fetchone()
        return int(row[0]) if row else 0

    def recover_stale_deep_jobs(self, max_age_hours: int = 6) -> int:
        """Mark jobs left in ``running`` by a crashed worker as failed."""
        cutoff = (
            datetime.now() - timedelta(hours=max_age_hours)
        ).isoformat(timespec="seconds")
        cursor = self.conn.execute(
            """
            UPDATE deep_queue
            SET status = 'error', finished_at = ?,
                error = 'задача прервана: worker перезапущен'
            WHERE status = 'running'
              AND (started_at IS NULL OR started_at < ?)
            """,
            (now_iso(), cutoff),
        )
        self.conn.commit()
        return cursor.rowcount

    def cleanup_deep_state(self, retention_days: int = 30) -> int:
        """Remove old finished jobs and callback ids."""
        cutoff = (
            datetime.now() - timedelta(days=retention_days)
        ).isoformat(timespec="seconds")
        jobs = self.conn.execute(
            """
            DELETE FROM deep_queue
            WHERE status IN ('done', 'error') AND finished_at IS NOT NULL
              AND finished_at < ?
            """,
            (cutoff,),
        ).rowcount
        callbacks = self.conn.execute(
            "DELETE FROM telegram_callbacks WHERE received_at < ?",
            (cutoff,),
        ).rowcount
        self.conn.commit()
        return max(0, jobs) + max(0, callbacks)

    def get_stats(self) -> dict[str, int | str | None]:
        def scalar(sql: str, params: tuple = ()):
            row = self.conn.execute(sql, params).fetchone()
            return row[0] if row else 0

        return {
            "total": scalar("SELECT COUNT(*) FROM tenders"),
            "analyzed": scalar("SELECT COUNT(*) FROM tenders WHERE analyzed_at IS NOT NULL"),
            "high_score": scalar("SELECT COUNT(*) FROM tenders WHERE ai_score >= 6"),
            "notified": scalar("SELECT COUNT(*) FROM tenders WHERE notified_at IS NOT NULL"),
            "errors": scalar("SELECT COUNT(*) FROM tenders WHERE ai_error != ''"),
            "last_analyzed_at": scalar("SELECT MAX(analyzed_at) FROM tenders"),
        }

    def get_state(self, key: str, default: str | None = None) -> str | None:
        row = self.conn.execute(
            "SELECT value FROM bot_state WHERE key = ?",
            (key,),
        ).fetchone()
        return row["value"] if row else default

    def set_state(self, key: str, value: str) -> None:
        self.conn.execute(
            """
            INSERT INTO bot_state (key, value, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value = excluded.value,
                updated_at = excluded.updated_at
            """,
            (key, str(value), now_iso()),
        )
        self.conn.commit()

    def delete_state(self, key: str) -> None:
        self.conn.execute("DELETE FROM bot_state WHERE key = ?", (key,))
        self.conn.commit()

    def get_states(self, prefix: str = "") -> dict[str, str]:
        if prefix:
            rows = self.conn.execute(
                "SELECT key, value FROM bot_state WHERE key LIKE ? ORDER BY key",
                (prefix + "%",),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT key, value FROM bot_state ORDER BY key"
            ).fetchall()
        return {row["key"]: row["value"] for row in rows}

    # -- icetrade card cache -------------------------------------------------
    def get_icetrade_cards(self) -> set[str]:
        return {
            str(row["card_id"])
            for row in self.conn.execute("SELECT card_id FROM icetrade_cards")
        }

    def add_icetrade_card(
        self, card_id: str, source: str, external_id: str
    ) -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO icetrade_cards(card_id, source, external_id) "
            "VALUES (?, ?, ?)",
            (card_id, source, external_id),
        )
        self.conn.commit()

    def get_icetrade_watermark(self) -> int:
        """Watermark stored explicitly in bot_state (advanced continuously)."""
        raw = self.get_state("icetrade_watermark")
        try:
            return int(raw or 0)
        except (TypeError, ValueError):
            return 0

    def commit_icetrade_capture(
        self, card_id: int, source: str, external_id: str, tender: Tender
    ) -> None:
        """Save icetrade card+tender and advance the watermark atomically.

        Called in ascending card_id order; the watermark reaches exactly the
        last fully persisted id, so an error later in the chain never loses
        the tail (next run retries from watermark+1).
        """
        now = now_iso()
        row = self.conn.execute(
            "SELECT first_seen_at FROM tenders WHERE source = ? AND external_id = ?",
            (tender.source, tender.external_id),
        ).fetchone()
        first_seen = row["first_seen_at"] if row and row["first_seen_at"] else now
        try:
            self.conn.execute("BEGIN")
            self._upsert_tender_row(tender, first_seen, now)
            self.conn.execute(
                "INSERT OR IGNORE INTO icetrade_cards(card_id, source, external_id) "
                "VALUES (?, ?, ?)",
                (str(card_id), source, external_id),
            )
            self.conn.execute(
                "INSERT INTO bot_state(key, value, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
                "updated_at = excluded.updated_at",
                ("icetrade_watermark", str(card_id), now),
            )
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    def seed_icetrade_cards_from_tenders(self) -> None:
        """One-off: import already-stored icetrade tenders into the card cache
        so the watermark/cache becomes valid without a fresh full crawl."""
        rows = self.conn.execute(
            "SELECT external_id FROM tenders WHERE source = 'icetrade'"
        ).fetchall()
        inserted = 0
        for row in rows:
            m = re.match(r"ice(\d+)", row["external_id"])
            if not m:
                continue
            cur = self.conn.execute(
                "SELECT 1 FROM icetrade_cards WHERE card_id = ?", (m.group(1),)
            ).fetchone()
            if cur:
                continue
            self.conn.execute(
                "INSERT OR IGNORE INTO icetrade_cards(card_id, source, external_id) "
                "VALUES (?, 'icetrade', ?)",
                (m.group(1), row["external_id"]),
            )
            inserted += 1
        if inserted:
            log.info("icetrade: в кэш карточек добавлено %d записей", inserted)
        self.conn.commit()

    def merge_tender(
        self,
        keep_source: str,
        keep_external_id: str,
        drop_source: str,
        drop_external_id: str,
    ) -> bool:
        """Merge a cross-source duplicate into ``keep`` and delete ``drop``.

        The keeper is normally the goszakupki row: it owns the canonical id and
        URL. Detail fields, documents and a better analysis are copied from the
        duplicate when the keeper lacks them, so no information is lost.
        """
        if (keep_source, keep_external_id) == (drop_source, drop_external_id):
            return False
        keep = self.conn.execute(
            "SELECT * FROM tenders WHERE source = ? AND external_id = ?",
            (keep_source, keep_external_id),
        ).fetchone()
        drop = self.conn.execute(
            "SELECT * FROM tenders WHERE source = ? AND external_id = ?",
            (drop_source, drop_external_id),
        ).fetchone()
        if keep is None or drop is None:
            return False

        def pick(field: str) -> str:
            return keep[field] or drop[field] or ""

        def pick_detail(field: str) -> str:
            # Prefer the row whose card was actually loaded; otherwise the
            # keeper stays the source of record.
            if keep["detail_loaded"] and not drop["detail_loaded"]:
                return keep[field] or ""
            if drop["detail_loaded"] and not keep["detail_loaded"]:
                return drop[field] or ""
            return keep[field] or drop[field] or ""

        def pick_detail_price(field: str):
            if keep["detail_loaded"] and not drop["detail_loaded"]:
                return keep[field]
            if drop["detail_loaded"] and not keep["detail_loaded"]:
                return drop[field]
            return keep[field] if keep[field] is not None else drop[field]

        def pick_json(field: str) -> str:
            keep_value = keep[field] or ""
            if keep_value not in ("", "[]"):
                return keep_value
            return drop[field] or keep_value or "[]"

        def analysis_rank(row: sqlite3.Row) -> tuple[int, int, str]:
            return (
                1 if row["analyzed_at"] and not row["ai_error"] else 0,
                row["ai_score"] if row["ai_score"] is not None else -1,
                row["analyzed_at"] or "",
            )

        analysis = keep if analysis_rank(keep) >= analysis_rank(drop) else drop
        first_seen_values = [v for v in (keep["first_seen_at"], drop["first_seen_at"]) if v]
        last_seen_values = [v for v in (keep["last_seen_at"], drop["last_seen_at"]) if v]
        notified_values = [v for v in (keep["notified_at"], drop["notified_at"]) if v]

        updates = {
            "number": pick("number"),
            "url": pick("url"),
            "title": pick_detail("title"),
            "customer": pick_detail("customer"),
            "procedure": pick_detail("procedure"),
            "status": pick("status"),
            "deadline": pick("deadline"),
            "price_raw": pick_detail("price_raw"),
            "price_byn": pick_detail_price("price_byn"),
            "region": pick("region"),
            "industry": pick("industry"),
            "published": pick("published"),
            "delivery_place": pick("delivery_place"),
            "okrb": pick("okrb"),
            "contact": pick("contact"),
            "detail_loaded": 1 if (keep["detail_loaded"] or drop["detail_loaded"]) else 0,
            "detail_rechecked": (
                1 if (keep["detail_rechecked"] or drop["detail_rechecked"]) else 0
            ),
            "lots_json": pick_json("lots_json"),
            "documents_json": pick_json("documents_json"),
            "detail_text": keep["detail_text"] or drop["detail_text"] or "",
            "search_query": pick("search_query"),
            "ai_score": analysis["ai_score"],
            "ai_relevant": analysis["ai_relevant"],
            "ai_category": analysis["ai_category"] or "",
            "ai_topic": analysis["ai_topic"] or "",
            "ai_reason": analysis["ai_reason"] or "",
            "ai_signals_json": analysis["ai_signals_json"] or "[]",
            "ai_model": analysis["ai_model"] or "",
            "ai_criteria_hash": analysis["ai_criteria_hash"] or "",
            "ai_guardrails_version": analysis["ai_guardrails_version"] or "",
            "ai_error": analysis["ai_error"] or "",
            "ai_attempts": (keep["ai_attempts"] or 0) + (drop["ai_attempts"] or 0),
            "analyzed_at": analysis["analyzed_at"],
            "notified_at": min(notified_values) if notified_values else None,
            "first_seen_at": min(first_seen_values) if first_seen_values else now_iso(),
            "last_seen_at": max(last_seen_values) if last_seen_values else now_iso(),
        }
        assignments = ", ".join(f"{field} = ?" for field in updates)
        params = [*updates.values(), keep_source, keep_external_id]
        try:
            with self.conn:
                self.conn.execute(
                    f"UPDATE tenders SET {assignments} "
                    "WHERE source = ? AND external_id = ?",
                    params,
                )
                self.conn.execute(
                    "UPDATE icetrade_cards SET source = ?, external_id = ? "
                    "WHERE source = ? AND external_id = ?",
                    (keep_source, keep_external_id, drop_source, drop_external_id),
                )
                self.conn.execute(
                    "DELETE FROM tenders WHERE source = ? AND external_id = ?",
                    (drop_source, drop_external_id),
                )
        except Exception:
            log.exception(
                "Не удалось склеить %s/%s с %s/%s",
                keep_source,
                keep_external_id,
                drop_source,
                drop_external_id,
            )
            raise
        log.info(
            "Склеен дубль %s/%s -> %s/%s",
            drop_source,
            drop_external_id,
            keep_source,
            keep_external_id,
        )
        return True

    def cleanup(self, retention_days: int = 30) -> int:
        cutoff = (datetime.now() - timedelta(days=max(1, retention_days))).isoformat(timespec="seconds")
        cursor = self.conn.execute(
            "DELETE FROM tenders WHERE last_seen_at < ? AND (ai_score IS NULL OR ai_score < 6)",
            (cutoff,),
        )
        self.conn.commit()
        return cursor.rowcount

    # -- v2 gate and review queue -------------------------------------------
    def save_gate_decision(
        self,
        source: str,
        external_id: str,
        *,
        state: str,
        reason: str,
        priority: float,
        checked_at: str | None = None,
    ) -> None:
        """Store the deterministic gate verdict for a tender (no commit)."""
        self.conn.execute(
            "UPDATE tenders SET gate_state = ?, gate_reason = ?, "
            "gate_priority = ?, gate_checked_at = ? "
            "WHERE source = ? AND external_id = ?",
            (
                state,
                reason,
                float(priority),
                checked_at or now_iso(),
                source,
                external_id,
            ),
        )

    def save_scope_decision(
        self,
        source: str,
        external_id: str,
        *,
        scope: str,
        kind: str = "",
        reason: str = "",
        origin: str = "",
        checked_at: str | None = None,
    ) -> None:
        """Store the AI scope verdict for a tender (no commit)."""
        self.conn.execute(
            "UPDATE tenders SET scope_state = ?, scope_kind = ?, "
            "scope_reason = ?, scope_source = ?, scope_checked_at = ? "
            "WHERE source = ? AND external_id = ?",
            (
                scope,
                kind,
                reason,
                origin,
                checked_at or now_iso(),
                source,
                external_id,
            ),
        )

    def get_scope_cache(self, cache_key: str) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM scope_cache WHERE cache_key = ?", (cache_key,)
        ).fetchone()
        return dict(row) if row is not None else None

    def save_scope_cache(
        self,
        cache_key: str,
        *,
        scope: str,
        kind: str,
        object_place: str,
        reason: str,
        model: str = "",
    ) -> None:
        self.conn.execute(
            "INSERT INTO scope_cache "
            "(cache_key, scope, kind, object_place, reason, model, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(cache_key) DO UPDATE SET "
            "scope = excluded.scope, kind = excluded.kind, "
            "object_place = excluded.object_place, reason = excluded.reason, "
            "model = excluded.model, created_at = excluded.created_at",
            (
                cache_key,
                scope,
                kind,
                object_place,
                reason,
                model,
                now_iso(),
            ),
        )
        self.conn.commit()

    def enqueue_review(
        self,
        source: str,
        external_id: str,
        *,
        priority: float,
        reason: str = "",
    ) -> str:
        """Queue a tender for deep review unless it already is/was queued.

        Returns ``queued``, ``pending``, ``running``, ``done`` or ``skipped``.
        A tender is reviewed once; a new job is allowed only after an error or
        a skip.
        """
        row = self.conn.execute(
            "SELECT state FROM review_queue WHERE source = ? AND external_id = ? "
            "ORDER BY id DESC LIMIT 1",
            (source, external_id),
        ).fetchone()
        if row is not None and row["state"] in ("pending", "running", "done"):
            return str(row["state"])
        self.conn.execute(
            "INSERT INTO review_queue "
            "(source, external_id, priority, state, reason, created_at) "
            "VALUES (?, ?, ?, 'pending', ?, ?)",
            (source, external_id, float(priority), reason, now_iso()),
        )
        self.conn.commit()
        return "queued"

    def next_review_job(self) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM review_queue WHERE state = 'pending' "
            "ORDER BY priority DESC, id LIMIT 1"
        ).fetchone()
        return dict(row) if row is not None else None

    def claim_review_job(self, job_id: int) -> bool:
        self.conn.commit()
        cursor = self.conn.execute(
            "UPDATE review_queue SET state = 'running', started_at = ?, "
            "attempts = attempts + 1 WHERE id = ? AND state = 'pending'",
            (now_iso(), job_id),
        )
        self.conn.commit()
        return cursor.rowcount > 0

    def finish_review_job(
        self,
        job_id: int,
        state: str,
        *,
        verdict: str = "",
        report_path: str = "",
        error: str = "",
        evidence: list | None = None,
        note: str = "",
    ) -> None:
        self.conn.execute(
            "UPDATE review_queue SET state = ?, finished_at = ?, verdict = ?, "
            "report_path = ?, error = ?, evidence_json = COALESCE(?, evidence_json), "
            "note = COALESCE(NULLIF(?, ''), note) "
            "WHERE id = ?",
            (
                state,
                now_iso(),
                verdict,
                report_path,
                error,
                json.dumps(evidence, ensure_ascii=False) if evidence is not None else None,
                note,
                job_id,
            ),
        )
        self.conn.commit()

    def requeue_review_job(self, job_id: int) -> None:
        self.conn.execute(
            "UPDATE review_queue SET state = 'pending', started_at = NULL "
            "WHERE id = ?",
            (job_id,),
        )
        self.conn.commit()

    def recover_stale_review_jobs(self, max_age_hours: int = 6) -> int:
        cutoff = (
            datetime.now() - timedelta(hours=max(1, max_age_hours))
        ).isoformat(timespec="seconds")
        cursor = self.conn.execute(
            "UPDATE review_queue SET state = 'error', finished_at = ?, "
            "error = 'прервано: воркер не завершил разбор' "
            "WHERE state = 'running' AND started_at IS NOT NULL AND started_at < ?",
            (now_iso(), cutoff),
        )
        self.conn.commit()
        return cursor.rowcount

    # -- web price cache ----------------------------------------------------
    def replace_price_rows(self, source: str, rows: list[dict]) -> int:
        self.conn.execute("DELETE FROM price_web_cache WHERE source = ?", (source,))
        self.conn.executemany(
            "INSERT INTO price_web_cache "
            "(source, url, name, price, unit, currency, fetched_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    source,
                    str(row.get("url") or ""),
                    str(row.get("name") or ""),
                    float(row.get("price") or 0),
                    str(row.get("unit") or ""),
                    str(row.get("currency") or "BYN"),
                    str(row.get("fetched_at") or now_iso()),
                )
                for row in rows
                if row.get("name") and float(row.get("price") or 0) > 0
            ],
        )
        self.conn.commit()
        return len(rows)

    def price_rows(self, source: str | None = None) -> list[dict]:
        if source is None:
            cursor = self.conn.execute(
                "SELECT * FROM price_web_cache ORDER BY price"
            )
        else:
            cursor = self.conn.execute(
                "SELECT * FROM price_web_cache WHERE source = ? ORDER BY price",
                (source,),
            )
        return [dict(row) for row in cursor]

    def price_cache_fetched_at(self, source: str) -> str:
        row = self.conn.execute(
            "SELECT MAX(fetched_at) t FROM price_web_cache WHERE source = ?",
            (source,),
        ).fetchone()
        return str(row["t"] or "") if row is not None else ""

    # -- web search cache ---------------------------------------------------
    def search_cache_get(self, query_key: str) -> tuple[list[dict] | None, str]:
        row = self.conn.execute(
            "SELECT payload_json, fetched_at FROM search_cache WHERE query_key = ?",
            (query_key,),
        ).fetchone()
        if row is None:
            return None, ""
        try:
            rows = json.loads(row["payload_json"] or "[]")
        except (TypeError, ValueError, json.JSONDecodeError):
            return None, ""
        if not isinstance(rows, list):
            return None, ""
        return [dict(item) for item in rows if isinstance(item, dict)], str(
            row["fetched_at"] or ""
        )

    def search_cache_put(
        self, query_key: str, query_text: str, rows: list[dict]
    ) -> None:
        self.conn.execute(
            "INSERT INTO search_cache (query_key, query_text, payload_json, fetched_at) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(query_key) DO UPDATE SET "
            "payload_json = excluded.payload_json, fetched_at = excluded.fetched_at",
            (
                query_key,
                query_text,
                json.dumps(rows, ensure_ascii=False),
                now_iso(),
            ),
        )
        self.conn.commit()

    def clear_search_cache(self) -> int:
        cursor = self.conn.execute("DELETE FROM search_cache")
        self.conn.commit()
        return cursor.rowcount

    # -- proposal protocols -------------------------------------------------
    def save_tender_proposals(
        self,
        source: str,
        external_id: str,
        *,
        lot_id: int = 1,
        url: str = "",
        state: str = "",
        participants: int | None = None,
        min_price_byn: float | None = None,
        max_price_byn: float | None = None,
        winner_price_byn: float | None = None,
        winner_reg: str = "",
        winner_name: str = "",
        bids: list[dict] | None = None,
        checked_at: str | None = None,
    ) -> None:
        self.conn.execute(
            "INSERT INTO tender_proposals (source, external_id, lot_id, url, state, "
            "participants, min_price_byn, max_price_byn, winner_price_byn, "
            "winner_reg, winner_name, bids_json, checked_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(source, external_id, lot_id) DO UPDATE SET "
            "url = excluded.url, state = excluded.state, "
            "participants = excluded.participants, "
            "min_price_byn = excluded.min_price_byn, "
            "max_price_byn = excluded.max_price_byn, "
            "winner_price_byn = excluded.winner_price_byn, "
            "winner_reg = excluded.winner_reg, "
            "winner_name = excluded.winner_name, "
            "bids_json = excluded.bids_json, checked_at = excluded.checked_at",
            (
                source,
                external_id,
                lot_id,
                url,
                state,
                participants,
                min_price_byn,
                max_price_byn,
                winner_price_byn,
                winner_reg,
                winner_name,
                json.dumps(bids or [], ensure_ascii=False),
                checked_at or now_iso(),
            ),
        )
        self.conn.commit()

    def proposals_checked_at(
        self, source: str, external_id: str, lot_id: int = 1
    ) -> str:
        row = self.conn.execute(
            "SELECT checked_at FROM tender_proposals "
            "WHERE source = ? AND external_id = ? AND lot_id = ?",
            (source, external_id, lot_id),
        ).fetchone()
        return str(row["checked_at"] or "") if row is not None else ""

    def proposals_checked_at_any(self, source: str, external_id: str) -> str:
        row = self.conn.execute(
            "SELECT MAX(checked_at) FROM tender_proposals "
            "WHERE source = ? AND external_id = ?",
            (source, external_id),
        ).fetchone()
        return str(row[0] or "") if row is not None else ""

    def tender_proposals_summary(
        self, source: str, external_id: str
    ) -> dict | None:
        """Aggregate all lots of one tender for the digest card."""
        rows = [
            dict(row)
            for row in self.conn.execute(
                "SELECT * FROM tender_proposals "
                "WHERE source = ? AND external_id = ? ORDER BY lot_id",
                (source, external_id),
            ).fetchall()
        ]
        if not rows:
            return None
        participants = 0
        minimums: list[float] = []
        maximums: list[float] = []
        bids: list[dict] = []
        winner_row: dict | None = None
        states: set[str] = set()
        checked_at = ""
        for raw in rows:
            row = dict(raw)
            states.add(str(row.get("state") or ""))
            participants += int(row.get("participants") or 0)
            if row.get("min_price_byn") is not None:
                minimums.append(float(row["min_price_byn"]))
            if row.get("max_price_byn") is not None:
                maximums.append(float(row["max_price_byn"]))
            try:
                lot_bids = json.loads(row.get("bids_json") or "[]")
            except (TypeError, ValueError):
                lot_bids = []
            for bid in lot_bids:
                if isinstance(bid, dict):
                    entry = dict(bid)
                    entry["lot"] = int(row.get("lot_id") or 1)
                    bids.append(entry)
            if winner_row is None and row.get("winner_price_byn") is not None:
                winner_row = row
            checked_at = max(checked_at, str(row.get("checked_at") or ""))
        if "winner" in states:
            state = "winner"
        elif "no_winner" in states:
            state = "no_winner"
        elif "empty" in states:
            state = "empty"
        elif "pending" in states:
            state = "pending"
        else:
            state = next(iter(states), "")
        summary = {
            "source": source,
            "external_id": external_id,
            "lot_id": 0,
            "url": str(rows[0]["url"] or ""),
            "state": state,
            "participants": participants or None,
            "min_price_byn": min(minimums) if minimums else None,
            "max_price_byn": max(maximums) if maximums else None,
            "winner_price_byn": (
                float(winner_row["winner_price_byn"])
                if winner_row is not None
                else None
            ),
            "winner_reg": str(winner_row.get("winner_reg") or "")
            if winner_row is not None
            else "",
            "winner_name": str(winner_row.get("winner_name") or "")
            if winner_row is not None
            else "",
            "winner_lot": int(winner_row.get("lot_id") or 0)
            if winner_row is not None
            else 0,
            "winner_count": sum(
                1 for row in rows if row["winner_price_byn"] is not None
            ),
            "lot_winners": [
                {
                    "lot": int(row["lot_id"]),
                    "reg": str(row.get("winner_reg") or ""),
                    "name": str(row.get("winner_name") or ""),
                    "price": float(row["winner_price_byn"]),
                }
                for row in rows
                if row["winner_price_byn"] is not None
            ],
            "lot_count": len(rows),
            "bids": bids,
            "checked_at": checked_at,
        }
        return summary

    def tender_proposals(
        self, source: str, external_id: str, lot_id: int = 1
    ) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM tender_proposals "
            "WHERE source = ? AND external_id = ? AND lot_id = ?",
            (source, external_id, lot_id),
        ).fetchone()
        if row is None:
            return None
        data = dict(row)
        try:
            data["bids"] = json.loads(data.get("bids_json") or "[]")
        except (TypeError, ValueError):
            data["bids"] = []
        data.pop("bids_json", None)
        return data

    def review_queue_stats(self) -> dict[str, int]:
        rows = self.conn.execute(
            "SELECT state, COUNT(*) n FROM review_queue GROUP BY state"
        ).fetchall()
        stats = {"pending": 0, "running": 0, "done": 0, "error": 0}
        for row in rows:
            stats[str(row["state"])] = int(row["n"])
        return stats

    def review_queue_items(self, state: str = "pending", limit: int = 50) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM review_queue WHERE state = ? "
            "ORDER BY priority DESC, id LIMIT ?",
            (state, limit),
        ).fetchall()
        return [dict(row) for row in rows]

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self) -> "Database":
        self.init()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()
