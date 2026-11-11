from __future__ import annotations

import json
from datetime import date, datetime, timedelta

import pytest

from tender_bot.digest import (
    build_digest_caption,
    count_urgent,
    report_fingerprint,
    should_send_digest,
    trim_caption,
)
from tender_bot.models import Analysis, Tender, TenderResult


def make_result(external_id: str = "auc1", deadline: str = "31.12.2027") -> TenderResult:
    tender = Tender(
        source="goszakupki",
        external_id=external_id,
        url=f"https://goszakupki.by/single-source/view/{external_id}",
        title="Доставка песка",
        deadline=deadline,
    )
    analysis = Analysis(score=7, relevant=True, model="fake")
    return TenderResult(tender=tender, analysis=analysis)


def test_fingerprint_hashes_tender_data(tmp_path):
    path = tmp_path / "report.json"
    content = '[{"id": "auc1", "score": 7}]'
    path.write_text(content, encoding="utf-8")
    first = report_fingerprint(path)
    path.write_text(content, encoding="utf-8")
    assert report_fingerprint(path) == first

    path.write_text('[{"id": "auc1", "score": 8}]', encoding="utf-8")
    assert report_fingerprint(path) != first


def test_fingerprint_ignores_volatile_last_seen_at(tmp_path):
    path = tmp_path / "report.json"
    first_data = [
        {
            "id": "auc1",
            "score": 7,
            "first_seen_at": "2026-11-09T10:00:00",
            "last_seen_at": "2026-11-11T04:00:00",
        }
    ]
    path.write_text(json.dumps(first_data), encoding="utf-8")
    first = report_fingerprint(path)

    first_data[0]["last_seen_at"] = "2026-11-11T08:00:00"
    path.write_text(json.dumps(first_data), encoding="utf-8")
    assert report_fingerprint(path) == first

    first_data[0]["score"] = 8
    path.write_text(json.dumps(first_data), encoding="utf-8")
    assert report_fingerprint(path) != first


@pytest.mark.parametrize(
    (
        "mode",
        "last_sent",
        "last_morning",
        "last_hash",
        "current_hash",
        "now",
        "expected",
    ),
    [
        # always sends regardless
        ("always", "2026-11-09T08:00:00", None, "a", "a",
         datetime(2026, 11, 10, 7, 0), (True, "always")),
        # changes + hash difference sends
        ("changes", "2026-11-10T08:00:00", None, "a", "b",
         datetime(2026, 11, 10, 7, 0), (True, "отчёт изменился")),
        # changes + no difference + morning already sent today -> skip
        ("changes", "2026-11-10T08:00:00", "2026-11-10T08:00:00", "a", "a",
         datetime(2026, 11, 10, 12, 0), (False, "без изменений")),
        # changes + no difference + last sent yesterday -> send in the morning
        ("changes", "2026-11-09T08:00:00", "2026-11-09T08:00:00", "a", "a",
         datetime(2026, 11, 10, 9, 0), (True, "ежедневная отправка (утро)")),
        # changes + no difference + last sent yesterday, before 08:00 -> skip
        ("changes", "2026-11-09T08:00:00", "2026-11-09T08:00:00", "a", "a",
         datetime(2026, 11, 10, 7, 0),
         (False, "изменений нет, ежедневная отправка ещё не наступила")),
        # change-triggered send at 04:00 does not replace the morning delivery
        ("changes", "2026-11-10T04:00:00", "2026-11-09T08:00:00", "a", "a",
         datetime(2026, 11, 10, 9, 0), (True, "ежедневная отправка (утро)")),
        # daily + sent yesterday -> send
        ("daily", "2026-11-09T08:00:00", None, "a", "a",
         datetime(2026, 11, 10, 9, 0), (True, "ежедневная отправка")),
        # daily + sent today -> skip
        ("daily", "2026-11-10T08:00:00", None, "a", "a",
         datetime(2026, 11, 10, 9, 0), (False, "сегодня уже отправлено")),
        # first ever run -> send
        ("changes", None, None, None, "a",
         datetime(2026, 11, 10, 7, 0), (True, "отчёт изменился")),
    ],
)
def test_should_send_digest(
    mode, last_sent, last_morning, last_hash, current_hash, now, expected
):
    send, reason = should_send_digest(
        mode=mode,
        last_sent_at=last_sent,
        last_morning_at=last_morning,
        last_hash=last_hash,
        current_hash=current_hash,
        now=now,
    )
    assert (send, reason) == expected


def test_count_urgent_counts_deadlines_within_window():
    today = date(2026, 11, 10)
    results = [
        make_result("a", (today + timedelta(days=1)).strftime("%d.%m.%Y")),
        make_result("b", (today + timedelta(days=3)).strftime("%d.%m.%Y")),
        make_result("c", (today + timedelta(days=10)).strftime("%d.%m.%Y")),
        make_result("d", ""),
    ]
    assert count_urgent(results, urgent_days=3, today=today) == 2


def test_build_digest_caption_summarizes_stats():
    stats = {
        "results": 53,
        "new_count": 5,
        "skipped": 14,
        "telegram_sent": 3,
    }
    results = [make_result(f"a{i}") for i in range(5)]
    for result in results:
        result.is_new = True
    caption = build_digest_caption(stats, results, urgent_count=9)
    lines = caption.splitlines()
    assert len(lines) == 3
    assert "53" in lines[0]
    assert "новых: 5" in lines[0]
    assert "9" in lines[1]
    assert "14" in lines[2]


def test_build_digest_caption_does_not_invent_new_tenders():
    stats = {
        "results": 0,
        "new_count": 5,
        "skipped": 14,
        "telegram_sent": 0,
    }
    caption = build_digest_caption(stats, [], urgent_count=0)
    assert "<b>0</b> подходящих" in caption
    assert "новых: 0" in caption


def test_trim_caption_limits_length():
    long = "x" * 2000
    assert len(trim_caption(long)) <= 1024
    assert trim_caption("короткий") == "короткий"
