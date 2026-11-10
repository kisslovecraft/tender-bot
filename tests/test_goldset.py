from __future__ import annotations

import argparse
import csv
import json
from dataclasses import replace

import pytest

from tender_bot.db import Database
from tender_bot.lock import SingleInstanceLock
from tender_bot.models import Analysis, Tender
from tender_bot.textutils import now_iso
from tools import eval_goldset
from tools.eval_goldset import (
    build_json_payload,
    classify_group,
    collect_labeled_rows,
    compute_group_metrics,
    compute_metrics,
    compute_selected_metrics,
    compute_threshold_metrics,
    count_uncertain,
    estimate_random_zero_missed,
    evaluate_tender,
    parse_label,
    prefetch_details,
    predict,
    read_goldset,
    write_json_report,
    zero_counts_in_db,
)
from tools.make_goldset import CSV_COLUMNS, matches_profile, select_rows, write_csv


def make_row(external_id: str, score: int, title: str, **overrides) -> dict:
    values = {
        "source": "goszakupki",
        "external_id": external_id,
        "title": title,
        "customer": "Заказчик",
        "region": "Витебская область",
        "price_raw": "1 000 BYN",
        "ai_score": score,
        "ai_reason": "Причина",
    }
    values.update(overrides)
    return values


def test_matches_profile_is_case_and_yo_insensitive():
    keywords = ("пес", "щеб", "жби")
    assert matches_profile("Доставка ПЕСКА строительного", keywords) is True
    assert matches_profile("Поставка щебня", keywords) is True
    assert matches_profile("Ремонт принтера", keywords) is False


def test_select_rows_keeps_all_high_mid_and_keyword_zeros():
    rows = [
        make_row("h9", 9, "Песок строительный"),
        make_row("h6", 6, "Щебень"),
        make_row("m5", 5, "Ремонт дороги"),
        make_row("m3", 3, "Уборка территории"),
        make_row("zk", 0, "Доставка песка"),
        make_row("z1", 0, "Канцелярия"),
        make_row("z2", 0, "Мебель"),
    ]
    selected, stats = select_rows(rows, ("пес", "щеб"), random_zero=1, seed=42)

    ids = {row["external_id"] for row in selected}
    assert {"h9", "h6", "m5", "m3", "zk"} <= ids
    assert len(selected) == 6
    assert stats["high"] == 2
    assert stats["mid"] == 2
    assert stats["zero_random"] == 1
    assert stats["zero_keywords"] == 1
    assert stats["zero_total"] == 2
    assert stats["total"] == 6


def test_select_rows_is_deterministic_for_same_seed():
    rows = [make_row(f"z{i}", 0, "Канцелярия") for i in range(20)]
    first, _ = select_rows(rows, ("пес",), random_zero=5, seed=7)
    second, _ = select_rows(rows, ("пес",), random_zero=5, seed=7)
    assert [row["external_id"] for row in first] == [
        row["external_id"] for row in second
    ]


def test_select_rows_deduplicates_by_external_id():
    rows = [
        make_row("same", 9, "Песок"),
        make_row("same", 0, "Песок"),
    ]
    selected, _ = select_rows(rows, ("пес",), random_zero=0)
    assert len(selected) == 1
    assert selected[0]["ai_score"] == 9


def test_write_csv_has_expected_columns_and_empty_labels(tmp_path):
    rows = [
        make_row("h9", 9, "Песок; с доставкой", customer='КУП "Заказчик"'),
    ]
    path = write_csv(tmp_path / "goldset.csv", rows)

    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle, delimiter=";")
        assert reader.fieldnames == CSV_COLUMNS
        data = list(reader)

    assert len(data) == 1
    assert data[0]["id"] == "h9"
    assert data[0]["title"] == "Песок; с доставкой"
    assert data[0]["price"] == "1 000 BYN"
    assert data[0]["my_label"] == ""


def test_compute_metrics():
    metrics = compute_metrics(
        [(1, 1), (1, 1), (0, 1), (1, 0), (0, 0), (0, 0)]
    )
    assert metrics["tp"] == 2
    assert metrics["fp"] == 1
    assert metrics["fn"] == 1
    assert metrics["tn"] == 2
    assert metrics["total"] == 6
    assert metrics["precision"] == pytest.approx(2 / 3)
    assert metrics["recall"] == pytest.approx(2 / 3)
    assert metrics["f1"] == pytest.approx(2 / 3)
    assert metrics["accuracy"] == pytest.approx(4 / 6)


