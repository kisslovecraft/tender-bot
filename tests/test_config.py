from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from tender_bot.config import _bool, _float, _int, _list, _path


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("true", True),
        ("TRUE", True),
        ("1", True),
        ("yes", True),
        ("on", True),
        ("false", False),
        ("0", False),
        ("", False),
        (None, False),
    ],
)
def test_bool(value, expected):
    assert _bool(value) is expected


def test_int_and_float_fallbacks():
    assert _int("42", 0) == 42
    assert _int(" 7 ", 0) == 7
    assert _int("abc", 5) == 5
    assert _int(None, 5) == 5
    assert _float("1,5", 0.0) == 1.5
    assert _float("2.5", 0.0) == 2.5
    assert _float("abc", 3.0) == 3.0


def test_list_normalizes_and_skips_empty_items():
    assert _list("Песок, ЩЕБЕНЬ, , гравий ") == ("песок", "щебень", "гравий")
    assert _list("") == ()
    assert _list(None) == ()


def test_path_keeps_absolute_and_resolves_relative(tmp_path):
    absolute = tmp_path / "reports"
    assert _path(str(absolute), Path("fallback")) == absolute
    relative = _path("reports", Path("fallback"))
    assert relative.is_absolute()
    assert relative.name == "reports"


def test_validate_passes_for_default_config(config):
    config.validate()


def test_validate_requires_criteria_file(config, tmp_path):
    broken = replace(config, criteria_path=tmp_path / "missing.txt")
    with pytest.raises(FileNotFoundError):
        broken.validate()


def test_validate_rejects_empty_criteria_file(config, tmp_path):
    empty = tmp_path / "empty.txt"
    empty.write_text("   \n", encoding="utf-8")
    broken = replace(config, criteria_path=empty)
    with pytest.raises(ValueError, match="пуст"):
        broken.validate()


def test_validate_requires_telegram_credentials(config):
    broken = replace(config, telegram_enabled=True, telegram_bot_token="", telegram_chat_id="")
    with pytest.raises(ValueError, match="TELEGRAM"):
        broken.validate()


def test_validate_rejects_invalid_limits(config):
    with pytest.raises(ValueError, match="MAX_PAGES_PER_KEYWORD"):
        replace(config, max_pages_per_keyword=0).validate()
    with pytest.raises(ValueError, match="REPORT_TOP_N"):
        replace(config, report_top_n=0).validate()
    with pytest.raises(ValueError, match="AI_MAX_CANDIDATES"):
        replace(config, ai_max_candidates=-1).validate()
    with pytest.raises(ValueError, match="SCHEDULE_INTERVAL_MINUTES"):
        replace(config, schedule_interval_minutes=0).validate()
    with pytest.raises(ValueError, match="LOOKBACK_DAYS"):
        replace(config, lookback_days=-1).validate()


def test_validate_rejects_invalid_health_settings(config):
    with pytest.raises(ValueError, match="HEARTBEAT_STALE_HOURS"):
        replace(config, heartbeat_stale_hours=0).validate()
    with pytest.raises(ValueError, match="AI_ERROR_ALERT_RATE"):
        replace(config, ai_error_alert_rate=1.5).validate()
    with pytest.raises(ValueError, match="AI_ERROR_ALERT_MIN_SAMPLE"):
        replace(config, ai_error_alert_min_sample=0).validate()
    with pytest.raises(ValueError, match="LISTING_DROP_RATIO"):
        replace(config, listing_drop_ratio=0).validate()
    with pytest.raises(ValueError, match="LISTING_DROP_MIN_BASELINE"):
        replace(config, listing_drop_min_baseline=0).validate()


def test_validate_rejects_invalid_ocr_settings(config):
    with pytest.raises(ValueError, match="DEEP_OCR_ENGINE"):
        replace(config, deep_ocr_engine="magic").validate()
    with pytest.raises(ValueError, match="DEEP_OCR_PSM"):
        replace(config, deep_ocr_psm=14).validate()
    with pytest.raises(ValueError, match="DEEP_OCR_MAX_PAGES"):
        replace(config, deep_ocr_max_pages=0).validate()
    with pytest.raises(ValueError, match="DEEP_OCR_DPI"):
        replace(config, deep_ocr_dpi=20).validate()
