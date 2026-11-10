from __future__ import annotations

import logging
import time
from typing import Any

import requests
from requests import Response
from requests.exceptions import ConnectionError as RequestsConnectionError
from requests.exceptions import SSLError, Timeout

log = logging.getLogger(__name__)

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


class HttpError(RuntimeError):
    def __init__(self, status_code: int, url: str, message: str = ""):
        self.status_code = status_code
        self.url = url
        text = f"HTTP {status_code} для {url}"
        if message:
            text += f": {message}"
        super().__init__(text)


def _inject_truststore() -> bool:
    try:
        import truststore

        truststore.inject_into_ssl()
        return True
    except Exception as exc:  # pragma: no cover - depends on local setup
        log.warning("truststore недоступен (%s), используется стандартная проверка TLS", exc)
        return False


def _retry_after(response: Response, default: float = 10.0) -> float:
    value = response.headers.get("Retry-After")
    if not value:
        return default
    try:
        return max(1.0, float(value))
    except (TypeError, ValueError):
        return default


class HttpClient:
    """HTTP client with retries, throttling and a session bootstrap for goszakupki.by."""

    def __init__(
        self,
        base_url: str,
        timeout: float = 40.0,
        retries: int = 3,
        delay: float = 1.0,
        user_agent: str = DEFAULT_USER_AGENT,
    ):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.retries = max(1, retries)
        self.delay = max(0.0, delay)
        self.user_agent = user_agent
        self._truststore_ok = _inject_truststore()
        self._verify = True
        self._session: requests.Session | None = None
        self._last_request = 0.0
        self._bootstrapped = False
        self._new_session()

    def _new_session(self) -> None:
        if self._session is not None:
            self._session.close()
        self._session = requests.Session()
        self._session.headers.update(
            {
                "User-Agent": self.user_agent,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.5",
                "Connection": "keep-alive",
            }
        )
        self._bootstrapped = False

    def reset_session(self) -> None:
        log.info("Сброс HTTP-сессии и повторный вход на сайт")
        self._new_session()
        self.bootstrap()

    def _throttle(self) -> None:
        now = time.monotonic()
        wait = self.delay - (now - self._last_request)
        if wait > 0:
            time.sleep(wait)
        self._last_request = time.monotonic()

    def _raw_get(
        self,
        url: str,
        params: dict[str, Any] | None = None,
        allow_redirects: bool = True,
    ) -> Response:
        assert self._session is not None
        self._throttle()
        return self._session.get(
            url,
            params=params,
            timeout=self.timeout,
            verify=self._verify,
            allow_redirects=allow_redirects,
        )

    def bootstrap(self) -> None:
        if self._bootstrapped:
            return
        url = self.base_url + "/"
        log.debug("bootstrap: GET %s", url)
        response = self._raw_get(url)
        if response.status_code >= 400:
            raise HttpError(response.status_code, url, "не удалось открыть главную страницу")
        self._bootstrapped = True
        log.debug("bootstrap: cookies=%s", list(self._session.cookies.keys()) if self._session else [])

    def get(
        self,
        path_or_url: str,
        params: dict[str, Any] | None = None,
        allow_redirects: bool = True,
    ) -> Response:
        url = path_or_url if path_or_url.startswith("http") else self.base_url + path_or_url
        if not self._bootstrapped and url != self.base_url + "/":
            self.bootstrap()

        last_error: Exception | None = None
        for attempt in range(1, self.retries + 1):
            try:
                response = self._raw_get(url, params=params, allow_redirects=allow_redirects)
                if response.status_code == 429:
                    wait = _retry_after(response)
                    log.warning("HTTP 429 от %s, пауза %.0f с", url, wait)
                    time.sleep(wait)
                    continue
                if response.status_code in (401, 403):
                    log.warning("HTTP %s от %s, сброс сессии", response.status_code, url)
                    self.reset_session()
                    continue
                if response.status_code >= 500:
                    last_error = HttpError(response.status_code, url)
                    log.warning(
                        "HTTP %s от %s, попытка %d/%d",
                        response.status_code,
                        url,
                        attempt,
                        self.retries,
                    )
                    time.sleep(min(30, 2**attempt))
                    continue
                if response.status_code >= 400:
                    raise HttpError(response.status_code, url)
                return response
            except SSLError as exc:
                last_error = exc
                if self._verify:
                    log.warning(
                        "Ошибка TLS (%s). Повторяю без проверки сертификата только для этого сайта.",
                        exc,
                    )
                    self._verify = False
                    try:
                        import urllib3

                        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
                    except Exception:
                        pass
                    continue
                log.warning("TLS-ошибка, попытка %d/%d: %s", attempt, self.retries, exc)
                time.sleep(min(30, 2**attempt))
            except (RequestsConnectionError, Timeout) as exc:
                last_error = exc
                log.warning("Сетевая ошибка (%s), попытка %d/%d", exc, attempt, self.retries)
                time.sleep(min(30, 2**attempt))

        raise HttpError(
            0,
            url,
            f"не удалось выполнить запрос после {self.retries} попыток: {last_error}",
        )

    def close(self) -> None:
        if self._session is not None:
            self._session.close()
            self._session = None
