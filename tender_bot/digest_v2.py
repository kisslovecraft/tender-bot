"""One digest per review pass: three buckets plus a full HTML report.

The Telegram message stays short (counts and a few lines per bucket); the whole
detail — numbers, reasons, evidence, links — goes into the attached HTML.
"""

from __future__ import annotations

import html
import hashlib
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from . import __version__
from .client_profile import client_profile
from .config import Config
from .db import Database
from .protocols import protocol_file_url, protocol_url
from .review import CHECK, DECLINE, PARTICIPATE
from .textutils import parse_date
from .deep.extract import build_document_index
from .topics import TOPIC_CONSTRUCTION, TOPIC_LABELS, TOPIC_ORDER, topic_for_text

log = logging.getLogger(__name__)

STATE_ORDER = (PARTICIPATE, CHECK, DECLINE)
STATE_ICONS = {PARTICIPATE: "✅", CHECK: "⚠️", DECLINE: "⛔"}
STATE_TITLES = {PARTICIPATE: "Участвовать", CHECK: "Проверить", DECLINE: "Не участвовать"}
UNRESOLVED = "unresolved"
DOC_STATUS_LABELS = {
    "read": "прочитан",
    "partial": "прочитан частично",
    "ocr": "распознан OCR",
    "binary": "извлечён бинарный текст",
    "ocr_failed": "OCR не распознал",
    "empty": "текста нет",
    "unsupported": "формат не поддерживается",
    "too_large": "файл больше лимита",
    "not_cached": "файл удалён из кэша",
    "skipped": "пропущен старым лимитом",
    "error": "ошибка чтения",
}
# A tender is archived once the outcome is decided: no point bidding anymore.
ARCHIVE_STATUSES = (
    "Завершен",
    "Отменен",
    "Признан несостоявшимся",
    "Подписание договора",
)
# The archive sheet would grow forever; keep a working quarter.
ARCHIVE_DAYS = 120

# Public registries worth a look without logging in. Kept short on purpose:
# the digest links to evidence, not to the whole portal menu.
USEFUL_LINKS = (
    ("Результаты закупок", "https://icetrade.by/search/results?sort=num%3Adesc"),
    (
        "Реестр договоров (архив)",
        "https://icetrade.by/search/tenders8000",
    ),
    ("Реестр недопускаемых", "https://icetrade.by/badProviders/view"),
    (
        "Аккредитованные лица",
        "https://goszakupki.by/registry/accredited-companies",
    ),
    ("Планы закупок", "https://goszakupki.by/purchases/all"),
    ("Объявленные закупки", "https://goszakupki.by/tenders/posted"),
)


@dataclass
class DigestItem:
    external_id: str
    title: str
    customer: str
    url: str
    state: str
    note: str = ""
    source: str = "goszakupki"
    deadline: str = ""
    price: float | None = None
    cost: float | None = None
    margin: float | None = None
    margin_percent: float | None = None
    report_path: str = ""
    evidence: list[dict] = field(default_factory=list)
    documents: int = 0
    unreadable: list[str] = field(default_factory=list)
    document_index: list[dict] = field(default_factory=list)
    estimate_ai: bool = False
    status: str = ""
    days_left: int | None = None
    is_new: bool = False
    reviewed_at: str = ""
    proposals: dict | None = None
    topic: str = TOPIC_CONSTRUCTION
    headline: str = ""
    confidence: int = 0
    positions: list[dict] = field(default_factory=list)
    risks: list[dict] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    assumptions: list[str] = field(default_factory=list)
    urgent: bool = False


@dataclass
class DigestData:
    created_at: datetime
    items: list[DigestItem] = field(default_factory=list)
    archive: list[DigestItem] = field(default_factory=list)
    unresolved: list[DigestItem] = field(default_factory=list)
    urgent: list[DigestItem] = field(default_factory=list)
    hours: int = 24
    gate_at: str = ""
    gate_checked: int = 0
    gate_passed: int = 0
    review_at: str = ""
    review_processed: int = 0

    def by_state(self, state: str) -> list[DigestItem]:
        return [item for item in self.items if item.state == state]

    @property
    def counts(self) -> dict[str, int]:
        counts = {state: len(self.by_state(state)) for state in STATE_ORDER}
        for item in self.urgent:
            counts[item.state] = counts.get(item.state, 0) + 1
        return counts

    @property
    def new_items(self) -> list[DigestItem]:
        return [item for item in self.items + self.urgent if item.is_new]


def _money(value: float | None) -> str:
    if value is None:
        return "—"
    text = f"{value:,.2f}".replace(",", " ").replace(".", ",")
    return f"{text} BYN"


def _signed(value: float | None) -> str:
    if value is None:
        return "—"
    sign = "+" if value >= 0 else "−"
    text = f"{abs(value):,.2f}".replace(",", " ").replace(".", ",")
    return f"{sign}{text} BYN"


def _as_dict(value) -> dict:
    """Model output is not guaranteed to keep its shape."""
    return value if isinstance(value, dict) else {}


def _as_int(value) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


def _as_list(value) -> list:
    return value if isinstance(value, list) else []


