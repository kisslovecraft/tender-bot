from __future__ import annotations

from pathlib import Path

from tender_bot.gui import SetupWizard, gate_defaults


def test_gate_defaults_reads_existing_file(tmp_path: Path):
    path = tmp_path / "gate.json"
    path.write_text(
        '{"places": ["Витебск"], "okrb_prefixes": ["41"], "min_days_left": 3}',
        encoding="utf-8",
    )

    data = gate_defaults(path)

    assert data["places"] == ["Витебск"]
    assert data["okrb_prefixes"] == ["41"]


def test_gate_defaults_tolerates_missing_and_broken_files(tmp_path: Path):
    assert gate_defaults(tmp_path / "missing.json") == {}
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")

    assert gate_defaults(broken) == {}


def test_to_int_handles_junk():
    assert SetupWizard._to_int(" 12 ") == 12
    assert SetupWizard._to_int("", 5) == 5
    assert SetupWizard._to_int("abc", 7) == 7
