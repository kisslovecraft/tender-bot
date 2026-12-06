from __future__ import annotations

from datetime import datetime, timedelta

from tender_bot.models import Tender


def make_tender(external_id: str = "auc1") -> Tender:
    return Tender(
        source="goszakupki",
        external_id=external_id,
        url=f"https://goszakupki.by/single-source/view/{external_id}",
        title="Текущий ремонт помещений",
        status="Подача предложений",
        deadline="08.12.2026",
    )


def test_enqueue_is_idempotent_while_active(db):
    assert db.enqueue_review("goszakupki", "auc1", priority=1.0) == "queued"
    assert db.enqueue_review("goszakupki", "auc1", priority=1.0) == "pending"

    job = db.next_review_job()
    assert job is not None
    assert db.claim_review_job(job["id"]) is True
    assert db.enqueue_review("goszakupki", "auc1", priority=1.0) == "running"


def test_done_tender_is_not_queued_again(db):
    db.enqueue_review("goszakupki", "auc1", priority=1.0)
    job = db.next_review_job()
    db.claim_review_job(job["id"])
    db.finish_review_job(job["id"], "done", verdict="go")

    assert db.enqueue_review("goszakupki", "auc1", priority=1.0) == "done"


def test_error_allows_a_new_attempt(db):
    db.enqueue_review("goszakupki", "auc1", priority=1.0)
    job = db.next_review_job()
    db.claim_review_job(job["id"])
    db.finish_review_job(job["id"], "error", error="нет документов")

    assert db.enqueue_review("goszakupki", "auc1", priority=1.0) == "queued"


def test_queue_returns_highest_priority_first(db):
    db.enqueue_review("goszakupki", "low", priority=1.0)
    db.enqueue_review("goszakupki", "high", priority=9.0)
    db.enqueue_review("goszakupki", "mid", priority=5.0)

    order = []
    while True:
        job = db.next_review_job()
        if job is None:
            break
        order.append(job["external_id"])
        db.claim_review_job(job["id"])

    assert order == ["high", "mid", "low"]


def test_queue_stats_count_states(db):
    db.enqueue_review("goszakupki", "a1", priority=1.0)
    db.enqueue_review("goszakupki", "a2", priority=1.0)
    job = db.next_review_job()
    db.claim_review_job(job["id"])
    db.finish_review_job(job["id"], "done")

    stats = db.review_queue_stats()

    assert stats["pending"] == 1
    assert stats["done"] == 1


def test_stale_running_job_is_marked_error(db):
    db.enqueue_review("goszakupki", "auc1", priority=1.0)
    job = db.next_review_job()
    db.claim_review_job(job["id"])
    old = (datetime.now() - timedelta(hours=10)).isoformat(timespec="seconds")
    db.conn.execute(
        "UPDATE review_queue SET started_at = ? WHERE id = ?", (old, job["id"])
    )
    db.conn.commit()

    assert db.recover_stale_review_jobs(max_age_hours=6) == 1
    assert db.review_queue_stats()["error"] == 1


def test_empty_queue_does_not_start_the_model(config, db):
    from tender_bot.review import ReviewRunner

    class FakeQwen:
        def __init__(self):
            self.started = 0
            self.stopped = 0

        def ensure_running(self):
            self.started += 1
            return True

        def stop(self):
            self.stopped += 1

    qwen = FakeQwen()
    runner = ReviewRunner(config, db, qwen=qwen)

    assert runner.run() == []
    assert qwen.started == 0


def test_save_gate_decision_updates_tender(db):
    db.upsert_tender(make_tender("auc1"))

    db.save_gate_decision(
        "goszakupki",
        "auc1",
        state="pass",
        reason="ОКРБ 43; в зоне: Витебск",
        priority=12.5,
        checked_at="2026-11-28T10:00:00",
    )
    db.conn.commit()

    row = db.conn.execute(
        "SELECT gate_state, gate_reason, gate_priority, gate_checked_at "
        "FROM tenders WHERE external_id = 'auc1'"
    ).fetchone()

    assert row["gate_state"] == "pass"
    assert row["gate_reason"].startswith("ОКРБ 43")
    assert row["gate_priority"] == 12.5
    assert row["gate_checked_at"] == "2026-11-28T10:00:00"
