"""Synthetic digest for sales demos.

The demo never reads the customer database: it builds a throwaway SQLite file
with plausible tenders and renders the same HTML the bot sends to Telegram.
"""

from __future__ import annotations

import json
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

from .db import Database
from .digest_v2 import build_digest, render_html
from .models import Tender
from .review import CHECK, PARTICIPATE


def _date(offset_days: int) -> str:
    return (datetime.now() + timedelta(days=offset_days)).strftime("%d.%m.%Y")


def _tender(
    external_id: str,
    title: str,
    customer: str,
    price: float,
    *,
    status: str = "Опубликован",
    days_left: int = 10,
    industry: str = "Строительство",
) -> Tender:
    return Tender(
        source="goszakupki",
        external_id=external_id,
        url=f"https://goszakupki.by/tenders/posted/view/{external_id}",
        title=title,
        customer=customer,
        status=status,
        deadline=_date(days_left),
        price_byn=price,
        region="Витебская область",
        industry=industry,
        okrb="41.20",
    )


def _finance(rows: list[tuple[str, float, str, float, str]]) -> dict:
    items = [
        {
            "category": "material" if index < 2 else "labor",
            "category_label": "материалы" if index < 2 else "оплата труда",
            "name": name,
            "quantity": quantity,
            "unit": unit,
            "unit_price": unit_price,
            "total": round(quantity * unit_price, 2),
            "price_source": source,
        }
        for index, (name, quantity, unit, unit_price, source) in enumerate(rows)
    ]
    direct = sum(item["total"] for item in items)
    return {
        "line_items": items,
        "direct_cost_byn": direct,
        "material_cost_byn": sum(
            item["total"] for item in items if item["category"] == "material"
        ),
        "materials_share_percent": 45.0,
        "overheads_byn": round(direct * 0.12, 2),
        "risk_reserve_byn": round(direct * 0.05, 2),
        "cost_total_byn": round(direct * 1.17, 2),
        "assumptions": ["Демонстрационные данные, не реальная закупка."],
    }


def _analysis_payload(
    finance: dict,
    *,
    risks: list[dict] | None = None,
    estimate_ai: bool = False,
    documents: int = 2,
) -> str:
    if estimate_ai:
        finance["estimate_source"] = "ai"
    stored = [
        {"name": f"document_{index}.pdf", "path": "", "url": ""}
        for index in range(1, documents + 1)
    ]
    extraction = [
        {
            "name": item["name"],
            "kind": "pdf",
            "chars": 14000,
            "status": "read",
            "purpose": "смета" if index == 0 else "ТЗ",
        }
        for index, item in enumerate(stored)
    ]
    return json.dumps(
        {
            "finance": finance,
            "legal": {"risks": risks or []},
            "final": {"verdict": "go"},
            "documents": stored,
            "extraction": extraction,
        },
        ensure_ascii=False,
    )


def _add_review(
    db: Database,
    tender: Tender,
    *,
    verdict: str,
    note: str,
    margin: float,
    percent: float,
    confidence: int,
    result_json: str,
) -> None:
    db.upsert_tender(tender)
    db.enqueue_review(tender.source, tender.external_id, priority=1.0)
    job = db.next_review_job()
    if job is None:
        return
    db.claim_review_job(job["id"])
    db.finish_review_job(
        job["id"],
        "done",
        verdict=verdict,
        report_path="",
        note=note,
        evidence=[
            {
                "type": "quote",
                "doc": "smeta.pdf",
                "text": "ИТОГО по смете 162 000,00 BYN",
            }
        ],
    )
    revenue = float(tender.price_byn or 0)
    db.save_deep_analysis(
        tender.source,
        tender.external_id,
        model="qwen",
        verdict="go" if verdict == PARTICIPATE else "watch",
        confidence=confidence,
        revenue_byn=revenue,
        cost_byn=revenue - margin,
        margin_byn=margin,
        margin_percent=percent,
        documents_count=2,
        extracted_chars=28000,
        report_path="",
        result_json=result_json,
    )


