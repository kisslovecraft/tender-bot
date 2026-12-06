from __future__ import annotations

import json
from datetime import date, datetime, timedelta

import pytest

from tender_bot.digest_v2 import (
    DigestData,
    DigestItem,
    build_digest,
    live_caption,
    live_signature,
    render_caption,
    render_html,
    render_short_caption,
    write_digest_html,
)
from tender_bot.models import Tender
from tender_bot.review import CHECK, DECLINE, PARTICIPATE


def make_tender(external_id: str, title: str = "Ремонт") -> Tender:
    return Tender(
        source="goszakupki",
        external_id=external_id,
        url=f"https://goszakupki.by/single-source/view/{external_id}",
        title=title,
        customer="Заказчик",
        deadline="31.12.2030",
        price_byn=100_000.0,
    )


def add_review(db, external_id, state, *, note, margin, percent, title="Ремонт"):
    db.upsert_tender(make_tender(external_id, title))
    db.enqueue_review("goszakupki", external_id, priority=1.0)
    job = db.next_review_job()
    db.claim_review_job(job["id"])
    db.finish_review_job(
        job["id"],
        "done",
        verdict=state,
        report_path=f"reports/deep/{external_id}.html",
        note=note,
        evidence=[{"type": "quote", "doc": "smeta.pdf", "text": "ИТОГО 1 234,56"}],
    )
    db.save_deep_analysis(
        "goszakupki",
        external_id,
        model="qwen",
        verdict="go" if state == PARTICIPATE else "watch",
        confidence=80,
        revenue_byn=100_000.0,
        cost_byn=100_000.0 - margin,
        margin_byn=margin,
        margin_percent=percent,
        documents_count=3,
        extracted_chars=5000,
        report_path=f"reports/deep/{external_id}.html",
        result_json="{}",
    )


def test_gate_rejected_tender_is_not_in_the_digest(db):
    add_review(db, "ok", PARTICIPATE, note="маржа", margin=12_000.0, percent=6.8)
    add_review(db, "bad", CHECK, note="старый разбор", margin=-23_419.0, percent=-141.3)
    db.conn.execute(
        "UPDATE tenders SET gate_state = 'reject', gate_reason = 'география' "
        "WHERE external_id = 'bad'"
    )
    db.conn.commit()

    data = build_digest(db, hours=24)

    assert [item.external_id for item in data.items] == ["ok"]
    assert [item.external_id for item in data.archive] == []


def test_expired_gate_reject_stays_in_the_archive(db):
    add_review(db, "old", DECLINE, note="убыток", margin=-100.0, percent=-10.0)
    db.conn.execute(
        "UPDATE tenders SET gate_state = 'reject', gate_reason = 'до подачи 0 дн.', "
        "deadline = '01.12.2020' WHERE external_id = 'old'"
    )
    db.conn.commit()

    data = build_digest(db, hours=24)

    assert [item.external_id for item in data.archive] == ["old"]


def test_archive_is_collapsed_details(db):
    add_review(db, "a1", CHECK, note="нет сметы", margin=0.0, percent=0.0)

    html = render_html(build_digest(db, hours=24))

    assert '<details class="archive" id="archive">' in html
    assert '<details class="archive" id="archive" open>' not in html
    assert 'id="archive-count"' in html


def test_html_shows_version_for_support(db):
    from tender_bot import __version__

    add_review(db, "v1", CHECK, note="нет сметы", margin=0.0, percent=0.0)

    html = render_html(build_digest(db, hours=24))

    assert f"v{__version__}" in html


def test_winner_row_shows_asked_and_closed_prices():
    item = make_item(
        price=1452.59,
        proposals={
            "state": "winner",
            "participants": 6,
            "lot_count": 2,
            "lot_winners": [
                {"lot": 1, "reg": "", "name": "ООО Свет", "price": 300.06},
                {"lot": 2, "reg": "", "name": "ООО Свет", "price": 985.44},
            ],
            "bids": [
                {"lot": 1, "name": "ООО Свет", "price": 300.06},
                {"lot": 2, "name": "ООО Свет", "price": 985.44},
            ],
        },
    )
    data = DigestData(created_at=datetime(2026, 12, 5, 1, 0), archive=[item])

    html = render_html(data)
    section = html.split('id="winners"', 1)[1].split("</section>", 1)[0]

    assert "запрошено 1 452,59 BYN" in section
    assert "закрылось 1 285,50 BYN (−11,5%)" in section


