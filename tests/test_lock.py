from __future__ import annotations

import os

from tender_bot.lock import SingleInstanceLock, wait_for_lock


def test_lock_prevents_second_instance(tmp_path):
    path = tmp_path / "bot.lock"
    first = SingleInstanceLock(path)
    second = SingleInstanceLock(path)

    assert first.acquire() is True
    try:
        assert first.holder_pid() == str(os.getpid())
        assert second.acquire() is False
    finally:
        first.release()


def test_lock_can_be_reacquired_after_release(tmp_path):
    path = tmp_path / "bot.lock"
    first = SingleInstanceLock(path)
    assert first.acquire() is True
    first.release()

    second = SingleInstanceLock(path)
    assert second.acquire() is True
    second.release()


def test_lock_context_manager(tmp_path):
    path = tmp_path / "bot.lock"
    with SingleInstanceLock(path) as lock:
        assert lock.holder_pid() == str(os.getpid())
    with SingleInstanceLock(path):
        pass


class FakeLock:
    def __init__(self, results: list[bool]):
        self.results = list(results)
        self.attempts = 0

    def acquire(self) -> bool:
        self.attempts += 1
        return self.results.pop(0) if self.results else False


def test_wait_for_lock_retries_until_acquired(monkeypatch):
    monkeypatch.setattr("tender_bot.lock.time.sleep", lambda _: None)
    lock = FakeLock([False, False, True])
    waits: list[float] = []

    assert wait_for_lock(lock, timeout=10, interval=1, on_wait=waits.append)
    assert lock.attempts == 3
    assert waits


def test_wait_for_lock_returns_false_on_timeout(monkeypatch):
    times = iter([0.0, 0.0, 2.0, 4.0])
    monkeypatch.setattr("tender_bot.lock.time.monotonic", lambda: next(times))
    monkeypatch.setattr("tender_bot.lock.time.sleep", lambda _: None)
    lock = FakeLock([False, False, False])

    assert wait_for_lock(lock, timeout=1, interval=1) is False


def test_wait_for_lock_honours_stop_callback(monkeypatch):
    monkeypatch.setattr("tender_bot.lock.time.sleep", lambda _: None)
    lock = FakeLock([False, False])

    assert (
        wait_for_lock(lock, timeout=10, interval=1, should_stop=lambda: True)
        is False
    )
    assert lock.attempts == 1
