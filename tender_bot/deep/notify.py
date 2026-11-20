from __future__ import annotations

import html
import logging
from pathlib import Path
from typing import Any

from ..telegram import TelegramNotifier
from ..textutils import format_deadline, truncate
from .pipeline import DeepResult

log = logging.getLogger(__name__)

_VERDICT_LABELS = {
    "go": "МОЖНО УЧАСТВОВАТЬ",
    "watch": "НУЖНА ПРОВЕРКА",
    "no_go": "НЕ УЧАСТВОВАТЬ",
    "unknown": "НЕТ ДАННЫХ",
}


def _escape(value: Any) -> str:
    return html.escape(str(value if value is not None else ""), quote=True)


def _money(value: Any) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "—"
    return f"{number:,.2f}".replace(",", " ") + " BYN"


def _percent(value: Any) -> str:
    try:
        return f"{float(value):+.1f}%"
    except (TypeError, ValueError):
        return "—"


def build_deep_caption(result: DeepResult) -> str:
    data = result.data
    tender = data.get("tender") if isinstance(data.get("tender"), dict) else {}
    finance = data.get("finance") if isinstance(data.get("finance"), dict) else {}
    final = data.get("final") if isinstance(data.get("final"), dict) else {}
    documents = data.get("documents") if isinstance(data.get("documents"), list) else []
    extraction = data.get("extraction") if isinstance(data.get("extraction"), list) else []
    verdict = str(final.get("verdict") or "unknown")
    title = truncate(str(tender.get("title") or tender.get("id") or "Тендер"), 180)
    url = str(tender.get("url") or "")
    lines = [
        f'🔎 <b>Глубокий разбор:</b> <a href="{_escape(url)}">{_escape(title)}</a>',
        "",
        f"🆔 <b>{_escape(tender.get('id'))}</b> · {_escape(tender.get('customer'))}",
        f"💰 <b>Цена:</b> {_escape(tender.get('price') or '—')} · "
        f"срок: {_escape(format_deadline(str(tender.get('deadline') or '')))}",
        f"📊 <b>{_escape(_VERDICT_LABELS.get(verdict, verdict))}</b> · "
        f"уверенность {_escape(final.get('confidence') or 0)}%",
    ]
    if finance:
        lines.extend(
            [
                f"🧾 Себестоимость: <b>{_escape(_money(finance.get('cost_total_byn')))}</b>",
                f"📉 Маржа: <b>{_escape(_money(finance.get('margin_byn')))}</b> "
                f"({_escape(_percent(finance.get('margin_percent')))})",
            ]
        )
    risks = final.get("top_risks") if isinstance(final.get("top_risks"), list) else []
    if risks:
        lines.append("⚠️ <b>Риски:</b>")
        for risk in risks[:3]:
            if isinstance(risk, dict) and risk.get("title"):
                lines.append(f"• {_escape(truncate(str(risk['title']), 160))}")
    chars = sum(int(item.get("chars") or 0) for item in extraction if isinstance(item, dict))
    lines.append(f"📄 Документов: {len(documents)}, извлечено текста: {chars} символов")
    if result.error:
        lines.append(f"❌ <b>Ошибка:</b> {_escape(truncate(result.error, 300))}")
    return "\n".join(lines)[:4000]


def send_deep_result(
    notifier: TelegramNotifier,
    result: DeepResult,
    *,
    thread_id: int,
) -> None:
    caption = build_deep_caption(result)
    notifier.send_message(caption, message_thread_id=thread_id)
    if result.paths is not None and Path(result.paths.html).exists():
        short = (
            f"Глубокий разбор {result.tender.external_id}: "
            f"{_VERDICT_LABELS.get(result.verdict, result.verdict)}"
        )
        notifier.send_document(
            Path(result.paths.html),
            caption=short,
            message_thread_id=thread_id,
        )
    log.info(
        "Telegram: глубокий разбор %s отправлен (thread %s)",
        result.tender.external_id,
        thread_id or "general",
    )