def test_card_shows_closed_price_for_a_single_lot():
    item = make_item(
        price=100_000.0,
        proposals={
            "state": "winner",
            "participants": 2,
            "winner_price_byn": 95_000.0,
            "lot_winners": [
                {"lot": 1, "reg": "1", "name": "ООО Победитель", "price": 95_000.0}
            ],
        },
    )
    data = DigestData(created_at=datetime(2026, 12, 5, 1, 0), archive=[item])

    html = render_html(data)

    assert "Закрылось" in html
    assert "95 000,00 BYN (−5,0%)" in html


def test_empty_category_shows_hint_on_its_tab():
    data = DigestData(
        created_at=datetime(2026, 12, 5, 1, 0),
        items=[make_item(topic="construction")],
    )

    empty_copy = render_html(data, topic="equipment", default_topic="equipment")
    full_copy = render_html(
        data, topic="construction", default_topic="construction"
    )

    assert "В категории «🚜 Аренда техники» сейчас нет актуальных тендеров" in empty_copy
    assert ".topic-empty-equipment" in empty_copy
    assert "В категории «🏗 Стройка и материалы» сейчас" not in full_copy


def test_digest_uses_industry_for_railway_topic(db):
    # Gate may pass a terse title because the industry says «железнодорожные
    # работы»; the digest must put such a tender into the railway tab too.
    add_review(db, "r2", CHECK, note="маржа", margin=0.0, percent=0.0,
               title="Содержание пути")
    db.conn.execute(
        "UPDATE tenders SET industry = ? WHERE external_id = ?",
        ("Железнодорожные работы", "r2"),
    )
    db.conn.commit()

    data = build_digest(db, hours=24)

    item = next(item for item in data.items if item.external_id == "r2")
    assert item.topic == "railway"


def test_archive_subtitle_shows_category_breakdown():
    data = DigestData(
        created_at=datetime(2026, 12, 5, 1, 0),
        archive=[
            make_item(external_id="r1", topic="railway"),
            make_item(external_id="c1", topic="construction"),
            make_item(external_id="c2", topic="construction"),
        ],
    )

    html = render_html(data)

    assert "Все категории: 🚂 Железка 1 · 🏗 Стройка и материалы 2" in html


def test_winners_tab_lists_successful_tenders_and_bids():
    won = make_item(
        external_id="w1",
        title="Выигранный ремонт пути",
        proposals={
            "state": "winner",
            "participants": 2,
            "winner_reg": "23654",
            "winner_price_byn": 179325.31,
            "lot_winners": [
                {
                    "lot": 1,
                    "reg": "23654",
                    "name": "ООО Победитель",
                    "price": 179325.31,
                }
            ],
            "bids": [
                {"reg": "23654", "name": "ООО Победитель", "price": 179325.31},
                {"reg": "1", "name": "ООО Второй", "price": 179295.31},
            ],
        },
    )
    open_tender = make_item(
        external_id="l1",
        title="Ещё без результата",
        proposals={"state": "pending"},
    )
    data = DigestData(
        created_at=datetime(2026, 12, 5, 1, 0),
        items=[open_tender],
        archive=[won],
    )

    html = render_html(data)
    section = html.split('id="winners"', 1)[1].split("</section>", 1)[0]

    assert 'id="tf-winners"' in html
    assert "🏆 Удачные" in html
    assert "ООО Победитель" in section
    assert "179 325,31 BYN" in section
    assert "179 295,31 BYN" in section
    assert "заявки" in section
    assert "&amp;quot;" not in section
    assert "Ещё без результата" not in section


