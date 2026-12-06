from __future__ import annotations

import html
import json
import logging
import shutil
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from .extract import build_document_index
from .storage import safe_filename

log = logging.getLogger(__name__)

_VERDICT_LABELS = {
    "go": "МОЖНО УЧАСТВОВАТЬ",
    "watch": "НУЖНА ПРОВЕРКА",
    "no_go": "НЕ УЧАСТВОВАТЬ",
    "unknown": "НЕТ ДАННЫХ",
}
_LEVEL_LABELS = {"high": "высокий", "medium": "средний", "low": "низкий"}
_SOURCE_LABELS = {"finance": "финансы", "legal": "юрист", "documents": "документы"}


@dataclass
class DeepReportPaths:
    html: Path
    json: Path
    latest_html: Path


def _escape(value: Any) -> str:
    return html.escape(str(value if value is not None else ""), quote=True)


def _money(value: Any) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "—"
    text = f"{number:,.2f}".replace(",", " ")
    return f"{text} BYN"


def _percent(value: Any) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "—"
    return f"{number:+.1f}%"


def _verdict_badge(verdict: str) -> str:
    verdict = verdict if verdict in _VERDICT_LABELS else "unknown"
    return (
        f'<span class="badge badge-{verdict}">{_escape(_VERDICT_LABELS[verdict])}</span>'
    )


def _risk_level(level: str) -> str:
    return level if level in _LEVEL_LABELS else "medium"


def _render_key_numbers(finance: dict) -> str:
    rows = [
        ("Предельная цена тендера", _money(finance.get("revenue_byn"))),
        ("Прямые затраты", _money(finance.get("direct_cost_byn"))),
        ("Накладные", _money(finance.get("overheads_byn"))),
        ("Резерв риска", _money(finance.get("risk_reserve_byn"))),
        ("Расчётная себестоимость", _money(finance.get("cost_total_byn"))),
        ("Маржа", _money(finance.get("margin_byn"))),
        ("Маржа, %", _percent(finance.get("margin_percent"))),
        ("Безубыточная цена", _money(finance.get("break_even_byn"))),
        ("Рекомендуемая цена", _money(finance.get("recommended_price_byn"))),
    ]
    cells = "".join(
        f'<div class="metric"><div class="metric-label">{_escape(label)}</div>'
        f'<div class="metric-value">{_escape(value)}</div></div>'
        for label, value in rows
    )
    return f'<div class="metrics">{cells}</div>'


def _render_items(finance: dict) -> str:
    items = finance.get("items") if isinstance(finance.get("items"), list) else []
    if not items:
        return '<p class="muted">Построчный расчёт затрат не получен.</p>'
    rows = []
    has_model_estimate = False
    for item in items:
        if not isinstance(item, dict):
            continue
        quantity = item.get("quantity", 0)
        unit = item.get("unit", "")
        source = str(item.get("price_source") or "")
        if "оценка модели" in source.lower():
            has_model_estimate = True
        note = str(item.get("note") or "").strip()
        name_html = _escape(item.get("name"))
        if note:
            name_html += f'<br><small class="muted">{_escape(note[:180])}</small>'
        price_html = _escape(_money(item.get("unit_price")))
        low = item.get("price_low")
        high = item.get("price_high")
        if low is not None and high is not None:
            try:
                if float(low) != float(high):
                    price_html += (
                        f'<br><small class="muted">'
                        f"{_escape(_money(low))}–{_escape(_money(high))}</small>"
                    )
            except (TypeError, ValueError):
                pass
        source_html = _escape(source)
        basis = item.get("price_basis") or []
        if isinstance(basis, list):
            for url in basis[:2]:
                text = str(url or "").strip()
                if not text:
                    continue
                label = text.split("//", 1)[-1].split("/", 1)[0] or text
                source_html += (
                    f'<br><small><a href="{_escape(text)}">'
                    f"{_escape(label)}</a></small>"
                )
        rows.append(
            "<tr>"
            f"<td>{_escape(item.get('category_label') or item.get('category'))}</td>"
            f"<td>{name_html}</td>"
            f"<td class=\"num\">{_escape(quantity)} {_escape(unit)}</td>"
            f"<td class=\"num\">{price_html}</td>"
            f"<td class=\"num\">{_escape(_money(item.get('total')))}</td>"
            f"<td>{source_html}</td>"
            "</tr>"
        )
    note_html = (
        '<p class="muted">Цены с источником «оценка модели» — предварительные: '
        "без коммерческого предложения поставщика их нужно проверять.</p>"
        if has_model_estimate
        else ""
    )
    return (
        '<div class="table-wrap"><table>'
        "<thead><tr><th>Категория</th><th>Позиция</th><th>Кол-во</th>"
        "<th>Цена</th><th>Сумма</th><th>Источник</th></tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table></div>"
        + note_html
    )