def test_compute_metrics_empty():
    metrics = compute_metrics([])
    assert metrics["total"] == 0
    assert metrics["precision"] == 0.0
    assert metrics["recall"] == 0.0


@pytest.mark.parametrize(
    ("value", "expected"),
    [("", None), (None, None), ("  ", None), ("0", 0), ("1", 1), (" 1 ", 1)],
)
def test_parse_label(value, expected):
    assert parse_label(value) == expected


def test_parse_label_rejects_other_values():
    with pytest.raises(ValueError, match="0 или 1"):
        parse_label("2")
    with pytest.raises(ValueError, match="0 или 1"):
        parse_label("да")


def test_read_goldset_supports_comma_and_semicolon(tmp_path):
    comma = tmp_path / "comma.csv"
    comma.write_text(
        "id,my_label,title\n1,1,Песок\n2,0,Мебель\n",
        encoding="utf-8-sig",
    )
    rows = read_goldset(comma)
    assert [row["id"] for row in rows] == ["1", "2"]
    assert rows[0]["my_label"] == "1"

    semicolon = tmp_path / "semicolon.csv"
    semicolon.write_text(
        "id;my_label;title\n3;0;Канцелярия\n",
        encoding="utf-8-sig",
    )
    rows = read_goldset(semicolon)
    assert rows[0]["id"] == "3"
    assert rows[0]["title"] == "Канцелярия"


def test_read_goldset_preserves_cyrillic_bom_and_optional_columns(tmp_path):
    path = tmp_path / "bom.csv"
    path.write_text(
        "id;title;my_label\n"
        "1;Доставка песка;1\n"
        "2;Мебель;\n"
        "3;Щебень;0\n"
        "4;Сомнительно;?\n",
        encoding="utf-8-sig",
    )
    rows = read_goldset(path)
    assert rows[0]["title"] == "Доставка песка"
    assert "ai_score" not in rows[0]
    assert "ai_reason" not in rows[0]

    labeled, errors = collect_labeled_rows(rows)
    assert errors == []
    assert [(row["id"], label) for row, label in labeled] == [("1", 1), ("3", 0)]
    assert count_uncertain(rows) == 1


def test_read_goldset_requires_label_column(tmp_path):
    path = tmp_path / "bad.csv"
    path.write_text("id,title\n1,Песок\n", encoding="utf-8")
    with pytest.raises(ValueError, match="my_label"):
        read_goldset(path)


class FakeAnalyzer:
    def __init__(self, score: int = 7):
        self.score = score
        self.calls = 0

    def analyze(self, tender, include_detail=True):
        self.calls += 1
        return Analysis(
            score=self.score,
            relevant=self.score >= 6,
            category="Песок",
            reason="Подходит",
            model="fake",
        )


def make_tender(**overrides) -> Tender:
    values = {
        "source": "goszakupki",
        "external_id": "auc1",
        "url": "https://goszakupki.by/single-source/view/1",
        "title": "Доставка песка",
        "customer": "Заказчик",
        "deadline": "31.12.2027",
        "region": "Витебская область",
    }
    values.update(overrides)
    return Tender(**values)


def test_predict_returns_relevant_score(config):
    analyzer = FakeAnalyzer(score=7)
    predicted, score, reason, error = predict(
        make_tender(), analyzer, config, threshold=6
    )
    assert predicted == 1
    assert score == 7
    assert reason == "Подходит"
    assert error == ""
    assert analyzer.calls == 1


def test_predict_respects_threshold(config):
    analyzer = FakeAnalyzer(score=5)
    predicted, score, _, _ = predict(make_tender(), analyzer, config, threshold=6)
    assert predicted == 0
    assert score == 5


def test_predict_expiry_can_be_ignored_or_applied(config):
    expired = make_tender(deadline="01.01.2020")

    ignored = FakeAnalyzer(score=8)
    predicted, score, _, _ = predict(
        expired, ignored, config, threshold=6, apply_expiry=False
    )
    assert predicted == 1
    assert score == 8
    assert ignored.calls == 1

    applied = FakeAnalyzer(score=8)
    predicted, score, reason, _ = predict(
        expired, applied, config, threshold=6, apply_expiry=True
    )
    assert predicted == 0
    assert score == 0
    assert "истёк" in reason
    assert applied.calls == 0