def test_winners_tab_has_css_filter_without_javascript():
    data = DigestData(created_at=datetime(2026, 12, 5, 1, 0))

    html = render_html(data)

    assert '#tf-winners:checked ~ .content [data-section="winners"]' in html
    assert '[data-section="winners"]' in html
    assert "Пока нет завершённых закупок" in html


def test_html_has_all_topic_tabs_and_railway_default(db):
    add_review(db, "r1", PARTICIPATE, note="маржа", margin=1000.0, percent=5.0,
               title="Ремонт железнодорожного пути")
    add_review(db, "c1", CHECK, note="нет сметы", margin=0.0, percent=0.0,
               title="Ремонт кровли школы")
    data = build_digest(db, hours=24)

    html = render_html(data, topic="railway", default_topic="railway")

    assert 'data-default-topic="railway"' in html
    assert 'data-topic="railway"' in html
    assert 'data-topic="construction"' in html
    assert 'data-topic="equipment"' in html
    assert 'class="topic-btn active" data-topic="railway"' in html
    assert "Ремонт кровли школы" in html


@pytest.mark.parametrize("topic", ["railway", "construction", "equipment"])
def test_every_topic_copy_contains_all_categories_and_opens_on_its_tab(
    db, config, topic
):
    add_review(db, "r1", PARTICIPATE, note="маржа", margin=1000.0, percent=5.0,
               title="Ремонт железнодорожного пути")
    add_review(db, "c1", CHECK, note="нет сметы", margin=0.0, percent=0.0,
               title="Ремонт кровли школы")
    add_review(db, "e1", CHECK, note="нет сметы", margin=0.0, percent=0.0,
               title="Аренда экскаватора с экипажем")
    data = build_digest(db, hours=24)

    path = write_digest_html(data, config, topic=topic, default_topic=topic)
    html = path.read_text(encoding="utf-8")

    assert f'data-default-topic="{topic}"' in html
    assert f'class="topic-btn active" data-topic="{topic}"' in html
    for other in ("railway", "construction", "equipment"):
        assert f'data-topic="{other}"' in html
    # The full set of active cards is present in every copy, not only the
    # cards of the thread the file was sent to.
    assert html.count('<article class="card') == 3


def test_participate_rejected_only_by_deadline_goes_to_urgent(db):
    add_review(db, "u1", PARTICIPATE, note="маржа", margin=12_000.0, percent=6.8)
    deadline = (date.today() + timedelta(days=2)).strftime("%d.%m.%Y")
    db.conn.execute(
        "UPDATE tenders SET deadline = ?, gate_state = 'reject', "
        "gate_reason = 'до подачи 2 дн.' WHERE external_id = 'u1'",
        (deadline,),
    )
    db.conn.commit()

    data = build_digest(db, hours=24)

    assert data.items == []
    assert [item.external_id for item in data.urgent] == ["u1"]
    assert data.counts[PARTICIPATE] == 1
    assert "⏰ срок 2 дн." in data.urgent[0].note
    html = render_html(data)
    assert "⏰ Срочные" in html
    assert "badge urgent" in html


def test_html_has_css_only_topic_switcher(db):
    add_review(db, "r1", PARTICIPATE, note="маржа", margin=1000.0, percent=5.0,
               title="Ремонт железнодорожного пути")
    data = build_digest(db, hours=24)

    html = render_html(data, topic="railway", default_topic="railway")

    assert (
        'id="tf-railway" class="topic-radio" value="railway" checked'
        in html
    )
    assert 'for="tf-railway"' in html
    assert (
        '#tf-railway:checked ~ .content article.card:not([data-topic="railway"])'
        in html
    )


def test_build_digest_groups_and_orders(db):
    add_review(db, "a1", DECLINE, note="убыток", margin=-30_000.0, percent=-17.6)
    add_review(db, "a2", PARTICIPATE, note="маржа +12 000", margin=12_000.0, percent=6.8)
    add_review(db, "a3", CHECK, note="нет себестоимости", margin=0.0, percent=0.0)

    data = build_digest(db, hours=24)

    assert data.counts == {PARTICIPATE: 1, CHECK: 1, DECLINE: 1}
    assert [item.state for item in data.items] == [PARTICIPATE, CHECK, DECLINE]


