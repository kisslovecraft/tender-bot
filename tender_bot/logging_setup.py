from __future__ import annotations

import logging
import sys
import time
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path


class SafeTimedRotatingFileHandler(TimedRotatingFileHandler):
    """Daily rotation that tolerates the log file being held by another process.

    On Windows two processes may briefly keep the same log open (a scheduled
    cycle and the long-running button worker). ``os.rename`` then raises
    PermissionError and the default handler dumps a traceback for every log
    record. Here a failed rotation is retried later instead.
    """

    RETRY_SECONDS = 300

    def doRollover(self) -> None:
        try:
            super().doRollover()
        except OSError:
            # Keep appending to the current file and retry in a few minutes.
            self.rolloverAt = int(time.time()) + self.RETRY_SECONDS


def setup_logging(
    logs_dir: Path,
    retention_days: int = 30,
    verbose: bool = False,
    filename: str = "tender_bot.log",
) -> None:
    logs_dir.mkdir(parents=True, exist_ok=True)
    level = logging.DEBUG if verbose else logging.INFO

    root = logging.getLogger()
    root.setLevel(level)
    for handler in list(root.handlers):
        root.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass

    formatter = logging.Formatter(
        "%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    console = logging.StreamHandler(sys.stdout)
    console.setLevel(level)
    console.setFormatter(formatter)

    file_handler = SafeTimedRotatingFileHandler(
        logs_dir / filename,
        when="midnight",
        backupCount=max(1, retention_days),
        encoding="utf-8",
        delay=True,
    )
    file_handler.setLevel(level)
    file_handler.setFormatter(formatter)

    root.addHandler(console)
    root.addHandler(file_handler)

    for noisy in ("urllib3", "charset_normalizer", "requests"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
