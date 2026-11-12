"""Fetch icetrade search pages via the browser extension /need handshake.

The extension (after reload) checks GET /need; when the bot sets need=1 it
fetches auction pages in the real browser and POSTs them to /pages.

Usage: python scripts/ice_fetch_test.py
Saves the first page to data/ic_page1.html for parser work.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tender_bot.sources.ice_cookie_bridge import CookieBridge  # noqa: E402

WAIT = 140.0


def main() -> int:
    bridge = CookieBridge(port=9339)
    bridge.start()
    print("Ставлю need=1 и жду страницы icetrade от расширения ...")
    bridge.set_need(1)
    pages = bridge.wait_pages(WAIT)
    bridge.stop()

    if not pages:
        print("TIMEOUT: расширение не прислало страницы. "
              "Убедитесь, что расширение перезагружено в Edge и он открыт.")
        return 1

    print("Получено страниц:", len(pages))
    total = 0
    for page in sorted(pages):
        html = pages[page]
        links = set(re.findall(r"/auction/view/(\d+)", html))
        total += len(links)
        if page == 1:
            (ROOT / "data" / "ic_page1.html").write_text(html, encoding="utf-8")
            print("Страница 1 сохранена в data/ic_page1.html, len=", len(html))
            print("  ссылок на аукционы:", len(links))
    print("уникальных аукционов по всем страницам:", total)
    return 0 if total else 2


if __name__ == "__main__":
    raise SystemExit(main())