def test_caption_has_counts_and_buckets(db):
    add_review(db, "a1", PARTICIPATE, note="маржа", margin=12_000.0, percent=6.8)
    add_review(db, "a2", DECLINE, note="убыток", margin=-30_000.0, percent=-17.6)

    caption = render_caption(build_digest(db, hours=24))

    assert "Актуальных: <b>2</b>" in caption
    assert "Участвовать (1)" in caption
    assert "Не участвовать (1)" in caption
    assert "маржа" in caption
    assert "Полный отчёт" in caption


def test_empty_digest_says_no_reviews(db):
    caption = render_caption(build_digest(db, hours=24))

    assert "Тендеров нет" in caption


def test_short_caption_fits_telegram_limit_and_is_balanced(db):
    for index in range(12):
        add_review(
            db,
            f"a{index}",
            PARTICIPATE,
            note="маржа",
            margin=1000.0 + index,
            percent=5.0,
            title="Очень длинное название тендера " * 6,
        )
    data = build_digest(db, hours=24)

    caption = render_short_caption(data)

    assert len(caption) <= 1024
    assert caption.count("<b>") == caption.count("</b>")
    assert "Участвовать" in caption


def test_html_escapes_titles_and_embeds_the_report(db):
    add_review(
        db, "a1", PARTICIPATE, note="маржа", margin=1000.0, percent=1.0,
        title="Ремонт <script>alert(1)</script>",
    )

    html = render_html(build_digest(db, hours=24))

    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;" in html
    # Отчёт встроен в файл, внешних file:// ссылок нет.
    assert "file://" not in html


def test_html_embeds_positions_and_risks(db):
    from tender_bot.digest_v2 import DigestData, DigestItem, render_html

    data = DigestData(
        created_at=datetime(2026, 12, 1, 4, 0),
        items=[
            DigestItem(
                external_id="a1",
                title="Ремонт",
                customer="Заказчик",
                url="https://goszakupki.by/request/view/1",
                state="check",
                positions=[
                    {"name": "Прокладка кабеля", "quantity": 100, "unit": "м",
                     "unit_price": 2.5, "total": 250.0, "price_source": "документ"}
                ],
                risks=[
                    {"title": "Оплата 60 дней", "level": "medium",
                     "quote": "в течение 60 дней", "recommendation": "учесть"}
                ],
                headline="Экономика положительная",
                confidence=45,
            )
        ],
    )

    html = render_html(data)

    assert "Прокладка кабеля" in html
    assert "Оплата 60 дней" in html
    assert "250,00 BYN" in html
    assert "Подробный разбор" in html
    assert "Уверенность модели: 45" in html


def test_write_digest_html_creates_file(db, config):
    add_review(db, "a1", CHECK, note="нет данных", margin=0.0, percent=0.0)
    data = build_digest(db, hours=24, now=datetime(2026, 11, 28, 21, 15))

    path = write_digest_html(data, config)

    assert path.exists()
    assert path.name == "digest_20261128_2115.html"
    assert "Тендеры" in path.read_text(encoding="utf-8")

def make_item(**overrides):
    values = {
        "external_id": "auc1",
        "title": "Ремонт",
        "customer": "Заказчик",
        "url": "https://goszakupki.by/single-source/view/1",
        "state": "participate",
        "price": 1000.0,
        "cost": 700.0,
        "margin": 300.0,
        "margin_percent": 30.0,
        "deadline": "03.12.2026",
    }
    values.update(overrides)
    return DigestItem(**values)


def test_caption_links_tender_titles():
    data = DigestData(created_at=datetime(2026, 11, 29, 4, 0), items=[make_item()])

    caption = render_caption(data)

    assert '<a href="https://goszakupki.by/single-source/view/1"' in caption
    assert "Участвовать" in caption


def test_caption_shows_pass_stats():
    data = DigestData(
        created_at=datetime(2026, 11, 29, 4, 0),
        items=[make_item()],
        gate_at="2026-11-29T04:00:00",
        gate_checked=120,
        gate_passed=7,
        review_at="2026-11-29T04:30:00",
        review_processed=7,
    )

    caption = render_caption(data)

    assert "Шлюз: проверено 120, прошло 7" in caption
    assert "разбор: 7" in caption


