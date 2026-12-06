"""Proposal protocols: who has already bid and at what price.

goszakupki.by publishes a protocol per lot once the submission window closes:
``/{kind}/wprotocol/{id}?lot_id=N`` (kind is ``request``, ``auction``,
``single-source``...). While the procedure is still open the page does not
exist (404), which simply means "no bids to show yet".
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta
from urllib.parse import urljoin, urlparse

from .db import Database
from .http import HttpClient, HttpError
from .textutils import now_iso

log = logging.getLogger(__name__)

# Protocols change only when a new protocol is published; re-reading every
# tender on every digest would be pointless traffic.
CACHE_HOURS = 6

_MONEY = r"([\d\s\u00a0.,]+)\s*BYN"
# Each participant of a single-source procedure is listed twice: once in the
# consideration block and once in the results block.
_SINGLE_BLOCK = re.compile(r"\b\d+\s+Наименование\s*\(")


def _to_float(text: str) -> float | None:
    cleaned = (
        text.replace("\u00a0", " ")
        .replace(" ", "")
        .replace(",", ".")
        .strip(".")
    )
    try:
        return float(cleaned)
    except ValueError:
        return None


def _url_lot_id(url: str, default: int = 1) -> int:
    match = re.search(r"[?&]lot_id=(\d+)", url or "")
    return int(match.group(1)) if match else default


def protocol_url(url: str, lot_id: int = 1) -> str:
    """Build a fallback protocol URL when the view page has no direct link.

    Auctions publish bids at ``/auction/bprotocol/...``; requests at
    ``/request/wprotocol/...``. The real lot id is discovered from the view
    page when possible (multi-lot auctions often use ``lot_id=3``, not 1).
    """
    parsed = urlparse(url or "")
    parts = [part for part in parsed.path.strip("/").split("/") if part]
    if len(parts) >= 3 and parts[1] == "view":
        kind = parts[0]
        endpoint = "bprotocol" if kind == "auction" else "wprotocol"
        return (
            f"{parsed.scheme or 'https'}://{parsed.netloc}"
            f"/{kind}/{endpoint}/{parts[2]}?lot_id={lot_id}"
        )
    return ""


# The official protocol file lives on a different endpoint per procedure:
# open tender and request use ``get-win-protocol``, a single-source purchase
# uses ``get-ess-protocol``, and an auction serves its protocol as a printable
# page from ``download?c=bProtocol``. The ``download=1`` flag is what turns
# the JSON metadata answer into the actual document.
_FILE_ENDPOINTS = {
    "single-source": "get-ess-protocol",
    "auction": "download",
}


def protocol_file_url(url: str, lot_id: int = 1) -> str:
    """Direct link to the official protocol file (PDF/DOCX) of one lot."""
    parsed = urlparse(url or "")
    parts = [part for part in parsed.path.strip("/").split("/") if part]
    if len(parts) < 3 or parts[1] != "view":
        return ""
    kind, tender_id = parts[0], parts[2]
    base = f"{parsed.scheme or 'https'}://{parsed.netloc}"
    if kind == "auction":
        return f"{base}/auction/download/{tender_id}?c=bProtocol&lot_id={lot_id}"
    endpoint = _FILE_ENDPOINTS.get(kind, "get-win-protocol")
    return f"{base}/{kind}/{endpoint}/{tender_id}?lot_id={lot_id}&f=0&download=1"


def _empty_protocol() -> dict:
    return {
        "participants": None,
        "bids": [],
        "min_price_byn": None,
        "max_price_byn": None,
        "winner_price_byn": None,
        "winner_reg": "",
        "winner_name": "",
        "state": "",
    }


def _parse_competitive(text: str) -> dict:
    """Request/auction protocol: «Регистрационный номер» + «Ценовое предложение»."""
    participants: int | None = None
    count_match = re.search(r"от\s+(\d+)\s+участник", text)
    if count_match:
        participants = int(count_match.group(1))

    bids: list[dict] = []
    seen_bids: dict[str, dict] = {}
    for chunk in re.split(r"Регистрационный номер:\s*", text)[1:]:
        chunk = chunk[:1200]
        reg = chunk.split()[0].strip(".,;:") if chunk.split() else ""
        price = None
        price_match = re.search(
            r"(?:Ценовое предложение|Ставка|Цена предложения)\s*:\s*" + _MONEY,
            chunk,
        )
        if price_match:
            price = _to_float(price_match.group(1))
        decision = ""
        decision_match = re.search(
            r"(?:Решение закупающей организации \(организатора\)|Решение)\s*:\s*"
            r"([^\d:;]{0,60})",
            chunk,
        )
        if decision_match:
            decision = re.split(
                r"Результаты|Место:|Выбран победителем", decision_match.group(1)
            )[0].strip(" .,;")
        name = ""
        name_match = re.search(
            r"Наименование(?:\s*\([^)]*\))?\s*:\s*(.+?)"
            r"(?:\s+(?:Место нахождения|УНП|Ценовое предложение|Решение|"
            r"Дата и время подачи)\b|$)",
            chunk,
            re.S,
        )
        if name_match:
            name = re.sub(r"\s+", " ", name_match.group(1)).strip(" .,;")
        entry = {"reg": reg, "name": name, "price": price, "decision": decision}
        # The winner is listed a second time in the "результаты" block: keep
        # one row per registration number and only fill the gaps.
        if reg and reg in seen_bids:
            if seen_bids[reg]["price"] is None and price is not None:
                seen_bids[reg]["price"] = price
            if not seen_bids[reg]["decision"] and decision:
                seen_bids[reg]["decision"] = decision
            if not seen_bids[reg].get("name") and name:
                seen_bids[reg]["name"] = name
        elif reg:
            seen_bids[reg] = entry
            bids.append(entry)

    winner_price: float | None = None
    winner_match = re.search(r"(?:с ценой договора|Цена договора:)\s*" + _MONEY, text)
    if winner_match:
        winner_price = _to_float(winner_match.group(1))

    winner_reg = ""
    winner_reg_match = re.search(
        r"(?:Участником-победителем выбрать участника|Победитель)"
        r"[^0-9]{0,60}(\d{4,6})",
        text,
    )
    if winner_reg_match:
        winner_reg = winner_reg_match.group(1)
    elif winner_price is not None:
        for code, bid in seen_bids.items():
            if bid.get("price") == winner_price:
                winner_reg = code
                break
    winner_name = seen_bids.get(winner_reg, {}).get("name", "") if winner_reg else ""

    prices = [bid["price"] for bid in bids if bid["price"] is not None]
    if participants is None and bids:
        participants = len(bids)

    if winner_price is not None:
        state = "winner"
    elif bids:
        state = "no_winner"
    else:
        state = "empty"
    return {
        "participants": participants,
        "bids": bids,
        "min_price_byn": min(prices) if prices else None,
        "max_price_byn": max(prices) if prices else None,
        "winner_price_byn": winner_price,
        "winner_reg": winner_reg,
        "winner_name": winner_name,
        "state": state,
    }


def _parse_single_source(text: str) -> dict:
    """Процедура из одного источника: «Цена» и «Выбран поставщиком»."""
    results_at = text.find("Результаты рассмотрения документов")
    head = text[:results_at] if results_at >= 0 else text

    bids: list[dict] = []
    for block in _SINGLE_BLOCK.split(head)[1:]:
        price_match = re.search(r"Цена:\s*" + _MONEY, block)
        price = _to_float(price_match.group(1)) if price_match else None
        decision = ""
        decision_match = re.search(
            r"Решение заказчика \(организатора\):\s*"
            r"(не\s+соответствует|соответствует)",
            block,
        )
        if decision_match:
            decision = decision_match.group(1)
        name = ""
        clean_block = re.sub(r"^.*?\):\s*", "", block, count=1, flags=re.S).strip()
        name_match = re.match(
            r"(.+?)(?:\s+Место нахождения|\s+УНП|\s+Цена:|$)",
            clean_block,
            re.S,
        )
        if name_match:
            name = re.sub(r"\s+", " ", name_match.group(1)).strip(" .,;")
        if price is None and not decision:
            continue
        bids.append(
            {"reg": "", "name": name, "price": price, "decision": decision}
        )

    chosen = bool(
        re.search(
            r"Выбран поставщиком \(подрядчиком, исполнителем\):\s*Да", text
        )
    )
    winner_price: float | None = None
    if chosen:
        winner_match = re.search(
            r"Цена товара \(работы, услуги\):\s*" + _MONEY, text
        )
        if winner_match:
            winner_price = _to_float(winner_match.group(1))
    winner_name = ""
    if chosen:
        for bid in bids:
            if winner_price is not None and bid["price"] == winner_price:
                winner_name = bid.get("name", "")
                break
        if not winner_name and bids:
            winner_name = bids[0].get("name", "")

    prices = [bid["price"] for bid in bids if bid["price"] is not None]
    return {
        "participants": len(bids) or None,
        "bids": bids,
        "min_price_byn": min(prices) if prices else None,
        "max_price_byn": max(prices) if prices else None,
        "winner_price_byn": winner_price,
        "winner_reg": "",
        "winner_name": winner_name,
        "state": "winner" if chosen else ("no_winner" if bids else ""),
    }


def _parse_auction_table(html: str, text: str) -> dict:
    """Auction «Протокол торгов»: admitted table + «Ход торгов» price table."""
    rows = re.findall(r"<tr[^>]*>(.*?)</tr>", html or "", re.S | re.I)
    admitted: set[str] = set()
    best: dict[str, float] = {}
    names: dict[str, str] = {}
    for row in rows:
        cells = [
            re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", cell)).strip()
            for cell in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row, re.S | re.I)
        ]
        cells = [cell for cell in cells if cell]
        if len(cells) >= 3 and re.fullmatch(r"\d{4,6}", cells[0]):
            admitted.add(cells[0])
            if len(cells) >= 2 and cells[1]:
                names.setdefault(cells[0], cells[1])
        if len(cells) >= 4 and re.fullmatch(r"\d{4,6}", cells[2]):
            price = _to_float(cells[3])
            if price is not None:
                code = cells[2]
                if len(cells) >= 5 and cells[-1]:
                    names.setdefault(code, cells[-1])
                if code not in best or price < best[code]:
                    best[code] = price

    participants = len(admitted) or len(best) or None
    bids = [
        {
            "reg": code,
            "name": names.get(code, ""),
            "price": price,
            "decision": "ставка",
        }
        for code, price in sorted(best.items(), key=lambda item: item[1])
    ]
    prices = list(best.values())
    winner_price: float | None = None
    winner_match = re.search(
        r"(?:с ценой договора|Цена договора)[^0-9]{0,60}" + _MONEY,
        text,
    )
    if winner_match is None:
        winner_match = re.search(
            r"Победитель[^0-9]{0,60}\d{4,6}[^0-9]{0,80}" + _MONEY,
            text,
        )
    if winner_match:
        winner_price = _to_float(winner_match.group(1))

    winner_reg = ""
    winner_reg_match = re.search(
        r"(?:Участником-победителем выбрать участника|Победитель)"
        r"[^0-9]{0,60}(\d{4,6})",
        text,
    )
    if winner_reg_match:
        winner_reg = winner_reg_match.group(1)
    elif winner_price is not None:
        for code, price in best.items():
            if price == winner_price:
                winner_reg = code
                break
    winner_name = names.get(winner_reg, "") if winner_reg else ""

    if len(admitted) > len(best):
        participants = len(admitted)
    return {
        "participants": participants,
        "bids": bids,
        "min_price_byn": min(prices) if prices else None,
        "max_price_byn": max(prices) if prices else None,
        "winner_price_byn": winner_price,
        "winner_reg": winner_reg,
        "winner_name": winner_name,
        "state": "winner" if winner_price is not None else (
            "no_winner" if bids else "empty"
        ),
    }


def _parse_no_bids(text: str) -> dict:
    """Auction where participants registered but nobody made a bid."""
    codes = set(re.findall(r"\b\d{5}\b", text))
    # A year (2026) is four digits, so five-digit participant codes are safe.
    return {
        "participants": len(codes) or None,
        "bids": [],
        "min_price_byn": None,
        "max_price_byn": None,
        "winner_price_byn": None,
        "winner_reg": "",
        "winner_name": "",
        "state": "empty",
    }


def parse_protocol(html: str) -> dict:
    """Extract bids (prices and decisions) from a protocol page."""
    text = re.sub(r"<[^>]+>", " ", html)
    text = re.sub(r"\s+", " ", text).replace("\u00a0", " ")

    if "Файл не найден" in text:
        return _empty_protocol()
    if "Ход торгов" in text and "Ценовое предложение" in text:
        return _parse_auction_table(html, text)
    if "не сделано ни одной ставки" in text or "не сделал ставку" in text:
        return _parse_no_bids(text)
    if "Регистрационный номер:" in text:
        return _parse_competitive(text)
    if "Наименование (фамилия" in text and "Цена:" in text:
        return _parse_single_source(text)
    return _empty_protocol()


class ProtocolFetcher:
    """Refreshes protocols for the tenders of one digest pass."""

    def __init__(self, client: HttpClient, *, cache_hours: float = CACHE_HOURS):
        self.client = client
        self.cache_hours = cache_hours

    def _fresh(self, db: Database, tender, hours: float | None = None) -> bool:
        checked_at = db.proposals_checked_at_any(
            tender.source, tender.external_id
        )
        if not checked_at:
            return False
        try:
            moment = datetime.fromisoformat(checked_at)
        except ValueError:
            return False
        window = self.cache_hours if hours is None else hours
        return datetime.now() - moment < timedelta(hours=window)

    def _candidate_urls(self, tender) -> list[str]:
        """Protocol links from the tender page, then a kind-specific fallback."""
        fallback = protocol_url(tender.url)
        candidates = [fallback] if fallback else []
        try:
            view = self.client.get(tender.url)
        except Exception:  # noqa: BLE001 - fallback is enough
            return candidates
        links = re.findall(r'href="([^"]+)"', view.text or "")
        found: list[str] = []
        for link in links:
            low = link.lower()
            if not any(
                marker in low
                for marker in (
                    "bprotocol",
                    "wprotocol",
                    "cprotocol",
                    "no-bids-protocol",
                    "/protocol/",
                )
            ):
                continue
            if low.endswith(".pdf"):
                continue
            found.append(urljoin(tender.url, link.replace("&amp;", "&")))

        def rank(url: str) -> int:
            low = url.lower()
            if "bprotocol" in low:
                return 0
            if "wprotocol" in low:
                return 1
            if "cprotocol" in low:
                return 2
            if "no-bids-protocol" in low:
                return 3
            if "/protocol/" in low:
                return 4
            return 5

        ordered = sorted(set(found), key=rank)
        for url in candidates:
            if url not in ordered:
                ordered.append(url)
        return ordered

    def refresh(
        self, db: Database, tenders, *, cache_hours: float | None = None
    ) -> dict[str, int]:
        hours = self.cache_hours if cache_hours is None else cache_hours
        stats = {
            "checked": 0,
            "with_bids": 0,
            "pending": 0,
            "empty": 0,
            "skipped": 0,
            "errors": 0,
        }
        for tender in tenders:
            urls = self._candidate_urls(tender)
            if not urls:
                stats["skipped"] += 1
                continue
            if self._fresh(db, tender, hours):
                stats["skipped"] += 1
                continue

            grouped: dict[int, list[str]] = {}
            for url in urls:
                grouped.setdefault(_url_lot_id(url), []).append(url)
            parsed_lots: list[tuple[int, dict, str]] = []
            used_url = urls[0]
            had_error = False
            # Lot 1 first, then ascending. Every lot gets its own row.
            for lot in sorted(grouped, key=lambda value: (value != 1, value)):
                for url in grouped[lot]:
                    used_url = url
                    try:
                        response = self.client.get(url)
                    except HttpError as exc:
                        if exc.status_code in (404, 410):
                            continue
                        # 500 is a real server error: do not cache it.
                        stats["errors"] += 1
                        log.warning("Протокол %s: %s", url, exc)
                        had_error = True
                        break
                    except Exception as exc:  # noqa: BLE001 - one page must not stop the pass
                        stats["errors"] += 1
                        log.warning("Протокол %s: %s", url, exc)
                        had_error = True
                        break
                    text = response.text or ""
                    if "Файл не найден" in text:
                        continue
                    candidate = parse_protocol(text)
                    if candidate["state"] or candidate["bids"]:
                        parsed_lots.append((lot, candidate, url))
                        break
                    # An opening/admission protocol has no «Ход торгов»; keep
                    # looking for bprotocol/wprotocol before declaring "pending".

            if not parsed_lots:
                if had_error:
                    continue
                # 404, an empty file page, or only an admission protocol:
                # the bid protocol is not published yet.
                db.save_tender_proposals(
                    tender.source,
                    tender.external_id,
                    lot_id=_url_lot_id(used_url),
                    url=used_url,
                    state="pending",
                    checked_at=now_iso(),
                )
                stats["pending"] += 1
                stats["checked"] += 1
                continue

            has_bids = False
            for lot, parsed, url in parsed_lots:
                db.save_tender_proposals(
                    tender.source,
                    tender.external_id,
                    lot_id=lot,
                    url=url,
                    participants=parsed["participants"],
                    min_price_byn=parsed["min_price_byn"],
                    max_price_byn=parsed["max_price_byn"],
                    winner_price_byn=parsed["winner_price_byn"],
                    winner_reg=parsed.get("winner_reg", ""),
                    winner_name=parsed.get("winner_name", ""),
                    state=parsed["state"] or "empty",
                    bids=parsed["bids"],
                    checked_at=now_iso(),
                )
                if parsed["bids"]:
                    has_bids = True
            stats["checked"] += 1
            if has_bids:
                stats["with_bids"] += 1
            else:
                stats["empty"] += 1
        return stats
