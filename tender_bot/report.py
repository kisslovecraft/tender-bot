from __future__ import annotations

import csv
import html
import json
import logging
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from .client_profile import client_profile
from .config import Config
from .digest import URGENT_DAYS
from .documents import normalize_documents
from .models import TenderResult
from .textutils import format_deadline, parse_date
from .topics import (
    REGION_LABELS,
    REGION_OTHER,
    REGION_UNKNOWN,
    REGION_VITEBSK,
    TOPIC_ORDER,
    assign_topic,
    tender_region,
)

log = logging.getLogger(__name__)

# Short labels used on the in-page filter buttons.
_TOPIC_SHORT_LABELS = {
    "railway": "🚂 Железка",
    "construction": "🏗 Стройка",
    "equipment": "🚜 Техника",
}


@dataclass
class ReportPaths:
    html: Path
    json: Path
    csv: Path
    latest_html: Path


def _result_to_dict(result: TenderResult) -> dict:
    tender = result.tender
    analysis = result.analysis
    return {
        "score": analysis.score,
        "relevant": analysis.relevant,
        "category": analysis.category,
        "topic": assign_topic(result),
        "reason": analysis.reason,
        "signals": analysis.signals,
        "id": tender.external_id,
        "number": tender.number,
        "title": tender.title,
        "customer": tender.customer,
        "price": tender.display_price,
        "price_byn": tender.price_byn,
        "deadline": tender.deadline,
        "procedure": tender.procedure,
        "status": tender.status,
        "region": tender.region,
        "industry": tender.industry,
        "published": tender.published,
        "delivery_place": tender.delivery_place,
            "contact": tender.contact,
        "okrb": tender.okrb,
        "url": tender.url,
        "lots": tender.lots,
        "documents": normalize_documents(tender.documents),
        "search_query": tender.search_query,
        "first_seen_at": tender.first_seen_at,
        "last_seen_at": tender.last_seen_at,
    }


def _score_class(score: int) -> str:
    if score >= 9:
        return "score-9"
    if score >= 7:
        return "score-7"
    return "score-6"


def _escape(value: object) -> str:
    if value is None:
        return ""
    return html.escape(str(value), quote=True)


def _duration_text(seconds: object) -> str:
    duration = float(seconds or 0)
    return f"{duration / 60:.1f} мин" if duration >= 60 else f"{duration:.0f} сек"


def _meta_item(label: str, value: str) -> str:
    if not value:
        return ""
    return (
        f'<span class="meta-item"><span class="meta-label">{_escape(label)}</span>'
        f"<span>{_escape(value)}</span></span>"
    )


def _days_left(deadline: str, today: date | None = None) -> int | None:
    parsed = parse_date(deadline)
    if parsed is None:
        return None
    return (parsed - (today or date.today())).days


def _badges_html(result: TenderResult) -> str:
    badges: list[str] = []
    if result.is_new:
        badges.append('<span class="badge badge-new">НОВЫЙ</span>')
    days = _days_left(result.tender.deadline)
    if days is not None and 0 <= days <= URGENT_DAYS:
        text = "СРОЧНО — сегодня" if days == 0 else f"СРОЧНО — {days} дн."
        badges.append(f'<span class="badge badge-urgent">{_escape(text)}</span>')
    return "".join(f"<div>{badge}</div>" for badge in badges)


def _lots_html(result: TenderResult) -> str:
    lots = result.tender.lots
    if not lots:
        return ""
    keys = list(lots[0].keys())
    if not keys:
        return ""
    header = "".join(f"<th>{_escape(key)}</th>" for key in keys)
    rows = []
    for lot in lots[:10]:
        cells = "".join(f"<td>{_escape(lot.get(key, ''))}</td>" for key in keys)
        rows.append(f"<tr>{cells}</tr>")
    return (
        '<div class="table-wrap"><table class="lots">'
        f"<thead><tr>{header}</tr></thead><tbody>{''.join(rows)}</tbody>"
        "</table></div>"
    )


def _documents_html(result: TenderResult) -> str:
    documents = normalize_documents(result.tender.documents)
    if not documents:
        return ""
    items = []
    for document in documents[:20]:
        name = _escape(document.get("name", "документ"))
        url = _escape(document.get("url", ""))
        if url:
            items.append(f'<li><a href="{url}" target="_blank" rel="noopener">{name}</a></li>')
        else:
            items.append(f"<li>{name}</li>")
    return f'<div class="documents"><h4>Документы</h4><ul>{"".join(items)}</ul></div>'


_PRICE_BANDS = ((20000, "20000"), (50000, "50000"), (100000, "100000"))


