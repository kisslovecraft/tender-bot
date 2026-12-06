from __future__ import annotations

from types import SimpleNamespace

from tender_bot.deep.pipeline import DeepResult
from tender_bot.models import Tender
from tender_bot.review import CHECK, DECLINE, PARTICIPATE, classify


def _sample_smeta() -> str:
    rows = "Наименование работ | Ед. изм. | Кол-во | Цена | Сумма\n" * 3
    return "СМЕТА\n" + rows + "ИТОГО по смете 1 200.00 BYN\n"


def make_result(
    *,
    verdict: str = "go",
    confidence: int = 80,
    revenue: float | None = 1500.0,
    cost: float | None = 1200.0,
    margin: float | None = 300.0,
    percent: float | None = None,
    text: str | None = None,
    error: str = "",
    model_estimates: int = 0,
    rule_notes: list[str] | None = None,
    finance_verdict: str = "go",
    estimate_source: str = "",
) -> DeepResult:
    text = _sample_smeta() if text is None else text
    if percent is None and revenue and margin is not None:
        percent = round(margin / revenue * 100, 1)
    tender = Tender(
        source="goszakupki",
        external_id="auc1",
        url="https://goszakupki.by/single-source/view/1",
        title="Текущий ремонт",
    )
    data = {
        "final": {
            "verdict": verdict,
            "confidence": confidence,
            "headline": f"вердикт {verdict}",
            "rule_notes": rule_notes or [],
        },
        "finance": {
            "revenue_byn": revenue,
            "cost_total_byn": cost,
            "margin_byn": margin,
            "margin_percent": percent,
            "model_estimates": model_estimates,
            "verdict": finance_verdict,
            "estimate_source": estimate_source,
        },
        "extraction": [
            {"name": "smeta.pdf", "chars": len(text), "text": text}
        ],
        "legal": {},
    }
    return DeepResult(
        tender=tender,
        data=data,
        paths=SimpleNamespace(html="reports/deep/auc1.html"),
        error=error,
    )


def test_partially_readable_smeta_with_positions_is_not_forced_to_check():
    result = make_result(verdict="go", revenue=1500.0, cost=1200.0, margin=300.0)
    result.data["digests"] = [
        {
            "name": "smeta.pdf",
            "summary": "Часть таблицы нечитаема, но основные строки разобраны.",
            "readable": False,
            "chunks": 13,
            "positions": [
                {"name": "Работа", "kind": "work", "quantity": 1,
                 "unit": "шт.", "unit_price": 1200.0, "total": 1200.0},
            ],
        }
    ]

    outcome = classify(result)

    assert outcome.state == PARTICIPATE


def test_unreadable_smeta_is_check_not_decline():
    result = make_result(
        verdict="no_go",
        revenue=16579.73,
        cost=39998.94,
        margin=-23419.21,
    )
    result.data["digests"] = [
        {
            "name": "smeta-stupeni-pandus.pdf",
            "summary": "Документ представляет собой нечитаемый фрагмент таблицы: "
                       "невозможно выделить наименования, объёмы или цены.",
            "readable": False,
        }
    ]

    outcome = classify(result)

    assert outcome.state == CHECK
    assert "не распознана" in outcome.reason



    outcome = classify(
        make_result(verdict="go", margin=300.0, estimate_source="ai")
    )

    assert outcome.state == PARTICIPATE
    assert "приблизительные" in outcome.reason
    assert "ИИ" in outcome.reason


def test_ai_estimate_with_negative_margin_is_check():
    outcome = classify(
        make_result(verdict="go", margin=-100.0, estimate_source="ai")
    )

    assert outcome.state == CHECK


def test_ai_estimate_with_implausible_margin_is_check():
    outcome = classify(
        make_result(
            verdict="go",
            revenue=1000.0,
            cost=100.0,
            margin=900.0,
            estimate_source="ai",
        )
    )

    assert outcome.state == CHECK
    assert "смета ИИ" in outcome.reason


def test_ai_estimate_with_low_material_share_is_check():
    result = make_result(verdict="go", margin=300.0, estimate_source="ai")
    result.data["finance"]["materials_share_percent"] = 4.0

    outcome = classify(result)

    assert outcome.state == CHECK
    assert "материалы" in outcome.reason