def test_html_shows_unreadable_documents():
    data = DigestData(
        created_at=datetime(2026, 11, 29, 4, 0),
        items=[make_item(state="check", documents=3, unreadable=["smeta.pdf"])],
    )

    html = render_html(data)

    assert "Документов: 3" in html
    assert "Не прочитано: smeta.pdf" in html


def test_html_shows_document_index_with_purpose_and_status():
    data = DigestData(
        created_at=datetime(2026, 12, 4, 12, 0),
        items=[
            make_item(
                document_index=[
                    {
                        "name": "smeta.pdf",
                        "kind": "pdf",
                        "chars": 1200,
                        "purpose": "смета / расчёт стоимости",
                        "status": "read",
                        "note": "",
                        "error": "",
                        "url": "https://goszakupki.by/request/get-file/1",
                    },
                    {
                        "name": "scan.pdf",
                        "kind": "pdf",
                        "chars": 0,
                        "purpose": "скан / изображение",
                        "status": "ocr_failed",
                        "note": "текст не распознан",
                        "error": "",
                    },
                ]
            )
        ],
    )

    html = render_html(data)

    assert "📁 Документы и назначение" in html
    assert "smeta.pdf" in html
    assert 'href="https://goszakupki.by/request/get-file/1"' in html
    assert "смета / расчёт стоимости" in html
    assert "прочитан" in html
    assert "OCR не распознал" in html


def test_live_caption_shows_bid_summary():
    data = DigestData(
        created_at=datetime(2026, 12, 4, 21, 30),
        items=[
            make_item(
                external_id="a1",
                proposals={
                    "state": "ok",
                    "participants": 2,
                    "min_price_byn": 950.0,
                },
            ),
            make_item(
                external_id="a2",
                proposals={"state": "pending"},
            ),
        ],
    )

    caption = live_caption(data)

    assert "🔄 обновлено 04.12 21:30" in caption
    assert "1 из 1 с предложениями" in caption
    assert "2 участников" in caption
    assert "950,00 BYN" in caption


def test_live_signature_ignores_build_time_and_tracks_bids():
    def payload(participants: int, created_at: datetime) -> DigestData:
        return DigestData(
            created_at=created_at,
            items=[
                make_item(
                    proposals={
                        "state": "ok",
                        "participants": participants,
                        "min_price_byn": 950.0,
                    }
                )
            ],
        )

    first = payload(1, datetime(2026, 12, 4, 21, 0))
    later = payload(1, datetime(2026, 12, 4, 22, 0))
    more_bids = payload(2, datetime(2026, 12, 4, 22, 0))

    assert live_signature(first) == live_signature(later)
    assert live_signature(first) != live_signature(more_bids)


def test_live_signature_includes_archive_winner():
    pending = DigestData(
        created_at=datetime(2026, 12, 4, 21, 0),
        archive=[
            make_item(
                state="decline",
                proposals={"state": "pending", "participants": None},
            )
        ],
    )
    won = DigestData(
        created_at=datetime(2026, 12, 4, 21, 0),
        archive=[
            make_item(
                state="decline",
                proposals={
                    "state": "winner",
                    "participants": 1,
                    "min_price_byn": 950.0,
                    "winner_price_byn": 950.0,
                    "winner_reg": "72986",
                    "winner_name": "ООО АрхСтрой",
                },
            )
        ],
    )

    assert live_signature(pending) != live_signature(won)


def test_live_caption_mentions_archive_winners():
    data = DigestData(
        created_at=datetime(2026, 12, 5, 1, 0),
        archive=[
            make_item(
                state="decline",
                proposals={
                    "state": "winner",
                    "participants": 1,
                    "winner_price_byn": 950.0,
                },
            )
        ],
    )

    assert "🗄 победителей 1" in live_caption(data)