def _price_band(price: float | None) -> str:
    """Price buckets used by the pure-CSS minimum-price filter.

    A tender matches every band it is at or above; unknown prices get ``none``
    and stay visible for every preset. ``below`` means cheaper than 20 000 BYN.
    """
    if price is None:
        return "none"
    bands = [name for threshold, name in _PRICE_BANDS if price >= threshold]
    return " ".join(bands) if bands else "below"


def _card_html(result: TenderResult) -> str:
    tender = result.tender
    analysis = result.analysis
    score = analysis.score
    title = _escape(tender.title or tender.external_id)
    url = _escape(tender.url)
    title_html = (
        f'<a href="{url}" target="_blank" rel="noopener">{title}</a>' if url else title
    )

    meta = "".join(
        [
            _meta_item("Заказчик", tender.customer),
            _meta_item("Цена", tender.display_price),
            _meta_item("Срок", format_deadline(tender.deadline)),
            _meta_item("Категория", analysis.category),
            _meta_item("Процедура", tender.procedure),
            _meta_item("Статус", tender.status),
            _meta_item("Регион", tender.region),
            _meta_item("Место поставки", tender.delivery_place),
            _meta_item("Контакты", tender.contact),
            _meta_item("Отрасль", tender.industry),
            _meta_item("ОКРБ", tender.okrb),
            _meta_item("Опубликовано", tender.published),
            _meta_item("Номер", tender.number or tender.external_id),
        ]
    )

    signals = "".join(
        f'<span class="signal">{_escape(signal)}</span>' for signal in analysis.signals[:8]
    )
    reason = _escape(analysis.reason or "Причина не указана")

    details_parts = []
    lots_html = _lots_html(result)
    docs_html = _documents_html(result)
    if lots_html or docs_html:
        details_parts.append(
            f'<details><summary>Лоты и документы</summary>{lots_html}{docs_html}</details>'
        )

    topic = assign_topic(result)
    topic_label = _TOPIC_SHORT_LABELS.get(topic, topic)
    price_attr = f"{tender.price_byn:.2f}" if tender.price_byn is not None else ""
    price_band = _price_band(tender.price_byn)

    search_text = " ".join(
        [
            tender.title,
            tender.customer,
            analysis.category,
            topic_label,
            analysis.reason,
            " ".join(analysis.signals),
            tender.procedure,
            tender.region,
            tender.delivery_place,
        ]
    ).lower()

    region = tender_region(tender)
    region_marker = (
        '<span class="region-badge region-unknown">место не определено</span>'
        if region == REGION_UNKNOWN
        else f'<span class="region-badge region-{region}">{_escape(REGION_LABELS[region])}</span>'
    )

    return f"""
    <article class="card {_score_class(score)}" data-score="{score}" data-price="{price_attr}" data-price-band="{price_band}" data-text="{_escape(search_text)}" data-topic="{topic}" data-region="{region}">
      <div class="card-head">
        <div class="score">{score}<span>/10</span></div>
        <h2>{title_html}</h2>
        <div class="badges">{_badges_html(result)}</div>
      </div>
      <div class="meta">{meta}</div>
      <p class="reason">{reason}</p>
      <p class="region-line"><span class="topic-badge topic-{topic}">{_escape(topic_label)}</span>{region_marker}</p>
      <div class="signals">{signals}</div>
      {''.join(details_parts)}
    </article>
    """


