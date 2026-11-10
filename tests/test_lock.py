from __future__ import annotations

import os

from tender_bot.lock import SingleInstanceLock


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