def build_demo_digest():
    """Return DigestData assembled from synthetic tenders."""
    with tempfile.TemporaryDirectory() as tmp:
        db = Database(Path(tmp) / "demo.sqlite3")
        try:
            db.init()
            _add_review(
                db,
                _tender(
                    "demo-rail-1",
                    "Текущий ремонт железнодорожного подъездного пути, ст. Витебск",
                    "ОАО «Витебский ДОК»",
                    184_500.0,
                    industry="Железнодорожные работы",
                ),
                verdict=PARTICIPATE,
                note="смета читается, маржа положительная",
                margin=22_100.0,
                percent=12.0,
                confidence=84,
                result_json=_analysis_payload(
                    _finance(
                        [
                            ("Щебень гранитный фр. 5–20", 180.0, "м3", 55.0, "документ"),
                            ("Шпала деревянная", 40.0, "шт", 78.0, "каталог"),
                            ("Укладка пути с выправкой", 120.0, "м.п.", 640.0, "документ"),
                        ]
                    ),
                    risks=[
                        {
                            "title": "Работы на действующем пути",
                            "level": "medium",
                            "quote": "Производство работ согласовать с дистанцией пути",
                            "recommendation": "Заложить окна и согласование в график.",
                        }
                    ],
                ),
            )
            _add_review(
                db,
                _tender(
                    "demo-roof-2",
                    "Ремонт мягкой кровли административного здания",
                    "Витебский горисполком",
                    96_800.0,
                    industry="Строительство",
                ),
                verdict=PARTICIPATE,
                note="позиции закрыты каталогом и поставщиками",
                margin=17_400.0,
                percent=18.0,
                confidence=88,
                result_json=_analysis_payload(
                    _finance(
                        [
                            ("Битумная мастика", 1.2, "т", 2_400.0, "веб: deal.by"),
                            ("Утеплитель ППЖ 100 мм", 320.0, "м2", 24.5, "каталог"),
                            ("Демонтаж кровли", 420.0, "м2", 18.0, "оценка модели"),
                        ]
                    ),
                ),
            )
            _add_review(
                db,
                _tender(
                    "demo-windows-3",
                    "Замена оконных блоков в учебном корпусе",
                    "Гимназия №2 г. Витебска",
                    54_300.0,
                    industry="Строительство",
                ),
                verdict=CHECK,
                note="в документах нет сметы — расчёт по ТЗ, нужны КП",
                margin=6_200.0,
                percent=11.4,
                confidence=61,
                result_json=_analysis_payload(
                    _finance(
                        [
                            ("Окно ПВХ 1300×1400", 42.0, "шт", 410.0, "оценка модели"),
                            ("Монтаж и отделка откосов", 42.0, "шт", 95.0, "оценка модели"),
                        ]
                    ),
                    estimate_ai=True,
                ),
            )
            _add_review(
                db,
                _tender(
                    "demo-gravel-4",
                    "Поставка щебня фракции 5–20 мм",
                    "ДЭУ г. Витебска",
                    121_000.0,
                    industry="Материалы",
                ),
                verdict=PARTICIPATE,
                note="цена подтверждена двумя поставщиками",
                margin=10_900.0,
                percent=9.0,
                confidence=79,
                result_json=_analysis_payload(
                    _finance(
                        [
                            ("Щебень гранитный фр. 5–20", 1_500.0, "м3", 52.0, "веб: 682.by"),
                        ]
                    ),
                ),
            )

            archived = _tender(
                "demo-done-5",
                "Устройство основания из песка под площадку",
                "Витебскоблдорстрой",
                143_000.0,
                status="Завершен",
                days_left=-20,
                industry="Строительство",
            )
            _add_review(
                db,
                archived,
                verdict=PARTICIPATE,
                note="протокол опубликован",
                margin=15_000.0,
                percent=10.5,
                confidence=90,
                result_json=_analysis_payload(
                    _finance(
                        [
                            ("Песок строительный", 1_800.0, "м3", 16.0, "каталог"),
                            ("Уплотнение виброкатком", 6_000.0, "м2", 2.4, "документ"),
                        ]
                    ),
                ),
            )
            db.save_tender_proposals(
                archived.source,
                archived.external_id,
                state="winner",
                participants=3,
                min_price_byn=138_500.0,
                max_price_byn=143_000.0,
                winner_price_byn=138_500.0,
                winner_name="ООО «ДорСтрой»",
                winner_reg="190123456",
                bids=[
                    {"name": "ООО «ДорСтрой»", "reg": "190123456", "price": 138_500.0},
                    {"name": "ООО «Путь»", "reg": "190654321", "price": 141_200.0},
                    {"name": "ЧУП «Гранит»", "reg": "190777888", "price": 143_000.0},
                ],
            )
            return build_digest(db, hours=24)
        finally:
            db.close()


def write_demo(config) -> Path:
    """Render the demo digest into reports/demo and return the HTML path."""
    data = build_demo_digest()
    folder = config.report_dir / "demo"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "digest_demo.html"
    path.write_text(render_html(data), encoding="utf-8")
    return path