def funnel_lines(stats: dict) -> list[str]:
    """Plain-language cycle summary shared by console output and the HTML report.

    Every stage is shown, including zeros, so the counters add up and the reader
    can see why a report with zero new tenders still contains suitable ones.
    """
    lines: list[str] = []
    collected = int(stats.get("collected") or 0)
    known = int(stats.get("known") or 0)
    new_count = int(stats.get("new_count") or 0)
    if collected > 0:
        lines.append(
            f"Собрано за окно: {collected} — из них уже видели раньше: "
            f"{known}, новых: {new_count}."
        )
    else:
        lines.append("Собрано за окно: 0 — новых тендеров нет.")

    skipped = int(stats.get("skipped") or 0)
    skip_parts: list[str] = []
    for label, key in (
        ("статус/отмена", "skipped_status"),
        ("истёк срок", "skipped_expired"),
        ("не наша тема", "skipped_negative"),
        ("прочее", "skipped_other"),
    ):
        count = int(stats.get(key) or 0)
        if count:
            skip_parts.append(f"{label}: {count}")
    detail = f" ({', '.join(skip_parts)})" if skip_parts else ""
    skipped_line = f"Отсеяно без ИИ: {skipped}{detail}."
    if skipped:
        skipped_line += (
            " Это нормально: очевидно неподходящие закупки (продукты, мебель, "
            "канцелярия и т.п.) и закупки с истёкшим сроком подачи. Они не "
            "теряются — остаются в базе."
        )
    lines.append(skipped_line)

    skipped_new = int(stats.get("skipped_new") or 0)
    analyzed_first_new = int(stats.get("analyzed_first_new") or 0)
    deferred_new = int(stats.get("deferred_new") or 0)
    lines.append(
        f"Новые: {new_count} — отсеяно без ИИ: {skipped_new}, "
        f"оценено ИИ впервые: {analyzed_first_new}, отложено: {deferred_new}."
    )

    skipped_repeat = int(stats.get("skipped_repeat") or 0)
    analyzed_first_known = int(stats.get("analyzed_first_known") or 0)
    reanalyzed = int(stats.get("reanalyzed") or 0)
    deferred_repeat = int(stats.get("deferred_repeat") or 0)
    known_total = (
        skipped_repeat + analyzed_first_known + reanalyzed + deferred_repeat
    )
    if known_total:
        lines.append(
            f"Проверено известных из базы: {known_total} — "
            f"отсеяно без ИИ: {skipped_repeat}, оценено ИИ: "
            f"{analyzed_first_known + reanalyzed} (впервые: "
            f"{analyzed_first_known}, повторно: {reanalyzed}), "
            f"отложено: {deferred_repeat}."
        )

    analyzed = int(stats.get("analyzed") or 0)
    analyzed_first = int(stats.get("analyzed_first") or 0)
    rechecks = int(stats.get("rechecks") or 0)
    lines.append(
        f"Оценено ИИ: {analyzed} (впервые: {analyzed_first}, "
        f"повторных анализов: {reanalyzed + rechecks})."
    )

    failed = int(stats.get("failed") or 0)
    if failed:
        lines.append(f"Ошибок анализа ИИ: {failed}.")

    results = int(stats.get("results") or 0)
    telegram_sent = int(stats.get("telegram_sent") or 0)
    lines.append(
        f"Подходящих сейчас в базе: {results} · Немедленных уведомлений "
        f"в Telegram: {telegram_sent} · Времени: "
        f"{_duration_text(stats.get('duration_sec'))}."
    )
    return lines


def _funnel_html(stats: dict) -> str:
    """Cycle summary shown in the report header."""
    paragraphs = "".join(f"<p>{_escape(line)}</p>" for line in funnel_lines(stats))
    skipped = int(stats.get("skipped") or 0)
    skipped_html = ""
    skipped_items = stats.get("skipped_items") or []
    if skipped_items:
        items = "".join(
            f"<li><b>{_escape(item.get('title', ''))}</b>: "
            f"{_escape(item.get('reason', ''))}</li>"
            for item in skipped_items[:200]
        )
        shown_note = (
            ""
            if len(skipped_items) <= 200
            else f"<li class=\"muted\">… и ещё {len(skipped_items) - 200}.</li>"
        )
        skipped_html = (
            f'<details class="skipped"><summary>Отсеяно без ИИ: '
            f"{skipped} — показать, что именно и почему</summary>"
            f"<ul>{items}{shown_note}</ul></details>"
        )
    return f'<div class="funnel">{paragraphs}{skipped_html}</div>'


def _filter_radios(initial_topic: str | None) -> str:
    """Hidden radio inputs (direct children of <main>): topic + score + region.

    The filters are implemented in pure CSS (:checked + general sibling
    selectors), so they work in any browser even when JavaScript is disabled
    (e.g. in-app HTML viewers on phones). Clicking a <label for=...> toggles
    the hidden radio natively.
    """
    checked_topic = [initial_topic] if initial_topic in TOPIC_ORDER else ["all"]
    radios = []
    for topic in ("all",) + TOPIC_ORDER:
        radios.append(
            f'<input type="radio" class="fradio" name="ftopic" id="ftopic-{topic}" '
            f'{"checked" if topic in checked_topic else ""}>'
        )
    for score in ("all", "9", "7", "6"):
        radios.append(
            f'<input type="radio" class="fradio" name="fscore" id="fscore-{score}" '
            f'{"checked" if score == "all" else ""}>'
        )
    for region in ("all", REGION_VITEBSK, REGION_OTHER, REGION_UNKNOWN):
        radios.append(
            f'<input type="radio" class="fradio" name="fregion" id="fregion-{region}" '
            f'{"checked" if region == "all" else ""}>'
        )
    for price in ("all", "20000", "50000", "100000"):
        radios.append(
            f'<input type="radio" class="fradio" name="fprice" id="fprice-{price}" '
            f'{"checked" if price == "all" else ""}>'
        )
    return "".join(radios)


