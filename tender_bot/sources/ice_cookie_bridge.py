"""Local bridge that receives icetrade.by cookies pushed by the browser extension.

The Edge extension "ICETRADE Cookie Courier" sends the icetrade.by cookies to
http://127.0.0.1:9339/cookies once per minute. The bot starts this little HTTP
server for a short while during collection, waits for a fresh push, stores the
cookies to a file, and then uses them with ``requests``.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

log = logging.getLogger(__name__)

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 9339


def _read_body(handler: BaseHTTPRequestHandler) -> bytes:
    length = int(handler.headers.get("Content-Length") or 0)
    if length <= 0:
        return b""
    return handler.rfile.read(length)


class _Handler(BaseHTTPRequestHandler):
    bridge: "CookieBridge" = None  # type: ignore[assignment]

    def do_GET(self):  # noqa: N802
        path = self.path.split("?")[0]
        if path == "/need":
            body = json.dumps({"need": self.bridge.need}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ping")

    def do_POST(self):  # noqa: N802
        payload = _read_body(self)
        try:
            data = json.loads(payload.decode("utf-8", errors="replace")) if payload else {}
        except ValueError:
            data = {}
        path = self.path.split("?")[0]
        if path == "/cookies":
            self.bridge.accept(payload)
        elif path == "/need":
            self.bridge.set_need(int(data.get("need", 0)))
        elif path == "/pages":
            self.bridge.accept_page(data)
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")

    def do_DELETE(self):  # noqa: N802
        if self.path.split("?")[0] == "/need":
            self.bridge.set_need(0)
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args):  # noqa: N802
        return


class CookieBridge:
    """Short-lived HTTP listener that collects the extension's cookie pushes."""

    def __init__(self, host: str = DEFAULT_HOST, port: int = DEFAULT_PORT):
        self.host = host
        self.port = port
        self._lock = threading.Lock()
        self._cookies: list[dict] | None = None
        self._received_at: str = ""
        self._user_agent: str = ""
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._stopping = False
        self.need: int = 0
        self.pages: dict[int, str] = {}

    # -- server lifecycle ---------------------------------------------------
    def start(self) -> None:
        if self._server is not None:
            return
        handler = type("CookieHandler", (_Handler,), {"bridge": self})
        self._server = ThreadingHTTPServer((self.host, self.port), handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(
            target=self._server.serve_forever, daemon=True
        )
        self._thread.start()
        log.debug("CookieBridge слушает %s:%d", self.host, self.port)

    def stop(self) -> None:
        self._stopping = True
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        self._server = None
        self._thread = None

    def accept(self, raw_body: bytes) -> None:
        try:
            data = json.loads(raw_body.decode("utf-8", errors="replace"))
        except ValueError:
            return
        cookies = data.get("cookies")
        if not isinstance(cookies, list):
            return
        with self._lock:
            if self._cookies is None:
                self._cookies = cookies
                self._received_at = str(data.get("receivedAt", ""))
                self._user_agent = str(data.get("userAgent", "") or "")
                log.info(
                    "CookieBridge: получены куки icetrade (%d шт.)",
                    len(cookies),
                )

    def user_agent(self) -> str:
        with self._lock:
            return self._user_agent

    def set_need(self, value: int) -> None:
        with self._lock:
            self.need = 1 if value else 0
            if self.need:
                self.pages = {}
        log.debug("CookieBridge: need=%d", self.need)

    def accept_page(self, data: dict) -> None:
        page = int(data.get("page", 0))
        html = data.get("html")
        if not html or page <= 0:
            return
        with self._lock:
            self.pages[page] = html
            self.need = 0
        log.info("CookieBridge: получена страница icetrade №%d (%d б)", page, len(html))

    # -- accessors ----------------------------------------------------------
    def cookies(self) -> list[dict] | None:
        with self._lock:
            return self._cookies

    def wait_pages(self, timeout: float) -> dict[int, str]:
        deadline = time.monotonic() + max(0.0, timeout)
        while time.monotonic() < deadline:
            with self._lock:
                pages = dict(self.pages)
            if pages:
                return pages
            if self._stopping:
                return {}
            time.sleep(1.0)
        with self._lock:
            return dict(self.pages)

    def wait_for_cookies(self, timeout: float) -> list[dict] | None:
        deadline = time.monotonic() + max(0.0, timeout)
        while time.monotonic() < deadline:
            cookies = self.cookies()
            if cookies:
                return cookies
            if self._stopping:
                return None
            time.sleep(1.0)
        return self.cookies()


def cookies_file_path(data_dir: Path) -> Path:
    return data_dir / "icetrade_cookies.json"


def save_cookies(cookies: list[dict], path: Path) -> None:
    path.write_text(
        json.dumps(cookies, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    log.info("Куки icetrade сохранены: %s", path)


def load_cookies(path: Path) -> list[dict] | None:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return None
    return data if isinstance(data, list) else None


def apply_cookies(session, cookies: list[dict]) -> None:
    """Apply cookie dicts (from the extension) to a requests session."""
    from http.cookiejar import Cookie

    jar = session.cookies
    for c in cookies:
        jar.set_cookie(
            Cookie(
                version=0,
                name=c.get("name", ""),
                value=c.get("value", ""),
                port=None,
                port_specified=False,
                domain=c.get("domain") or "",
                domain_specified=bool(c.get("domain")),
                domain_initial_dot=bool(c.get("domain", "").startswith(".")),
                path=c.get("path") or "/",
                path_specified=bool(c.get("path")),
                secure=bool(c.get("secure")),
                expires=None,
                discard=bool(c.get("session")),
                comment=None,
                comment_url=None,
                rest={"HttpOnly": bool(c.get("httpOnly"))},
                rfc2109=False,
            )
        )