def build_digest(
    db: Database,
    *,
    hours: int = 24,
    now: datetime | None = None,
    since: str | None = None,
) -> DigestData:
    """Build the full picture: active tenders, unresolved, and the archive.

    Every reviewed tender that is still open goes into the report, not only the
    ones reviewed since the previous send: the file is a working list. ``since``
    marks which of them are new since the last digest.
    """
    now = now or datetime.now()
    cutoff = (now - timedelta(hours=max(1, hours))).isoformat(timespec="seconds")
    if since and since > cutoff:
        cutoff = since
    rows = db.conn.execute(
        """
        SELECT q.external_id, q.source, q.verdict, q.note, q.report_path,
               q.evidence_json, q.finished_at,
               t.title, t.customer, t.url, t.deadline, t.price_byn, t.status,
               t.industry, t.gate_state, t.gate_reason,
               d.cost_byn, d.margin_byn, d.margin_percent, d.result_json
        FROM review_queue q
        JOIN tenders t ON t.source = q.source AND t.external_id = q.external_id
        LEFT JOIN deep_analyses d
            ON d.source = q.source AND d.external_id = q.external_id
        WHERE q.state = 'done'
        ORDER BY q.finished_at DESC
        """,
    ).fetchall()

    data = DigestData(created_at=now, hours=hours)
    data.gate_at = db.get_state("pass_gate_at") or ""
    data.gate_checked = _as_int(db.get_state("pass_gate_checked"))
    data.gate_passed = _as_int(db.get_state("pass_gate_passed"))
    data.review_at = db.get_state("pass_review_at") or ""
    data.review_processed = _as_int(db.get_state("pass_review_processed"))
    today = now.date()
    archive_cutoff = now - timedelta(days=ARCHIVE_DAYS)
    for row in rows:
        gate_state = str(row["gate_state"] or "")
        gate_reason = str(row["gate_reason"] or "")
        try:
            evidence = json.loads(row["evidence_json"] or "[]")
        except (TypeError, ValueError):
            evidence = []
        documents = 0
        unreadable: list[str] = []
        try:
            payload = json.loads(row["result_json"] or "{}")
        except (TypeError, ValueError):
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        extraction = _as_list(payload.get("extraction"))
        stored_documents = _as_list(payload.get("documents"))
        document_index = build_document_index(stored_documents, extraction)
        finance = _as_dict(payload.get("finance"))
        legal = _as_dict(payload.get("legal"))
        final = _as_dict(payload.get("final"))
        estimate_ai = (
            str(finance.get("estimate_source") or "").lower() == "ai"
        )
        documents = len(document_index)
        unreadable = [
            str(entry.get("name") or "")[:60]
            for entry in document_index
            if entry.get("status")
            in {
                "empty",
                "unsupported",
                "ocr_failed",
                "skipped",
                "too_large",
                "not_cached",
                "error",
            }
        ]
        deadline_text = str(row["deadline"] or "")
        deadline = parse_date(deadline_text)
        status = str(row["status"] or "")
        finished_at = str(row["finished_at"] or "")
        archived = status.strip() in ARCHIVE_STATUSES or (
            deadline is not None and deadline < today
        )
        if archived and finished_at:
            try:
                if datetime.fromisoformat(finished_at) < archive_cutoff:
                    continue
            except ValueError:
                pass
        # The gate is re-evaluated as the rules change. Active tenders must obey
        # the current gate; in the archive only profile/geography/blacklist
        # false positives are removed (a past deadline reject is still history).
        substantive_reject = gate_state == "reject" and gate_reason.startswith(
            ("не наш профиль", "география:", "исключено")
        )
        verdict = str(row["verdict"] or CHECK)
        deadline_reject = gate_state == "reject" and gate_reason.startswith(
            "до подачи"
        )
        urgent = bool(
            deadline_reject and not archived and verdict == PARTICIPATE
        )
        if (
            gate_state == "reject"
            and (not archived or substantive_reject)
            and not urgent
        ):
            continue
        positions = []
        for entry in _as_list(finance.get("line_items")):
            if not isinstance(entry, dict):
                continue
            quantity = _to_float(entry.get("quantity"))
            unit_price = _to_float(entry.get("unit_price"))
            total = _to_float(entry.get("total"))
            if not total and quantity and unit_price:
                total = round(quantity * unit_price, 2)
            positions.append(
                {
                    "name": str(entry.get("name") or "")[:200],
                    "quantity": entry.get("quantity"),
                    "unit": str(entry.get("unit") or ""),
                    "unit_price": unit_price,
                    "total": total,
                    "price_source": str(entry.get("price_source") or ""),
                }
            )
        risks = [
            {
                "title": str(risk.get("title") or "")[:200],
                "level": str(risk.get("level") or ""),
                "quote": str(risk.get("quote") or "")[:400],
                "recommendation": str(risk.get("recommendation") or "")[:300],
            }
            for risk in _as_list(legal.get("risks"))
            if isinstance(risk, dict)
        ]
        item = DigestItem(
            external_id=str(row["external_id"]),
            source=str(row["source"] or "goszakupki"),
            title=str(row["title"] or ""),
            customer=str(row["customer"] or ""),
            url=str(row["url"] or ""),
            state=str(row["verdict"] or CHECK),
            note=str(row["note"] or ""),
            deadline=deadline_text,
            price=row["price_byn"],
            cost=row["cost_byn"],
            margin=row["margin_byn"],
            margin_percent=row["margin_percent"],
            report_path=str(row["report_path"] or ""),
            evidence=evidence if isinstance(evidence, list) else [],
            documents=documents,
            unreadable=unreadable,
            document_index=document_index,
            estimate_ai=estimate_ai,
            status=status,
            days_left=(deadline - today).days if deadline is not None else None,
            is_new=finished_at > cutoff,
            reviewed_at=finished_at[:10],
            topic=topic_for_text(
                str(row["title"] or ""), str(row["industry"] or "")
            ),
            headline=str(final.get("headline") or "")[:400],
            confidence=_as_int(final.get("confidence")),
            positions=positions,
            risks=risks,
            missing=[
                str(text)[:200] for text in _as_list(finance.get("missing_data"))
            ],
            assumptions=[
                str(text)[:200] for text in _as_list(finance.get("assumptions"))
            ],
        )
        if urgent:
            item.urgent = True
            prefix = f"⏰ срок {item.days_left} дн. — ниже порога"
            item.note = prefix + (f"; {item.note}" if item.note else "")
            data.urgent.append(item)
        elif archived:
            data.archive.append(item)
        else:
            data.items.append(item)

    # Bids already submitted: the digest answers "who is already in and at what
    # price" for every tender it shows, active or archived. Aggregate all lots.
    for item in data.items + data.archive:
        item.proposals = db.tender_proposals_summary(
            item.source, item.external_id
        )

    def sort_key(item: DigestItem) -> tuple[int, float, str]:
        order = STATE_ORDER.index(item.state) if item.state in STATE_ORDER else 9
        margin = item.margin if item.margin is not None else -10**12
        return (order, -margin, item.deadline)

    data.items.sort(key=sort_key)
    data.archive.sort(key=lambda item: item.reviewed_at, reverse=True)

    # Tenders the gate could not place: they match the profile but the address
    # is too vague to decide. They are never queued for the (expensive) deep
    # review, so without this section they would vanish silently.
    unresolved_rows = db.conn.execute(
        """
        SELECT external_id, title, customer, url, deadline, price_byn, gate_reason
        FROM tenders
        WHERE gate_state = 'check' AND first_seen_at > ?
        ORDER BY (deadline = ''), deadline
        """,
        (cutoff,),
    ).fetchall()
    for row in unresolved_rows:
        data.unresolved.append(
            DigestItem(
                external_id=str(row["external_id"]),
                title=str(row["title"] or ""),
                customer=str(row["customer"] or ""),
                url=str(row["url"] or ""),
                state=UNRESOLVED,
                note=str(row["gate_reason"] or ""),
                deadline=str(row["deadline"] or ""),
                price=row["price_byn"],
                topic=topic_for_text(str(row["title"] or "")),
            )
        )
    return data


def select_topic(data: DigestData, topic: str) -> DigestData:
    """The same file reduced to one forum topic (ЖД / стройка / техника)."""
    return DigestData(
        created_at=data.created_at,
        items=[item for item in data.items if item.topic == topic],
        archive=[item for item in data.archive if item.topic == topic],
        unresolved=[item for item in data.unresolved if item.topic == topic],
        urgent=[item for item in data.urgent if item.topic == topic],
        hours=data.hours,
        gate_at=data.gate_at,
        gate_checked=data.gate_checked,
        gate_passed=data.gate_passed,
        review_at=data.review_at,
        review_processed=data.review_processed,
    )


def digest_title(topic: str = "") -> str:
    """Heading of one file: the topic name, or the generic one."""
    if topic:
        return TOPIC_LABELS.get(topic, topic)
    return "Тендеры"


def topics_in(data: DigestData) -> list[str]:
    """Topics that have at least one tender in this digest, in stable order."""
    present = {item.topic for item in data.items}
    present.update(item.topic for item in data.unresolved)
    present.update(item.topic for item in data.urgent)
    return [topic for topic in TOPIC_ORDER if topic in present]


def _trim(text: str, limit: int) -> str:
    """Cut at a word boundary so the caption does not end mid-word."""
    text = text.strip()
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0].rstrip(" ,.;:—-")
    return cut + "…"


def _percent(value: float | None) -> str:
    if value is None:
        return ""
    return f" ({value:+.1f}%)".replace(".", ",")


def _title_html(item: DigestItem, limit: int) -> str:
    title = html.escape(_trim(item.title, limit))
    if item.url:
        return f'<a href="{html.escape(item.url, quote=True)}">{title}</a>'
    return title


def _line(item: DigestItem, *, detailed: bool) -> str:
    parts = [f"• <b>{_title_html(item, 110)}</b>"]
    if item.is_new:
        parts.append("🆕")
    if item.estimate_ai:
        parts.append("🧮 смета ИИ")
    if detailed:
        parts.append(_money(item.price))
        if item.margin is not None:
            parts.append(f"маржа {_signed(item.margin)}{_percent(item.margin_percent)}")
        if item.deadline:
            parts.append(f"до {html.escape(item.deadline)}")
    elif item.note:
        parts.append(html.escape(_trim(item.note, 120)))
    return " — ".join(parts)