def test_parse_label_accepts_question_mark():
    assert parse_label("?") == "?"
    assert parse_label(" ? ") == "?"


def test_collect_labeled_rows_skips_uncertain_and_counts_them():
    rows = [
        {"id": "1", "my_label": "1"},
        {"id": "2", "my_label": "?"},
        {"id": "3", "my_label": ""},
        {"id": "4", "my_label": "0"},
    ]
    labeled, errors = collect_labeled_rows(rows)
    assert errors == []
    assert [(row["id"], label) for row, label in labeled] == [("1", 1), ("4", 0)]
    assert count_uncertain(rows) == 1


def test_read_goldset_falls_back_to_cp1251(tmp_path):
    path = tmp_path / "cp1251.csv"
    path.write_bytes(
        "id;title;my_label\r\n1;Доставка песка;1\r\n".encode("cp1251")
    )
    rows = read_goldset(path)
    assert rows[0]["title"] == "Доставка песка"
    assert rows[0]["my_label"] == "1"


def test_read_goldset_detects_delimiter_from_header(tmp_path):
    path = tmp_path / "comma.csv"
    path.write_text(
        'id,title,my_label\n1,"Песок; щебень",1\n',
        encoding="utf-8",
    )
    rows = read_goldset(path)
    assert rows[0]["title"] == "Песок; щебень"


def test_compute_threshold_metrics_for_5_8():
    predictions = [
        {"my_label": 1, "ai_score": 7, "error": ""},
        {"my_label": 0, "ai_score": 6, "error": ""},
        {"my_label": 1, "ai_score": 5, "error": ""},
        {"my_label": 0, "ai_score": 0, "error": ""},
    ]
    metrics = compute_threshold_metrics(predictions)

    assert set(metrics) == {5, 6, 7, 8}
    assert (metrics[5]["tp"], metrics[5]["fp"], metrics[5]["fn"], metrics[5]["tn"]) == (
        2,
        1,
        0,
        1,
    )
    assert (metrics[6]["tp"], metrics[6]["fp"], metrics[6]["fn"], metrics[6]["tn"]) == (
        1,
        1,
        1,
        1,
    )
    assert (metrics[7]["tp"], metrics[7]["fp"], metrics[7]["fn"], metrics[7]["tn"]) == (
        1,
        0,
        1,
        2,
    )
    assert (metrics[8]["tp"], metrics[8]["fp"], metrics[8]["fn"], metrics[8]["tn"]) == (
        0,
        0,
        2,
        2,
    )


def test_group_recall_and_random_zero_estimate():
    predictions = [
        {"my_label": 1, "predicted": 1, "baseline_score": 7, "group": "high"},
        {"my_label": 1, "predicted": 0, "baseline_score": 6, "group": "high"},
        {"my_label": 1, "predicted": 1, "baseline_score": 4, "group": "mid"},
        {"my_label": 1, "predicted": 0, "baseline_score": 0, "group": "zero_keywords"},
        {"my_label": 1, "predicted": 0, "baseline_score": 0, "group": "zero_random"},
        {"my_label": 0, "predicted": 1, "baseline_score": 0, "group": "zero_random"},
        {"my_label": 1, "predicted": 1, "baseline_score": 0, "group": "zero_random"},
    ]
    groups = compute_group_metrics(predictions)

    assert groups["high"]["recall"] == pytest.approx(0.5)
    assert groups["mid"]["recall"] == pytest.approx(1.0)
    assert groups["zero_keywords"]["recall"] == pytest.approx(0.0)
    assert groups["zero_random"]["positives"] == 2
    assert groups["zero_random"]["tp"] == 1
    assert groups["zero_random"]["recall"] == pytest.approx(0.5)

    # 3 random zeros without profile keywords are in the sample, 400-3 outside.
    estimate = estimate_random_zero_missed(
        predictions,
        {"total": 600, "without_keywords": 400},
    )
    assert estimate["zeros_in_sample_without_keywords"] == 3
    assert estimate["positives_in_sample"] == 2
    assert estimate["missed_in_sample"] == 1
    assert estimate["zeros_in_db_without_keywords"] == 400
    assert estimate["zeros_outside_sample"] == 397
    assert estimate["fn_rate"] == pytest.approx(0.5)
    assert estimate["estimated_missed"] == pytest.approx(198.5)