def test_ai_estimate_with_unpriced_items_is_check():
    result = make_result(verdict="go", margin=300.0, estimate_source="ai")
    result.data["finance"]["unpriced_items"] = 4

    outcome = classify(result)

    assert outcome.state == CHECK
    assert "неполная" in outcome.reason


def test_model_estimates_block_participate_even_with_positive_margin():
    outcome = classify(make_result(verdict="go", margin=300.0, model_estimates=3))

    assert outcome.state == CHECK
    assert "оценка модели" in outcome.reason


def test_go_with_implausible_margin_is_check():
    outcome = classify(make_result(verdict="go", revenue=1000.0, cost=100.0, margin=900.0))

    assert outcome.state == CHECK
    assert "завышенной" in outcome.reason


def test_go_with_positive_margin_is_participate():
    outcome = classify(make_result())

    assert outcome.state == PARTICIPATE
    assert "маржа" in outcome.reason
    assert outcome.report_path.endswith("auc1.html")


def test_go_with_negative_margin_downgrades_to_check():
    outcome = classify(make_result(verdict="go", margin=-50.0))

    assert outcome.state == CHECK
    assert "отрицательная маржа" in outcome.reason


def test_go_without_numbers_downgrades_to_check():
    outcome = classify(make_result(verdict="go", revenue=None, cost=None, margin=None))

    assert outcome.state == CHECK
    assert "нет цены" in outcome.reason


def test_watch_is_check():
    assert classify(make_result(verdict="watch")).state == CHECK


def test_no_go_from_legal_risk_only_is_check_when_profitable():
    outcome = classify(
        make_result(
            verdict="no_go",
            margin=5000.0,
            finance_verdict="watch",
            rule_notes=["юрист нашёл стоп-риск"],
        )
    )

    assert outcome.state == CHECK
    assert "юридическ" in outcome.reason


def test_no_go_from_loss_stays_decline():
    outcome = classify(
        make_result(
            verdict="no_go",
            margin=-100.0,
            finance_verdict="no_go",
            rule_notes=["финансовый расчёт показывает убыток"],
        )
    )

    assert outcome.state == DECLINE


def test_no_go_with_unknown_economics_stays_decline():
    outcome = classify(
        make_result(
            verdict="no_go",
            margin=5000.0,
            finance_verdict="unknown",
        )
    )

    assert outcome.state == DECLINE


def test_no_go_is_decline():
    outcome = classify(make_result(verdict="no_go", margin=-100.0))

    assert outcome.state == DECLINE


def test_no_go_without_cost_is_check():
    """«Экономику не удалось посчитать» — это не отказ, а нехватка данных."""
    outcome = classify(
        make_result(verdict="no_go", revenue=1000.0, cost=0.0, margin=1000.0)
    )

    assert outcome.state == CHECK
    assert "себестоимост" in outcome.reason


def test_go_with_zero_cost_is_check():
    outcome = classify(make_result(verdict="go", cost=0.0, margin=5000.0))

    assert outcome.state == CHECK


def test_missing_text_becomes_check():
    outcome = classify(make_result(text="", verdict="go"))

    assert outcome.state == CHECK
    assert "текста" in outcome.reason


def test_error_becomes_check():
    outcome = classify(make_result(error="Qwen недоступен"))

    assert outcome.state == CHECK
    assert "разбор не выполнен" in outcome.reason


def test_totals_are_kept_as_evidence():
    outcome = classify(make_result())

    assert outcome.evidence
    quote = outcome.evidence[0]
    assert quote["doc"] == "smeta.pdf"
    assert "ИТОГО" in quote["text"]


def test_numbers_are_reported():
    outcome = classify(make_result(revenue=2000.0, cost=1500.0, margin=500.0))

    assert outcome.price_byn == 2000.0
    assert outcome.cost_byn == 1500.0
    assert outcome.margin_byn == 500.0


def test_cost_several_times_above_price_is_not_a_decline():
    # auc0003893712: a tariff table was read as a ведомость, the cost came out
    # at 24 billion. Such a "loss" is a broken estimate, not a verdict.
    outcome = classify(
        make_result(
            verdict="no_go",
            revenue=686_965.0,
            cost=2_593_227.0,
            margin=-1_906_262.0,
            percent=-277.5,
        )
    )

    assert outcome.state == CHECK
    assert "расчёт похож на ошибку" in outcome.reason
