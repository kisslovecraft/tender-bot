from __future__ import annotations

import logging
import os
import time
from pathlib import Path
from typing import Callable

log = logging.getLogger(__name__)


class SingleInstanceLock:
    """Cross-platform non-blocking file lock.

    The lock is held for the lifetime of the process and released automatically
    by the OS even if the process crashes.
    """

    def __init__(self, path: Path):
        self.path = Path(path)
        self.pid_path = self.path.with_name(self.path.name + ".pid")
        self._file = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._file = self.path.open("a+", encoding="utf-8")
        try:
            if os.name == "nt":
                import msvcrt

                self._file.seek(0, os.SEEK_END)
                if self._file.tell() == 0:
                    self._file.write(" ")
                    self._file.flush()
                self._file.seek(0)
                msvcrt.locking(self._file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (OSError, IOError):
            self._file.close()
            self._file = None
            return False

        try:
            self.pid_path.write_text(str(os.getpid()), encoding="utf-8")
        except OSError:
            pass
        return True

    def holder_pid(self) -> str:
        try:
            return self.pid_path.read_text(encoding="utf-8").strip()
        except OSError:
            return ""

    def release(self) -> None:
        if self._file is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                self._file.seek(0)
                msvcrt.locking(self._file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._file.fileno(), fcntl.LOCK_UN)
        except (OSError, IOError):
            pass
        finally:
            self._file.close()
            self._file = None
            try:
                self.pid_path.unlink(missing_ok=True)
            except OSError:
                pass

    def __enter__(self) -> "SingleInstanceLock":
        if not self.acquire():
            raise RuntimeError(f"Бот уже запущен (PID {self.holder_pid() or '?'})")
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()


def wait_for_lock(
    lock: SingleInstanceLock,
    timeout: float,
    interval: float = 5.0,
    *,
    should_stop: Callable[[], bool] | None = None,
    on_wait: Callable[[float], None] | None = None,
) -> bool:
    """Try to acquire ``lock``, retrying for up to ``timeout`` seconds.

    ``timeout <= 0`` means a single non-blocking attempt. ``should_stop`` lets
    a worker abandon the wait on shutdown; ``on_wait`` is called periodically
    with the number of seconds already spent waiting.
    """
    started = time.monotonic()
    deadline = started + max(0.0, timeout)
    while True:
        if lock.acquire():
            return True
        if should_stop is not None and should_stop():
            return False
        now = time.monotonic()
        if now >= deadline:
            return False
        if on_wait is not None:
            on_wait(now - started)
        sleep_for = min(max(0.05, interval), max(0.0, deadline - now))
        if sleep_for <= 0:
            return False
        time.sleep(sleep_for)
