from __future__ import annotations

import argparse
import logging
import signal
import sys
from dataclasses import replace

from tender_bot import __version__
from tender_bot.ai.errors import LocalAIError
from tender_bot.config import Config
from tender_bot.db import Database
from tender_bot.deep.llm import DeepLLM
from tender_bot.deep.pipeline import DeepAnalyzer, DeepError
from tender_bot.deep.qwen import QwenLifecycle
from tender_bot.deep.worker import DeepWorker
from tender_bot.health import HealthMonitor, format_status
from tender_bot.lock import SingleInstanceLock, wait_for_lock
from tender_bot.logging_setup import setup_logging
from tender_bot.service import RunStats, TenderBotService, funnel_lines
from tender_bot.telegram import TelegramError, TelegramNotifier

log = logging.getLogger(__name__)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Бот мониторинга тендеров goszakupki.by с локальным анализом LLM.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="выполнить один цикл сбора и анализа")
    mode.add_argument("--daemon", action="store_true", help="работать постоянно по расписанию")
    mode.add_argument("--check", action="store_true", help="проверить конфигурацию, локальную модель, сайт и Telegram")
    mode.add_argument("--stats", action="store_true", help="показать статистику базы данных")
    mode.add_argument("--status", action="store_true", help="показать состояние циклов и heartbeat")
    mode.add_argument("--test-telegram", action="store_true", help="отправить тестовое сообщение в Telegram")
    mode.add_argument("--deep", action="store_true", help="глубокий финансовый и юридический разбор тендеров")
    mode.add_argument("--worker", action="store_true", help="локальный воркер кнопок Telegram (работает постоянно)")
    mode.add_argument("--worker-once", action="store_true", help="обработать одну задачу из очереди кнопок и выйти")

    parser.add_argument("--deep-id", action="append", default=[], metavar="ID", help="ID тендера для глубокого разбора (можно несколько)")
    parser.add_argument("--deep-pending", action="store_true", help="разобрать все подходящие тендеры без глубокого разбора")
    parser.add_argument("--deep-send", action="store_true", help="отправить результат глубокого разбора в ALERT")
    parser.add_argument("--deep-limit", type=int, default=0, help="ограничить число тендеров для --deep-pending")
    parser.add_argument("--deep-force-docs", action="store_true", help="скачать документы заново, не использовать кэш")
    parser.add_argument("--deep-allow-any-model", action="store_true", help="не проверять, что загружен Qwen")
    parser.add_argument("--deep-include-expired", action="store_true", help="включить просроченные тендеры")
    parser.add_argument("--deep-url", default=None, help="URL llama-server для глубокого разбора (например, http://127.0.0.1:8080)")
    parser.add_argument("--deep-no-autostart", action="store_true", help="не запускать Qwen автоматически для --deep")
    parser.add_argument("--deep-no-fetch-detail", action="store_true", help="не догружать карточку тендера перед разбором")
    parser.add_argument("--deep-no-cleanup", action="store_true", help="не удалять старые папки документов")

    parser.add_argument("--force", action="store_true", help="повторно анализировать уже обработанные тендеры")
    parser.add_argument("--repass", action="store_true", help="прогон ИИ без предфильтра (ручной контроль)")
    parser.add_argument("--alert", action="store_true", help="(совместно с --repass) отправить отчёт «упущенных» в тему ALERT")
    parser.add_argument("--no-telegram", action="store_true", help="не отправлять сообщения в Telegram в этом запуске")
    parser.add_argument("--skip-if-locked", action="store_true", help="если другой запуск уже идёт — штатно пропустить цикл (код 0); для плановых заданий")
    parser.add_argument("--limit", type=int, default=None, help="ограничить число тендеров для анализа ИИ")
    parser.add_argument("--days", type=int, default=None, help="переопределить LOOKBACK_DAYS")
    parser.add_argument("--open-report", action="store_true", help="открыть HTML-отчёт после завершения")
    parser.add_argument("--verbose", action="store_true", help="подробный вывод в консоль и лог")
    parser.add_argument("--version", action="store_true", help="показать версию и выйти")
    return parser


def _print_stats(stats: RunStats) -> None:
    print()
    print("=" * 64)
    print(f"Готово за {stats.duration_sec / 60:.1f} мин")
    if stats.skipped_reason:
        print(f"- Пропуск: {stats.skipped_reason}")
    for line in funnel_lines(stats):
        print(f"- {line}")
    if stats.report_paths is not None:
        print(f"Отчёт: {stats.report_paths.html}")
        print(f"Последний отчёт: {stats.report_paths.latest_html}")
    print("=" * 64)


