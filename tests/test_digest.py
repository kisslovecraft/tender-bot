from __future__ import annotations

from datetime import date, datetime, time, timedelta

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


def test_fingerprint_ignores_header_timestamp(tmp_path):
    path = tmp_path / "latest.html"
    content_a = "<html><header>Сформировано: 01.01.2026 10:00</header><main><p>x</p></main></html>"
    content_b = "<html><header>Сформировано: 02.01.2026 12:00</header><main><p>x</p></main></html>"
    path.write_text(content_a, encoding="utf-8")
    first = report_fingerprint(path)
    path.write_text(content_b, encoding="utf-8")
    assert report_fingerprint(path) == first

    path.write_text(
        "<main><p>y</p></main>",
        encoding="utf-8",
    )
    assert report_fingerprint(path) != first


@pytest.mark.parametrize(
    ("mode", "last_sent", "last_hash", "current_hash", "now", "expected"),
    [
        # always sends regardless
        ("always", "2026-11-09T08:00:00", "a", "a", datetime(2026, 11, 10, 7, 0),
         (True, "always")),
        # changes + hash difference sends
        ("changes", "2026-11-10T08:00:00", "a", "b", datetime(2026, 11, 10, 7, 0),
         (True, "отчёт изменился")),
        # changes + no difference + already sent today -> skip
        ("changes", "2026-11-10T08:00:00", "a", "a", datetime(2026, 11, 10, 7, 0),
         (False, "без изменений")),
        # changes + no difference + last sent yesterday -> send in the morning
        ("changes", "2026-11-09T08:00:00", "a", "a", datetime(2026, 11, 10, 9, 0),
         (True, "ежедневная отправка (утро)")),
        # changes + no difference + last sent yesterday, before 08:00 -> skip
        ("changes", "2026-11-09T08:00:00", "a", "a", datetime(2026, 11, 10, 7, 0),
         (False, "изменений нет, ежедневная отправка ещё не наступила")),
        # daily + sent yesterday -> send
        ("daily", "2026-11-09T08:00:00", "a", "a", datetime(2026, 11, 10, 9, 0),
         (True, "ежедневная отправка")),
        # daily + sent today -> skip
        ("daily", "2026-11-10T08:00:00", "a", "a", datetime(2026, 11, 10, 9, 0),
         (False, "сегодня уже отправлено")),
        # first ever run -> send
        ("changes", None, None, "a", datetime(2026, 11, 10, 7, 0),
         (True, "отчёт изменился")),
    ],
)
def test_should_send_digest(mode, last_sent, last_hash, current_hash, now, expected):
    send, reason = should_send_digest(
        mode=mode,
        last_sent_at=last_sent,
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
    caption = build_digest_caption(stats, [], urgent_count=9)
    lines = caption.splitlines()
    assert len(lines) == 3
    assert "53" in lines[0]
    assert "новых: 5" in lines[0]
    assert "9" in lines[1]
    assert "14" in lines[2]


def test_trim_caption_limits_length():
    long = "x" * 2000
    assert len(trim_caption(long)) <= 1024
    assert trim_caption("короткий") == "короткий"