def bids_text(item: DigestItem) -> str:
    """How many bids exist and at what price, relative to the tender price."""
    proposals = item.proposals or {}
    participants = proposals.get("participants")
    minimum = proposals.get("min_price_byn")
    if "отмен" in (item.status or "").lower():
        # An open application window on a cancelled tender would be a lie.
        return "закупка отменена"
    if not proposals:
        return "—"
    if proposals.get("state") == "pending":
        # Before the commission publishes the protocol nobody can know how
        # many bids were submitted; «заявок нет» would be a lie.
        if item.days_left is not None and item.days_left > 0:
            days = _plural(item.days_left, "день", "дня", "дней")
            return f"приём заявок ещё {item.days_left} {days} · итоги после торгов"
        if item.days_left is not None:
            return "приём заявок закрыт · протокол ещё не опубликован"
        return "протокол не опубликован"
    if proposals.get("state") == "empty":
        if participants:
            lot_count = int(proposals.get("lot_count") or 1)
            suffix = f" по {lot_count} лотам" if lot_count > 1 else ""
            applications = _plural(
                int(participants), "заявка", "заявки", "заявок"
            )
            return f"{participants} {applications}{suffix} · ставок нет"
        return "заявок нет"
    if not participants and minimum is None:
        return "заявок нет"
    lot_count = int(proposals.get("lot_count") or 1)
    applications = _plural(
        int(participants or 0), "заявка", "заявки", "заявок"
    )
    people = f"{participants or '—'} {applications}"
    if lot_count > 1:
        people = f"{participants or '—'} {applications} по {lot_count} лотам"
    text = f"{people} · мин. {_money(minimum)}"
    if minimum and item.price:
        delta = (minimum - item.price) / item.price * 100.0
        text += f" ({delta:+.1f}% к нашей)".replace(".", ",")
    winner = proposals.get("winner_price_byn")
    winner_name = str(proposals.get("winner_name") or "").strip()
    winner_reg = str(proposals.get("winner_reg") or "").strip()
    if "скрыт" in winner_name.lower() or winner_name.startswith("["):
        winner_name = ""
    label = winner_name or winner_reg
    if label:
        text += f" · победитель {label[:60]}"
        winner_lot = int(proposals.get("winner_lot") or 0)
        if lot_count > 1 and winner_lot:
            text += f" (лот {winner_lot})"
    if winner:
        text += f" · договор {_money(winner)}"
    winner_count = int(proposals.get("winner_count") or 0)
    if winner_count > 1:
        text += f" · победителей {winner_count}"
    return text


def protocol_links(item: DigestItem) -> list[tuple[str, str]]:
    """Public links to the protocol page and the official protocol file."""
    proposals = item.proposals or {}
    state = str(proposals.get("state") or "")
    if not proposals or state in ("", "pending"):
        return []
    lot = int(proposals.get("winner_lot") or 1)
    page = str(proposals.get("url") or "") or protocol_url(item.url, lot)
    links: list[tuple[str, str]] = []
    if page:
        links.append(("протокол", page))
    file_url = protocol_file_url(item.url, lot)
    if file_url:
        links.append(("файл протокола", file_url))
    return links


def _protocol_links_html(item: DigestItem) -> str:
    links = protocol_links(item)
    if not links:
        return ""
    parts = [
        f'<a href="{html.escape(url, quote=True)}" target="_blank">'
        f"{html.escape(label)}</a>"
        for label, url in links
    ]
    return '<div class="links">📄 ' + " · ".join(parts) + "</div>"


def _participant_label(name, reg) -> str:
    name = str(name or "").strip()
    if "скрыт" in name.lower() or name.startswith("["):
        name = ""
    label = name or (f"рег. {reg}" if reg else "участник")
    return html.escape(label[:80])


def winners_list(data: DigestData) -> list[DigestItem]:
    """Tenders whose procedure produced at least one winner, latest first."""
    seen: set[str] = set()
    result: list[DigestItem] = []
    for item in data.items + data.urgent + data.archive:
        proposals = item.proposals or {}
        winners_count = int(proposals.get("winner_count") or 0)
        if winners_count <= 0 and (
            proposals.get("lot_winners")
            or proposals.get("winner_price_byn") is not None
        ):
            winners_count = 1
        if winners_count <= 0:
            continue
        key = f"{item.source}:{item.external_id}"
        if key in seen:
            continue
        seen.add(key)
        result.append(item)
    result.sort(key=lambda item: item.reviewed_at or "", reverse=True)
    return result


def _winner_row_html(item: DigestItem) -> str:
    proposals = item.proposals or {}
    lot_count = int(proposals.get("lot_count") or 1)
    lot_winners = proposals.get("lot_winners") or []
    winner_parts: list[str] = []
    for entry in lot_winners:
        if not isinstance(entry, dict):
            continue
        lot = int(entry.get("lot") or 0)
        prefix = f"лот {lot}: " if lot_count > 1 and lot else ""
        winner_parts.append(
            f"{prefix}{_participant_label(entry.get('name'), entry.get('reg'))}"
            f" — {_money(_to_float(entry.get('price')))}"
        )
    if not winner_parts:
        winner_parts.append(
            f"{_participant_label(proposals.get('winner_name'), proposals.get('winner_reg'))}"
            f" — {_money(_to_float(proposals.get('winner_price_byn')))}"
        )

    bids = proposals.get("bids") or []
    bid_labels: list[str] = []
    for bid in bids:
        if not isinstance(bid, dict):
            continue
        lot = int(bid.get("lot") or 0)
        prefix = f"лот {lot}: " if lot_count > 1 and lot else ""
        bid_labels.append(
            f"{prefix}{_participant_label(bid.get('name'), bid.get('reg'))}"
            f" — {_money(_to_float(bid.get('price')))}"
        )
    participants = int(proposals.get("participants") or len(bid_labels) or 0)
    applications = _plural(participants, "заявка", "заявки", "заявок")
    meta = f"{participants} {applications}"
    if lot_count > 1:
        meta += f" · лотов {lot_count}"
    bids_html = ""
    if bid_labels:
        shown = " · ".join(bid_labels[:8])
        if len(bid_labels) > 8:
            shown += " · …"
        bids_html = f'<div class="win-bids">ставки: {shown}</div>'

    topic_label = html.escape(TOPIC_LABELS.get(item.topic, item.topic))
    deadline = (
        f'<span class="win-date">{html.escape(item.deadline)}</span>'
        if item.deadline
        else ""
    )
    title = _title_html(item, 110)
    asked = _to_float(item.price)
    closed = closed_price(item)
    price_parts: list[str] = []
    if asked is not None:
        price_parts.append(f"запрошено {_money(asked)}")
    if closed is not None:
        price_parts.append(f"закрылось {_money(closed)}{_price_delta(closed, asked)}")
    prices_html = (
        f'<div class="win-prices">{" → ".join(price_parts)}</div>'
        if price_parts
        else ""
    )
    return (
        '<article class="win">'
        f'<div class="win-top"><span class="chip">{topic_label}</span>'
        f"{deadline}</div>"
        f"<h3>{title}</h3>"
        f"{prices_html}"
        f'<div class="win-winner">🏆 {"<br>".join(winner_parts)}</div>'
        f'<div class="win-meta">{html.escape(meta)}</div>'
        f"{bids_html}"
        "</article>"
    )


def closed_price(item: DigestItem) -> float | None:
    """What the procedure actually closed at (sum of lot winners)."""
    proposals = item.proposals or {}
    winners = [
        entry
        for entry in (proposals.get("lot_winners") or [])
        if isinstance(entry, dict) and _to_float(entry.get("price")) is not None
    ]
    if winners:
        return sum(_to_float(entry["price"]) or 0.0 for entry in winners)
    return _to_float(proposals.get("winner_price_byn"))


