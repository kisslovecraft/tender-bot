from __future__ import annotations

from datetime import date

import pytest

from tender_bot.textutils import (
    clean_text,
    contains_any,
    extract_phone,
    format_contact,
    format_deadline,
    format_price,
    is_expired,
    normalize_text,
    parse_date,
    parse_price,
    truncate,
)


def test_clean_text_collapses_whitespace_and_nbsp():
    assert clean_text("  Песок\u00a0 строительный \n\n с доставкой  ") == (
        "Песок строительный с доставкой"
    )
    assert clean_text(None) == ""


def test_normalize_text_lowercases_and_replaces_yo():
    assert normalize_text("ПГС, Ёлка и ЩЕБЕНЬ") == "пгс, елка и щебень"


def test_contains_any_is_case_and_yo_insensitive():
    hits = contains_any("Доставка песка и щебня, Ёмкость", ("ПЕСОК", "пес", "щеб", "ёмкость"))
    assert hits == ["пес", "щеб", "ёмкость"]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("3 960.88 BYN", 3960.88),
        ("1 135 363.37 BYN", 1135363.37),
        ("3 960,88 BYN", 3960.88),
        ("734 BYN", 734.0),
        ("бел. руб. 1 200,50", 1200.5),
        ("-", None),
        ("", None),
        (None, None),
        ("не указана", None),
    ],
)
def test_parse_price(raw, expected):
    assert parse_price(raw) == expected


def test_format_price():
    assert format_price(3960.88) == "3 960,88 BYN"
    assert format_price(None, "734 BYN") == "734 BYN"
    assert format_price(None) == "—"


def test_parse_date_supports_site_and_iso_formats():
    assert parse_date("12.11.2026") == date(2026, 11, 12)
    assert parse_date("2026-11-12") == date(2026, 11, 12)
    assert parse_date("12.11.2026 15:30") == date(2026, 11, 12)
    assert parse_date("31.02.2026") is None
    assert parse_date("") is None


def test_is_expired():
    today = date(2026, 11, 9)
    assert is_expired("08.11.2026", today) is True
    assert is_expired("09.11.2026", today) is False
    assert is_expired("10.11.2026", today) is False
    assert is_expired("", today) is False


def test_format_deadline_keeps_time_and_marks_today():
    today = date(2026, 11, 10)
    assert format_deadline("10.11.2026 15:30", today) == (
        "10.11.2026 15:30 — истекает сегодня"
    )
    assert format_deadline("10.11.2026", today) == "10.11.2026 — истекает сегодня"
    assert format_deadline("11.11.2026 09:00", today) == "11.11.2026 09:00"
    assert format_deadline("", today) == ""
    assert format_deadline("10.11.2026 — истекает сегодня", today) == (
        "10.11.2026 — истекает сегодня"
    )


def test_extract_phone_and_format_contact():
    assert extract_phone("Иванов И., +375 33 309 32 31") == "+375 33 309 32 31"
    assert extract_phone("тел. +375(29)123-45-67") == "+375(29)123-45-67"
    assert extract_phone("8 017 360 79 00 доб. 1") == "8 017 360 79 00"
    assert extract_phone("без телефонов") == ""
    assert extract_phone("") == ""

    # Предпочтение строке с телефоном, обрезание до лимита.
    raw = (
        "Вероника Валерьевна, Татьяна Михайловна по вопросам процедуры\n"
        "+375 17 360-79 00\nЮрий Владимирович +375 29 704 64 75 по техн. вопросам"
    )
    assert format_contact(raw) == "+375 17 360-79 00"
    long = "Фамилия Имя Отчество очень длинное " * 4 + "+375 29 111 22 33"
    assert len(format_contact(long, 60)) <= 60
    assert "обучен" not in format_contact(long, 60)
    assert format_contact("") == ""


def test_truncate():
    assert truncate("Короткий текст", 50) == "Короткий текст"
    assert truncate("Длинный текст", 8) == "Длинный…"
    assert truncate(None, 5) == ""