def _run_stats(config: Config) -> int:
    db = Database(config.db_path)
    try:
        db.init()
        stats = db.get_stats()
        print(f"База данных: {config.db_path}")
        print(f"Всего тендеров: {stats['total']}")
        print(f"Проанализировано: {stats['analyzed']}")
        print(f"С высоким баллом (>= 6): {stats['high_score']}")
        print(f"Отправлено в Telegram: {stats['notified']}")
        print(f"Ошибок анализа: {stats['errors']}")
        print(f"Последний анализ: {stats['last_analyzed_at'] or '—'}")
        print(
            "Глубокие разборы: "
            f"{stats.get('deep_ok', 0)} из {stats.get('deep_total', 0)}"
            f", ошибок {stats.get('deep_errors', 0)}"
        )
        print(
            "Очередь глубоких разборов: "
            f"{stats.get('deep_queued', 0)} в ожидании, "
            f"{stats.get('deep_running', 0)} выполняется"
        )
        return 0
    finally:
        db.close()


def _run_status(config: Config) -> int:
    db = Database(config.db_path)
    try:
        db.init()
        health = HealthMonitor(db, config, None)
        status = health.status()
        status_path = health.write_status(config.data_dir / "status.json")
        print(format_status(status, config, status_path))
        return 0
    finally:
        db.close()


def _run_test_telegram(config: Config) -> int:
    if not config.telegram_enabled:
        print("Telegram отключен в config.env (TELEGRAM_ENABLED=false).")
        return 1
    if not config.telegram_bot_token or not config.telegram_chat_id:
        print("Не заданы TELEGRAM_BOT_TOKEN и/или TELEGRAM_CHAT_ID в config.env.")
        return 1
    notifier = TelegramNotifier(config.telegram_bot_token, config.telegram_chat_id)
    try:
        me = notifier.get_me()
        username = me.get("username") or me.get("first_name") or "bot"
        print(f"Подключение к Telegram: OK (@{username})")
        thread = config.telegram_alert_thread_id or 0
        if thread > 0:
            print(f"Тестовое сообщение уйдёт в тему ALERT (thread_id={thread}).")
            notifier.send_message(
                "✅ Тест: бот <b>tender_bot</b> подключен и готов отправлять тендеры.",
                message_thread_id=thread,
            )
        else:
            notifier.send_message(
                "✅ Тест: бот <b>tender_bot</b> подключен и готов отправлять тендеры."
            )
        print("Тестовое сообщение отправлено.")
        return 0
    except TelegramError as exc:
        print(f"Ошибка Telegram: {exc}")
        return 1
    finally:
        notifier.close()


def _run_check(config: Config) -> int:
    try:
        service = TenderBotService(config)
    except (FileNotFoundError, ValueError) as exc:
        print(f"Ошибка конфигурации: {exc}")
        return 1
    try:
        return 0 if service.check() else 1
    finally:
        service.close()


def _run_service(config: Config, args: argparse.Namespace) -> int:
    config.data_dir.mkdir(parents=True, exist_ok=True)
    lock = SingleInstanceLock(config.data_dir / "bot.lock")
    if not lock.acquire():
        pid = lock.holder_pid() or "?"
        if args.skip_if_locked:
            # Плановый запуск (Планировщик Windows) штатно пропускается,
            # если бот уже работает: это не сбой, алерт не нужен.
            log.info("Пропуск цикла: другой запуск уже идёт (PID %s)", pid)
            print(f"Пропуск цикла: другой запуск уже идёт (PID {pid}).")
            return 0
        print(f"Бот уже запущен (PID {pid}). Дождитесь завершения или закройте другой процесс.")
        return 2

    service: TenderBotService | None = None

    def handle_signal(signum, frame):
        log.info("Получен сигнал %s, завершаю работу", signum)
        if service is not None:
            service.stop()

    for signal_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, signal_name, None)
        if sig is None:
            continue
        try:
            signal.signal(sig, handle_signal)
        except (ValueError, OSError):
            pass

    try:
        try:
            service = TenderBotService(config)
        except (FileNotFoundError, ValueError) as exc:
            print(f"Ошибка конфигурации: {exc}")
            return 1
        if args.daemon:
            service.run_forever()
            return 0
        stats = service.run_once(
            force=args.force,
            no_telegram=args.no_telegram,
            limit=args.limit,
            open_report_after=args.open_report,
        )
        _print_stats(stats)
        return 0
    except KeyboardInterrupt:
        print("\nОстановлено пользователем.")
        return 0
    except Exception:
        log.exception("Критическая ошибка")
        return 1
    finally:
        if service is not None:
            service.close()
        lock.release()


