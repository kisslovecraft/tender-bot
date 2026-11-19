from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from tender_bot.deep.pipeline import DeepAnalyzer
from tender_bot.deep.prices import PriceCatalog
from tender_bot.deep.storage import DocumentStore
from tender_bot.models import Analysis, Tender
from tender_bot.textutils import now_iso


class FakeResponse:
    def __init__(self, content: bytes, content_type: str = "text/plain"):
        self.content = content
        self.headers = {"Content-Type": content_type}


class FakeHttp:
    def __init__(self, content: bytes):
        self.content = content
        self.calls: list[str] = []

    def get(self, url: str) -> FakeResponse:
        self.calls.append(url)
        return FakeResponse(self.content)


class FakeLLM:
    def __init__(self, config):
        self.config = config
        self.model_name = "Qwen3.6-test"
        self.calls: list[str] = []

    def check(self) -> list[str]:
        return [self.model_name]

    def json(self, system, user, schema, *, schema_name="response", max_tokens=None) -> dict:
        self.calls.append(schema_name)
        if schema_name == "deep_finance":
            return {
                "summary": "Песок и два рейса самосвала.",
                "line_items": [
                    {
                        "category": "material",
                        "name": "Песок строительный",
                        "quantity": 20,
                        "unit": "м3",
                        "unit_price": 0,
                        "total": 0,
                        "price_source": "оценка",
                        "note": "",
                    },
                    {
                        "category": "transport",
                        "name": "Самосвал 20 т",
                        "quantity": 2,
                        "unit": "рейс",
                        "unit_price": 0,
                        "total": 0,
                        "price_source": "оценка",
                        "note": "два рейса",
                    },
                ],
                "revenue_byn": 167.04,
                "cost_total_byn": 0,
                "margin_byn": 0,
                "margin_percent": 0,
                "profitable": True,
                "break_even_price_byn": 0,
                "assumptions": ["доставка в Оршу"],
                "risks": [],
                "missing_data": [],
            }
        if schema_name == "deep_legal":
            return {
                "summary": "Срок поставки короткий.",
                "verdict": "caution",
                "risks": [
                    {
                        "level": "high",
                        "title": "Короткий срок поставки",
                        "quote": "с 13.11.2026 по 30.11.2026",
                        "why": "17 дней на поставку",
                        "recommendation": "уточнить у заказчика",
                    }
                ],
                "deadlines": [],
                "payment_terms": "казначейство",
                "penalties": "",
                "required_documents": [],
                "questions_to_customer": ["Можно ли продлить срок?"],
                "missing_data": [],
            }
        return {
            "verdict": "watch",
            "confidence": 70,
            "headline": "Нужна проверка",
            "summary": "Цена ниже расчётной себестоимости.",
            "top_risks": [
                {"level": "high", "title": "Убыток", "source": "finance"}
            ],
            "conditions": [],
            "next_steps": ["Не подавать в текущих условиях"],
            "questions_to_customer": [],
        }

    def vision(self, path):
        raise RuntimeError("vision not configured")

    def close(self) -> None:
        pass


class FakeNotifier:
    def __init__(self):
        self.messages: list[tuple[str, int | None]] = []
        self.documents: list[tuple[str, int | None]] = []

    def send_message(self, text: str, message_thread_id: int | None = None) -> None:
        self.messages.append((text, message_thread_id))

    def send_document(self, path: Path, caption: str = "", message_thread_id: int | None = None) -> None:
        self.documents.append((str(path), message_thread_id))


def _make_tender() -> Tender:
    return Tender(
        source="goszakupki",
        external_id="auc0003824777",
        url="https://goszakupki.by/marketing/view/3824777",
        title="Песок",
        customer="ИК-8",
        procedure="Заявка о предоставлении сведений",
        deadline="30.11.2026",
        price_raw="167.04 BYN",
        price_byn=167.04,
        region="Витебская область",
        delivery_place="Орша, ул. Ленина 195-а",
        documents=[
            {
                "name": "sand.txt",
                "url": "https://example.test/sand.txt",
                "info_url": "https://example.test/sand.txt",
            }
        ],
    )


def test_deep_pipeline_end_to_end(tmp_path: Path, config) -> None:
    config = replace(
        config,
        deep_dir=tmp_path / "deep",
        deep_reports_dir=tmp_path / "reports" / "deep",
        deep_prices_path=Path(__file__).resolve().parent.parent / "config" / "prices.example.json",
        deep_alert_thread_id=59,
    )
    from tender_bot.db import Database

    db = Database(config.db_path)
    db.init()
    try:
        tender = _make_tender()
        db.upsert_tender(tender)
        db.save_detail(tender)
        tender = db.get_tender(tender.source, tender.external_id)
        assert tender is not None
        db.save_analysis(
            tender,
            Analysis(
                score=9,
                relevant=True,
                category="Песок",
                topic="construction",
                reason="профильный груз",
                analyzed_at=now_iso(),
            ),
        )
        http = FakeHttp("Песок строительный, 20 м3, доставка в Оршу".encode("utf-8"))
        llm = FakeLLM(config)
        notifier = FakeNotifier()
        analyzer = DeepAnalyzer(
            config,
            db,
            http=http,
            llm=llm,
            store=DocumentStore(config.deep_dir),
            catalog=PriceCatalog.load(config.deep_prices_path),
            notifier=notifier,
            fetch_detail=False,
        )
        assert analyzer.check() == ["Qwen3.6-test"]
        result = analyzer.analyze(tender.external_id, send=True)

        assert result.error == ""
        assert result.verdict == "no_go"
        assert result.sent is True
        assert result.paths is not None
        assert result.paths.html.exists()
        html = result.paths.html.read_text(encoding="utf-8")
        assert "НЕ УЧАСТВОВАТЬ" in html
        assert "Убыток" in html

        row = db.get_deep_analysis(tender.source, tender.external_id)
        assert row is not None
        assert row["verdict"] == "no_go"
        assert row["documents_count"] == 1
        assert row["extracted_chars"] > 0
        assert notifier.messages and notifier.messages[0][1] == 59
        assert notifier.documents and notifier.documents[0][1] == 59
        assert db.deep_candidates(6, include_expired=True, only_pending=True) == []
    finally:
        db.close()
