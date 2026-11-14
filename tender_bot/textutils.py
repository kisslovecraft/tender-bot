from __future__ import annotations

import re
from datetime import date, datetime

_WHITESPACE_RE = re.compile(r"\s+")


def clean_text(value: str | None) -> str:
    """Collapse whitespace and remove non-breaking spaces."""
    if not value:
        return ""
    text = str(value).replace("\u00a0", " ").replace("\u202f", " ")
    return _WHITESPACE_RE.sub(" ", text).strip()


def plural_ru(n: int, one: str, few: str, many: str) -> str:
    """Decline a Russian noun after a number, e.g. plural_ru(2, "тендер", "тендера", "тендеров")."""
    n = abs(int(n))
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not (12 <= n % 100 <= 14):
        return few
    return many


def normalize_text(value: str | None) -> str:
    """Lowercase text and unify common Russian characters for matching."""
    return clean_text(value).lower().replace("ё", "е")


def contains_any(text: str | None, keywords: tuple[str, ...] | list[str]) -> list[str]:
    """Return keywords that occur in the text (case/ё insensitive)."""
    haystack = normalize_text(text)
    hits: list[str] = []
    for keyword in keywords:
        needle = normalize_text(keyword)
        if needle and needle in haystack:
            hits.append(keyword)
    return hits


def parse_price(value: str | None) -> float | None:
    """Parse prices like '1 135 363.37 BYN' or '3 960,88 BYN'."""
    if not value:
        return None
    text = normalize_text(value)
    if text in {"-", "—", "–", "нет", "не указана", "не указано"}:
        return None
    text = text.replace("byn", " ")
    text = text.replace("бел. руб.", " ").replace("бел.руб.", " ")
    text = text.replace("руб.", " ").replace("руб", " ")
    text = re.sub(r"[^\d,.\-]", "", text)
    if not text:
        return None
    text = text.replace(",", ".")
    if text.count(".") > 1:
        parts = text.split(".")
        text = "".join(parts[:-1]) + "." + parts[-1]
    try:
        number = float(text)
    except ValueError:
        return None
    return number if number >= 0 else None


def format_price(value: float | None, raw: str = "") -> str:
    if value is None:
        return clean_text(raw) or "—"
    formatted = f"{value:,.2f}".replace(",", " ").replace(".", ",")
    return f"{formatted} BYN"


def parse_date(value: str | None) -> date | None:
    """Parse dd.mm.yyyy (the site format) or ISO yyyy-mm-dd."""
    text = clean_text(value)
    if not text:
        return None
    match = re.search(r"(\d{1,2})\.(\d{1,2})\.(\d{4})", text)
    if match:
        try:
            return date(int(match.group(3)), int(match.group(2)), int(match.group(1)))
        except ValueError:
            return None
    match = re.search(r"(\d{4})-(\d{2})-(\d{2})", text)
    if match:
        try:
            return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
        except ValueError:
            return None
    return None


def is_expired(deadline: str | None, today: date | None = None) -> bool:
    parsed = parse_date(deadline)
    if parsed is None:
        return False
    return parsed < (today or date.today())


def format_date_ru(value: date | None) -> str:
    return value.strftime("%d.%m.%Y") if value else ""


def format_deadline(value: str | None, today: date | None = None) -> str:
    """Keep the site's deadline text (including time) and mark today's deadline."""
    text = clean_text(value)
    if not text:
        return ""
    if "истекает сегодня" in text.lower():
        return text
    parsed = parse_date(text)
    if parsed is not None and parsed == (today or date.today()):
        return f"{text} — истекает сегодня"
    return text


def truncate(value: str | None, limit: int) -> str:
    text = clean_text(value)
    if limit <= 0 or len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"


# Телефоны на сайте записаны как "+375 29 704 64 75", "+375 17 360 79 00",
# "+375(29)123-45-67", "8 017 360 79 00", "8 029 704 64 75" ит.п.
_PHONE_RE = re.compile(r"(?:\+375|8\s?0(?:29|33|25|44|17|16|162))[\d\s()\-]{6,}(?:\d)")


def extract_phone(value: str | None) -> str:
    """Return the first phone number found in the text (normalized a bit)."""
    if not value:
        return ""
    match = _PHONE_RE.search(str(value))
    if not match:
        return ""
    phone = re.sub(r"[\s\-()]*(?<!\d)-(?!\d)", "", match.group(0)).strip()
    return re.sub(r"\s+", " ", phone).strip() or match.group(0).strip()


def format_contact(raw: str, limit: int = 220) -> str:
    """Format 'Контактные данные' into a short, useful string.

    Prefers the first 'Имя: телефон' line, falls back to a truncated raw text.
    """
    if not raw:
        return ""
    # Делим на строки ДО схлопывания пробелов, чтобы clean_text не склеил
    # переносы в одну линию.
    for line in str(raw).replace("\r", "\n").split("\n"):
        line = clean_text(line)
        if line and _PHONE_RE.search(line):
            return truncate(line, limit)
    return truncate(clean_text(raw), limit)


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")