def _run_worker(config: Config, args: argparse.Namespace) -> int:
    if not config.telegram_enabled:
        print("Telegram отключён в config.env (TELEGRAM_ENABLED=false).")
        return 1
    if not config.telegram_bot_token or not config.telegram_chat_id:
        print("Не заданы TELEGRAM_BOT_TOKEN и/или TELEGRAM_CHAT_ID.")
        return 1
    config.data_dir.mkdir(parents=True, exist_ok=True)
    lock = SingleInstanceLock(config.data_dir / "worker.lock")
    if not lock.acquire():
        pid = lock.holder_pid() or "?"
        print(f"Воркер уже запущен (PID {pid}).")
        return 0 if args.worker_once else 2

    worker: DeepWorker | None = None
    try:
        worker = DeepWorker(config)
        if args.worker_once:
            processed = worker.run_once()
            if processed:
                print("Обработана одна задача из очереди.")
            else:
                print("Очередь глубоких разборов пуста.")
            return 0
        worker.run_forever()
        return 0
    except (DeepError, LocalAIError, TelegramError) as exc:
        print(f"Ошибка воркера: {exc}")
        return 1
    except Exception:
        log.exception("Критическая ошибка воркера")
        return 1
    finally:
        if worker is not None:
            worker.close()
        lock.release()


def _build_deep_llm(config: Config, args: argparse.Namespace) -> DeepLLM:
    return DeepLLM(
        config,
        url=args.deep_url,
        allow_any_model=args.deep_allow_any_model,
    )


def _run_deep(config: Config, args: argparse.Namespace) -> int:
    if args.deep_send:
        if not config.telegram_enabled:
            print("Telegram отключён в config.env (TELEGRAM_ENABLED=false).")
            return 1
        if not config.telegram_bot_token or not config.telegram_chat_id:
            print("Не заданы TELEGRAM_BOT_TOKEN и/или TELEGRAM_CHAT_ID.")
            return 1
        if not (config.deep_alert_thread_id or config.telegram_alert_thread_id):
            print("Не задан thread_id для ALERT (DEEP_ALERT_THREAD_ID / TELEGRAM_ALERT_THREAD_ID).")
            return 1

    ids: list[str] = []
    for value in args.deep_id or []:
        ids.extend(part.strip() for part in str(value).split(",") if part.strip())
    if not ids and not args.deep_pending:
        args.deep_pending = True

    config.data_dir.mkdir(parents=True, exist_ok=True)

    # The shared AI lock is taken first, then the deep-only lock. The regular
    # cycle uses the same ai.lock, so a deep run never overlaps with it.
    ai_lock = SingleInstanceLock(config.data_dir / "ai.lock")
    last_wait_log = {"at": 0.0}

    def on_ai_wait(waited: float) -> None:
        if waited - last_wait_log["at"] >= 60:
            last_wait_log["at"] = waited
            print(f"ИИ занят, жду освобождения ({waited / 60:.0f} мин)...")

    if not wait_for_lock(
        ai_lock,
        timeout=config.ai_lock_wait_seconds,
        interval=config.ai_lock_poll_seconds,
        on_wait=on_ai_wait,
    ):
        print(
            "ИИ занят общим анализом дольше "
            f"{config.ai_lock_wait_seconds / 60:.0f} мин. Попробуйте позже."
        )
        return 2

    lock = SingleInstanceLock(config.data_dir / "deep.lock")
    if not lock.acquire():
        ai_lock.release()
        print(f"Глубокий разбор уже идёт (PID {lock.holder_pid() or '?'}).")
        return 2

    qwen = QwenLifecycle(
        config,
        url=args.deep_url,
        allow_autostart=(
            not args.deep_no_autostart and args.deep_url is None
        ),
    )
    qwen_started = False

    db = Database(config.db_path)
    notifier = (
        TelegramNotifier(config.telegram_bot_token, config.telegram_chat_id)
        if args.deep_send
        else None
    )
    analyzer: DeepAnalyzer | None = None
    try:
        db.init()
        qwen_started = qwen.ensure_running()
        llm = _build_deep_llm(config, args)
        analyzer = DeepAnalyzer(
            config,
            db,
            llm=llm,
            notifier=notifier,
            fetch_detail=not args.deep_no_fetch_detail,
        )
        models = analyzer.check()
        print(f"Модель глубокого анализа: {', '.join(models)}")
        if not args.deep_no_cleanup:
            removed = analyzer.cleanup()
            if removed:
                print(f"Удалено старых папок документов: {removed}")
        results = []
        if ids:
            for external_id in ids:
                print(f"\nРазбираю {external_id}...")
                results.append(
                    analyzer.analyze(
                        external_id,
                        refresh_docs=args.deep_force_docs,
                        send=args.deep_send,
                        include_expired=args.deep_include_expired,
                    )
                )
        else:
            results = analyzer.run_pending(
                limit=args.deep_limit,
                include_expired=args.deep_include_expired,
                send=args.deep_send,
                refresh_docs=args.deep_force_docs,
            )
        if not results:
            print("Нет подходящих тендеров для глубокого разбора.")
            return 0
        print("\n" + "=" * 64)
        for result in results:
            final = result.data.get("final") if isinstance(result.data.get("final"), dict) else {}
            finance = result.data.get("finance") if isinstance(result.data.get("finance"), dict) else {}
            verdict = final.get("verdict") or "unknown"
            margin = finance.get("margin_byn")
            cost = finance.get("cost_total_byn")
            line = f"- {result.tender.external_id}: {verdict}"
            if cost is not None:
                line += f", себестоимость {cost:.2f} BYN"
            if margin is not None:
                line += f", маржа {margin:+.2f} BYN"
            if result.sent:
                line += " [отправлено в ALERT]"
            if result.error:
                line += f" [ошибка: {result.error[:120]}]"
            print(line)
            if result.paths is not None:
                print(f"  отчёт: {result.paths.html}")
        errors = sum(1 for result in results if result.error)
        print("=" * 64)
        return 1 if errors == len(results) else 0
    except (DeepError, LocalAIError, TelegramError) as exc:
        print(f"Ошибка глубокого разбора: {exc}")
        return 1
    except Exception:
        log.exception("Критическая ошибка глубокого разбора")
        return 1
    finally:
        if analyzer is not None:
            analyzer.close()
        if notifier is not None:
            notifier.close()
        if qwen_started:
            qwen.stop()
        db.close()
        lock.release()
        ai_lock.release()


