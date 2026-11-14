from __future__ import annotations

import html
import logging
import time
from pathlib import Path

import requests

from .models import TenderResult
from .textutils import format_deadline, truncate

log = logging.getLogger(__name__)


class TelegramError(RuntimeError):
    pass


def _escape(value: object) -> str:
    return html.escape(str(value or ""), quote=True)


class TelegramNotifier:
    def __init__(self, token: str, chat_id: str, timeout: float = 30.0):
        self.token = token
        self.chat_id = chat_id
        self.timeout = timeout
        self.base_url = f"https://api.telegram.org/bot{token}"
        self.session = requests.Session()

    def get_me(self) -> dict:
        try:
            response = self.session.get(self.base_url + "/getMe", timeout=self.timeout)
            data = response.json()
        except (requests.RequestException, ValueError) as exc:
            raise TelegramError(f"Telegram недоступен: {exc}") from exc
        if not data.get("ok"):
            raise TelegramError(f"Telegram getMe: {data.get('description', 'неизвестная ошибка')}")
        return data.get("result", {})

    def send_message(self, text: str, message_thread_id: int | None = None) -> None:
        payload: dict = {
            "chat_id": self.chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if message_thread_id:
            payload["message_thread_id"] = message_thread_id
        last_error = self._post_with_retry("/sendMessage", json=payload)
        if last_error:
            raise TelegramError(f"не удалось отправить сообщение: {last_error}")

    def send_document(
        self, path: Path, caption: str = "", message_thread_id: int | None = None
    ) -> None:
        """Send a file (e.g. the HTML digest) with a short caption."""
        # Read once into memory: a retry must resend the same bytes instead of
        # an already exhausted file handle.
        content = path.read_bytes()
        data: dict = {
            "chat_id": self.chat_id,
            "caption": caption[:1024],
            "parse_mode": "HTML",
        }
        if message_thread_id:
            data["message_thread_id"] = message_thread_id
        response, data = self._post_file(
            "/sendDocument",
            files={"document": (path.name, content, "text/html")},
            data=data,
        )
        if response.status_code == 429:
            retry_after = 5
            try:
                retry_after = int(data.get("parameters", {}).get("retry_after", 5))
            except (TypeError, ValueError):
                pass
            log.warning("Telegram 429 при отправке файла, пауза %d с", retry_after)
            time.sleep(max(1, retry_after))
            raise TelegramError("429")
        if not data.get("ok"):
            raise TelegramError(
                str(data.get("description", "неизвестная ошибка"))
            )

    def _post_with_retry(self, path: str, json: dict) -> str:
        """POST JSON with retries; returns empty string on success, else last error."""
        last_error = ""
        for attempt in range(1, 4):
            try:
                response = self.session.post(
                    self.base_url + path,
                    json=json,
                    timeout=self.timeout,
                )
                data = response.json()
            except (requests.RequestException, ValueError) as exc:
                last_error = str(exc)
                log.warning("Ошибка отправки в Telegram (попытка %d/3): %s", attempt, exc)
                time.sleep(min(5, attempt * 2))
                continue

            if response.status_code == 429:
                retry_after = 5
                try:
                    retry_after = int(data.get("parameters", {}).get("retry_after", 5))
                except (TypeError, ValueError):
                    pass
                log.warning("Telegram 429, пауза %d с", retry_after)
                time.sleep(max(1, retry_after))
                continue

            if not data.get("ok"):
                last_error = str(data.get("description", "неизвестная ошибка"))
                log.warning("Telegram отклонил сообщение: %s", last_error)
                if response.status_code >= 500:
                    time.sleep(min(5, attempt * 2))
                    continue
                break

            return ""

        return last_error

    def _post_file(
        self, path: str, *, files: dict, data: dict
    ) -> tuple[requests.Response, dict]:
        """POST multipart with retries; returns (response, json) on non-429."""
        for attempt in range(1, 4):
            try:
                response = self.session.post(
                    self.base_url + path,
                    data=data,
                    files=files,
                    timeout=self.timeout,
                )
                parsed = response.json()
                if response.status_code == 429:
                    retry_after = 5
                    try:
                        retry_after = int(
                            parsed.get("parameters", {}).get("retry_after", 5)
                        )
                    except (TypeError, ValueError):
                        pass
                    log.warning("Telegram 429, пауза %d с", retry_after)
                    time.sleep(max(1, retry_after))
                    continue
                return response, parsed
            except (requests.RequestException, ValueError, OSError) as exc:
                log.warning("Ошибка отправки файла (попытка %d/3): %s", attempt, exc)
                if attempt < 3:
                    time.sleep(min(5, attempt * 2))
        raise TelegramError("не удалось отправить файл")

    def _format_result(self, result: TenderResult) -> str:
        tender = result.tender
        analysis = result.analysis
        title = _escape(truncate(tender.title or tender.external_id, 180))
        url = _escape(tender.url)
        customer = _escape(truncate(tender.customer, 180))
        price = _escape(tender.display_price)
        deadline = _escape(format_deadline(tender.deadline))
        contact = _escape(truncate(tender.contact, 160))
        category = _escape(truncate(analysis.category, 100))
        reason = _escape(truncate(analysis.reason, 350))

        lines = [f'🎯 <b>{analysis.score}/10</b> — <a href="{url}">{title}</a>', ""]
        if customer:
            lines.append(f"🏢 <b>Заказчик:</b> {customer}")
        if contact:
            lines.append(f"📞 <b>Контакты:</b> {contact}")
        if price:
            lines.append(f"💰 <b>Цена:</b> {price}")
        if deadline:
            lines.append(f"⏳ <b>Срок:</b> {deadline}")
        if category:
            lines.append(f"📂 <b>Категория:</b> {category}")
        if reason:
            lines.append(f"💬 <b>Почему:</b> {reason}")
        lines.append(f'🔗 <a href="{url}">Открыть тендер</a>')
        return "\n".join(lines)

    def send_results(
        self, results: list[TenderResult], message_thread_id: int | None = None
    ) -> list[TenderResult]:
        sent: list[TenderResult] = []
        for result in results:
            try:
                text = self._format_result(result)
                if message_thread_id:
                    self.send_message(text, message_thread_id)
                else:
                    self.send_message(text)
                sent.append(result)
                log.info(
                    "Telegram: отправлен %s (%d/10%s) %s",
                    result.tender.external_id,
                    result.analysis.score,
                    f", тема {message_thread_id}" if message_thread_id else "",
                    result.tender.title[:80],
                )
            except TelegramError as exc:
                log.error(
                    "Telegram: не удалось отправить %s: %s",
                    result.tender.external_id,
                    exc,
                )
            time.sleep(0.7)
        return sent

    def close(self) -> None:
        self.session.close()