def _filter_topics_labels(results: list[TenderResult], initial_topic: str | None) -> str:
    counts: dict[str, int] = {topic: 0 for topic in TOPIC_ORDER}
    for result in results:
        counts[assign_topic(result)] += 1

    labels = [
        f'<label class="btn" for="ftopic-all">Все темы · {len(results)}</label>'
    ]
    for topic in TOPIC_ORDER:
        labels.append(
            f'<label class="btn" for="ftopic-{topic}">'
            f"{_TOPIC_SHORT_LABELS[topic]} · {counts[topic]}</label>"
        )
    return "".join(labels)


def _filter_region_labels() -> str:
    labels = (
        ("all", "Все места"),
        ("vitebsk", "Витебск и район"),
        ("other", "Другой регион"),
        ("unknown", "Неизвестно"),
    )
    return "".join(
        f'<label class="btn" for="fregion-{key}">{label}</label>'
        for key, label in labels
    )


def _filter_css() -> str:
    """Pure-CSS rules that show only the cards selected by the radios.

    Cards are hidden by default and shown when the checked topic, score and
    region radios match them (intersection). Works without any JavaScript.
    """

    def pieces(value) -> list[str]:
        """Turn a filter value into attribute-selector pieces; 'all' -> none."""
        if not value:  # "" or () means "all / no constraint"
            return [""]
        if isinstance(value, (tuple, list)):
            return [f"[{item}]" for item in value]
        return [f"[{value}]"]

    topics = (
        ("all", ""),
        ("railway", 'data-topic="railway"'),
        ("construction", 'data-topic="construction"'),
        ("equipment", 'data-topic="equipment"'),
    )
    scores = (
        ("all", ()),
        ("9", ('data-score="9"', 'data-score="10"')),
        ("7", ('data-score="7"', 'data-score="8"')),
        ("6", ('data-score="6"',)),
    )
    regions = (
        ("all", ()),
        ("vitebsk", ('data-region="vitebsk"',)),
        ("other", ('data-region="other"',)),
        ("unknown", ('data-region="unknown"',)),
    )
    prices = (
        ("all", ()),
        ("20000", ('data-price-band~="20000"', 'data-price-band~="none"')),
        ("50000", ('data-price-band~="50000"', 'data-price-band~="none"')),
        ("100000", ('data-price-band~="100000"', 'data-price-band~="none"')),
    )

    lines = ["#cards .card { display: none; }"]
    for tid, tvalue in topics:
        for sid, svalue in scores:
            for rid, rvalue in regions:
                for pid, pvalue in prices:
                    prefix = (
                        f"#ftopic-{tid}:checked ~ #fscore-{sid}:checked "
                        f"~ #fregion-{rid}:checked ~ #fprice-{pid}:checked ~ #cards .card"
                    )
                    selectors = [
                        prefix + t + s + r + p
                        for t in pieces(tvalue)
                        for s in pieces(svalue)
                        for r in pieces(rvalue)
                        for p in pieces(pvalue)
                    ]
                    lines.append(", ".join(selectors) + " { display: block; }")

    for key in ("railway", "construction", "equipment"):
        lines.append(
            f'#ftopic-{key}:checked ~ .toolbar label[for="ftopic-{key}"] '
            "{ background: var(--accent); color: #fff; border-color: var(--accent); }"
        )
    for key in ("9", "7", "6"):
        lines.append(
            f'#fscore-{key}:checked ~ .toolbar label[for="fscore-{key}"] '
            "{ background: var(--accent); color: #fff; border-color: var(--accent); }"
        )
    for key in ("vitebsk", "other", "unknown"):
        lines.append(
            f'#fregion-{key}:checked ~ .toolbar label[for="fregion-{key}"] '
            "{ background: var(--accent); color: #fff; border-color: var(--accent); }"
        )
    for key in ("20000", "50000", "100000"):
        lines.append(
            f'#fprice-{key}:checked ~ .toolbar label[for="fprice-{key}"] '
            "{ background: var(--accent); color: #fff; border-color: var(--accent); }"
        )
    return "\n    ".join(lines)


