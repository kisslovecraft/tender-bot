"""Fetch the icetrade.by auction search page using the browser-extension cookies.

Useful to (a) test the cookie bridge and (b) capture a real listing HTML sample
for the parser. Usage:
    python scripts/ice_fetch_sample.py [--wait 90]
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import requests  # noqa: E402

from tender_bot.sources.ice_cookie_bridge import (  # noqa: E402
    CookieBridge,
    DEFAULT_PORT,
    apply_cookies,
    save_cookies,
    cookies_file_path,
)

LISTING_URL = "https://icetrade.by/search/auctions"

SEARCH_FIELDS = {
    "search_text": "",
    "search": "Найти",
    "zakup_type[1]": "1",
    "zakup_type[2]": "1",
    "auc_num": "",
    "okrb": "",
    "company_title": "",
    "establishment": "0",
    "created_from": "",
    "created_to": "",
    "request_end_from": "",
    "request_end_to": "",
    "t[Trade]": "1",
    "t[eTrade]": "1",
    "t[Request]": "1",
    "t[singleSource]": "1",
    "t[Auction]": "1",
    "t[Other]": "1",
    "t[contractingTrades]": "1",
    "t[negotiations]": "1",
    "t[Limited]": "1",
    "t[twoStageFirst]": "1",
    "t[twoStageSecond]": "1",
    "t[Marketing]": "1",
    "t[MarketingForPrice]": "1",
    "r[1]": "1",
    "r[2]": "2",
    "r[7]": "7",
    "r[3]": "3",
    "r[4]": "4",
    "r[6]": "6",
    "r[5]": "5",
    "sort": "num:desc",
    "onPage": "20",
    "page": "1",
}
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--wait", type=float, default=90.0)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--out", type=str, default="data/ic_listing_sample.html")
    args = parser.parse_args()

    bridge = CookieBridge(port=args.port)
    bridge.start()
    print(f"Ожидаю куки icetrade на 127.0.0.1:{args.port} до {args.wait:.0f} c ...")
    cookies = bridge.wait_for_cookies(args.wait)
    bridge.stop()

    if not cookies:
        print("TIMEOUT: куки icetrade не получены. Убедитесь, что расширение "
              "установлено и Edge открыт (куки icetrade есть).")
        return 1

    cookie_path = cookies_file_path(ROOT / "data")
    save_cookies(cookies, cookie_path)

    print(f"Получено кук: {len(cookies)}. POST поиска закупок ...")
    session = requests.Session()
    session.headers.update({"User-Agent": UA, "Accept-Language": "ru,en;q=0.9"})
    apply_cookies(session, cookies)

    try:
        r = session.post(LISTING_URL, data=SEARCH_FIELDS, timeout=45, verify=False)
    except requests.RequestException as exc:
        print("Ошибка запроса:", exc)
        return 2

    print("HTTP:", r.status_code, "| len:", len(r.text))
    title = r.text[r.text.find("<title>") + 7:r.text.find("</title>") + 8] if "<title>" in r.text else ""
    print("title:", title[:120])

    out = ROOT / args.out
    out.write_text(r.text, encoding="utf-8")
    print("Сохранено:", out)

    import re

    auction = re.findall(r"/auction/view/\d+", r.text)
    print("аукционных ссылок:", len(auction))
    print("уникальных номеров:", len(set(auction)))
    for a in sorted(set(auction))[:10]:
        print("   ", a)
    print("это страница-заглушка Verification:", "Verification" in r.text or "заблокирован" in r.text)
    return 0 if (r.status_code == 200 and len(auction) > 0) else 3


if __name__ == "__main__":
    raise SystemExit(main())