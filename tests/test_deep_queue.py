from __future__ import annotations

from pathlib import Path

import pytest

from tender_bot.db import Database


@pytest.fixture
def db(tmp_path: Path):
    database = Database(tmp_path / "queue.sqlite3")
    database.init()
    yield database
    database.close()


def enqueue(db: Database, callback_id: str = "cb1", **overrides) -> tuple[str, int | None]:
    values = {
        "callback_id": callback_id,
        "source": "goszakupki",
        "external_id": "auc1",
        "chat_id": "42",
        "message_id": 10,
        "thread_id": 7,
        "cooldown_minutes": 60,
    }
    values.update(overrides)
    return db.enqueue_deep_callback(**values)


def test_enqueue_creates_pending_job(db):
    status, job_id = enqueue(db)

    assert status == "queued"
    assert job_id is not None
    job = db.next_deep_job()
    assert job is not None
    assert job["source"] == "goszakupki"
    assert job["external_id"] == "auc1"
    assert job["thread_id"] == 7
    assert job["status"] == "pending"


def test_same_callback_id_is_ignored(db):
    assert enqueue(db)[0] == "queued"
    assert enqueue(db)[0] == "duplicate"
    assert db.deep_stats()["deep_queued"] == 1


def test_second_click_while_active_does_not_enqueue(db):
    assert enqueue(db)[0] == "queued"
    status, job_id = enqueue(db, callback_id="cb2")

    assert status == "active"
    assert job_id is not None
    assert db.deep_stats()["deep_queued"] == 1


def test_cooldown_after_finished_job(db):
    _, job_id = enqueue(db)
    assert job_id is not None
    assert db.claim_deep_job(job_id) is True
    db.finish_deep_job(job_id, "done", verdict="go")

    status, new_id = enqueue(db, callback_id="cb2")

    assert status == "cooldown"
    assert new_id is None
    assert db.next_deep_job() is None


def test_cooldown_after_existing_deep_analysis(db):
    db.save_deep_analysis(
        "goszakupki",
        "auc1",
        model="Qwen",
        verdict="go",
        confidence=80,
        revenue_byn=100,
        cost_byn=50,
        margin_byn=50,
        margin_percent=50,
        documents_count=1,
        extracted_chars=100,
        report_path="report.html",
        result_json="{}",
    )

    status, _ = enqueue(db)

    assert status == "cooldown"


def test_error_job_does_not_block_retry(db):
    _, job_id = enqueue(db)
    assert job_id is not None
    assert db.claim_deep_job(job_id) is True
    db.finish_deep_job(job_id, "error", error="boom")

    status, new_id = enqueue(db, callback_id="cb2")

    assert status == "queued"
    assert new_id is not None


def test_fifo_order_and_queue_position(db):
    _, first = enqueue(db, callback_id="cb1", external_id="auc1")
    _, second = enqueue(db, callback_id="cb2", external_id="auc2")
    assert first is not None and second is not None

    job = db.next_deep_job()
    assert job is not None and job["id"] == first
    assert db.deep_queue_position(first) == 1
    assert db.deep_queue_position(second) == 2


def test_update_deep_progress(db):
    _, job_id = enqueue(db)
    assert job_id is not None
    assert db.claim_deep_job(job_id) is True

    db.update_deep_progress(job_id, 40, "Финансы")

    job = db.get_deep_job(job_id)
    assert job is not None
    assert job["progress"] == 40
    assert job["stage"] == "Финансы"


def test_requeue_after_clean_shutdown(db):
    _, job_id = enqueue(db)
    assert job_id is not None
    assert db.claim_deep_job(job_id) is True

    db.requeue_deep_job(job_id)

    job = db.get_deep_job(job_id)
    assert job is not None
    assert job["status"] == "pending"
    assert job["started_at"] is None


def test_recover_stale_running_jobs(db):
    _, job_id = enqueue(db)
    assert job_id is not None
    assert db.claim_deep_job(job_id) is True
    db.conn.execute(
        "UPDATE deep_queue SET started_at = '2020-01-01T00:00:00' WHERE id = ?",
        (job_id,),
    )
    db.conn.commit()

    assert db.recover_stale_deep_jobs(max_age_hours=1) == 1
    job = db.get_deep_job(job_id)
    assert job is not None
    assert job["status"] == "error"


def test_unique_active_index_allows_retry_after_finish(db):
    _, first = enqueue(db)
    assert first is not None
    assert db.claim_deep_job(first) is True
    db.finish_deep_job(first, "done")

    status, second = enqueue(db, callback_id="cb2", cooldown_minutes=0)

    assert status == "queued"
    assert second is not None and second != first
