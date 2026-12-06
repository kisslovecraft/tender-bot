from __future__ import annotations

import logging
import time

from tender_bot.logging_setup import SafeTimedRotatingFileHandler, setup_logging


def _make_handler(tmp_path, name="test.log") -> SafeTimedRotatingFileHandler:
    handler = SafeTimedRotatingFileHandler(
        tmp_path / name, when="midnight", backupCount=3, encoding="utf-8", delay=True
    )
    handler.setFormatter(logging.Formatter("%(message)s"))
    return handler


def test_setup_logging_writes_to_requested_file(tmp_path):
    setup_logging(tmp_path, retention_days=3, filename="worker.log")
    logging.getLogger("test.worker").info("строка для журнала")

    content = (tmp_path / "worker.log").read_text(encoding="utf-8")
    assert "строка для журнала" in content
    assert not (tmp_path / "tender_bot.log").exists()


def test_rollover_survives_locked_file(tmp_path, monkeypatch):
    handler = _make_handler(tmp_path)
    record = logging.LogRecord("t", logging.INFO, __file__, 1, "hello", None, None)
    handler.emit(record)

    def locked(*args, **kwargs):
        raise PermissionError(32, "файл занят другим процессом")

    monkeypatch.setattr(handler, "rotate", locked)
    handler.rolloverAt = int(time.time()) - 1

    # Must not raise and must reschedule instead of retrying on every record.
    handler.emit(record)

    assert handler.rolloverAt > int(time.time())
    handler.close()


def test_rollover_retries_later_not_every_record(tmp_path, monkeypatch):
    handler = _make_handler(tmp_path)
    record = logging.LogRecord("t", logging.INFO, __file__, 1, "x", None, None)
    handler.emit(record)

    calls = {"n": 0}

    def locked(*args, **kwargs):
        calls["n"] += 1
        raise OSError(32, "locked")

    monkeypatch.setattr(handler, "rotate", locked)
    handler.rolloverAt = int(time.time()) - 1
    for _ in range(5):
        handler.emit(record)

    assert calls["n"] == 1
    handler.close()