def _render_html(
    results: list[TenderResult],
    stats: dict,
    topic_label: str | None = None,
    topic_filter: str | None = None,
) -> str:
    generated = datetime.now().strftime("%d.%m.%Y %H:%M")
    duration_text = _duration_text(stats.get("duration_sec"))
    topic_suffix = f" · Тема: {topic_label}" if topic_label else ""
    initial_topic = topic_filter if topic_filter in TOPIC_ORDER else None
    cards = "".join(_card_html(result) for result in results)
    if not cards:
        cards = (
            '<div class="empty">Подходящих тендеров не найдено. '
            "Попробуйте увеличить период или изменить criteria.txt.</div>"
        )
    topic_buttons = _filter_topics_labels(results, initial_topic)
    filter_radios = _filter_radios(initial_topic)
    score_labels = "".join(
        f'<label class="btn" for="fscore-{key}">{label}</label>'
        for key, label in (("all", "Все"), ("9", "9–10"), ("7", "7–8"), ("6", "6"))
    )
    region_labels = _filter_region_labels()
    filter_css = _filter_css()

    errors = stats.get("errors") or []
    errors_html = ""
    if errors:
        items = "".join(
            f"<li><b>{_escape(item.get('title', ''))}</b>: {_escape(item.get('error', ''))}</li>"
            for item in errors[:30]
        )
        errors_html = (
            f'<details class="errors"><summary>Ошибки анализа: {len(errors)}</summary>'
            f"<ul>{items}</ul></details>"
        )

    return f"""<!DOCTYPE html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Тендеры — {_escape(stats.get('date_to', ''))}</title>
  <style>
    :root {{
      --bg: #f4f6f8;
      --card: #ffffff;
      --text: #1c2733;
      --muted: #617080;
      --line: #dfe5ea;
      --accent: #1f6feb;
      --high: #1f9d55;
      --good: #b7791f;
      --border: #c05621;
    }}
    * {{ box-sizing: border-box; }}
    html {{ max-width: 100%; overflow-x: hidden; }}
    body {{
      margin: 0;
      max-width: 100%;
      overflow-x: hidden;
      font-family: "Segoe UI", system-ui, -apple-system, sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.45;
    }}
    header {{
      background: linear-gradient(135deg, #13202e, #24425f);
      color: #fff;
      padding: 28px 20px 24px;
    }}
    header .wrap, main {{ max-width: 1180px; margin: 0 auto; }}
    h1 {{ margin: 0 0 6px; font-size: 26px; }}
    .subtitle {{ color: #c9d6e2; margin: 0 0 18px; overflow-wrap: anywhere; }}
    .stats {{ display: flex; flex-wrap: wrap; gap: 10px; }}
    .stat {{
      background: rgba(255,255,255,.10);
      border: 1px solid rgba(255,255,255,.16);
      border-radius: 10px;
      padding: 8px 12px;
      min-width: 105px;
    }}
    .stat b {{ display: block; font-size: 20px; }}
    .stat span {{ color: #c9d6e2; font-size: 12px; }}
    .funnel {{
      background: #fff;
      border: 1px solid var(--line);
      border-radius: 12px;
      padding: 12px 16px;
      margin: 0 0 16px;
      font-size: 13px;
      overflow-wrap: anywhere;
    }}
    .funnel p {{ margin: 4px 0; }}
    details.skipped {{ margin-top: 6px; }}
    details.skipped summary {{ cursor: pointer; color: var(--accent); font-size: 13px; }}
    details.skipped ul {{ margin: 8px 0 0; padding-left: 18px; font-size: 13px; }}
    details.skipped .muted {{ color: var(--muted); }}
    main {{ padding: 20px; }}
    .toolbar {{
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      align-items: center;
      margin-bottom: 16px;
    }}
    .toolbar input {{
      flex: 1 1 280px;
      min-width: 0;
      padding: 10px 12px;
      border: 1px solid var(--line);
      border-radius: 9px;
      font-size: 14px;
      background: #fff;
    }}
    .toolbar .btn {{
      display: inline-block;
      padding: 9px 13px;
      border: 1px solid var(--line);
      border-radius: 9px;
      background: #fff;
      color: var(--text);
      cursor: pointer;
      font-size: 13px;
      user-select: none;
      touch-action: manipulation;
      -webkit-tap-highlight-color: transparent;
    }}
    .toolbar .btn:hover {{ border-color: var(--accent); }}
    .price-filter {{
      display: flex;
      flex: 1 1 100%;
      flex-wrap: wrap;
      gap: 8px;
      align-items: center;
      padding-top: 2px;
    }}
    .price-filter .price-label, .price-filter .price-custom {{
      font-size: 13px;
      color: var(--muted);
    }}
    .price-filter .price-input {{ flex: 0 1 120px; min-width: 90px; }}
    .price-filter .price-unit, .price-filter .price-hint {{
      font-size: 12px;
      color: var(--muted);
    }}
    .price-filter .price-hint {{ flex: 1 1 100%; }}
    .price-filter .btn {{ padding: 7px 11px; }}
    .fradio {{ position: absolute; width: 0; height: 0; opacity: 0; pointer-events: none; }}
    {filter_css}
    .card {{
      background: var(--card);
      border: 1px solid var(--line);
      border-left: 5px solid var(--good);
      border-radius: 12px;
      padding: 16px 18px;
      margin-bottom: 14px;
      box-shadow: 0 1px 2px rgba(15, 30, 50, .04);
    }}
    .card.score-9 {{ border-left-color: var(--high); }}
    .card.score-7 {{ border-left-color: var(--good); }}
    .card.score-6 {{ border-left-color: var(--border); }}
    .card-head {{ display: flex; gap: 12px; align-items: flex-start; flex-wrap: wrap; }}
    .card-head h2 {{ flex: 1 1 220px; min-width: 0; overflow-wrap: anywhere; }}
    .badges {{ display: flex; flex-direction: column; gap: 6px; align-items: flex-end; max-width: 100%; }}
    .badge {{
      display: inline-block;
      font-size: 11px;
      font-weight: 700;
      letter-spacing: .3px;
      border-radius: 999px;
      padding: 3px 9px;
      white-space: nowrap;
    }}
    .badge-new {{ background: #e63946; color: #fff; }}
    .badge-urgent {{ background: #fff4e5; color: #9a4b0f; border: 1px solid #f0d4b8; }}
    .score {{
      flex: 0 0 auto;
      width: 54px;
      height: 54px;
      border-radius: 12px;
      display: flex;
      align-items: baseline;
      justify-content: center;
      padding-top: 10px;
      font-size: 24px;
      font-weight: 700;
      background: #eef4ff;
      color: var(--accent);
    }}
    .score span {{ font-size: 12px; font-weight: 500; color: var(--muted); }}
    .card h2 {{ margin: 2px 0 0; font-size: 18px; line-height: 1.3; }}
    .card h2 a {{ color: var(--text); text-decoration: none; }}
    .card h2 a:hover {{ color: var(--accent); text-decoration: underline; }}
    .meta {{ display: flex; flex-wrap: wrap; gap: 8px 18px; margin: 12px 0 10px; }}
    .meta-item {{ font-size: 13px; color: var(--text); min-width: 0; max-width: 100%; overflow-wrap: anywhere; }}
    .meta-label {{ color: var(--muted); margin-right: 5px; }}
    .reason {{ margin: 8px 0 10px; color: #2c3b4a; overflow-wrap: anywhere; }}
    .region-line {{ margin: 4px 0 8px; font-size: 12px; }}
    .region-badge {{
      display: inline-block;
      padding: 2px 9px;
      border-radius: 999px;
      font-size: 11px;
      font-weight: 600;
      background: #eef4f8;
      color: #3d5266;
    }}
    .region-badge.region-vitebsk {{ background: #e6f6ec; color: #1e7a41; }}
    .region-badge.region-other {{ background: #fbecec; color: #ac2c2c; }}
    .region-badge.region-unknown {{ background: #fff3da; color: #8f5f0a; }}
    .topic-badge {{
      display: inline-block;
      padding: 2px 9px;
      border-radius: 999px;
      font-size: 11px;
      font-weight: 600;
      margin-right: 6px;
      background: #eef4f8;
      color: #3d5266;
    }}
    .topic-badge.topic-railway {{ background: #e8f0fe; color: #1a4fa0; }}
    .topic-badge.topic-construction {{ background: #fff1e6; color: #9a4b0f; }}
    .topic-badge.topic-equipment {{ background: #eef7e6; color: #3f6b1e; }}
    .signals {{ display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 10px; }}
    .signal {{
      background: #f0f4f8;
      color: #3d5266;
      border-radius: 999px;
      padding: 3px 9px;
      font-size: 12px;
    }}
    details {{ margin-top: 8px; }}
    summary {{ cursor: pointer; color: var(--accent); font-size: 13px; }}
    .table-wrap {{ overflow-x: auto; margin-top: 10px; }}
    table.lots {{ border-collapse: collapse; width: 100%; font-size: 12px; }}
    table.lots th, table.lots td {{
      border: 1px solid var(--line);
      padding: 6px 8px;
      text-align: left;
      vertical-align: top;
      word-break: break-word;
    }}
    table.lots th {{ background: #f7f9fb; color: var(--muted); font-weight: 600; }}
    .documents {{ margin-top: 12px; }}
    .documents h4 {{ margin: 0 0 6px; font-size: 13px; }}
    .documents ul {{ margin: 0; padding-left: 18px; font-size: 13px; }}
    .documents li {{ overflow-wrap: anywhere; }}
    .documents a {{ color: var(--accent); overflow-wrap: anywhere; }}
    .errors {{
      background: #fff8f0;
      border: 1px solid #f0d4b8;
      border-radius: 10px;
      padding: 12px 14px;
      margin: 16px 0;
      font-size: 13px;
    }}
    .errors summary {{ color: #9a4b0f; font-weight: 600; }}
    .errors ul {{ margin: 8px 0 0; padding-left: 18px; }}
    .empty {{
      background: #fff;
      border: 1px dashed var(--line);
      border-radius: 12px;
      padding: 28px;
      text-align: center;
      color: var(--muted);
    }}
    footer {{ color: var(--muted); font-size: 12px; padding: 8px 0 28px; text-align: center; }}
    @media (max-width: 640px) {{
      header {{ padding: 20px 14px; }}
      main {{ padding: 14px; }}
      .toolbar input {{ flex: 1 1 100%; min-width: 0; }}
      .toolbar .btn {{ flex: 1 1 auto; min-width: 0; padding: 11px 8px; font-size: 13px; }}
      .toolbar label[for^="ftopic-"], .toolbar label[for^="fregion-"] {{ flex-basis: 46%; }}
      .card-head {{
        display: grid;
        grid-template-columns: auto minmax(0, 1fr);
        column-gap: 12px;
        row-gap: 8px;
      }}
      .card-head .score {{ grid-column: 1; grid-row: 1; }}
      .card-head h2 {{ grid-column: 2; grid-row: 1; }}
      .card-head .badges {{
        grid-column: 1 / -1;
        grid-row: 2;
        flex-direction: row;
        flex-wrap: wrap;
        align-items: center;
      }}
      .score {{ width: 46px; height: 46px; font-size: 21px; padding-top: 8px; }}
      .card h2 {{ font-size: 16px; }}
    }}
  </style>
</head>
<body>
<header>
  <div class="wrap">
    <h1>Тендеры для {_escape(client_profile().company)}</h1>
    <p class="subtitle">Период сбора: {_escape(stats.get('date_from', ''))} — {_escape(stats.get('date_to', ''))} · В списке: все актуальные подходящие{topic_suffix} · Сформировано: {generated}</p>
    <div class="stats">
      <div class="stat"><b>{_escape(stats.get('collected', 0))}</b><span>собрано за окно</span></div>
      <div class="stat"><b>{_escape(stats.get('new_count', 0))}</b><span>новых</span></div>
      <div class="stat"><b>{_escape(stats.get('skipped', 0))}</b><span>отсеяно без ИИ</span></div>
      <div class="stat"><b>{_escape(stats.get('analyzed', 0))}</b><span>оценено ИИ</span></div>
      <div class="stat"><b>{_escape(stats.get('results', 0))}</b><span>подходящих</span></div>
      <div class="stat"><b>{_escape(stats.get('telegram_sent', 0))}</b><span>в Telegram</span></div>
      <div class="stat"><b>{_escape(duration_text)}</b><span>время</span></div>
    </div>
  </div>
</header>
<main>
  {_funnel_html(stats)}
  {filter_radios}
  <div class="toolbar">
    <input id="search" type="search" placeholder="Поиск по названию, заказчику, причине, категории...">
    {score_labels}
    {topic_buttons}
    {region_labels}
    <div class="price-filter" role="group" aria-label="Фильтр по цене">
      <span class="price-label">Цена от</span>
      <label class="btn" for="fprice-20000">20 000</label>
      <label class="btn" for="fprice-50000">50 000</label>
      <label class="btn" for="fprice-100000">100 000</label>
      <label class="btn" for="fprice-all">Сброс</label>
      <label class="price-custom" for="min-price">своя сумма</label>
      <input id="min-price" class="price-input" type="number" min="0" step="1000" inputmode="numeric" placeholder="0">
      <span class="price-unit">BYN</span>
      <span class="price-hint">Кнопки работают без JavaScript. Тендеры без указанной цены не скрываются.</span>
    </div>
  </div>
  {errors_html}
  <div id="cards">
    {cards}
  </div>
  <footer>
    Модель: {_escape(stats.get('model', ''))} · Ошибок анализа: {_escape(stats.get('failed', 0))}
  </footer>
</main>
<script>
  // Фильтры темы/оценки/региона работают на чистом CSS через radio + :checked.
  // Здесь живой текстовый поиск и фильтр по минимальной цене поверх них.
  const cards = Array.from(document.querySelectorAll('.card'));
  const search = document.getElementById('search');
  const minPrice = document.getElementById('min-price');
  const priceAll = document.getElementById('fprice-all');
  const priceRadios = Array.from(document.querySelectorAll('input[name="fprice"]'));

  function applyFilters() {{
    const query = (search.value || '').toLowerCase().trim();
    const min = parseFloat(minPrice.value) || 0;
    // Preset buttons are pure CSS; a custom sum is a JS enhancement and must
    // temporarily disable the preset so both filters do not fight each other.
    if (min > 0 && priceAll) {{
      priceAll.checked = true;
    }}
    for (const card of cards) {{
      const text = card.dataset.text || '';
      const price = parseFloat(card.dataset.price || '');
      const hasPrice = !Number.isNaN(price);
      let visible = true;
      if (query && !text.includes(query)) {{
        visible = false;
      }}
      if (min > 0 && hasPrice && price < min) {{
        visible = false;
      }}
      card.style.display = visible ? '' : 'none';
    }}
  }}

  search.addEventListener('input', applyFilters);
  minPrice.addEventListener('input', applyFilters);
  for (const radio of priceRadios) {{
    radio.addEventListener('change', () => {{
      // Switching to a preset (or reset) clears the custom sum and its
      // inline display overrides, so the pure-CSS preset takes effect.
      minPrice.value = '';
      applyFilters();
    }});
  }}
</script>
</body>
</html>
"""


