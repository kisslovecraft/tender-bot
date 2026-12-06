from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from tender_bot.config import Config


def build_config(tmp_path: Path, **overrides) -> Config:
    """Build a deterministic config that does not depend on config.env."""
    root = tmp_path
    criteria = root / "criteria.txt"
    criteria.write_text("Тестовые критерии компании.", encoding="utf-8")

    config = Config(
        root=root,
        base_url="https://goszakupki.by",
        request_delay=0.0,
        request_timeout=5.0,
        max_retries=1,
        max_pages_per_query=2,
        max_pages_per_keyword=1,
        vitebsk_region_id=2,
        extra_keywords=("песок", "щебень"),
        positive_keywords=("пес", "щеб", "грави", "экскаватор"),
        negative_keywords=("продукт", "ремонт принтер", "медикамент"),
        skip_status_keywords=("отмен", "завершен"),
        ollama_url="http://localhost:11434",
        ollama_model="qwen2.5:7b",
        ollama_wait_seconds=0.0,
        ollama_wait_interval=5.0,
        ollama_autostart=True,
        ollama_stop_after_run=True,
        ollama_executable="ollama",
        ai_backend="ollama",
        llamacpp_url="http://127.0.0.1:8080",
        llamacpp_model_path="",
        llamacpp_executable="llama-server",
        llamacpp_gpu_layers=99,
        llamacpp_autostart=True,
        llamacpp_stop_after_run=True,
        llamacpp_wait_seconds=0.0,
        llamacpp_wait_interval=2.0,
        llamacpp_backend_path="",
        llamacpp_reasoning="off",
        llamacpp_extra_args=(),
        ai_min_score=6,
        ai_num_ctx=8192,
        ai_num_predict=400,
        ai_timeout=30.0,
        ai_retries=1,
        ai_keep_alive="10m",
        ai_detail_recheck=False,
        ai_max_candidates=0,
        prefilter_enabled=True,
        icetrade_enabled=False,
        icetrade_max_pages=5,
        fetch_details=True,
        detail_min_score=6,
        report_dir=root / "reports",
        report_top_n=50,
        open_report=False,
        telegram_enabled=False,
        telegram_bot_token="",
        telegram_chat_id="",
        telegram_min_score=7,
        telegram_top_n=20,
        telegram_send_report="changes",
        telegram_alert_thread_id=0,
        telegram_topics_enabled=False,
        telegram_thread_railway=0,
        telegram_thread_construction=0,
        telegram_thread_equipment=0,
        heartbeat_stale_hours=12,
        ai_error_alert_rate=0.10,
        ai_error_alert_min_sample=10,
        listing_drop_ratio=0.5,
        listing_drop_min_baseline=20,
        zero_tenders_weekdays_only=True,
        schedule_interval_minutes=240,
        lookback_days=2,
        log_retention_days=30,
        data_dir=root / "data",
        logs_dir=root / "logs",
        db_path=root / "data" / "test.sqlite3",
        criteria_path=criteria,
    )
    return replace(config, **overrides)


@pytest.fixture
def config(tmp_path: Path) -> Config:
    return build_config(tmp_path)


@pytest.fixture
def db(config):
    """Empty initialised database in a temporary directory."""
    from tender_bot.db import Database

    database = Database(config.db_path)
    database.init()
    yield database
    database.close()
