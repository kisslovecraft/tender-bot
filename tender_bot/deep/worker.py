from __future__ import annotations

import html
import logging
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

from ..config import Config
from ..db import Database
from ..lock import SingleInstanceLock, wait_for_lock
from ..telegram import (
    TelegramError,
    TelegramNotifier,
    deep_keyboard,
    progress_keyboard,
)
from ..textutils import truncate
from .pipeline import DeepAnalyzer, DeepError, DeepResult
from .qwen import QwenLifecycle

log = logging.getLogger(__name__)


@dataclass
class WorkerJob:
    id: int
    source: str
    external_id: str
    chat_id: str
    message_id: int
    thread_id: int
    created_at: str = ""

    @classmethod
    def from_row(cls, row: dict) -> "WorkerJob":
        return cls(
            id=int(row["id"]),
            source=str(row["source"]),
            external_id=str(row["external_id"]),
            chat_id=str(row.get("chat_id") or ""),
            message_id=int(row.get("message_id") or 0),
            thread_id=int(row.get("thread_id") or 0),
            created_at=str(row.get("created_at") or ""),
        )


class DeepWorker:
    """Local Telegram callback worker for button-triggered deep analysis.

    A poller thread owns ``getUpdates`` and answers clicks immediately (queue,
    duplicate, cooldown), while the main thread executes one queued job at a
    time. Both use the shared ``ai.lock`` so the regular analysis cycle and a
    deep job never use the GPU at the same time.
    """

    def __init__(
        self,
        config: Config,
        *,
        db: Database | None = None,
        notifier: Any | None = None,
        qwen: Any | None = None,
        analyzer_factory: Callable[[], DeepAnalyzer] | None = None,
    ):
        self.config = config
        self.db = db or Database(config.db_path)
        self.notifier = notifier or (
            TelegramNotifier(config.telegram_bot_token, config.telegram_chat_id)
            if config.telegram_enabled
            else None
        )
        self.qwen = qwen or QwenLifecycle(config)
        self.analyzer_factory = analyzer_factory or self._default_analyzer
        self._stop = threading.Event()
        self._poll_thread: threading.Thread | None = None
        self._recovered = False
        self._license_warned = False
        self._control_warned = False

    def _default_analyzer(self) -> DeepAnalyzer:
        return DeepAnalyzer(self.config, self.db, notifier=self.notifier)

    # -- lifecycle -----------------------------------------------------------
    def run_forever(self) -> None:
        if self.notifier is None:
            raise DeepError("Telegram не настроен: нет notifier")
        self.db.init()
        self._recover_once()
        self.db.cleanup_deep_state(retention_days=30)

        try:
            self.notifier.delete_webhook(drop_pending_updates=False)
        except TelegramError as exc:
            log.warning("Воркер: не удалось удалить webhook: %s", exc)

        offset = int(self.db.get_state("telegram_update_offset", "0") or 0)
        self._poll_thread = threading.Thread(
            target=self._poll_loop,
            args=(offset,),
            name="telegram-callbacks",
            daemon=True,
        )
        self._poll_thread.start()
        log.info("Воркер кнопок запущен (offset=%s)", offset)
        try:
            while not self._stop.is_set():
                if not self.run_once():
                    self._stop.wait(self.config.deep_worker_queue_interval)
        finally:
            self._stop.set()
            if self._poll_thread is not None:
                self._poll_thread.join(timeout=5)
            self.qwen.stop()
            log.info("Воркер кнопок остановлен")

    def _recover_once(self) -> None:
        if self._recovered:
            return
        self._recovered = True
        removed = self.db.recover_stale_deep_jobs(self.config.deep_job_stale_hours)
        if removed:
            log.warning("Воркер: помечено прерванных задач: %d", removed)

    def run_once(self) -> bool:
        """Claim and execute one pending job. Returns False if the queue is empty."""
        self.db.init()
        self._recover_once()
        from ..licensing import feature_allowed

        allowed, message = feature_allowed(self.config, "deep_review")
        if not allowed:
            # Keep the queue intact: after a valid key is installed the worker
            # picks the jobs up without a restart.
            if not self._license_warned:
                log.warning("Воркер: %s", message)
                self._license_warned = True
            return False
        self._license_warned = False

        from ..control import gate_action

        blocked, control_message = gate_action(self.config, "worker")
        if blocked:
            if not self._control_warned:
                log.warning("Воркер: %s", control_message)
                self._control_warned = True
            return False
        self._control_warned = False
        row = self.db.next_deep_job()
        if row is None:
            return False
        job = WorkerJob.from_row(row)
        if not self.db.claim_deep_job(job.id):
            return False
        log.info(
            "Воркер: задача %d — %s:%s, тема %s",
            job.id,
            job.source,
            job.external_id,
            job.thread_id or "общая",
        )
        self._process_job(job)
        return True

    def close(self) -> None:
        self._stop.set()
        self.qwen.stop()
        if self.notifier is not None:
            try:
                self.notifier.close()
            except Exception:  # noqa: BLE001 - best effort
                pass
        self.db.close()

    # -- job execution -------------------------------------------------------
    def _process_job(self, job: WorkerJob) -> None:
        ai_lock = SingleInstanceLock(self.config.data_dir / "ai.lock")
        deep_lock = SingleInstanceLock(self.config.data_dir / "deep.lock")
        ai_acquired = False
        deep_acquired = False
        qwen_started = False
        last_log = {"at": 0.0}

        def on_wait(waited: float) -> None:
            if waited - last_log["at"] >= 60:
                last_log["at"] = waited
                log.info(
                    "Воркер: жду освобождения ИИ %.0f мин (задача %s)",
                    waited / 60,
                    job.external_id,
                )

        try:
            if not wait_for_lock(
                ai_lock,
                timeout=self.config.deep_lock_wait_seconds,
                interval=self.config.ai_lock_poll_seconds,
                should_stop=self._stop.is_set,
                on_wait=on_wait,
            ):
                if self._stop.is_set():
                    self.db.requeue_deep_job(job.id)
                    self._restore_button(job)
                    log.info("Воркер: остановка, задача %d возвращена в очередь", job.id)
                    return
                self._fail(
                    job,
                    "не дождался освобождения ИИ: идёт общий анализ "
                    f"дольше {self.config.deep_lock_wait_seconds / 60:.0f} мин",
                )
                return
            ai_acquired = True

            if not wait_for_lock(
                deep_lock,
                timeout=60.0,
                interval=2.0,
                should_stop=self._stop.is_set,
            ):
                if self._stop.is_set():
                    self.db.requeue_deep_job(job.id)
                    self._restore_button(job)
                    return
                self._fail(job, "другой глубокий разбор не завершился за 60 сек")
                return
            deep_acquired = True

            def on_progress(percent: int, stage: str) -> None:
                self.db.update_deep_progress(job.id, percent, stage)
                self._set_progress_button(job, f"⏳ {percent}% · {stage}")
                log.info(
                    "Воркер: задача %d — %d%% %s", job.id, percent, stage
                )

            on_progress(1, "Подготовка")
            qwen_started = self.qwen.ensure_running()
            result = self._analyze(job, progress=on_progress)
            report_path = str(result.paths.html) if result.paths is not None else ""
            if result.error:
                self._finish(
                    job,
                    "error",
                    error=result.error,
                    verdict=result.verdict,
                    report_path=report_path,
                )
                self._set_progress_button(job, "❌ Ошибка")
            else:
                self._finish(
                    job,
                    "done",
                    verdict=result.verdict,
                    report_path=report_path,
                )
                self._set_progress_button(
                    job, f"✅ Готово · {result.verdict}"
                )
            log.info(
                "Воркер: задача %d завершена: %s (отчёт: %s)",
                job.id,
                result.verdict,
                report_path or "нет",
            )
        except Exception as exc:  # noqa: BLE001 - a bad job must not kill the worker
            log.exception("Воркер: задача %d не выполнена", job.id)
            self._fail(job, f"{type(exc).__name__}: {exc}")
        finally:
            if qwen_started:
                self.qwen.stop()
            if deep_acquired:
                deep_lock.release()
            if ai_acquired:
                ai_lock.release()

    def _set_progress_button(self, job: WorkerJob, text: str) -> None:
        if self.notifier is None or not job.message_id:
            return
        keyboard = progress_keyboard(job.source, job.external_id, text)
        if keyboard is None:
            return
        self.notifier.edit_message_reply_markup(
            job.chat_id, job.message_id, keyboard
        )

    def _restore_button(self, job: WorkerJob) -> None:
        if self.notifier is None or not job.message_id:
            return
        keyboard = deep_keyboard(job.source, job.external_id)
        if keyboard is None:
            return
        self.notifier.edit_message_reply_markup(
            job.chat_id, job.message_id, keyboard
        )

    def _analyze(
        self, job: WorkerJob, *, progress=None
    ) -> DeepResult:
        analyzer = self.analyzer_factory()
        try:
            analyzer.check()
            result = analyzer.analyze(
                job.external_id,
                source=job.source,
                send=False,
                include_expired=True,
                progress=progress,
            )
            analyzer.send(result, thread_id=job.thread_id)
            return result
        finally:
            analyzer.close()

    def _finish(
        self,
        job: WorkerJob,
        status: str,
        *,
        error: str = "",
        verdict: str = "",
        report_path: str = "",
    ) -> None:
        self.db.finish_deep_job(
            job.id,
            status,
            error=error,
            verdict=verdict,
            report_path=report_path,
        )

    def _fail(self, job: WorkerJob, error: str) -> None:
        error = truncate(str(error), 800)
        self.db.finish_deep_job(job.id, "error", error=error)
        if self.notifier is None or self._stop.is_set():
            return
        self._set_progress_button(job, "❌ Ошибка")
        text = (
            "❌ <b>Глубокий разбор не выполнен</b>\n"
            f"🆔 <b>{html.escape(job.external_id)}</b>\n"
            f"<code>{html.escape(error)}</code>"
        )
        try:
            self.notifier.send_message(
                text, message_thread_id=job.thread_id or None
            )
        except TelegramError as exc:
            log.warning("Воркер: не удалось сообщить об ошибке: %s", exc)

    # -- Telegram polling and callbacks -------------------------------------
    def _poll_loop(self, offset: int) -> None:
        db = Database(self.config.db_path)
        db.init()
        notifier = TelegramNotifier(
            self.config.telegram_bot_token, self.config.telegram_chat_id
        )
        log.info("Воркер: слушаю Telegram (offset=%s)", offset)
        try:
            while not self._stop.is_set():
                try:
                    updates = notifier.get_updates(
                        offset=offset,
                        timeout=self.config.deep_worker_poll_timeout,
                        allowed_updates=["callback_query"],
                    )
                except TelegramError as exc:
                    message = str(exc)
                    if "webhook" in message.lower() or "409" in message:
                        try:
                            notifier.delete_webhook(drop_pending_updates=False)
                        except TelegramError:
                            pass
                    log.warning("Воркер: getUpdates не удался: %s", exc)
                    self._stop.wait(5)
                    continue

                if updates:
                    log.info("Воркер: получено обновлений: %d", len(updates))
                for update in updates:
                    update_id = int(update.get("update_id") or 0)
                    if update_id:
                        offset = max(offset, update_id + 1)
                    try:
                        self._handle_update(db, notifier, update)
                    except Exception:  # noqa: BLE001 - keep polling
                        log.exception(
                            "Воркер: ошибка обработки update %s",
                            update.get("update_id"),
                        )
                    finally:
                        if update_id:
                            db.set_state(
                                "telegram_update_offset", str(offset)
                            )
        finally:
            notifier.close()
            db.close()

    def _handle_update(
        self,
        db: Database,
        notifier: TelegramNotifier,
        update: dict,
    ) -> None:
        callback = update.get("callback_query")
        if not isinstance(callback, dict):
            message = update.get("message")
            if isinstance(message, dict):
                chat = message.get("chat") if isinstance(message.get("chat"), dict) else {}
                log.info(
                    "Воркер: message chat=%s thread=%s text=%r",
                    chat.get("id"),
                    message.get("message_thread_id"),
                    str(message.get("text") or "")[:120],
                )
            return
        callback_id = str(callback.get("id") or "")
        data = str(callback.get("data") or "")
        message = callback.get("message") if isinstance(callback.get("message"), dict) else {}
        chat = message.get("chat") if isinstance(message.get("chat"), dict) else {}
        chat_id = str(chat.get("id") or "")
        log.info(
            "Воркер: callback %s data=%s chat=%s thread=%s",
            callback_id,
            data,
            chat_id,
            message.get("message_thread_id"),
        )

        if chat_id != str(self.config.telegram_chat_id):
            notifier.answer_callback_query(callback_id, "Недоступно")
            log.warning("Воркер: callback из чужого чата %s", chat_id)
            return

        if data.startswith("deep_status:"):
            self._answer_status(db, notifier, callback_id, data)
            return
        if not data.startswith("deep:"):
            notifier.answer_callback_query(callback_id, "Неизвестная команда")
            return

        parts = data.split(":", 2)
        if len(parts) != 3 or not parts[1] or not parts[2]:
            notifier.answer_callback_query(callback_id, "Некорректные данные кнопки")
            return
        _, source, external_id = parts

        message_date = int(message.get("date") or 0)
        max_age = self.config.deep_button_max_age_hours * 3600
        if max_age > 0 and message_date and time.time() - message_date > max_age:
            log.warning(
                "Воркер: кнопка %s устарела (%s ч)",
                external_id,
                self.config.deep_button_max_age_hours,
            )
            notifier.answer_callback_query(
                callback_id,
                "Кнопка устарела: глубокий разбор доступен "
                f"{self.config.deep_button_max_age_hours} ч после сообщения.",
            )
            return

        if db.get_tender(source, external_id) is None:
            log.warning("Воркер: тендер %s:%s не найден", source, external_id)
            notifier.answer_callback_query(
                callback_id, "Тендер не найден в базе — обновите список."
            )
            return

        message_id = int(message.get("message_id") or 0)
        thread_id = int(message.get("message_thread_id") or 0)
        status, job_id = db.enqueue_deep_callback(
            callback_id=callback_id,
            source=source,
            external_id=external_id,
            chat_id=chat_id,
            message_id=message_id,
            thread_id=thread_id,
            cooldown_minutes=self.config.deep_button_cooldown_minutes,
        )

        if status == "queued":
            notifier.answer_callback_query(
                callback_id, "✅ Принято: глубокий разбор поставлен в очередь."
            )
            if message_id:
                notifier.edit_message_reply_markup(
                    chat_id,
                    message_id,
                    progress_keyboard(source, external_id, "⏳ В очереди"),
                )
            log.info(
                "Воркер: %s:%s поставлен в очередь (job %s, тема %s)",
                source,
                external_id,
                job_id,
                thread_id or "общая",
            )
        elif status == "active":
            notifier.answer_callback_query(
                callback_id, "⏳ Этот тендер уже в очереди или разбирается."
            )
        elif status == "cooldown":
            notifier.answer_callback_query(
                callback_id,
                "🕒 Недавно уже был глубокий разбор. "
                f"Повторить можно через {self.config.deep_button_cooldown_minutes} мин.",
            )
        else:
            notifier.answer_callback_query(callback_id, "Уже принято.")

    def _answer_status(
        self,
        db: Database,
        notifier: TelegramNotifier,
        callback_id: str,
        data: str,
    ) -> None:
        parts = data.split(":", 2)
        if len(parts) != 3:
            notifier.answer_callback_query(callback_id, "Некорректные данные кнопки")
            return
        _, source, external_id = parts
        job = db.active_deep_job(source, external_id)
        if job is not None:
            if job["status"] == "pending":
                position = db.deep_queue_position(int(job["id"]))
                text = f"⏳ В очереди, позиция {position}."
            else:
                percent = int(job.get("progress") or 0)
                stage = str(job.get("stage") or "")
                if stage:
                    text = f"⚙️ {percent}% · {stage}"
                else:
                    text = (
                        f"⚙️ Выполняется с {job.get('started_at') or '…'}."
                    )
        else:
            last = db.latest_deep_job(source, external_id)
            if last is not None and last["status"] == "done":
                text = f"✅ Готово: {last.get('verdict') or 'без вердикта'}."
            elif last is not None and last["status"] == "error":
                text = "❌ Ошибка: " + truncate(
                    str(last.get("error") or "неизвестная"), 140
                )
            else:
                analysis = db.get_deep_analysis(source, external_id)
                if analysis is not None:
                    verdict = analysis.get("verdict") or "без вердикта"
                    text = f"✅ Последний разбор: {verdict}."
                else:
                    text = "Разбор ещё не запускался."
        notifier.answer_callback_query(callback_id, text)