def test_classify_group_uses_db_score_and_profile_keywords():
    keywords = ("пес", "щеб")
    assert classify_group(7, "Любой тендер", keywords) == "high"
    assert classify_group(5, "Любой тендер", keywords) == "mid"
    assert classify_group(0, "Доставка песка", keywords) == "zero_keywords"
    assert classify_group(0, "Канцелярия", keywords) == "zero_random"
    assert classify_group(None, "Доставка песка", keywords) == ""


def test_predict_ignores_status_by_default(config):
    analyzer = FakeAnalyzer(score=8)
    predicted, score, _, _ = predict(
        make_tender(status="Закупка отменена"),
        analyzer,
        config,
        threshold=6,
    )
    assert predicted == 1
    assert score == 8
    assert analyzer.calls == 1


def test_predict_applies_status_with_apply_expiry(config):
    analyzer = FakeAnalyzer(score=8)
    predicted, score, reason, _ = predict(
        make_tender(status="Закупка отменена"),
        analyzer,
        config,
        threshold=6,
        apply_expiry=True,
    )
    assert predicted == 0
    assert score == 0
    assert "статус" in reason
    assert analyzer.calls == 0


def test_predict_applies_negative_keywords_even_without_status_and_expiry(config):
    analyzer = FakeAnalyzer(score=8)
    predicted, score, reason, _ = predict(
        make_tender(title="Поставка медикаментов"),
        analyzer,
        config,
        threshold=6,
    )
    assert predicted == 0
    assert score == 0
    assert "медикамент" in reason
    assert analyzer.calls == 0


class SequenceAnalyzer:
    def __init__(self, scores: list[int]):
        self.scores = list(scores)
        self.details: list[bool] = []

    def analyze(self, tender, include_detail=True):
        self.details.append(include_detail)
        score = self.scores.pop(0)
        return Analysis(
            score=score,
            relevant=score >= 6,
            category="Тест",
            reason=f"Оценка {score}",
            model="fake",
        )


class FakeDetailSource:
    def __init__(self, fail_ids=()):
        self.calls: list[str] = []
        self.fail_ids = set(fail_ids)

    def fetch_detail(self, tender):
        self.calls.append(tender.external_id)
        if tender.external_id in self.fail_ids:
            raise RuntimeError("карточка недоступна")
        tender.detail_loaded = True
        tender.lots = [{"Предмет закупки": "песок"}]
        return tender


class FakeDetailDb:
    def __init__(self):
        self.saved: list[str] = []

    def save_detail(self, tender):
        self.saved.append(tender.external_id)


def test_evaluate_tender_auto_fetches_details_and_rechecks(config):
    config = replace(
        config,
        fetch_details=True,
        ai_detail_recheck=True,
        ai_min_score=6,
        detail_min_score=6,
    )
    analyzer = SequenceAnalyzer([7, 9])
    source = FakeDetailSource()
    db = FakeDetailDb()

    predicted, score, _, error, fetched = evaluate_tender(
        make_tender(detail_loaded=False),
        analyzer,
        config,
        6,
        details_mode="auto",
        source=source,
        db=db,
    )

    assert fetched is True
    assert predicted == 1
    assert score == 9
    assert error == ""
    assert analyzer.details == [False, True]
    assert source.calls == ["auc1"]
    assert db.saved == ["auc1"]


def test_evaluate_tender_auto_skips_details_below_min_score(config):
    config = replace(
        config,
        fetch_details=True,
        ai_detail_recheck=True,
        ai_min_score=6,
        detail_min_score=6,
    )
    analyzer = SequenceAnalyzer([5])
    source = FakeDetailSource()
    db = FakeDetailDb()

    _, score, _, _, fetched = evaluate_tender(
        make_tender(detail_loaded=False),
        analyzer,
        config,
        6,
        details_mode="auto",
        source=source,
        db=db,
    )

    assert fetched is False
    assert score == 5
    assert analyzer.details == [False]
    assert source.calls == []


def test_evaluate_tender_no_details_uses_listing_only(config):
    analyzer = SequenceAnalyzer([7])
    source = FakeDetailSource()
    db = FakeDetailDb()

    _, score, _, _, fetched = evaluate_tender(
        make_tender(detail_loaded=True),
        analyzer,
        config,
        6,
        details_mode="none",
        source=source,
        db=db,
    )

    assert fetched is False
    assert score == 7
    assert analyzer.details == [False]
    assert source.calls == []


