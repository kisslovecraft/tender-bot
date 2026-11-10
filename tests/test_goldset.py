from __future__ import annotations

import csv

import pytest

from tender_bot.models import Analysis, Tender
from tools.eval_goldset import (
    collect_labeled_rows,
    compute_metrics,
    parse_label,
    predict,
    read_goldset,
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
        "3;Щебень;0\n",
        encoding="utf-8-sig",
    )
    rows = read_goldset(path)
    assert rows[0]["title"] == "Доставка песка"
    assert "ai_score" not in rows[0]
    assert "ai_reason" not in rows[0]

    labeled, errors = collect_labeled_rows(rows)
    assert errors == []
    assert [(row["id"], label) for row, label in labeled] == [("1", 1), ("3", 0)]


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
