from __future__ import annotations

from datetime import date
from pathlib import Path

from tender_bot.licensing import verify_license
from tools.make_license import add_months, main


def test_add_months_handles_year_end_and_short_months():
    assert add_months(date(2026, 12, 7), 12) == date(2027, 12, 7)
    assert add_months(date(2026, 1, 31), 1) == date(2026, 2, 28)
    assert add_months(date(2024, 2, 29), 12) == date(2025, 2, 28)


def test_init_issue_and_inspect(tmp_path: Path):
    private = tmp_path / "private.pem"
    public = tmp_path / "public.pem"
    out = tmp_path / "license.key"

    assert (
        main(
            [
                "--init-keys",
                "--private-key",
                str(private),
                "--public-key",
                str(public),
            ]
        )
        == 0
    )
    assert (
        main(
            [
                "--company",
                "ООО Тест",
                "--machine",
                "M1",
                "--months",
                "12",
                "--private-key",
                str(private),
                "--public-key",
                str(public),
                "--out",
                str(out),
            ]
        )
        == 0
    )

    info = verify_license(out.read_text(encoding="utf-8"), public.read_bytes())
    assert info.company == "ООО Тест"
    assert info.machine == "M1"
    assert info.days_left is not None and info.days_left >= 360

    assert (
        main(
            [
                "--inspect",
                str(out),
                "--public-key",
                str(public),
            ]
        )
        == 0
    )