def test_live_caption_says_protocols_not_published():
    data = DigestData(
        created_at=datetime(2026, 12, 4, 21, 30),
        items=[make_item(proposals={"state": "pending"})],
    )

    assert "протоколы пока не опубликованы" in live_caption(data)


def test_live_caption_counts_tenders_still_accepting():
    data = DigestData(
        created_at=datetime(2026, 12, 4, 21, 30),
        items=[
            make_item(external_id="a1", proposals={"state": "pending"}, days_left=2),
            make_item(external_id="a2", proposals={"state": "pending"}, days_left=-1),
        ],
    )

    caption = live_caption(data)

    assert "приём заявок идёт по 1" in caption


def test_live_signature_changes_when_application_window_closes():
    def payload(days_left: int) -> DigestData:
        return DigestData(
            created_at=datetime(2026, 12, 4, 21, 0),
            items=[
                make_item(
                    proposals={"state": "pending"},
                    days_left=days_left,
                )
            ],
        )

    assert live_signature(payload(1)) == live_signature(payload(5))
    assert live_signature(payload(1)) != live_signature(payload(0))


def test_build_digest_includes_document_index(db):
    add_review(db, "a1", CHECK, note="проверить", margin=0.0, percent=0.0)
    result = {
        "documents": [{"name": "smeta.pdf", "path": "smeta.pdf"}],
        "extraction": [
            {
                "name": "smeta.pdf",
                "kind": "pdf",
                "chars": 0,
                "note": "пропущен: исчерпан общий лимит текста",
            }
        ],
    }
    db.conn.execute(
        "UPDATE deep_analyses SET result_json = ? WHERE external_id = 'a1'",
        (json.dumps(result, ensure_ascii=False),),
    )
    db.conn.commit()

    data = build_digest(db, hours=24)

    entry = data.items[0].document_index[0]
    assert entry["purpose"].startswith("смета")
    assert entry["status"] == "skipped"
    assert data.items[0].unreadable == ["smeta.pdf"]


def test_check_breakdown_groups_reasons(db):
    add_review(db, "c1", CHECK, note="нет себестоимости — нужна ручная проверка", margin=0.0, percent=0.0)
    add_review(db, "c2", CHECK, note="цены по 3 позициям — оценка модели, нужна проверка", margin=0.0, percent=0.0)
    add_review(db, "c3", CHECK, note="экономика положительная, но есть юридические риски — решение за вами", margin=0.0, percent=0.0)

    from tender_bot.digest_v2 import check_breakdown

    breakdown = dict(check_breakdown(build_digest(db, hours=24)))

    assert breakdown["нет расчёта"] == 1
    assert breakdown["оценка модели"] == 1
    assert breakdown["юридические риски"] == 1


def test_caption_marks_ai_estimate():
    data = DigestData(
        created_at=datetime(2026, 11, 29, 4, 0),
        items=[make_item(state="check", estimate_ai=True)],
    )

    caption = render_caption(data)

    assert "смета ИИ" in caption


def test_html_marks_ai_estimate():
    data = DigestData(
        created_at=datetime(2026, 11, 29, 4, 0),
        items=[make_item(state="check", estimate_ai=True)],
    )

    assert "смета ИИ" in render_html(data)


def test_short_caption_lists_check_items_with_reason():
    data = DigestData(
        created_at=datetime(2026, 12, 1, 4, 20),
        items=[
            make_item(
                external_id="c1",
                state="check",
                title="Ремонт электропроводки",
                note="цены по 13 позициям — оценка модели, нужна проверка",
            )
        ],
    )

    caption = render_short_caption(data)

    assert "⚠️ <b>Проверить</b>" in caption
    assert "Ремонт электропроводки" in caption
    assert "оценка модели" in caption
    assert len(caption) <= 1024


def test_past_deadline_goes_to_archive(db):
    add_review(db, "old", CHECK, note="нет сметы", margin=0.0, percent=0.0)
    db.conn.execute(
        "UPDATE tenders SET deadline = '01.11.2026' WHERE external_id = 'old'"
    )
    db.conn.commit()

    data = build_digest(db, hours=24)

    assert data.items == []
    assert [item.external_id for item in data.archive] == ["old"]
    page = render_html(data)
    assert "Архив" in page
    assert "01.11.2026" in page


