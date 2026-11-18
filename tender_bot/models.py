from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .textutils import format_price


@dataclass
class Tender:
    source: str
    external_id: str
    url: str
    title: str
    number: str = ""
    customer: str = ""
    procedure: str = ""
    status: str = ""
    deadline: str = ""
    price_raw: str = ""
    price_byn: float | None = None
    region: str = ""
    industry: str = ""
    published: str = ""
    delivery_place: str = ""
    okrb: str = ""
    contact: str = ""
    detail_loaded: bool = False
    detail_rechecked: bool = False
    lots: list[dict[str, str]] = field(default_factory=list)
    documents: list[dict[str, str]] = field(default_factory=list)
    detail_text: str = ""
    search_query: str = ""
    first_seen_at: str = ""
    last_seen_at: str = ""

    @property
    def key(self) -> str:
        return f"{self.source}:{self.external_id}"

    @property
    def display_price(self) -> str:
        return format_price(self.price_byn, self.price_raw)

    def ai_payload(self, include_detail: bool = True) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": self.external_id,
            "title": self.title,
            "customer": self.customer,
            "procedure": self.procedure,
            "status": self.status,
            "deadline": self.deadline,
            "price": self.display_price,
            "region": self.region,
            "industry": self.industry,
            "delivery_place": self.delivery_place,
            "okrb": self.okrb,
            "contact": self.contact,
        }
        if include_detail:
            if self.lots:
                payload["lots"] = self.lots[:10]
            if self.documents:
                payload["documents"] = [item.get("name", "") for item in self.documents[:10]]
        return payload


@dataclass
class Analysis:
    score: int = 0
    relevant: bool = False
    category: str = ""
    topic: str = ""
    reason: str = ""
    signals: list[str] = field(default_factory=list)
    model: str = ""
    criteria_hash: str = ""
    guardrails_version: str = ""
    error: str = ""
    analyzed_at: str = ""
    attempts: int = 0

    @property
    def ok(self) -> bool:
        return not self.error


@dataclass
class TenderResult:
    tender: Tender
    analysis: Analysis
    is_new: bool = False