def _price_delta(closed: float | None, asked: float | None) -> str:
    """«−11,5%» or «+0,02%»: closed price against the customer's price."""
    if closed is None or not asked:
        return ""
    pct = (closed - asked) / asked * 100.0
    text = f"{pct:+.2f}" if abs(pct) < 1 else f"{pct:+.1f}"
    return f" ({text.replace('.', ',').replace('-', '−')}%)"


def bid_summary(data: DigestData) -> str:
    """One-line bid tracker for the live digest caption."""
    published = [
        item
        for item in data.items
        if item.proposals and item.proposals.get("state") != "pending"
    ]
    archive_winners = sum(
        int(
            (item.proposals or {}).get("winner_count")
            or (
                1
                if (item.proposals or {}).get("winner_price_byn")
                else 0
            )
        )
        for item in data.archive
    )
    if not published:
        line = "📊 Заявки: протоколы пока не опубликованы"
        accepting = sum(
            1
            for item in data.items
            if item.days_left is not None
            and item.days_left > 0
            and "отмен" not in (item.status or "").lower()
        )
        if accepting:
            line += f" · приём заявок идёт по {accepting}"
        if archive_winners:
            line += f" · 🗄 победителей {archive_winners}"
        return line
    with_bids = [
        item for item in published if (item.proposals or {}).get("participants")
    ]
    participants = sum(
        int((item.proposals or {}).get("participants") or 0)
        for item in with_bids
    )
    line = (
        f"📊 Заявки: {len(with_bids)} из {len(published)} "
        f"с предложениями · {participants} участников"
    )
    minimums = [
        (item.proposals or {}).get("min_price_byn") for item in with_bids
    ]
    values = [float(value) for value in minimums if value]
    if values:
        line += f" · минимум {_money(min(values))}"
    if archive_winners:
        line += f" · 🗄 победителей {archive_winners}"
    return line


def live_caption(data: DigestData, *, topic: str = "") -> str:
    """Caption of the live digest: refresh time + bid summary + short cards."""
    stamp = data.created_at.strftime("%d.%m %H:%M")
    return (
        f"🔄 обновлено {stamp}\n"
        f"{bid_summary(data)}\n"
        f"{render_short_caption(data, topic=topic)}"
    )


