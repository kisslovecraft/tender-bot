from __future__ import annotations

import logging
import os
from pathlib import Path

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
