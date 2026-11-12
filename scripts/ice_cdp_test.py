"""Experiment: fetch icetrade results in a headless Edge with extension cookies.

Shows whether a real (headless) browser + the icetrade session cookies can pull
the auction search results (POST /search/auctions) despite the WAF.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import websocket  # noqa: E402

from tender_bot.sources.ice_cookie_bridge import (  # noqa: E402
    CookieBridge,
    apply_cookies,
    cookies_file_path,
    save_cookies,
)

EDGE = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
PORT = 9341

FIELDS = {
    "search_text": "", "search": "Найти",
    "zakup_type[1]": "1", "zakup_type[2]": "1",
    "auc_num": "", "okrb": "", "company_title": "", "establishment": "0",
    "created_from": "", "created_to": "",
    "request_end_from": "", "request_end_to": "",
    "t[Trade]": "1", "t[eTrade]": "1", "t[Request]": "1", "t[singleSource]": "1",
    "t[Auction]": "1", "t[Other]": "1", "t[contractingTrades]": "1",
    "t[negotiations]": "1", "t[Limited]": "1", "t[twoStageFirst]": "1",
    "t[twoStageSecond]": "1", "t[Marketing]": "1", "t[MarketingForPrice]": "1",
    "r[1]": "1", "r[2]": "2", "r[7]": "7", "r[3]": "3", "r[4]": "4",
    "r[6]": "6", "r[5]": "5",
    "sort": "num:desc", "onPage": "20", "page": "1",
}


class Cdp:
    def __init__(self, ws_url):
        self.ws = websocket.create_connection(ws_url, timeout=40)
        self._id = 0

    def send(self, method, params=None):
        self._id += 1
        self.ws.send(json.dumps({"id": self._id, "method": method, "params": params or {}}))
        while True:
            msg = json.loads(self.ws.recv())
            if msg.get("id") == self._id:
                if "error" in msg:
                    raise RuntimeError(msg["error"])
                return msg.get("result", {})

    def close(self):
        try:
            self.ws.close()
        except Exception:
            pass


def target_ws_url():
    for _ in range(40):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/json/version", timeout=3) as r:
                pass
            targets = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{PORT}/json/list", timeout=3).read())
            for t in targets:
                if t.get("type") == "page":
                    return t["webSocketDebuggerUrl"]
        except Exception:
            pass
        time.sleep(1)
    raise RuntimeError("headless Edge debug endpoint not available")


def main() -> int:
    bridge = CookieBridge(port=9339)
    bridge.start()
    cookies = bridge.wait_for_cookies(160.0)
    bridge.stop()
    if not cookies:
        print("TIMEOUT: cookies icetrade не получены")
        return 1
    save_cookies(cookies, cookies_file_path(ROOT / "data"))
    print(f"cookies: {len(cookies)}")

    profile = Path(tempfile.mkdtemp(prefix="ice-headless-"))
    proc = subprocess.Popen(
        [EDGE, "--headless=new", "--disable-gpu", "--no-first-run",
         "--disable-blink-features=AutomationControlled",
         f"--remote-debugging-port={PORT}", f"--user-data-dir={profile}",
         "about:blank"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        ws_url = target_ws_url()
        cdp = Cdp(ws_url)
        cdp.send("Network.enable")
        cdp.send("Runtime.enable")
        # inject icetrade cookies into the headless profile
        cookie_objs = [
            {"name": c["name"], "value": c["value"],
             "domain": c.get("domain", "icetrade.by"),
             "path": c.get("path", "/"),
             "secure": bool(c.get("secure")),
             "httpOnly": bool(c.get("httpOnly"))}
            for c in cookies
        ]
        cdp.send("Network.setCookies", {"cookies": cookie_objs})

        url = "https://icetrade.by/search/auctions"
        cdp.send("Page.enable")
        cdp.send("Page.navigate", {"url": url})
        time.sleep(7)

        js = (
            "fetch('/search/auctions',{method:'POST',headers:{'Content-Type':"
            "'application/x-www-form-urlencoded;charset=UTF-8'},"
            "body:new URLSearchParams(" + json.dumps(FIELDS, ensure_ascii=False) +
            ").toString(),credentials:'include'}).then(r=>r.text())"
        )
        res = cdp.send("Runtime.evaluate", {"expression": js, "awaitPromise": True, "returnByValue": True})
        text = (res.get("result") or {}).get("value") or ""
        print("fetch len:", len(text))
        sys.stdout.flush()
        if not text:
            print("no text from fetch; exception:", (res.get("exceptionDetails") or {}).get("text"))
            return 2
        Path(ROOT / "data" / "ic_cdp_results.html").write_text(text, encoding="utf-8")
        import re
        links = sorted(set(re.findall(r"/auction/view/(\d+)", text)))
        print("auction links:", len(links))
        for a in links[:10]:
            print("  ", a)
        cdp.close()
    finally:
        proc.terminate()
    return 0 if text else 3


if __name__ == "__main__":
    raise SystemExit(main())