def test_select_topic_filters_all_sections(db):
    from tender_bot.digest_v2 import select_topic, topics_in

    add_review(db, "r1", PARTICIPATE, note="маржа", margin=1000.0, percent=5.0,
               title="Ремонт железнодорожного пути")
    add_review(db, "c1", CHECK, note="нет сметы", margin=0.0, percent=0.0,
               title="Ремонт кровли школы")
    add_review(db, "e1", CHECK, note="нет сметы", margin=0.0, percent=0.0,
               title="Аренда экскаватора с экипажем")

    data = build_digest(db, hours=24)
    assert topics_in(data) == ["railway", "construction", "equipment"]

    railway = select_topic(data, "railway")
    assert [item.external_id for item in railway.items] == ["r1"]
    assert railway.counts[PARTICIPATE] == 1

    construction = select_topic(data, "construction")
    assert [item.external_id for item in construction.items] == ["c1"]


def test_topic_caption_and_html_use_topic_title(db):
    from tender_bot.digest_v2 import select_topic

    add_review(db, "r1", PARTICIPATE, note="маржа", margin=1000.0, percent=5.0,
               title="Ремонт железнодорожного пути")
    data = select_topic(build_digest(db, hours=24), "railway")

    assert "Железка" in render_caption(data, topic="railway")
    assert "Железка" in render_short_caption(data, topic="railway")
    assert "Железка" in render_html(data, topic="railway")


def test_bids_text_shows_count_and_delta():
    from tender_bot.digest_v2 import bids_text

    item = make_item(
        price=100_000.0,
        proposals={"participants": 2, "min_price_byn": 95_000.0},
    )

    text = bids_text(item)

    assert "2" in text
    assert "95 000,00 BYN" in text
    assert "5,0% к нашей" in text


def test_bids_text_without_protocol():
    from tender_bot.digest_v2 import bids_text

    assert bids_text(make_item(proposals=None)) == "—"


def test_bids_text_shows_winner_name():
    from tender_bot.digest_v2 import bids_text

    item = make_item(
        proposals={
            "state": "winner",
            "participants": 2,
            "min_price_byn": 950.0,
            "winner_price_byn": 950.0,
            "winner_reg": "72986",
            "winner_name": "ООО АрхСтрой",
            "bids": [
                {"reg": "72986", "name": "ООО АрхСтрой", "price": 950.0},
                {"reg": "19212", "name": "ООО Зубр", "price": 960.0},
            ],
        }
    )

    text = bids_text(item)

    assert "победитель ООО АрхСтрой" in text
    assert "договор 950,00 BYN" in text


def test_html_escapes_winner_name_and_bids():
    data = DigestData(
        created_at=datetime(2026, 12, 5, 1, 0),
        items=[
            make_item(
                proposals={
                    "state": "winner",
                    "participants": 1,
                    "min_price_byn": 10.0,
                    "winner_price_byn": 10.0,
                    "winner_name": "ООО <script>alert(1)</script>",
                    "bids": [
                        {
                            "name": "ООО <script>alert(1)</script>",
                            "price": 10.0,
                            "decision": "соответствует",
                        }
                    ],
                }
            )
        ],
    )

    html = render_html(data)

    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;" in html


def test_bids_text_pending_protocol_is_not_no_bids():
    from tender_bot.digest_v2 import bids_text

    item = make_item(
        proposals={
            "state": "pending",
            "participants": None,
            "min_price_byn": None,
        }
    )

    # До публикации протокола мы не знаем, сколько заявок подали.
    assert bids_text(item) == "протокол не опубликован"


def test_bids_text_pending_before_deadline_says_accepting():
    from tender_bot.digest_v2 import bids_text

    item = make_item(proposals={"state": "pending"}, days_left=2)

    text = bids_text(item)

    # Пока приём заявок идёт, «протокол не опубликован» вводит в заблуждение:
    # протокол и не может появиться раньше торгов.
    assert "приём заявок ещё 2 дня" in text
    assert "протокол" not in text