def _write_csv(path: Path, results: list[TenderResult]) -> None:
    fields = [
        "score",
        "title",
        "customer",
        "price",
        "deadline",
        "category",
        "topic",
        "reason",
        "signals",
        "procedure",
        "status",
        "region",
        "delivery_place",
        "contact",
        "url",
        "number",
        "industry",
        "published",
        "okrb",
    ]
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, delimiter=";", lineterminator="\n")
        writer.writeheader()
        for result in results:
            row = _result_to_dict(result)
            writer.writerow(
                {
                    "score": row["score"],
                    "title": row["title"],
                    "customer": row["customer"],
                    "price": row["price"],
                    "deadline": row["deadline"],
                    "category": row["category"],
                    "topic": row["topic"],
                    "reason": row["reason"],
                    "signals": "; ".join(row["signals"]),
                    "procedure": row["procedure"],
                    "status": row["status"],
                    "region": row["region"],
                    "delivery_place": row["delivery_place"],
                    "contact": row["contact"],
                    "url": row["url"],
                    "number": row["number"],
                    "industry": row["industry"],
                    "published": row["published"],
                    "okrb": row["okrb"],
                }
            )


def build_reports(results: list[TenderResult], config: Config, stats: dict) -> ReportPaths:
    config.report_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    base_name = f"report_{timestamp}"
    html_path = config.report_dir / f"{base_name}.html"
    json_path = config.report_dir / f"{base_name}.json"
    csv_path = config.report_dir / f"{base_name}.csv"
    latest_html = config.report_dir / "latest.html"
    latest_json = config.report_dir / "latest.json"
    latest_csv = config.report_dir / "latest.csv"

    html_path.write_text(_render_html(results, stats), encoding="utf-8")
    json_path.write_text(
        json.dumps([_result_to_dict(result) for result in results], ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    _write_csv(csv_path, results)

    shutil.copyfile(html_path, latest_html)
    shutil.copyfile(json_path, latest_json)
    shutil.copyfile(csv_path, latest_csv)

    log.info("HTML-отчёт: %s", html_path)
    log.info("JSON-отчёт: %s", json_path)
    log.info("CSV-отчёт: %s", csv_path)
    return ReportPaths(html=html_path, json=json_path, csv=csv_path, latest_html=latest_html)


def write_topic_report(
    results: list[TenderResult],
    stats: dict,
    config: Config,
    tag: str,
    topic_label: str,
) -> tuple[Path, Path]:
    """Write a self-contained per-topic HTML report plus its JSON data.

    Used for Telegram forum topics: each topic gets its own digest file so a
    thread only ever contains tenders relevant to that topic.
    """
    config.report_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    html_path = config.report_dir / f"report_{timestamp}_{tag}.html"
    json_path = config.report_dir / f"report_{timestamp}_{tag}.json"
    latest = config.report_dir / f"latest_{tag}.html"

    html_path.write_text(
        _render_html(results, stats, topic_label=topic_label, topic_filter=tag),
        encoding="utf-8",
    )
    json_path.write_text(
        json.dumps(
            [_result_to_dict(result) for result in results],
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    shutil.copyfile(html_path, latest)
    log.info("Топиковый HTML-отчёт: %s", html_path)
    return html_path, json_path


def open_report(path: Path) -> None:
    try:
        if os.name == "nt":
            os.startfile(str(path))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(path)])
        else:
            subprocess.Popen(["xdg-open", str(path)])
    except Exception as exc:
        log.warning("Не удалось открыть отчёт %s: %s", path, exc)
