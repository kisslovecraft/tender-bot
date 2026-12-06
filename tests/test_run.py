from __future__ import annotations

import argparse

import run as run_module


def test_run_status_without_saved_state(config, capsys):
    assert run_module._run_status(config) == 0
    output = capsys.readouterr().out
    assert "Последний успешный цикл: нет данных" in output
    assert (config.data_dir / "status.json").exists()


def test_review_stops_without_a_license(config, monkeypatch):
    monkeypatch.setattr(
        "tender_bot.licensing.feature_allowed",
        lambda config, feature="": (False, "нужен ключ"),
    )

    code = run_module._run_review(config, argparse.Namespace(review_limit=0))

    assert code == 3


def test_telegram_status_without_token_is_a_hint():
    status = run_module._telegram_status("")

    assert "TELEGRAM_BOT_TOKEN" in status


def test_main_returns_nonzero_on_unhandled_exception(monkeypatch):
    def fail(argv=None):
        raise RuntimeError("boom")

    monkeypatch.setattr(run_module, "_main", fail)
    assert run_module.main([]) == 1


def test_main_uses_separate_log_file_for_worker(config, monkeypatch):
    captured = {}

    def fake_setup_logging(logs_dir, retention_days, verbose=False, filename=""):
        captured["filename"] = filename

    monkeypatch.setattr(run_module, "setup_logging", fake_setup_logging)
    monkeypatch.setattr(run_module.Config, "load", classmethod(lambda cls: config))
    monkeypatch.setattr(run_module, "_run_worker", lambda cfg, args: 0)

    assert run_module._main(["--worker"]) == 0
    assert captured["filename"] == "worker.log"


def test_main_uses_default_log_file_for_cycle(config, monkeypatch):
    captured = {}

    def fake_setup_logging(logs_dir, retention_days, verbose=False, filename=""):
        captured["filename"] = filename

    monkeypatch.setattr(run_module, "setup_logging", fake_setup_logging)
    monkeypatch.setattr(run_module.Config, "load", classmethod(lambda cls: config))
    monkeypatch.setattr(run_module, "_run_stats", lambda cfg: 0)

    assert run_module._main(["--stats"]) == 0
    assert captured["filename"] == "tender_bot.log"


def make_run_args(**overrides) -> argparse.Namespace:
    values = {
        "skip_if_locked": False,
        "daemon": False,
        "force": False,
        "no_telegram": False,
        "limit": None,
        "open_report_after": False,
    }
    values.update(overrides)
    return argparse.Namespace(**values)


def test_run_service_skips_gracefully_when_locked_with_flag(config, capsys):
    assert config.data_dir.is_dir() or not config.data_dir.exists()
    config.data_dir.mkdir(parents=True, exist_ok=True)
    lock = run_module.SingleInstanceLock(config.data_dir / "bot.lock")
    assert lock.acquire() is True
    try:
        code = run_module._run_service(config, make_run_args(skip_if_locked=True))
    finally:
        lock.release()

    assert code == 0
    assert "Пропуск цикла" in capsys.readouterr().out


def test_run_service_reports_busy_without_flag(config, capsys):
    config.data_dir.mkdir(parents=True, exist_ok=True)
    lock = run_module.SingleInstanceLock(config.data_dir / "bot.lock")
    assert lock.acquire() is True
    try:
        code = run_module._run_service(config, make_run_args())
    finally:
        lock.release()

    assert code == 2
    assert "уже запущен" in capsys.readouterr().out


def test_build_deep_llm_passes_url_and_model_flag(config, monkeypatch):
    captured = {}

    class FakeDeepLLM:
        def __init__(self, cfg, **kwargs):
            captured["config"] = cfg
            captured.update(kwargs)

    monkeypatch.setattr(run_module, "DeepLLM", FakeDeepLLM)
    args = argparse.Namespace(
        deep_url="http://127.0.0.1:8081",
        deep_allow_any_model=True,
    )
    result = run_module._build_deep_llm(config, args)
    assert isinstance(result, FakeDeepLLM)
    assert captured["config"] is config
    assert captured["url"] == "http://127.0.0.1:8081"
    assert captured["allow_any_model"] is True


def test_gpu_busy_detects_held_deep_lock(config):
    config.data_dir.mkdir(parents=True, exist_ok=True)
    lock = run_module.SingleInstanceLock(config.data_dir / "deep.lock")
    assert lock.acquire() is True
    try:
        assert run_module._gpu_busy(config) is True
    finally:
        lock.release()

    assert run_module._gpu_busy(config) is False


def _digest_args(**overrides) -> argparse.Namespace:
    values = {"digest_all": False, "digest_topics": False}
    values.update(overrides)
    return argparse.Namespace(**values)


def test_digest_targets_follow_config_switch(config):
    enabled = run_module.replace(
        config,
        telegram_topics_enabled=True,
        telegram_thread_railway=2,
        telegram_thread_construction=4,
        telegram_thread_equipment=6,
    )

    targets = run_module._digest_targets(enabled, _digest_args())

    assert targets == [("railway", 2), ("construction", 4), ("equipment", 6)]


def test_digest_all_flag_turns_filtering_off(config):
    enabled = run_module.replace(
        config,
        telegram_topics_enabled=True,
        telegram_thread_railway=2,
        telegram_thread_construction=4,
        telegram_thread_equipment=6,
    )

    assert run_module._digest_targets(enabled, _digest_args(digest_all=True)) == []


def test_digest_without_topics_sends_one_file(config):
    disabled = run_module.replace(config, telegram_topics_enabled=False)

    assert run_module._digest_targets(disabled, _digest_args()) == []


def test_digest_topics_flag_overrides_config(config):
    disabled = run_module.replace(
        config,
        telegram_topics_enabled=False,
        telegram_thread_railway=0,
        telegram_thread_construction=4,
        telegram_thread_equipment=0,
    )

    targets = run_module._digest_targets(disabled, _digest_args(digest_topics=True))

    assert targets == [("construction", 4)]