def _render_legal(legal: dict) -> str:
    risks = legal.get("risks") if isinstance(legal.get("risks"), list) else []
    parts: list[str] = []
    if not risks:
        parts.append('<p class="muted">Юрист не выделил отдельных рисков.</p>')
    for risk in risks:
        if not isinstance(risk, dict):
            continue
        level = _risk_level(str(risk.get("level") or "medium"))
        quote = str(risk.get("quote") or "").strip()
        quote_html = f'<blockquote>{_escape(quote)}</blockquote>' if quote else ""
        parts.append(
            f'<div class="risk risk-{level}">'
            f'<div class="risk-head"><span class="pill pill-{level}">'
            f'{_escape(_LEVEL_LABELS[level])}</span> {_escape(risk.get("title"))}</div>'
            f'<p>{_escape(risk.get("why"))}</p>'
            f"{quote_html}"
            f'<p class="recommendation"><b>Что делать:</b> {_escape(risk.get("recommendation"))}</p>'
            "</div>"
        )
    meta: list[str] = []
    if legal.get("payment_terms"):
        meta.append(f"<p><b>Оплата:</b> {_escape(legal['payment_terms'])}</p>")
    if legal.get("penalties"):
        meta.append(f"<p><b>Штрафы/пени:</b> {_escape(legal['penalties'])}</p>")
    deadlines = legal.get("deadlines") if isinstance(legal.get("deadlines"), list) else []
    if deadlines:
        items = "".join(
            f"<li><b>{_escape(item.get('date'))}</b> — {_escape(item.get('what'))}"
            + (f" ({_escape(item.get('note'))})" if item.get("note") else "")
            + "</li>"
            for item in deadlines
            if isinstance(item, dict)
        )
        meta.append(f"<p><b>Сроки:</b></p><ul>{items}</ul>")
    required = legal.get("required_documents") if isinstance(legal.get("required_documents"), list) else []
    if required:
        meta.append(
            "<p><b>Требуемые документы:</b></p><ul>"
            + "".join(f"<li>{_escape(item)}</li>" for item in required)
            + "</ul>"
        )
    return "".join(parts) + "".join(meta)


def _render_list(values: Any, css: str = "") -> str:
    if not isinstance(values, list) or not values:
        return '<p class="muted">—</p>'
    return f'<ul class="{css}">' + "".join(
        f"<li>{_escape(item)}</li>" for item in values if item
    ) + "</ul>"