def test_bids_text_pending_after_deadline_says_not_published():
    from tender_bot.digest_v2 import bids_text

    item = make_item(proposals={"state": "pending"}, days_left=-3)

    assert bids_text(item) == "приём заявок закрыт · протокол ещё не опубликован"


def test_bids_text_cancelled_tender_says_cancelled():
    from tender_bot.digest_v2 import bids_text

    item = make_item(
        proposals={"state": "pending"}, days_left=2, status="Отменен"
    )

    assert bids_text(item) == "закупка отменена"


def test_card_links_protocol_and_official_file():
    item = make_item(
        url="https://goszakupki.by/etrade/view/3887993",
        proposals={
            "state": "winner",
            "url": "https://goszakupki.by/etrade/wprotocol/3887993?lot_id=1",
            "winner_lot": 1,
        },
    )
    data = DigestData(created_at=datetime(2026, 12, 5, 1, 0), items=[item])

    html = render_html(data)

    assert 'href="https://goszakupki.by/etrade/wprotocol/3887993?lot_id=1"' in html
    assert "get-win-protocol/3887993" in html
    assert "файл протокола" in html


def test_pending_card_has_no_protocol_link():
    item = make_item(
        url="https://goszakupki.by/etrade/view/3887993",
        proposals={"state": "pending"},
    )
    data = DigestData(created_at=datetime(2026, 12, 5, 1, 0), items=[item])

    html = render_html(data)

    assert "wprotocol" not in html
    assert "get-win-protocol" not in html


def test_html_lists_public_registries():
    data = DigestData(created_at=datetime(2026, 12, 5, 1, 0))

    html = render_html(data)

    assert "Полезные ссылки" in html
    assert "https://icetrade.by/search/results" in html
    assert "https://icetrade.by/badProviders/view" in html
    assert "https://goszakupki.by/tenders/posted" in html


def test_since_marks_new_items_but_keeps_active_ones(db):
    add_review(db, "a1", PARTICIPATE, note="маржа", margin=1000.0, percent=5.0)
    marker = datetime.now().isoformat(timespec="seconds")

    data = build_digest(db, hours=24, since=marker)

    assert [item.external_id for item in data.items] == ["a1"]
    assert data.new_items == []

def test_unresolved_geography_tenders_are_listed(db):
    db.upsert_tender(make_tender("g1", "Ремонт асфальта"))
    tender = db.conn.execute(
        "UPDATE tenders SET gate_state = 'check', gate_reason = ? "
        "WHERE external_id = 'g1'",
        ("проверить географию: адрес поставки не конкретный",),
    )
    db.conn.commit()
    assert tender.rowcount == 1

    data = build_digest(db, hours=24)

    assert data.items == []
    assert [item.external_id for item in data.unresolved] == ["g1"]
    assert "География не определена (1)" in render_caption(data)
    assert "география не определена: 1" in render_short_caption(data)
    assert "адрес поставки не конкретный" in render_html(data)


def test_unresolved_geography_ignores_old_tenders(db):
    db.upsert_tender(make_tender("g1"))
    db.conn.execute(
        "UPDATE tenders SET gate_state = 'check', gate_reason = 'нет', "
        "first_seen_at = '2026-11-01T00:00:00' WHERE external_id = 'g1'"
    )
    db.conn.commit()

    assert build_digest(db, hours=24).unresolved == []


def test_digest_survives_malformed_model_output(db):
    # A single broken result_json must not take the whole digest down: the
    # nightly file is the only thing the operator sees.
    add_review(db, "a1", CHECK, note="проверить", margin=0.0, percent=0.0)
    db.conn.execute(
        "UPDATE deep_analyses SET result_json = ? WHERE external_id = 'a1'",
        (
            '{"finance": ["не словарь"], "legal": "текст",'
            ' "final": {"confidence": "45%"}, "extraction": {"a": 1}}',
        ),
    )
    db.conn.commit()

    html = render_html(build_digest(db, hours=24))

    assert "Ремонт" in html
