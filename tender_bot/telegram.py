from __future__ import annotations

import html
import json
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


def _callback_data(prefix: str, source: str, external_id: str) -> str | None:
    value = f"{prefix}:{source}:{external_id}"
    # Telegram limits callback_data to 64 bytes.
    return value if len(value.encode("utf-8")) <= 64 else None


def deep_callback_data(source: str, external_id: str) -> str | None:
    return _callback_data("deep", source, external_id)


def deep_status_callback_data(source: str, external_id: str) -> str | None:
    return _callback_data("deep_status", source, external_id)


def deep_keyboard(source: str, external_id: str) -> dict | None:
    """Inline keyboard with the single deep-analysis button."""
    data = deep_callback_data(source, external_id)
    if data is None:
        return None
    return {
        "inline_keyboard": [[{"text": "🔎 Глубокий анализ", "callback_data": data}]]
    }


def progress_keyboard(
    source: str, external_id: str, text: str
) -> dict | None:
    """Replace the analysis button with a progress/status label.

    The button keeps a ``deep_status`` callback so a click reports the current
    stage without enqueueing the tender a second time.
    """
    data = deep_status_callback_data(source, external_id)
    if data is None:
        return None
    label = (text or "⏳ Анализ")[:64]
    return {"inline_keyboard": [[{"text": label, "callback_data": data}]]}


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

    def send_message(
        self,
        text: str,
        message_thread_id: int | None = None,
        reply_markup: dict | None = None,
    ) -> dict | None:
        payload: dict = {
            "chat_id": self.chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if message_thread_id:
            payload["message_thread_id"] = message_thread_id
        if reply_markup:
            payload["reply_markup"] = reply_markup
        result = self._call("/sendMessage", payload)
        return result if isinstance(result, dict) else None

    def send_document(
        self, path: Path, caption: str = "", message_thread_id: int | None = None
    ) -> dict | None:
        """Send a file (e.g. the HTML digest) with a short caption."""
        # Read once into memory: a retry must resend the same bytes instead of
        # an already exhausted file handle.
        content = path.read_bytes()
        if len(caption) > 1024:
            # Cut on a line boundary: a raw slice can split an HTML tag and
            # Telegram then rejects the whole caption.
            caption = caption[:1024].rsplit("\n", 1)[0]
        data: dict = {
            "chat_id": self.chat_id,
            "caption": caption,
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
        result = data.get("result")
        return result if isinstance(result, dict) else None

    def edit_message_document(
        self, message_id: int, path: Path, caption: str = ""
    ) -> dict | None:
        """Replace the document of a bot message in place (live digest).

        Telegram cannot edit a file's bytes; ``editMessageMedia`` uploads the
        new file into the same message, so the message stays where it was.
        """
        content = path.read_bytes()
        if len(caption) > 1024:
            caption = caption[:1024].rsplit("\n", 1)[0]
        media = {
            "type": "document",
            "media": "attach://file",
            "caption": caption,
            "parse_mode": "HTML",
        }
        data = {
            "chat_id": self.chat_id,
            "message_id": int(message_id),
            "media": json.dumps(media, ensure_ascii=False),
        }
        _, payload = self._post_file(
            "/editMessageMedia",
            files={"file": (path.name, content, "text/html")},
            data=data,
        )
        if not payload.get("ok"):
            raise TelegramError(
                str(payload.get("description", "не удалось обновить сообщение"))
            )
        result = payload.get("result")
        return result if isinstance(result, dict) else None

    def edit_message_caption(self, message_id: int, caption: str) -> dict | None:
        """Refresh the caption of a document message (live-digest heartbeat)."""
        if len(caption) > 1024:
            caption = caption[:1024].rsplit("\n", 1)[0]
        result = self._call(
            "/editMessageCaption",
            {
                "chat_id": self.chat_id,
                "message_id": int(message_id),
                "caption": caption,
                "parse_mode": "HTML",
            },
        )
        return result if isinstance(result, dict) else None

    def delete_message(self, message_id: int) -> bool:
        """Delete a bot message (fallback when it can no longer be edited)."""
        self._call(
            "/deleteMessage",
            {"chat_id": self.chat_id, "message_id": int(message_id)},
        )
        return True

    def _call(self, path: str, payload: dict) -> dict:
        """POST a Bot API method; return ``result`` or raise TelegramError."""
        last_error = ""
        for attempt in range(1, 4):
            try:
                response = self.session.post(
                    self.base_url + path,
                    json=payload,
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
                log.warning("Telegram отклонил %s: %s", path, last_error)
                if response.status_code >= 500:
                    time.sleep(min(5, attempt * 2))
                    continue
                raise TelegramError(last_error)

            result = data.get("result")
            return result if isinstance(result, dict) else {}

        raise TelegramError(last_error or "не удалось выполнить запрос Telegram")

    def get_updates(
        self,
        offset: int | None = None,
        timeout: int = 25,
        allowed_updates: list[str] | None = None,
    ) -> list[dict]:
        """Long-poll ``getUpdates`` (used by the local button worker)."""
        params: dict = {"timeout": max(0, int(timeout))}
        if offset is not None:
            params["offset"] = int(offset)
        if allowed_updates is not None:
            # Telegram expects a JSON-serialized array here. Passing a Python
            # list makes requests emit repeated keys, and Telegram keeps only
            # the last one (e.g. "message"), silently dropping callbacks.
            params["allowed_updates"] = json.dumps(
                list(allowed_updates), ensure_ascii=False
            )
        try:
            response = self.session.get(
                self.base_url + "/getUpdates",
                params=params,
                timeout=self.timeout + max(0, int(timeout)),
            )
            data = response.json()
        except (requests.RequestException, ValueError) as exc:
            raise TelegramError(f"Telegram getUpdates: {exc}") from exc
        if not data.get("ok"):
            description = str(data.get("description", "неизвестная ошибка"))
            if response.status_code == 409 or "webhook" in description.lower():
                raise TelegramError(f"webhook активен: {description}")
            raise TelegramError(f"Telegram getUpdates: {description}")
        result = data.get("result")
        return [item for item in result if isinstance(item, dict)] if isinstance(result, list) else []

    def delete_webhook(self, drop_pending_updates: bool = False) -> None:
        self._call(
            "/deleteWebhook",
            {"drop_pending_updates": bool(drop_pending_updates)},
        )

    def answer_callback_query(
        self,
        callback_query_id: str,
        text: str = "",
        show_alert: bool = False,
    ) -> None:
        payload: dict = {"callback_query_id": str(callback_query_id)}
        if text:
            payload["text"] = text[:200]
        if show_alert:
            payload["show_alert"] = True
        try:
            self._call("/answerCallbackQuery", payload)
        except TelegramError as exc:
            log.warning("Telegram: не удалось ответить на callback: %s", exc)

    def edit_message_reply_markup(
        self,
        chat_id: str | int,
        message_id: int,
        reply_markup: dict | None = None,
    ) -> bool:
        payload: dict = {
            "chat_id": chat_id,
            "message_id": int(message_id),
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        try:
            self._call("/editMessageReplyMarkup", payload)
            return True
        except TelegramError as exc:
            if "not modified" in str(exc).lower():
                return False
            log.warning("Telegram: не удалось обновить кнопки: %s", exc)
            return False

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
                self.send_message(
                    text,
                    message_thread_id,
                    reply_markup=deep_keyboard(
                        result.tender.source, result.tender.external_id
                    ),
                )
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