_DOC_STATUS_LABELS = {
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


def _render_documents(documents: list[dict], extraction: list[dict]) -> str:
    index = build_document_index(documents, extraction)
    if not index:
        return '<p class="muted">Документы не приложены.</p>'
    rows = []
    for entry in index:
        status = str(entry.get("status") or "read")
        status_text = _DOC_STATUS_LABELS.get(status, status)
        error = str(entry.get("error") or "")
        note = str(entry.get("note") or "")
        if error:
            status_text += f": {error}"
        elif note:
            status_text += f" · {note[:180]}"
        name = str(entry.get("name") or "")
        url = str(entry.get("url") or "")
        if not url.lower().startswith(("http://", "https://")):
            url = ""
        name_html = (
            f'<a href="{_escape(url)}">{_escape(name)}</a>'
            if url
            else _escape(name)
        )
        rows.append(
            "<tr>"
            f"<td>{name_html}</td>"
            f"<td>{_escape(str(entry.get('purpose') or ''))}</td>"
            f"<td>{_escape(str(entry.get('kind') or ''))}</td>"
            f"<td class=\"num\">{_escape(entry.get('chars') or 0)}</td>"
            f"<td>{_escape(status_text)}</td>"
            "</tr>"
        )
    return (
        '<div class="table-wrap"><table>'
        "<thead><tr><th>Файл</th><th>Назначение</th><th>Тип</th>"
        "<th>Символов</th><th>Статус</th></tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table></div>"
    )


def build_deep_report(data: dict) -> str:
    tender = data.get("tender") if isinstance(data.get("tender"), dict) else {}
    finance = data.get("finance") if isinstance(data.get("finance"), dict) else {}
    legal = data.get("legal") if isinstance(data.get("legal"), dict) else {}
    final = data.get("final") if isinstance(data.get("final"), dict) else {}
    documents = data.get("documents") if isinstance(data.get("documents"), list) else []
    extraction = data.get("extraction") if isinstance(data.get("extraction"), list) else []
    verdict = str(final.get("verdict") or "unknown")
    confidence = final.get("confidence")
    title = str(tender.get("title") or tender.get("id") or "Тендер")
    url = str(tender.get("url") or "")
    title_html = f'<a href="{_escape(url)}">{_escape(title)}</a>' if url else _escape(title)
    error = str(data.get("error") or "")
    error_html = f'<div class="error"><b>Ошибка:</b> {_escape(error)}</div>' if error else ""

    top_risks = final.get("top_risks") if isinstance(final.get("top_risks"), list) else []
    risks_html = "".join(
        f'<li><span class="pill pill-{_risk_level(str(item.get("level") or "medium"))}">'
        f'{_escape(_LEVEL_LABELS[_risk_level(str(item.get("level") or "medium"))])}</span> '
        f'{_escape(item.get("title"))} '
        f'<span class="muted">({_escape(_SOURCE_LABELS.get(str(item.get("source")), "документы"))})</span></li>'
        for item in top_risks
        if isinstance(item, dict)
    )
    if not risks_html:
        risks_html = '<li class="muted">Явных рисков не выделено.</li>'

    return f"""<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Глубокий разбор — {_escape(title)}</title>
<style>
  :root {{
    --bg: #f4f6f8; --card: #ffffff; --ink: #1f2933; --muted: #667085;
    --line: #d9e0e7; --green: #0f7b4f; --green-bg: #e7f6ee;
    --amber: #8a5a00; --amber-bg: #fff4d6; --red: #a61b1b; --red-bg: #fdecec;
    --blue: #1d4ed8; --blue-bg: #eef3ff;
  }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; padding: 20px; background: var(--bg); color: var(--ink);
    font: 15px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Arial, sans-serif; }}
  .wrap {{ max-width: 960px; margin: 0 auto; }}
  .card {{ background: var(--card); border: 1px solid var(--line); border-radius: 14px;
    padding: 18px 20px; margin: 0 0 16px; box-shadow: 0 1px 2px rgba(16,24,40,.04); }}
  h1 {{ font-size: 24px; line-height: 1.25; margin: 0 0 6px; }}
  h2 {{ font-size: 18px; margin: 0 0 12px; }}
  h3 {{ font-size: 16px; margin: 18px 0 8px; }}
  a {{ color: var(--blue); text-decoration: none; }}
  a:hover {{ text-decoration: underline; }}
  .muted {{ color: var(--muted); }}
  .meta {{ color: var(--muted); font-size: 14px; }}
  .badge {{ display: inline-block; padding: 6px 12px; border-radius: 999px;
    font-weight: 700; font-size: 13px; letter-spacing: .3px; }}
  .badge-go {{ background: var(--green-bg); color: var(--green); }}
  .badge-watch {{ background: var(--amber-bg); color: var(--amber); }}
  .badge-no_go {{ background: var(--red-bg); color: var(--red); }}
  .badge-unknown {{ background: #eef1f5; color: var(--muted); }}
  .verdict {{ display: flex; flex-wrap: wrap; gap: 12px; align-items: center; }}
  .verdict h1 {{ margin: 0; }}
  .confidence {{ color: var(--muted); font-size: 14px; }}
  .metrics {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(190px, 1fr));
    gap: 10px; margin: 12px 0 0; }}
  .metric {{ background: #f8fafc; border: 1px solid var(--line); border-radius: 10px; padding: 10px 12px; }}
  .metric-label {{ color: var(--muted); font-size: 12px; text-transform: uppercase; letter-spacing: .3px; }}
  .metric-value {{ font-weight: 700; font-size: 17px; margin-top: 2px; }}
  .table-wrap {{ overflow-x: auto; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 14px; }}
  th, td {{ text-align: left; padding: 8px 10px; border-bottom: 1px solid var(--line); vertical-align: top; }}
  th {{ color: var(--muted); font-size: 12px; text-transform: uppercase; letter-spacing: .3px; }}
  td.num, th.num {{ text-align: right; white-space: nowrap; }}
  ul {{ margin: 6px 0 0 20px; padding: 0; }}
  li {{ margin: 4px 0; }}
  .risk {{ border-left: 4px solid var(--line); padding: 10px 14px; margin: 10px 0; background: #fbfcfd; border-radius: 0 8px 8px 0; }}
  .risk-high {{ border-left-color: var(--red); }}
  .risk-medium {{ border-left-color: #d97706; }}
  .risk-low {{ border-left-color: #64748b; }}
  .risk-head {{ font-weight: 700; }}
  .pill {{ display: inline-block; padding: 1px 8px; border-radius: 999px; font-size: 12px; font-weight: 700; }}
  .pill-high {{ background: var(--red-bg); color: var(--red); }}
  .pill-medium {{ background: var(--amber-bg); color: var(--amber); }}
  .pill-low {{ background: #eef1f5; color: #475569; }}
  blockquote {{ margin: 8px 0; padding: 8px 12px; border-left: 3px solid var(--line);
    background: #f8fafc; color: #344054; font-style: italic; }}
  .recommendation {{ margin-bottom: 0; }}
  .grid2 {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap: 16px; }}
  .error {{ background: var(--red-bg); color: var(--red); border: 1px solid #f5c2c2;
    border-radius: 10px; padding: 12px 14px; margin-bottom: 16px; }}
  .footer {{ color: var(--muted); font-size: 12px; text-align: center; margin: 8px 0 24px; }}
  @media (max-width: 600px) {{ body {{ padding: 12px; }} .card {{ padding: 14px; }} h1 {{ font-size: 20px; }} }}
</style>
</head>
<body>
<div class="wrap">
  <div class="card">
    <div class="verdict">
      {_verdict_badge(verdict)}
      <div class="confidence">Уверенность: {_escape(confidence if confidence is not None else "—")}%</div>
    </div>
    <h1 style="margin-top:12px">{title_html}</h1>
    <div class="meta">
      {_escape(tender.get("id"))} · {_escape(tender.get("customer"))} ·
      {_escape(tender.get("procedure"))} · срок: {_escape(tender.get("deadline") or "—")}
    </div>
    {error_html}
    <p style="font-size:17px;margin:14px 0 6px"><b>{_escape(final.get("headline") or "")}</b></p>
    <p style="margin:0">{_escape(final.get("summary") or finance.get("summary") or "")}</p>
  </div>

  <div class="card">
    <h2>Ключевые цифры</h2>
    {_render_key_numbers(finance)}
  </div>

  <div class="card">
    <h2>Финансовый расчёт</h2>
    <p>{_escape(finance.get("summary") or "")}</p>
    {_render_items(finance)}
    <h3>Допущения</h3>
    {_render_list(finance.get("assumptions"))}
    <h3>Чего не хватает</h3>
    {_render_list(finance.get("missing_data"))}
  </div>

  <div class="card">
    <h2>Юридическая проверка</h2>
    <p>{_escape(legal.get("summary") or "")}</p>
    {_render_legal(legal)}
    <h3>Вопросы заказчику</h3>
    {_render_list(legal.get("questions_to_customer"))}
  </div>

  <div class="card">
    <h2>Итоговое решение</h2>
    <h3>Главные риски</h3>
    <ul>{risks_html}</ul>
    <div class="grid2">
      <div><h3>Условия</h3>{_render_list(final.get("conditions"))}</div>
      <div><h3>Следующие шаги</h3>{_render_list(final.get("next_steps"))}</div>
    </div>
    <h3>Вопросы заказчику</h3>
    {_render_list(final.get("questions_to_customer"))}
    <p class="muted">Правило бота: {_escape(final.get("rule_verdict"))}
      {("— " + _escape("; ".join(final.get("rule_notes") or []))) if final.get("rule_notes") else ""}</p>
  </div>

  <div class="card">
    <h2>Документы</h2>
    {_render_documents(documents, extraction)}
  </div>

  <div class="footer">
    Модель: {_escape(data.get("model") or "—")} · {_escape(data.get("created_at") or "")}<br>
    ИИ может ошибаться. Перед подачей заявки проверьте документы, цены и юридические условия вручную.
  </div>
</div>
</body>
</html>"""


def write_deep_report(
    report_dir: Path,
    external_id: str,
    data: dict,
    *,
    created_at: datetime | None = None,
) -> DeepReportPaths:
    report_dir = Path(report_dir)
    report_dir.mkdir(parents=True, exist_ok=True)
    stamp = (created_at or datetime.now()).strftime("%Y%m%d_%H%M%S")
    base = safe_filename(external_id, "tender")
    html_path = report_dir / f"{base}_{stamp}.html"
    json_path = report_dir / f"{base}_{stamp}.json"
    latest_html = report_dir / f"latest_{base}.html"
    html_text = build_deep_report(data)
    html_path.write_text(html_text, encoding="utf-8")
    json_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    shutil.copyfile(html_path, latest_html)
    log.info("Глубокий отчёт: %s", html_path)
    return DeepReportPaths(html=html_path, json=json_path, latest_html=latest_html)
