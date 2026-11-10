from __future__ import annotations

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