def _main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.version:
        print(f"tender_bot {__version__}")
        return 0

    if not any(
        [
            args.once,
            args.daemon,
            args.check,
            args.stats,
            args.status,
            args.test_telegram,
            args.deep,
            args.worker,
            args.worker_once,
        ]
    ):
        args.once = True

    if args.limit is not None and args.limit < 1:
        parser.error("--limit должен быть >= 1")
    if args.days is not None and args.days < 0:
        parser.error("--days должен быть >= 0")
    if args.deep_limit < 0:
        parser.error("--deep-limit должен быть >= 0")

    config = Config.load()
    if args.days is not None:
        config = replace(config, lookback_days=args.days)

    setup_logging(config.logs_dir, config.log_retention_days, verbose=args.verbose)
    log.info("tender_bot %s", __version__)

    if args.stats:
        return _run_stats(config)
    if args.status:
        return _run_status(config)
    if args.test_telegram:
        return _run_test_telegram(config)
    if args.check:
        return _run_check(config)
    if args.worker or args.worker_once:
        return _run_worker(config, args)
    if args.deep:
        return _run_deep(config, args)
    if args.repass:
        from tender_bot.lock import SingleInstanceLock

        config.data_dir.mkdir(parents=True, exist_ok=True)
        lock = SingleInstanceLock(config.data_dir / "bot.lock")
        if not lock.acquire():
            print(f"Бот уже запущен (PID {lock.holder_pid() or '?'}). Дождитесь завершения.")
            return 2
        service: TenderBotService | None = None
        try:
            service = TenderBotService(config)
            analyzed, missed = service.repass_no_prefilter(
                alert_to_telegram=args.alert, limit=args.limit
            )
            print(f"\nПрогон без предфильтра: {analyzed} проанализировано, "
                  f"упущенных с баллом >= {config.ai_min_score}: {len(missed)}.")
            return 0
        except Exception:
            log.exception("Критическая ошибка в прогоне --repass")
            return 1
        finally:
            if service is not None:
                service.close()
            lock.release()
    return _run_service(config, args)


def main(argv: list[str] | None = None) -> int:
    try:
        return _main(argv)
    except KeyboardInterrupt:
        print("\nОстановлено пользователем.")
        return 130
    except SystemExit:
        raise
    except Exception:
        logging.getLogger(__name__).exception("Необработанная ошибка верхнего уровня")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