def live_signature(data: DigestData) -> str:
    """Stable hash of what the live message actually tracks.

    The HTML contains the build timestamp, so hashing the file would change
    every 30 minutes and edit the message without new bids. This signature
    covers cards, verdicts, document statuses and bid figures only.
    """
    rows: list[list] = []
    for section, items in (
        ("active", data.items),
        ("archive", data.archive),
        ("urgent", data.urgent),
    ):
        for item in items:
            proposals = item.proposals or {}
            rows.append(
                [
                    section,
                    item.external_id,
                    item.state,
                    item.status,
                    item.price,
                    item.cost,
                    item.margin,
                    item.note,
                    item.headline,
                    item.documents,
                    # Deadline itself changes daily; only the moment when the
                    # application window closes must refresh the message.
                    bool(item.days_left is not None and item.days_left > 0),
                    proposals.get("state"),
                    proposals.get("participants"),
                    proposals.get("min_price_byn"),
                    proposals.get("winner_price_byn"),
                    proposals.get("winner_reg"),
                    proposals.get("winner_name"),
                    proposals.get("winner_lot"),
                    proposals.get("lot_count"),
                    proposals.get("winner_count"),
                    proposals.get("lot_winners"),
                    [
                        (entry.get("name"), entry.get("status"))
                        for entry in item.document_index
                    ],
                ]
            )
    return hashlib.sha256(
        json.dumps(rows, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()


REASON_BUCKETS = (
    ("нет расчёта", ("нет себестоимости", "нет цены")),
    ("оценка модели", ("оценка модели", "смета ии", "смета составлена ии")),
    ("юридические риски", ("юридическ", "решение за вами")),
    ("сомнительная маржа", ("завышенной", "неполная")),
)


def reason_bucket(note: str) -> str:
    low = (note or "").lower()
    for label, markers in REASON_BUCKETS:
        if any(marker in low for marker in markers):
            return label
    return "прочее"


def check_breakdown(data: DigestData) -> list[tuple[str, int]]:
    counts: dict[str, int] = {}
    for item in data.by_state(CHECK):
        label = reason_bucket(item.note)
        counts[label] = counts.get(label, 0) + 1
    return sorted(counts.items(), key=lambda kv: -kv[1])


def _pass_line(data: DigestData) -> str:
    if not data.gate_at:
        return ""
    returned = f" · разбор: {data.review_processed}" if data.review_at else ""
    return (
        f"Шлюз: проверено {data.gate_checked}, прошло {data.gate_passed}"
        f"{returned}"
    )


def render_caption(
    data: DigestData, *, max_items: int = 8, topic: str = ""
) -> str:
    counts = data.counts
    total = len(data.items)
    lines = [
        f"🔎 <b>{html.escape(digest_title(topic))}</b> · "
        f"{data.created_at:%d.%m.%Y %H:%M}",
        f"Актуальных: <b>{total}</b> · новых {len(data.new_items)} · "
        + " · ".join(
            f"{STATE_ICONS[state]} {counts[state]}" for state in STATE_ORDER
        ),
    ]
    pass_line = _pass_line(data)
    if pass_line:
        lines.append(pass_line)
    if data.urgent:
        lines.append(f"⏰ Срочных: {len(data.urgent)} (срок меньше порога)")
    for state in STATE_ORDER:
        items = data.by_state(state)
        if not items:
            continue
        lines.append("")
        lines.append(f"{STATE_ICONS[state]} <b>{STATE_TITLES[state]} ({len(items)})</b>")
        if state == CHECK:
            breakdown = check_breakdown(data)
            if breakdown:
                lines.append(
                    "   " + ", ".join(
                        f"{label} — {count}" for label, count in breakdown
                    )
                )
        for item in items[:max_items]:
            lines.append(_line(item, detailed=(state != CHECK)))
        if len(items) > max_items:
            lines.append(f"… ещё {len(items) - max_items}")
    if data.unresolved:
        lines.append("")
        lines.append(f"❓ <b>География не определена ({len(data.unresolved)})</b>")
        for item in data.unresolved[:max_items]:
            lines.append(_line(item, detailed=False))
        if len(data.unresolved) > max_items:
            lines.append(f"… ещё {len(data.unresolved) - max_items}")
    if data.archive:
        lines.append("")
        lines.append(f"🗄 В архиве: {len(data.archive)}")
    if total or data.unresolved or data.archive:
        lines.append("")
        lines.append("📄 Полный отчёт — во вложении.")
    else:
        lines.append("")
        lines.append("Тендеров нет.")
    return "\n".join(lines)


def render_short_caption(
    data: DigestData, *, max_items: int = 3, topic: str = ""
) -> str:
    """Compact caption for sendDocument (Telegram caps captions at 1024)."""
    counts = data.counts
    head = [
        f"🔎 <b>{html.escape(digest_title(topic))}</b> · {data.created_at:%d.%m.%Y}",
        f"Актуальных: <b>{len(data.items)}</b> · новых {len(data.new_items)} · "
        f"✅ {counts[PARTICIPATE]} · ⚠️ {counts[CHECK]} · ⛔ {counts[DECLINE]}",
    ]
    pass_line = _pass_line(data)
    if pass_line:
        head.append(html.escape(pass_line))
    if data.urgent:
        head.append(f"⏰ Срочных: {len(data.urgent)}")
    lines: list[str] = []
    for state, heading in (
        (PARTICIPATE, "✅ <b>Участвовать</b>"),
        (CHECK, "⚠️ <b>Проверить</b>"),
    ):
        items = data.by_state(state)[:max_items]
        if not items:
            continue
        lines.append("")
        lines.append(heading)
        for item in items:
            if state == PARTICIPATE:
                lines.append(f"• {_title_html(item, 64)} — {_signed(item.margin)}")
            else:
                reason = html.escape(_trim(item.note, 60))
                lines.append(f"• {_title_html(item, 64)} — {reason}")
    if data.urgent:
        lines.append("")
        lines.append("⏰ <b>Срочные</b>")
        for item in data.urgent[:max_items]:
            lines.append(f"• {_title_html(item, 64)} — {_signed(item.margin)}")
    if data.unresolved:
        lines.append("")
        lines.append(f"❓ география не определена: {len(data.unresolved)}")
    tail = ["", "📄 Полный отчёт во вложении."]
    # Telegram rejects captions over 1024 chars. Drop whole bullet lines (never
    # a piece of a tag) until it fits.
    while len("\n".join(head + lines + tail)) > 1000:
        for index in range(len(lines) - 1, 0, -1):
            if lines[index].startswith("• "):
                del lines[index]
                break
        else:
            break
    return "\n".join(head + lines + tail)


def _to_float(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number else None


def _plural(count: int, one: str, few: str, many: str) -> str:
    rest = abs(count) % 100
    if 11 <= rest <= 14:
        return many
    rest %= 10
    if rest == 1:
        return one
    if 2 <= rest <= 4:
        return few
    return many


def _details_html(item: DigestItem) -> str:
    """The whole deep report inside the digest: one file works on a phone."""
    if not (
        item.positions
        or item.risks
        or item.missing
        or item.headline
        or item.unreadable
        or item.proposals
    ):
        return ""
    parts = [
        '<details class="deep">',
        '<summary>📄 Подробный разбор</summary>',
        '<div class="deep-body">',
    ]
    if item.headline:
        parts.append(f'<p class="headline">{html.escape(item.headline)}</p>')
    if item.proposals and item.proposals.get("bids"):
        proposals = item.proposals
        winner_reg = str(proposals.get("winner_reg") or "")
        winner_price = _to_float(proposals.get("winner_price_byn"))
        lot_winners = {
            int(entry.get("lot") or 0): entry
            for entry in (proposals.get("lot_winners") or [])
            if isinstance(entry, dict)
        }
        parts.append("<h4>Заявки</h4><ul class=\"bids\">")
        for bid in (proposals.get("bids") or [])[:50]:
            name = str(bid.get("name") or bid.get("reg") or "участник")
            price = _money(_to_float(bid.get("price")))
            decision = str(bid.get("decision") or "")
            lot = bid.get("lot")
            lot_prefix = f"лот {lot}: " if lot else ""
            is_winner = bool(winner_reg and str(bid.get("reg") or "") == winner_reg)
            if not is_winner and lot in lot_winners:
                lot_winner = lot_winners[lot]
                is_winner = _to_float(bid.get("price")) == _to_float(
                    lot_winner.get("price")
                )
            if not is_winner and winner_price is not None and not lot_winners:
                is_winner = _to_float(bid.get("price")) == winner_price
            parts.append(
                f"<li>{'🏆 ' if is_winner else ''}"
                f"<b>{html.escape(lot_prefix + name)}</b> — {price}"
                + (f" · {html.escape(decision)}" if decision else "")
                + "</li>"
            )
        parts.append("</ul>")
    if item.unreadable:
        parts.append(
            '<p class="muted">Не прочитано: '
            + html.escape(", ".join(item.unreadable[:8]))
            + "</p>"
        )
    if item.confidence:
        parts.append(
            f'<p class="muted">Уверенность модели: {item.confidence} из 100</p>'
        )
    if item.positions:
        count = len(item.positions)
        parts.append(
            f"<h4>Смета — {count} "
            f"{_plural(count, 'позиция', 'позиции', 'позиций')}</h4>"
            '<div class="scroll"><table class="positions"><thead><tr>'
            "<th>Наименование</th><th>Кол-во</th><th>Ед.</th>"
            "<th>Цена</th><th>Сумма</th><th>Источник</th>"
            "</tr></thead><tbody>"
        )
        for position in item.positions:
            parts.append(
                "<tr>"
                f'<td class="name">{html.escape(position["name"])}</td>'
                f'<td class="num">{html.escape(str(position["quantity"] or ""))}</td>'
                f"<td>{html.escape(position['unit'])}</td>"
                f'<td class="num">{_money(_to_float(position["unit_price"]))}</td>'
                f'<td class="num">{_money(_to_float(position["total"]))}</td>'
                f'<td class="src">{html.escape(position["price_source"])}</td>'
                "</tr>"
            )
        parts.append("</tbody></table></div>")
    if item.risks:
        count = len(item.risks)
        parts.append(
            f"<h4>Риски — {count} "
            f"{_plural(count, 'риск', 'риска', 'рисков')}</h4>"
            '<ul class="risks">'
        )
        for risk in item.risks:
            level = risk.get("level") or ""
            parts.append(
                f'<li><span class="chip {html.escape(level)}">'
                f"{html.escape(level)}</span> "
                f'<b>{html.escape(risk["title"])}</b>'
                + (
                    f"<div class=\"quote\">«{html.escape(risk['quote'])}»</div>"
                    if risk.get("quote")
                    else ""
                )
                + (
                    f'<div class="muted">{html.escape(risk["recommendation"])}</div>'
                    if risk.get("recommendation")
                    else ""
                )
                + "</li>"
            )
        parts.append("</ul>")
    if item.evidence:
        quotes = "".join(
            f'<div class="quote">«{html.escape(str(q.get("text") or "")[:300])}» '
            f'<span class="src">{html.escape(str(q.get("doc") or ""))}</span></div>'
            for q in item.evidence[:3]
            if isinstance(q, dict)
        )
        if quotes:
            parts.append("<h4>Цитаты из документов</h4>" + quotes)
    if item.missing:
        parts.append("<h4>Чего не хватает</h4><ul class=\"missing\">")
        parts.extend(f"<li>{html.escape(text)}</li>" for text in item.missing[:20])
        parts.append("</ul>")
    if item.assumptions:
        parts.append("<h4>Допущения расчёта</h4><ul class=\"muted\">")
        parts.extend(
            f"<li>{html.escape(text)}</li>" for text in item.assumptions[:10]
        )
        parts.append("</ul>")
    parts.append("</div></details>")
    return "".join(parts)


def _doc_index_html(item: DigestItem) -> str:
    entries = item.document_index
    if not entries:
        return ""
    rows = []
    for entry in entries:
        name = html.escape(str(entry.get("name") or ""))
        url = str(entry.get("url") or "")
        if not url.lower().startswith(("http://", "https://")):
            url = ""
        name_html = (
            f'<a href="{html.escape(url, quote=True)}" target="_blank">{name}</a>'
            if url
            else name
        )
        purpose = html.escape(str(entry.get("purpose") or "документ"))
        status = str(entry.get("status") or "read")
        status_label = DOC_STATUS_LABELS.get(status, status)
        chars = int(entry.get("chars") or 0)
        note = html.escape(str(entry.get("note") or "")[:180])
        detail = f"{purpose} · {status_label} · {chars} симв."
        if note:
            detail += f" · {note}"
        rows.append(
            f"<li><b>{name_html}</b>"
            f'<div class="muted">{detail}</div></li>'
        )
    return (
        '<details class="doc-index"><summary>📁 Документы и назначение'
        f' <span class="count">{len(entries)}</span></summary>'
        f'<ul class="doc-list">{"".join(rows)}</ul></details>'
    )


def _card_html(item: DigestItem) -> str:
    title = html.escape(item.title)
    badges = []
    if item.is_new:
        badges.append('<span class="badge new">🆕 новый</span>')
    if item.estimate_ai:
        badges.append('<span class="badge">🧮 смета ИИ</span>')
    if item.state == UNRESOLVED:
        badges.append('<span class="badge">❓ география</span>')
    if item.urgent:
        days = f"{item.days_left} дн." if item.days_left is not None else "мало"
        badges.append(f'<span class="badge urgent">⏰ срок {days}</span>')
    badges_html = (
        f'<div class="badges">{" ".join(badges)}</div>' if badges else ""
    )
    docs = ""
    if item.document_index:
        total = len(item.document_index)
        read = sum(
            1
            for entry in item.document_index
            if entry.get("status") in {"read", "ocr"}
        )
        partial = sum(
            1
            for entry in item.document_index
            if entry.get("status") == "partial"
        )
        empty = total - read - partial
        docs = f"Документов: {total} · прочитано {read + partial}"
        if partial:
            docs += f" (частично {partial})"
        if empty:
            docs += f" · без текста {empty}"
    elif item.documents:
        docs = f"Документов: {item.documents}"
        if item.unreadable:
            docs += f" · не прочитано: {len(item.unreadable)}"
    days = (
        "—"
        if item.days_left is None
        else ("срок вышел" if item.days_left < 0 else f"{item.days_left} дн.")
    )
    facts = [("Цена", _money(item.price))]
    closed = closed_price(item)
    if closed is not None:
        facts.append(
            (
                "Закрылось",
                f"{_money(closed)}{_price_delta(closed, _to_float(item.price))}",
            )
        )
    facts.extend(
        [
            ("Себестоимость", _money(item.cost)),
            ("Маржа", f"{_signed(item.margin)}{_percent(item.margin_percent)}"),
            ("Срок", f"{html.escape(item.deadline) or '—'} · {days}"),
            ("Заявки", bids_text(item)),
        ]
    )
    facts_html = "".join(
        f'<div class="fact"><span>{label}</span>'
        f"<b>{html.escape(str(value))}</b></div>"
        for label, value in facts
        if value and value != "—"
    )
    margin_class = "neg" if (item.margin or 0) < 0 else "pos"
    return (
        f'<article class="card {margin_class}" data-topic="{html.escape(item.topic)}">'
        f'<div class="card-top">'
        f'<span class="state {html.escape(item.state)}">'
        f"{STATE_ICONS.get(item.state, '')} "
        f"{html.escape(STATE_TITLES.get(item.state, 'Без географии'))}</span>"
        f"{badges_html}</div>"
        f'<h3><a href="{html.escape(item.url, quote=True)}" target="_blank">'
        f"{title}</a></h3>"
        f'<div class="customer">{html.escape(item.customer[:120])}</div>'
        f'<div class="facts">{facts_html}</div>'
        + (f'<div class="docs">{html.escape(docs)}</div>' if docs else "")
        + _doc_index_html(item)
        + _protocol_links_html(item)
        + (f'<p class="note">{html.escape(item.note[:300])}</p>' if item.note else "")
        + _details_html(item)
        + "</article>"
    )


def render_html(
    data: DigestData, *, topic: str = "", default_topic: str = ""
) -> str:
    counts = data.counts
    profile = client_profile()
    active_topic = default_topic or topic or "all"
    if active_topic not in TOPIC_ORDER:
        active_topic = "all"
    topic_counts = {key: 0 for key in TOPIC_ORDER}
    for item in data.items + data.unresolved + data.urgent:
        if item.topic in topic_counts:
            topic_counts[item.topic] += 1
    winners = winners_list(data)

    tabs: list[str] = []
    radios: list[str] = []
    all_count = len(data.items) + len(data.unresolved) + len(data.urgent)
    radios.append(
        '<input type="radio" name="topic-filter" id="tf-all" '
        'class="topic-radio" value="all"'
        + (' checked' if active_topic == "all" else "")
        + ">"
    )
    tabs.append(
        '<label for="tf-all" class="topic-btn'
        + (" active" if active_topic == "all" else "")
        + '" data-topic="all">📋 Все '
        + f"<span>{all_count}</span></label>"
    )
    for key in TOPIC_ORDER:
        label = html.escape(TOPIC_LABELS.get(key, key))
        radios.append(
            f'<input type="radio" name="topic-filter" id="tf-{key}" '
            f'class="topic-radio" value="{key}"'
            + (' checked' if active_topic == key else "")
            + ">"
        )
        tabs.append(
            '<label for="tf-'
            + key
            + '" class="topic-btn'
            + (" active" if active_topic == key else "")
            + f'" data-topic="{key}">{label} '
            + f"<span>{topic_counts[key]}</span></label>"
        )
    radios.append(
        '<input type="radio" name="topic-filter" id="tf-winners" '
        'class="topic-radio" value="winners"'
        + (' checked' if active_topic == "winners" else "")
        + ">"
    )
    tabs.append(
        '<label for="tf-winners" class="topic-btn'
        + (" active" if active_topic == "winners" else "")
        + '" data-topic="winners">🏆 Удачные тендеры '
        + f"<span>{len(winners)}</span></label>"
    )
    tabs_html = (
        "".join(radios)
        + '<nav class="topics" id="topic-filter">'
        + "".join(tabs)
        + "</nav>"
    )

    blocks: list[str] = []
    for key in TOPIC_ORDER:
        if topic_counts.get(key, 0):
            continue
        label = html.escape(TOPIC_LABELS.get(key, key))
        blocks.append(
            f'<p class="topic-empty topic-empty-{key}">'
            f"В категории «{label}» сейчас нет актуальных тендеров — "
            "откройте «Все» или архив.</p>"
        )
    blocks.append(
        '<section data-section="urgent" id="urgent"'
        + ("" if data.urgent else " hidden")
        + ">"
        '<h2>⏰ Срочные <span class="count" id="urgent-count">'
        f"{len(data.urgent)}</span></h2>"
        '<p class="sub">Срок меньше обычного порога, но подача ещё открыта. '
        "Проверьте, успеете ли подготовить заявку.</p>"
    )
    blocks.extend(_card_html(item) for item in data.urgent)
    blocks.append("</section>")

    blocks.append(
        '<section data-section="winners" id="winners">'
        '<h2>🏆 Удачные тендеры <span class="count" id="winners-count">'
        f"{len(winners)}</span></h2>"
        '<p class="sub">Процедуры с победителем: цена договора и поступившие '
        "предложения. Видны все категории.</p>"
    )
    if winners:
        blocks.extend(_winner_row_html(item) for item in winners)
    else:
        blocks.append('<p class="sub">Пока нет завершённых закупок с победителем.</p>')
    blocks.append("</section>")

    blocks.append(
        '<section data-section="active" id="active">'
        f'<h2>📋 Актуальные <span class="count" id="active-count">'
        f"{len(data.items)}</span></h2>"
    )
    if data.items:
        blocks.extend(_card_html(item) for item in data.items)
    else:
        blocks.append('<p class="sub">Активных тендеров нет.</p>')
    blocks.append("</section>")

    blocks.append(
        '<section data-section="unresolved" id="unresolved"'
        + ("" if data.unresolved else " hidden")
        + ">"
        '<h2>❓ География не определена '
        f'<span class="count" id="unresolved-count">{len(data.unresolved)}</span>'
        "</h2>"
        '<p class="sub">Подходят по профилю, но адрес слишком общий: '
        "разбор не запускался — проверьте вручную.</p>"
    )
    blocks.extend(_card_html(item) for item in data.unresolved)
    blocks.append("</section>")

    blocks.append('<details class="archive" id="archive">')
    blocks.append(
        "<summary>"
        f'<span>🗄 Архив <span class="count" id="archive-count">'
        f"{len(data.archive)}</span></span>"
        '<span class="hint"></span>'
        "</summary>"
    )
    if data.archive:
        archive_by_topic = {
            key: sum(1 for item in data.archive if item.topic == key)
            for key in TOPIC_ORDER
        }
        composition = " · ".join(
            f"{html.escape(TOPIC_LABELS.get(key, key))} {count}"
            for key, count in archive_by_topic.items()
            if count
        )
        blocks.append(
            '<p class="sub">Срок вышел или процедура завершена — '
            "для истории и сравнения цен. Все категории"
            + (f": {composition}" if composition else "")
            + ".</p>"
        )
        blocks.extend(_card_html(item) for item in data.archive)
    else:
        blocks.append('<p class="sub">Архив пуст.</p>')
    blocks.append("</details>")

    pass_line = _pass_line(data)
    pass_html = (
        f'<div class="sub">{html.escape(pass_line)}</div>' if pass_line else ""
    )
    sites_html = " · ".join(
        f'<a href="{html.escape(url, quote=True)}" target="_blank">'
        f"{html.escape(label)}</a>"
        for label, url in USEFUL_LINKS
    )

    script = """
<script>
(function () {
  var buttons = Array.prototype.slice.call(document.querySelectorAll('.topic-btn'));
  var radios = Array.prototype.slice.call(document.querySelectorAll('.topic-radio'));
  var cards = Array.prototype.slice.call(document.querySelectorAll('article.card[data-topic]'));
  var archive = document.getElementById('archive');
  cards = cards.filter(function (card) {
    return !(archive && archive.contains(card));
  });
  var counters = {
    active: document.getElementById('active-count'),
    unresolved: document.getElementById('unresolved-count'),
    urgent: document.getElementById('urgent-count')
  };
  function apply(topic) {
    buttons.forEach(function (button) {
      button.classList.toggle('active', button.getAttribute('data-topic') === topic);
    });
    var visible = {active: 0, unresolved: 0, urgent: 0};
    cards.forEach(function (card) {
      var show = topic === 'all' || card.getAttribute('data-topic') === topic;
      card.hidden = !show;
      if (!show) { return; }
      if (card.closest('[data-section="urgent"]')) { visible.urgent += 1; }
      else if (card.closest('[data-section="unresolved"]')) { visible.unresolved += 1; }
      else { visible.active += 1; }
    });
    if (counters.active) { counters.active.textContent = visible.active; }
    if (counters.unresolved) { counters.unresolved.textContent = visible.unresolved; }
    if (counters.urgent) { counters.urgent.textContent = visible.urgent; }
    var unresolved = document.getElementById('unresolved');
    if (unresolved) { unresolved.hidden = visible.unresolved === 0; }
    var urgent = document.getElementById('urgent');
    if (urgent) { urgent.hidden = visible.urgent === 0; }
    var active = document.getElementById('active');
    if (active) { active.hidden = visible.active === 0; }
  }
  buttons.forEach(function (button) {
    button.addEventListener('click', function () {
      apply(button.getAttribute('data-topic'));
    });
  });
  radios.forEach(function (radio) {
    radio.addEventListener('change', function () {
      if (radio.checked) { apply(radio.value); }
    });
  });
  apply(document.body.getAttribute('data-default-topic') || 'all');
})();
</script>
"""

    return f"""<!DOCTYPE html>
<html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(profile.product_name)} · {html.escape(digest_title(topic))} {data.created_at:%d.%m.%Y}</title>
<style>
 :root {{ --ink:#1c1c1e; --muted:#6b6b70; --line:#e6e6ee; --bg:#f4f5f8; }}
 * {{ box-sizing: border-box; }}
 body {{ font-family: -apple-system, "Segoe UI", Roboto, sans-serif; margin: 12px;
        color: var(--ink); background: var(--bg); font-size: 15px; line-height: 1.45; }}
 h1 {{ font-size: 20px; margin: 4px 0 4px; }}
 h2 {{ font-size: 17px; margin: 22px 0 10px; }}
 h3 {{ font-size: 16px; margin: 6px 0 4px; line-height: 1.3; }}
 h4 {{ font-size: 14px; margin: 14px 0 6px; }}
 a {{ color: #185adb; text-decoration: none; }}
 .sub {{ color: var(--muted); margin-bottom: 12px; font-size: 13px; }}
 .topics {{ display:flex; gap:6px; overflow-x:auto; padding:8px 0 4px;
           position:sticky; top:0; z-index:10; background:var(--bg); }}
 .topic-btn {{ border:1px solid var(--line); background:#fff; color:var(--ink);
              border-radius:999px; padding:8px 12px; font-size:13px;
              font-weight:600; white-space:nowrap; cursor:pointer;
              display:inline-flex; align-items:center; min-height:40px;
              touch-action:manipulation; user-select:none; }}
 .topic-btn span {{ color:var(--muted); font-weight:400; }}
 .topic-radio {{ position:absolute; opacity:0; width:1px; height:1px;
                 pointer-events:none; }}
 #tf-all:checked ~ .topics label[for="tf-all"],
 #tf-railway:checked ~ .topics label[for="tf-railway"],
 #tf-construction:checked ~ .topics label[for="tf-construction"],
 #tf-equipment:checked ~ .topics label[for="tf-equipment"],
#tf-winners:checked ~ .topics label[for="tf-winners"] {{
     background:#185adb; color:#fff; border-color:#185adb; }}
 #tf-all:checked ~ .topics label[for="tf-all"] span,
 #tf-railway:checked ~ .topics label[for="tf-railway"] span,
 #tf-construction:checked ~ .topics label[for="tf-construction"] span,
 #tf-equipment:checked ~ .topics label[for="tf-equipment"] span,
#tf-winners:checked ~ .topics label[for="tf-winners"] span {{
     color:#dfe7ff; }}
 #tf-railway:checked ~ .content article.card:not([data-topic="railway"]),
 #tf-construction:checked ~ .content article.card:not([data-topic="construction"]),
 #tf-equipment:checked ~ .content article.card:not([data-topic="equipment"]) {{
     display:none !important; }}
 #tf-winners:checked ~ .content article.card {{ display:none !important; }}
 .topic-empty {{ display:none; }}
 #tf-railway:checked ~ .content .topic-empty-railway,
 #tf-construction:checked ~ .content .topic-empty-construction,
 #tf-equipment:checked ~ .content .topic-empty-equipment {{
      display:block; }}
 [data-section="winners"] {{ display:none; }}
 #tf-winners:checked ~ .content [data-section="winners"] {{ display:block; }}
 #tf-winners:checked ~ .content [data-section]:not([data-section="winners"]) {{
      display:none !important; }}
 article[hidden] {{ display:none; }}
 details.archive {{ background:#fff; border-radius:14px; padding:0 14px;
                   margin:22px 0 10px; box-shadow:0 1px 2px rgba(0,0,0,.06); }}
 details.archive > summary {{ list-style:none; cursor:pointer; display:flex;
     align-items:center; gap:8px; padding:14px 0; font-size:17px;
     font-weight:600; }}
 details.archive > summary::-webkit-details-marker {{ display:none; }}
 details.archive > summary .hint {{ margin-left:auto; font-size:12px;
     font-weight:400; color:var(--muted); }}
 details.archive > summary .hint::after {{ content:"показать"; }}
 details.archive[open] > summary .hint::after {{ content:"скрыть"; }}
 details.archive .card {{ box-shadow:none; border:1px solid var(--line); }}
 .count {{ background: #e8e8ee; border-radius: 10px; padding: 1px 9px;
           font-size: 13px; margin-left: 6px; }}
 .card {{ background:#fff; border-radius:14px; padding:14px; margin:10px 0;
          box-shadow:0 1px 2px rgba(0,0,0,.06); }}
 .win {{ background:#fff; border-radius:14px; padding:12px 14px; margin:10px 0;
        box-shadow:0 1px 2px rgba(0,0,0,.06); }}
 .win h3 {{ margin:2px 0 6px; }}
 .win-prices {{ font-size:14px; margin:2px 0 4px; font-weight:600; }}
 .win-top {{ display:flex; gap:8px; align-items:center; margin-bottom:4px; }}
 .win-date {{ color:var(--muted); font-size:12px; }}
 .win-winner {{ font-weight:600; color:#176d36; font-size:14px; }}
 .win-meta {{ color:var(--muted); font-size:12px; margin-top:4px;
             word-break:break-word; }}
 .win-bids {{ color:#43434a; font-size:12px; margin-top:4px;
             word-break:break-word; }}
 .card-top {{ display:flex; flex-wrap:wrap; gap:6px; align-items:center;
              margin-bottom:4px; }}
 .state {{ font-size:12px; font-weight:600; padding:3px 9px; border-radius:999px;
           background:#eef0f5; color:#333; white-space:nowrap; }}
 .state.participate {{ background:#e3f6e8; color:#176d36; }}
 .state.check {{ background:#fff3d6; color:#7a5800; }}
 .state.decline {{ background:#fdeaea; color:#a11d1d; }}
 .badge {{ font-size:11px; padding:3px 8px; border-radius:999px;
           background:#fff3cd; color:#7a5c00; }}
 .badge.new {{ background:#d8f0dc; color:#1e6b3a; }}
 .badge.urgent {{ background:#fdeaea; color:#a11d1d; }}
 .customer {{ color:var(--muted); font-size:12px; }}
 .facts {{ display:grid; grid-template-columns:repeat(2, minmax(0,1fr));
           gap:6px 12px; margin:10px 0 6px; }}
 .fact {{ display:flex; flex-direction:column; }}
 .fact span {{ color:var(--muted); font-size:11px; text-transform:uppercase;
               letter-spacing:.03em; }}
 .fact b {{ font-size:15px; }}
 .pos b {{ color:#176d36; }}
 .neg .fact b {{ color:inherit; }}
 .neg .fact:nth-child(3) b {{ color:#b3261e; }}
 .docs {{ color:#8a5a00; font-size:12px; margin-top:4px; }}
 .links {{ font-size:13px; margin-top:6px; }}
 .sites {{ color:var(--muted); font-size:12px; margin:18px 0 10px;
          line-height:1.9; }}
 .sites a {{ white-space:nowrap; }}
 .note {{ font-size:13px; color:#43434a; margin:8px 0 0; }}
 .muted {{ color:var(--muted); font-size:12px; }}
 details.deep {{ margin-top:10px; }}
 details.doc-index {{ margin-top:8px; }}
 details.doc-index > summary {{ list-style:none; cursor:pointer; color:#185adb;
     font-size:13px; font-weight:600; }}
 details.doc-index > summary::-webkit-details-marker {{ display:none; }}
 .doc-list {{ margin:8px 0 0; padding-left:18px; }}
 .doc-list li {{ margin-bottom:8px; font-size:13px; }}
 .doc-list .muted {{ color:var(--muted); font-size:12px; }}
 details.deep > summary {{ list-style:none; cursor:pointer; display:inline-block;
     background:#185adb; color:#fff; font-weight:600; font-size:14px;
     padding:9px 16px; border-radius:10px; }}
 details.deep > summary::-webkit-details-marker {{ display:none; }}
 details.deep[open] > summary {{ background:#0f3f9e; }}
 .deep-body {{ margin-top:10px; border-top:1px solid var(--line); padding-top:10px; }}
 .scroll {{ overflow-x:auto; -webkit-overflow-scrolling:touch; }}
 table.positions {{ border-collapse:collapse; width:100%; min-width:520px; }}
 table.positions th, table.positions td {{ padding:6px 8px; font-size:12px;
     border-bottom:1px solid var(--line); text-align:left; vertical-align:top; }}
 table.positions th {{ background:#f6f6fa; position:sticky; top:0; }}
 table.positions td.num {{ white-space:nowrap; text-align:right; }}
 table.positions td.src {{ color:var(--muted); white-space:nowrap; }}
 ul.risks, ul.missing, ul.bids {{ margin:0; padding-left:18px; }}
 ul.risks li {{ margin-bottom:8px; }}
 ul.bids li {{ margin-bottom:6px; font-size:13px; }}
 .chip {{ font-size:10px; text-transform:uppercase; font-weight:700;
          padding:2px 7px; border-radius:999px; background:#eee; }}
 .chip.high {{ background:#fdeaea; color:#a11d1d; }}
 .chip.medium {{ background:#fff3d6; color:#7a5800; }}
 .chip.low {{ background:#eef0f5; color:#333; }}
 .quote {{ color:#43434a; font-size:12px; margin-top:2px; font-style:italic; }}
 .headline {{ font-weight:600; margin:6px 0; }}
 .summary {{ background:#fff; border-radius:12px; padding:12px 14px; }}
 @media (min-width: 720px) {{
   body {{ max-width: 980px; margin: 20px auto; }}
   .facts {{ grid-template-columns:repeat(5, minmax(0,1fr)); }}
 }}
</style></head><body data-default-topic="{html.escape(active_topic)}">
<h1>{html.escape(profile.product_name)} · {html.escape(profile.digest_title)}</h1>
<div class="sub">{data.created_at:%d.%m.%Y %H:%M} ·
 активных {len(data.items)} · новых {len(data.new_items)} ·
 без географии {len(data.unresolved)} · срочных {len(data.urgent)} ·
 архив {len(data.archive)} ·
 все категории в одном файле · v{__version__}</div>
{tabs_html}
<div class="summary">
 ✅ участвовать: <b>{counts[PARTICIPATE]}</b> ·
 ⚠️ проверить: <b>{counts[CHECK]}</b> ·
 ⛔ не участвовать: <b>{counts[DECLINE]}</b>
{pass_html}
</div>
<div class="content">
{"".join(blocks) if blocks else "<p>Данных пока нет.</p>"}
</div>
<div class="sites"><b>🔗 Полезные ссылки</b><br>
{sites_html}
</div>
{script}
</body></html>
"""


def write_digest_html(
    data: DigestData,
    config: Config,
    *,
    topic: str = "",
    default_topic: str = "",
) -> Path:
    folder = config.report_dir / "digest"
    folder.mkdir(parents=True, exist_ok=True)
    suffix = f"_{topic}" if topic else ""
    path = folder / f"digest_{data.created_at:%Y%m%d_%H%M}{suffix}.html"
    path.write_text(
        render_html(data, topic=topic, default_topic=default_topic),
        encoding="utf-8",
    )
    return path


def send_digest(
    notifier,
    data: DigestData,
    config: Config,
    *,
    thread_id: int = 0,
    topic: str = "",
    default_topic: str = "",
) -> Path:
    path = write_digest_html(
        data, config, topic=topic, default_topic=default_topic
    )
    caption = render_short_caption(data, topic=topic)
    kwargs = {"message_thread_id": thread_id} if thread_id else {}
    notifier.send_document(path, caption, **kwargs)
    log.info(
        "Дайджест отправлен: %s (%d тендеров, тема %s)",
        path.name,
        len(data.items),
        topic or "всё",
    )
    return path
