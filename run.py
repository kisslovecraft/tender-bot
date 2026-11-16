from __future__ import annotations

import argparse
import logging
import signal
import sys
from dataclasses import replace

from tender_bot import __version__
from tender_bot.config import Config
from tender_bot.db import Database
from tender_bot.health import HealthMonitor, format_status
from tender_bot.lock import SingleInstanceLock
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
        [args.once, args.daemon, args.check, args.stats, args.status, args.test_telegram]
    ):
        args.once = True

    if args.limit is not None and args.limit < 1:
        parser.error("--limit должен быть >= 1")
    if args.days is not None and args.days < 0:
        parser.error("--days должен быть >= 0")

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