def test_prefetch_details_fetches_only_missing_and_counts_failures():
    tenders = [
        make_tender(external_id="loaded", detail_loaded=True),
        make_tender(external_id="ok"),
        make_tender(external_id="broken"),
    ]
    source = FakeDetailSource(fail_ids={"broken"})
    db = FakeDetailDb()

    fetched, failed = prefetch_details(source, db, tenders)

    assert source.calls == ["ok", "broken"]
    assert fetched == 1
    assert failed == 1
    assert db.saved == ["ok"]


def test_build_json_payload_contains_params_metrics_and_false_lists(
    config, tmp_path
):
    predictions = [
        {
            "id": "1",
            "title": "Подходит",
            "my_label": 1,
            "ai_score": 5,
            "predicted": 0,
            "reason": "низкая оценка",
            "error": "",
            "baseline_score": 6,
            "group": "high",
        },
        {
            "id": "2",
            "title": "Не подходит",
            "my_label": 0,
            "ai_score": 8,
            "predicted": 1,
            "reason": "высокая оценка",
            "error": "",
            "baseline_score": 0,
            "group": "zero_random",
        },
    ]
    args = argparse.Namespace(
        csv=tmp_path / "goldset.csv",
        source="goszakupki",
        apply_expiry=False,
        fetch_details=False,
        no_details=True,
        limit=10,
        threshold=6,
    )
    payload = build_json_payload(
        args=args,
        config=config,
        criteria_path=tmp_path / "criteria.txt",
        criteria_hash="hash",
        guardrails_version="2",
        details_mode="none",
        predictions=predictions,
        missing=["3"],
        uncertain=2,
        threshold_metrics=compute_threshold_metrics(predictions),
        selected_metrics=compute_selected_metrics(predictions),
        group_metrics=compute_group_metrics(predictions),
        zero_estimate=estimate_random_zero_missed(
            predictions, {"total": 600, "without_keywords": 400}
        ),
        details_fetched=0,
        details_failed=1,
    )

    assert payload["params"]["criteria_hash"] == "hash"
    assert payload["params"]["guardrails_version"] == "2"
    assert payload["params"]["threshold"] == 6
    assert payload["params"]["details_mode"] == "none"
    assert payload["false_negatives"][0]["id"] == "1"
    assert payload["false_positives"][0]["id"] == "2"
    assert payload["counts"]["uncertain"] == 2
    assert payload["counts"]["missing"] == 1

    path = write_json_report(tmp_path / "eval.json", payload)
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["metrics"]["thresholds"]["6"]["tp"] == 0
    assert data["false_negatives"][0]["reason"] == "низкая оценка"


def test_zero_counts_in_db_ignores_errors_and_unanalyzed(config):
    db = Database(config.db_path)
    db.init()
    try:
        for index, score in enumerate([0, 0, 5]):
            tender = db.upsert_tender(
                make_tender(external_id=f"z{index}", title="Канцелярия")
            )
            db.save_analysis(
                tender,
                Analysis(
                    score=score,
                    relevant=False,
                    model="m",
                    analyzed_at=now_iso(),
                ),
            )
        keyword_zero = db.upsert_tender(
            make_tender(external_id="zk", title="Доставка песка")
        )
        db.save_analysis(
            keyword_zero,
            Analysis(
                score=0,
                relevant=False,
                model="m",
                analyzed_at=now_iso(),
            ),
        )
        errored = db.upsert_tender(
            make_tender(external_id="err", title="Ошибка")
        )
        db.save_analysis(
            errored,
            Analysis(
                score=0,
                relevant=False,
                model="m",
                error="boom",
                analyzed_at=now_iso(),
            ),
        )
        db.upsert_tender(make_tender(external_id="new", title="Не оценён"))

        counts = zero_counts_in_db(db, ("пес", "щеб"))
        assert counts["total"] == 3
        assert counts["without_keywords"] == 2
    finally:
        db.close()


def test_main_exits_when_bot_lock_is_busy(config, monkeypatch, capsys):
    lock = SingleInstanceLock(config.data_dir / "bot.lock")
    assert lock.acquire() is True
    try:
        monkeypatch.setattr(eval_goldset.Config, "load", lambda: config)
        code = eval_goldset.main(["--csv", str(config.root / "missing.csv")])
    finally:
        lock.release()

    assert code == 2
    assert "уже запущен" in capsys.readouterr().out.lower()
