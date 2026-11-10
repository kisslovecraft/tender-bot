from __future__ import annotations

import argparse

import run as run_module


def test_run_status_without_saved_state(config, capsys):
    assert run_module._run_status(config) == 0
    output = capsys.readouterr().out
    assert "Последний успешный цикл: нет данных" in output
    assert (config.data_dir / "status.json").exists()


def test_main_returns_nonzero_on_unhandled_exception(monkeypatch):
    def fail(argv=None):
        raise RuntimeError("boom")

    monkeypatch.setattr(run_module, "_main", fail)
    assert run_module.main([]) == 1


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
