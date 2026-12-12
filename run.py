from __future__ import annotations

import argparse
import re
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
    mode.add_argument(
        "--gate-dry-run",
        action="store_true",
        help="сухой прогон шлюза v2: показать, что прошло бы на разбор (ничего не меняет)",
    )
    mode.add_argument(
        "--collect",
        action="store_true",
        help="только собрать тендеры в базу, без ИИ (цикл v2)",
    )
    mode.add_argument(
        "--gate-sync",
        action="store_true",
        help="прогнать шлюз v2, сохранить решения и поставить прошедшие тендеры в очередь разбора",
    )
    mode.add_argument(
        "--review",
        action="store_true",
        help="разобрать очередь v2 (глубокий разбор) и записать вердикты",
    )
    mode.add_argument(
        "--digest",
        action="store_true",
        help="собрать дайджест разборов за период (HTML + сводка)",
    )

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
    parser.add_argument(
        "--gate-agent",
        action="store_true",
        help="(для --gate-dry-run/--gate-sync) решать спорную географию мини-агентом; нужна локальная модель",
    )
    parser.add_argument(
        "--review-limit",
        type=int,
        default=0,
        help="сколько тендеров разобрать за --review (0 — все из очереди)",
    )
    parser.add_argument(
        "--price-check",
        metavar="URL",
        default=None,
        help="проверить страницу поставщика: robots.txt и распознанные цены",
    )
    parser.add_argument(
        "--price-scan",
        action="store_true",
        help="обойти источники из config/price_sources.json и наполнить кэш цен",
    )
    parser.add_argument(
        "--search-check",
        metavar="QUERY",
        default=None,
        help="проверить Yandex Search API и поиск цен по запросу",
    )
    parser.add_argument(
        "--doctor",
        action="store_true",
        help="диагностика: железо, модели, конфиг, задачи и архив для поддержки",
    )
    parser.add_argument(
        "--update-check",
        action="store_true",
        help="проверить подписанный манифест обновлений (URL из UPDATE_URL)",
    )
    parser.add_argument(
        "--update",
        action="store_true",
        help="скачать, проверить и применить обновление",
    )
    parser.add_argument(
        "--update-auto",
        action="store_true",
        help="тихая проверка обновления перед запуском задачи (никогда не падает)",
    )
    parser.add_argument(
        "--update-url",
        metavar="URL",
        default=None,
        help="адрес version.json (по умолчанию UPDATE_URL)",
    )
    parser.add_argument(
        "--update-rollback",
        action="store_true",
        help="откатить исходники к последнему бэкапу перед обновлением",
    )
    parser.add_argument(
        "--gui",
        action="store_true",
        help="открыть графический мастер настройки",
    )
    parser.add_argument(
        "--control-check",
        action="store_true",
        help="проверить подписанный список приостановки",
    )
    parser.add_argument(
        "--license",
        action="store_true",
        help="показать статус лицензии и ID компьютера",
    )
    parser.add_argument(
        "--license-install",
        metavar="FILE",
        default=None,
        help="установить файл лицензии",
    )
    parser.add_argument(
        "--backup",
        action="store_true",
        help="резервная копия базы и конфигурации (архив в backups/)",
    )
    parser.add_argument(
        "--demo-digest",
        action="store_true",
        help="собрать демонстрационный дайджест на вымышленных тендерах",
    )
    parser.add_argument(
        "--backup-dir",
        metavar="DIR",
        default=None,
        help="куда положить резервную копию (по умолчанию backups/)",
    )
    parser.add_argument(
        "--digest-hours",
        type=int,
        default=24,
        help="за сколько часов собирать дайджест (по умолчанию 24)",
    )
    parser.add_argument(
        "--digest-send",
        action="store_true",
        help="отправить дайджест в Telegram (иначе только собрать файл)",
    )
    parser.add_argument(
        "--digest-thread",
        type=int,
        default=0,
        help="тема Telegram для дайджеста (0 — тема ALERT из конфига)",
    )
    parser.add_argument(
        "--no-protocols",
        action="store_true",
        help="не проверять протоколы заявок (офлайн-прогон файла)",
    )
    parser.add_argument(
        "--digest-topics",
        action="store_true",
        help="разложить дайджест по темам (ЖД / стройка / техника)",
    )
    parser.add_argument(
        "--digest-all",
        action="store_true",
        help="не фильтровать по темам: один файл со всем в ALERT",
    )
    parser.add_argument(
        "--digest-force",
        action="store_true",
        help="отправить даже если новых тендеров нет (ручная отправка)",
    )
    parser.add_argument(
        "--digest-live",
        action="store_true",
        help="обновить последнее сообщение дайджеста цифрами заявок",
    )
    parser.add_argument(
        "--export-outcomes",
        nargs="?",
        const="",
        metavar="PATH",
        help="выгрузить результаты закупок (JSONL; .csv — таблица) для обучения",
    )
    parser.add_argument(
        "--init-client",
        action="store_true",
        help="мастер настройки под новую компанию: config/client.json и config/gate.json",
    )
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


def _ask(prompt: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    try:
        value = input(f"{prompt}{suffix}: ").strip()
    except (EOFError, KeyboardInterrupt):
        print()
        return default
    return value or default


def _telegram_status(token: str) -> str:
    """Check the bot token with getMe without ever printing the token."""
    token = (token or "").strip()
    if not token:
        return "токен не задан — впишите TELEGRAM_BOT_TOKEN в config.env"
    import requests

    try:
        response = requests.get(
            f"https://api.telegram.org/bot{token}/getMe", timeout=10
        )
        data = response.json()
    except Exception:  # noqa: BLE001 - a hint must never break the wizard
        return "не удалось проверить токен (нет сети или Telegram недоступен)"
    if isinstance(data, dict) and data.get("ok"):
        username = (data.get("result") or {}).get("username") or "?"
        return f"бот @{username} — токен рабочий"
    description = ""
    if isinstance(data, dict):
        description = str(data.get("description") or "")
    return f"токен не принят{f': {description}' if description else ''}"


def _run_init_client(config: Config, args: argparse.Namespace) -> int:
    """Interactive first-run setup for a customer installation."""
    from tender_bot.onboarding import (
        DEFAULT_SCOPE_PROFILE,
        build_client_profile,
        build_gate_rules,
        describe_hardware,
        parse_csv,
        update_env_file,
        write_client_files,
    )
    from tender_bot.client_profile import client_profile
    from tender_bot.doctor import gpu_info, total_ram_gb

    current = client_profile()
    print("Настройка нового клиента TenderBot")
    print("Enter — оставить значение в скобках.")
    print()
    company = _ask("Компания", current.company)
    city = _ask("Город", current.city)
    district = _ask("Район (прилагательное, напр. Витебский)", current.district_adjective)
    region = _ask("Область", current.region)
    region_id = _ask(
        "ID региона на goszakupki.by (2 = Витебская область)",
        str(config.vitebsk_region_id),
    )
    product = _ask("Название продукта", current.product_name)
    railway_answer = _ask(
        "ЖД-работы выполняются по всей Беларуси? (y/n)", "y"
    )
    railway_works = railway_answer.strip().lower() not in (
        "n",
        "no",
        "нет",
        "0",
    )
    scope_profile = _ask(
        "Профиль компании: техника, работы, материалы "
        "(Enter — стандартный строительный)",
        "",
    )
    if not scope_profile:
        scope_profile = current.scope_profile or DEFAULT_SCOPE_PROFILE
    scope_exclusions = _ask(
        "Что точно не наше (необязательно)", current.scope_exclusions
    )
    places = parse_csv(_ask("Населённые пункты рабочей зоны (через запятую)", city))
    far_places = parse_csv(
        _ask("Города вне зоны (через запятую, можно пусто)", "")
    )
    okrb = parse_csv(_ask("ОКРБ-префиксы (через запятую)", "41,42,43,49.41"))
    min_days = _ask("Минимум дней до подачи", "3")
    try:
        min_days_left = int(min_days)
    except ValueError:
        min_days_left = 3

    profile = build_client_profile(
        company=company,
        city=city,
        district=district,
        region=region,
        product_name=product,
        scope_profile=scope_profile,
        scope_exclusions=scope_exclusions,
        railway_works=railway_works,
    )
    gate_rules = build_gate_rules(
        profile,
        places=places,
        far_places=far_places,
        okrb_prefixes=okrb,
        min_days_left=min_days_left,
    )
    client_path, gate_path = write_client_files(
        profile, gate_rules, config_dir=config.root / "config"
    )
    update_env_file(
        config.root / "config.env",
        {
            "REGION_ID": region_id,
            "REGION_NAME": region,
            "VITEBSK_REGION_ID": region_id,
        },
    )
    print()
    print(f"Профиль клиента: {client_path}")
    print(f"Правила шлюза:   {gate_path}")
    print(f"Регион сбора:    {region} (ID {region_id}) — записан в config.env")
    print()
    gpu, vram = gpu_info()
    print("Железо:")
    for line in describe_hardware(total_ram_gb(), gpu, vram):
        print(line)
    print()
    print(f"Telegram: {_telegram_status(config.telegram_bot_token)}")
    print()
    print("Дальше проверьте config.env:")
    print("  TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, TELEGRAM_THREAD_*")
    print("  TELEGRAM_ENABLED=true после заполнения токена")
    print("  LLAMACPP_MODEL_PATH, LLAMACPP_EXECUTABLE (локальная модель)")
    print()
    print("Проверка: python run.py --check")
    print("Первый сбор: python run.py --collect")
    print("Шлюз и разбор: python run.py --gate-sync --gate-agent")
    print("Дайджест: python run.py --digest --digest-send")
    return 0


def _run_export_outcomes(config: Config, args: argparse.Namespace) -> int:
    """Dump tender outcomes (asked vs closed price) for future model training."""
    from pathlib import Path

    from tender_bot.outcomes import export_outcomes

    db = Database(config.db_path)
    try:
        db.init()
        path = Path(args.export_outcomes) if args.export_outcomes else (
            config.data_dir / "outcomes.jsonl"
        )
        count = export_outcomes(db, path)
        print(f"Выгружено результатов: {count}")
        print(f"Файл: {path.resolve()}")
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


def _start_geo_agent(config: Config):
    """Start the local model and return (llm, lifecycle, resolver)."""
    from tender_bot.ai.local import create_client, create_lifecycle, wait_for_llm
    from tender_bot.geo_agent import GeoAgent

    llm = create_client(config)
    lifecycle = create_lifecycle(config)
    try:
        lifecycle.ensure_running(llm)
        # A cloud endpoint is either reachable now or misconfigured; do not
        # wait the full local-model startup timeout before falling back.
        timeout = 5.0 if config.is_cloud_model else config.ai_wait_seconds
        wait_for_llm(
            llm,
            timeout=timeout,
            interval=config.ai_wait_interval,
        )
    except Exception:
        lifecycle.stop()
        llm.close()
        raise
    return llm, lifecycle, GeoAgent(llm).resolve


def _run_collect(config: Config, args: argparse.Namespace) -> int:
    """Collect tenders only (no AI): the v2 scheduled cycle."""
    config.data_dir.mkdir(parents=True, exist_ok=True)
    lock = SingleInstanceLock(config.data_dir / "bot.lock")
    if not lock.acquire():
        pid = lock.holder_pid() or "?"
        if args.skip_if_locked:
            log.info("Сбор пропущен: другой запуск уже идёт (PID %s)", pid)
            print(f"Сбор пропущен: другой запуск уже идёт (PID {pid}).")
            return 0
        print(f"Бот уже запущен (PID {pid}).")
        return 2
    service: TenderBotService | None = None
    try:
        service = TenderBotService(config)
        stats = service.collect_only()
        print()
        print("=" * 64)
        print(f"Сбор за {stats.duration_sec / 60:.1f} мин")
        print(f"  собрано: {stats.collected}")
        print(f"  новых:   {stats.new_count}")
        print(f"  уже были: {stats.known}")
        print("=" * 64)
        return 0
    except (FileNotFoundError, ValueError) as exc:
        print(f"Ошибка конфигурации: {exc}")
        return 1
    except Exception:
        log.exception("Ошибка сбора")
        return 1
    finally:
        if service is not None:
            service.close()
        lock.release()


def _run_price_check(config: Config, url: str) -> int:
    """Fetch one supplier page and show what the price parser recognises."""
    from tender_bot.deep.price_web import (
        SupplierSource,
        WebPriceService,
        extract_quotes,
    )

    db = Database(config.db_path)
    try:
        db.init()
        service = WebPriceService(
            [SupplierSource("проверка", url)],
            db=None,
            min_interval=0.0,
        )
        assert service._gate is not None and service.session is not None
        allowed = service._gate.allowed(url)
        print(f"robots.txt разрешает: {'да' if allowed else 'НЕТ — обход запрещён'}")
        if not allowed:
            return 2
        response = service.session.get(url, timeout=25)
        print(f"HTTP {response.status_code}, {len(response.text)} символов")
        quotes = extract_quotes(response.text, url=url, source="проверка")
        print(f"распознано позиций с ценой: {len(quotes)}")
        for quote in quotes[:20]:
            unit = f" / {quote.unit}" if quote.unit else ""
            print(f"  {quote.price:>12,.2f} {quote.currency}{unit}  {quote.name[:70]}")
        if len(quotes) > 20:
            print(f"  … ещё {len(quotes) - 20}")
        return 0
    except Exception:
        log.exception("Ошибка проверки источника цен")
        return 1
    finally:
        db.close()


def _run_search_check(config: Config, query: str) -> int:
    """Run one Yandex Search API query and show the prices it produces."""
    from tender_bot.deep.search_api import (
        SearchError,
        SearchPriceService,
        build_query,
        build_search_client,
    )

    client = build_search_client(config)
    if client is None:
        print(
            "Не задан ни один поисковый провайдер. Укажите SERPAPI_KEY или "
            "YANDEX_SEARCH_API_KEY + YANDEX_SEARCH_FOLDER_ID в config.env."
        )
        return 1
    print(f"Провайдер: {getattr(client, 'name', 'поиск')}")
    text = build_query(query)
    print(f"Запрос: {text}")
    try:
        results = client.search(text)
    except SearchError as exc:
        print(f"Ошибка поиска: {exc}")
        print(
            "Для Яндекса: привязан платёжный аккаунт, роль "
            "search-api.webSearch.user, область ключа yc.search-api.execute. "
            "Для SerpApi: проверьте SERPAPI_KEY и остаток бесплатных запросов."
        )
        return 2
    print(f"Ссылок в выдаче: {len(results)}")
    for result in results[:10]:
        print(f"  {result.title[:70]} — {result.url}")

    db = Database(config.db_path)
    try:
        db.init()
        service = SearchPriceService(
            client,
            db=db,
            ttl_hours=config.search_web_cache_hours,
            max_results=config.search_web_max_results,
        )
        quotes = service.search(query)
        print(f"\nЦены с белорусских страниц: {len(quotes)}")
        for quote in quotes[:15]:
            unit = f" / {quote.unit}" if quote.unit else ""
            print(
                f"  {quote.price:>10,.2f} {quote.currency}{unit}  "
                f"{quote.name[:60]}  {quote.url}"
            )
        return 0 if quotes else 3
    finally:
        db.close()


def _run_price_scan(config: Config) -> int:
    """Crawl configured supplier sources and fill the price cache."""
    from tender_bot.deep.price_web import WebPriceService, load_sources

    sources, interval = load_sources(config.deep_price_sources_path)
    enabled = [source for source in sources if source.enabled]
    if not enabled:
        print(
            "В config/price_sources.json нет включённых источников "
            "(enabled=true)."
        )
        return 1
    db = Database(config.db_path)
    try:
        db.init()
        service = WebPriceService(
            sources,
            db=db,
            min_interval=interval,
            ttl_hours=config.deep_price_cache_hours,
        )
        print(f"Источников: {len(enabled)}")
        for source in enabled:
            print(
                f"  {source.name}: {source.url}"
                + (f" (обход до {source.max_pages} стр.)" if source.discover else "")
            )
        added = service.refresh(force=True)
        print(f"\nВсего распознано цен: {added}")
        rows = db.price_rows()
        by_source: dict[str, int] = {}
        for row in rows:
            by_source[row["source"]] = by_source.get(row["source"], 0) + 1
        for name, count in sorted(by_source.items(), key=lambda kv: -kv[1]):
            print(f"  {name}: {count}")
        print("\nПримеры:")
        for row in rows[:15]:
            unit = f" / {row['unit']}" if row["unit"] else ""
            print(
                f"  {row['price']:>10,.2f} {row['currency']}{unit:8}"
                f"  {row['name'][:70]}"
            )
        return 0
    except Exception:
        log.exception("Ошибка обхода источников цен")
        return 1
    finally:
        db.close()


def _digest_targets(config: Config, args: argparse.Namespace) -> list[tuple[str, int]]:
    """Forum topics to send to, or [] when one combined message is wanted."""
    from tender_bot.topics import TOPIC_CONSTRUCTION, TOPIC_EQUIPMENT, TOPIC_RAILWAY

    if args.digest_all:
        return []
    if not (args.digest_topics or config.telegram_topics_enabled):
        return []
    pairs = (
        (TOPIC_RAILWAY, config.telegram_thread_railway),
        (TOPIC_CONSTRUCTION, config.telegram_thread_construction),
        (TOPIC_EQUIPMENT, config.telegram_thread_equipment),
    )
    targets = [(topic, thread) for topic, thread in pairs if thread > 0]
    if not targets:
        print(
            "Темы включены, но ни одна не настроена "
            "(TELEGRAM_THREAD_*) — отправляю одним файлом."
        )
    return targets


def _remember_live_message(db, key: str, result, data) -> None:
    """Remember which message the live refresher should edit next time."""
    if not isinstance(result, dict):
        return
    message_id = result.get("message_id")
    if not message_id:
        return
    from tender_bot.digest_v2 import live_signature

    db.set_state(f"digest_live_message_{key}", str(message_id))
    db.set_state(f"digest_live_hash_{key}", live_signature(data))


def _run_digest_live(config: Config, args: argparse.Namespace) -> int:
    """Update the latest digest message in every topic with current bids.

    Old daily digests stay untouched. The message sent by the nightly
    ``--digest-send`` is adopted as the live one, then edited in place with
    ``editMessageMedia`` whenever the bid numbers or cards change.
    """
    from tender_bot.digest_v2 import (
        build_digest,
        digest_title,
        live_caption,
        live_signature,
        select_topic,
        write_digest_html,
    )
    from tender_bot.http import HttpClient
    from tender_bot.protocols import ProtocolFetcher
    from tender_bot.textutils import now_iso

    lock = SingleInstanceLock(config.data_dir / "digest_live.lock")
    if not lock.acquire():
        print("Живой дайджест уже выполняется — пропуск.")
        return 0
    db = Database(config.db_path)
    notifier = None
    try:
        db.init()
        last_sent = db.get_state("digest_v2_last_at")
        data = build_digest(db, hours=args.digest_hours, since=last_sent)

        if not args.no_protocols and (data.items or data.archive):
            client = HttpClient(config.base_url, timeout=config.request_timeout)
            try:
                fetcher = ProtocolFetcher(client)
                stats = fetcher.refresh(
                    db,
                    data.items,
                    cache_hours=config.digest_live_cache_hours,
                )
                archived = fetcher.refresh(
                    db, data.archive, cache_hours=24
                )
                for key in stats:
                    stats[key] += archived[key]
                if stats["checked"]:
                    print(
                        f"Заявки: проверено {stats['checked']} "
                        f"(с предложениями {stats['with_bids']}, "
                        f"не опубликовано {stats['pending']}, "
                        f"пусто {stats['empty']}, ошибок {stats['errors']})"
                    )
                    data = build_digest(
                        db, hours=args.digest_hours, since=last_sent
                    )
            except Exception:  # noqa: BLE001 - a refresh must not kill the live file
                log.exception("Живой дайджест: протоколы не обновлены")
            finally:
                client.close()

        if not config.telegram_enabled:
            print("Telegram отключён (TELEGRAM_ENABLED=false).")
            return 1

        targets = _digest_targets(config, args)
        if targets:
            jobs = list(targets)
        else:
            thread = (
                args.digest_thread
                or config.deep_alert_thread_id
                or config.telegram_alert_thread_id
                or 0
            )
            jobs = [("", thread)]

        notifier = TelegramNotifier(
            config.telegram_bot_token, config.telegram_chat_id
        )
        for topic, thread in jobs:
            part = select_topic(data, topic) if topic else data
            if not part.items and not part.unresolved and not part.archive:
                print(f"{digest_title(topic)}: нечего обновлять.")
                continue
            path = write_digest_html(
                data, config, topic=topic, default_topic=topic
            )
            signature = live_signature(data)
            key = topic or "all"
            message_id = db.get_state(f"digest_live_message_{key}") or ""
            old_signature = db.get_state(f"digest_live_hash_{key}") or ""
            if message_id and old_signature == signature:
                try:
                    notifier.edit_message_caption(
                        int(message_id), live_caption(part, topic=topic)
                    )
                    print(
                        f"{digest_title(topic)}: без изменений "
                        "(время проверки обновлено)."
                    )
                except TelegramError as exc:
                    log.warning(
                        "Живой дайджест: не удалось обновить подпись %s: %s",
                        message_id,
                        exc,
                    )
                    print(f"{digest_title(topic)}: без изменений.")
                continue

            caption = live_caption(part, topic=topic)
            new_id = None
            if message_id:
                try:
                    notifier.edit_message_document(
                        int(message_id), path, caption
                    )
                    new_id = int(message_id)
                except TelegramError as exc:
                    log.warning(
                        "Живой дайджест: сообщение %s не обновилось (%s), "
                        "пересылаю новым",
                        message_id,
                        exc,
                    )
                    try:
                        notifier.delete_message(int(message_id))
                    except TelegramError as delete_exc:
                        log.warning(
                            "Живой дайджест: не удалось удалить %s: %s",
                            message_id,
                            delete_exc,
                        )
                    result = notifier.send_document(
                        path, caption, message_thread_id=thread or None
                    )
                    new_id = (result or {}).get("message_id")
            else:
                result = notifier.send_document(
                    path, caption, message_thread_id=thread or None
                )
                new_id = (result or {}).get("message_id")

            if new_id:
                current = db.get_state(f"digest_live_message_{key}") or ""
                if message_id and current != message_id:
                    print(
                        f"{digest_title(topic)}: сообщение уже заменено "
                        "другим прогоном — состояние не трогаю."
                    )
                else:
                    db.set_state(f"digest_live_message_{key}", str(new_id))
                    db.set_state(f"digest_live_hash_{key}", signature)
                    print(
                        f"Обновлено: {digest_title(topic)} — "
                        f"сообщение {new_id}"
                    )
            else:
                print(f"Не удалось отправить: {digest_title(topic)}")
        db.set_state("digest_live_at", now_iso())
        return 0
    except Exception:
        log.exception("Ошибка живого дайджеста")
        return 1
    finally:
        if notifier is not None:
            notifier.close()
        db.close()
        lock.release()


def _run_digest(config: Config, args: argparse.Namespace) -> int:
    """Build the review digest and optionally send it to Telegram."""
    from tender_bot.digest_v2 import (
        build_digest,
        digest_title,
        render_caption,
        render_short_caption,
        select_topic,
        topics_in,
        write_digest_html,
    )

    db = Database(config.db_path)
    notifier = None
    try:
        db.init()
        last_sent = db.get_state("digest_v2_last_at")
        data = build_digest(db, hours=args.digest_hours, since=last_sent)

        # Refresh bid protocols before building the file: every send answers
        # "who has already submitted and at what price".
        if not args.no_protocols:
            from tender_bot.http import HttpClient
            from tender_bot.protocols import ProtocolFetcher

            client = HttpClient(config.base_url, timeout=config.request_timeout)
            try:
                fetcher = ProtocolFetcher(client)
                stats = fetcher.refresh(db, data.items)
                # Archive protocols can be published days after the deadline;
                # a daily check catches them without re-reading every hour.
                archived = fetcher.refresh(db, data.archive, cache_hours=24)
                for key in stats:
                    stats[key] += archived[key]
                if stats["checked"]:
                    print(
                        f"Заявки: проверено {stats['checked']} "
                        f"(с предложениями {stats['with_bids']}, "
                        f"не опубликовано {stats['pending']}, "
                        f"пусто {stats['empty']}, ошибок {stats['errors']})"
                    )
                    data = build_digest(
                        db, hours=args.digest_hours, since=last_sent
                    )
            except Exception:  # noqa: BLE001 - protocols must not block the digest
                log.exception("Ошибка проверки протоколов")
            finally:
                client.close()

        targets = _digest_targets(config, args)
        if targets:
            print("Темы: " + ", ".join(
                f"{digest_title(topic)} → {thread}" for topic, thread in targets
            ))
        path = write_digest_html(data, config)
        counts = data.counts
        print()
        print("=" * 68)
        print(
            f"Файл: активных {len(data.items)} "
            f"(новых {len(data.new_items)}) · "
            f"без географии {len(data.unresolved)} · "
            f"архив {len(data.archive)}"
        )
        print(
            f"  участвовать {counts['participate']} · "
            f"проверить {counts['check']} · "
            f"не участвовать {counts['decline']}"
        )
        present = topics_in(data)
        if present:
            print(
                "  по темам: "
                + ", ".join(
                    f"{digest_title(topic)} {sum(1 for item in data.items + data.urgent if item.topic == topic)}"
                    for topic in present
                )
            )
        print(f"HTML: {path}")
        print("=" * 68)
        print(re.sub(r"<[^>]+>", "", render_caption(data)))

        if args.digest_send:
            if not data.items and not data.unresolved and not data.archive:
                print("Данных нет — сообщение не отправляю.")
                return 0
            # One file per day: a re-send inside the window would repeat the
            # same list and only add noise.
            if not args.digest_force and not data.new_items and last_sent:
                from datetime import datetime

                try:
                    last_at = datetime.fromisoformat(last_sent)
                except ValueError:
                    last_at = None
                if (
                    last_at is not None
                    and (datetime.now() - last_at).total_seconds()
                    < args.digest_hours * 3600
                ):
                    print("Новых тендеров с прошлой отправки нет — не повторяю.")
                    return 0
            if not config.telegram_enabled:
                print("Telegram отключён (TELEGRAM_ENABLED=false).")
                return 1
            from tender_bot.telegram import TelegramNotifier

            notifier = TelegramNotifier(
                config.telegram_bot_token, config.telegram_chat_id
            )
            sent = 0
            if targets:
                for topic, thread in targets:
                    part = select_topic(data, topic)
                    if not part.items and not part.unresolved and not part.archive:
                        continue
                    # One full report (all categories), opened on the tab of the
                    # thread it was sent to. The caption still describes only
                    # that thread's tenders.
                    topic_path = write_digest_html(
                        data, config, topic=topic, default_topic=topic
                    )
                    result = notifier.send_document(
                        topic_path,
                        render_short_caption(part, topic=topic),
                        message_thread_id=thread or None,
                    )
                    _remember_live_message(
                        db, topic or "all", result, data
                    )
                    sent += 1
                    print(
                        f"Отправлено: {digest_title(topic)} — полный файл, "
                        f"вкладка {digest_title(topic)}, активных в теме "
                        f"{len(part.items)} (thread {thread})"
                    )
                if not sent:
                    print("По темам нечего отправлять.")
                    return 0
            else:
                thread = (
                    args.digest_thread
                    or config.deep_alert_thread_id
                    or config.telegram_alert_thread_id
                    or 0
                )
                result = notifier.send_document(
                    path,
                    render_short_caption(data),
                    message_thread_id=thread or None,
                )
                _remember_live_message(db, "all", result, data)
                print(f"Отправлено в Telegram (thread {thread or 'общий'}).")
            db.set_state(
                "digest_v2_last_at",
                data.created_at.isoformat(timespec="seconds"),
            )
        return 0
    except Exception:
        log.exception("Ошибка сборки дайджеста")
        return 1
    finally:
        if notifier is not None:
            notifier.close()
        db.close()


def _run_review(config: Config, args: argparse.Namespace) -> int:
    """Process the v2 review queue and print the three-state decisions."""
    from tender_bot.licensing import feature_allowed
    from tender_bot.review import STATE_LABELS, ReviewRunner

    allowed, message = feature_allowed(config, "deep_review")
    if not allowed:
        print(message)
        return 3

    db = Database(config.db_path)
    runner = ReviewRunner(config, db)

    def show(job, outcome) -> None:
        price = f"{outcome.price_byn:,.2f}" if outcome.price_byn else "—"
        margin = (
            f"{outcome.margin_byn:+,.2f}"
            if outcome.margin_byn is not None
            else "—"
        )
        print(
            f"  {job['external_id']}  {outcome.label:14}"
            f"  цена {price:>14}  маржа {margin:>12}"
            f"  {outcome.reason[:80]}"
        )

    runner.on_done = show
    try:
        print()
        print("=" * 78)
        print(
            "Очередь v2 — разбор"
            + (f", лимит {args.review_limit}" if args.review_limit else "")
        )
        print("=" * 78)
        processed = runner.run(limit=args.review_limit)
        if not processed:
            print("Очередь пуста.")
            print("=" * 78)
            return 0

        counts = {}
        for _job, outcome in processed:
            counts[outcome.state] = counts.get(outcome.state, 0) + 1
        print("-" * 78)
        print(f"Разобрано: {len(processed)}")
        for state in ("participate", "check", "decline"):
            if counts.get(state):
                print(f"  {STATE_LABELS[state]:14} {counts[state]}")
        errors = sum(1 for _job, outcome in processed if outcome.error)
        print(f"  с ошибками     {errors}")
        print("=" * 78)
        return 1 if errors == len(processed) else 0
    except Exception:
        log.exception("Ошибка разбора очереди")
        return 1
    finally:
        runner.close()


def _gpu_busy(config: Config) -> bool:
    """True when a deep review/job holds the GPU lock right now."""
    lock = SingleInstanceLock(config.data_dir / "deep.lock")
    if lock.acquire():
        lock.release()
        return False
    return True


def _run_gate_sync(config: Config, args: argparse.Namespace) -> int:
    """Persist gate verdicts and enqueue the passing tenders for review."""
    from tender_bot.gate import GateRules, TenderGate, sync_pass

    if getattr(args, "gate_agent", False):
        from tender_bot.licensing import feature_allowed

        allowed, message = feature_allowed(config, "ai_gate_agent")
        if not allowed:
            print(message)
            return 3

    db = Database(config.db_path)
    llm = None
    lifecycle = None
    resolver = None
    try:
        db.init()
        if args.gate_agent and _gpu_busy(config):
            # The geography agent would start a second model next to Qwen.
            print("Идёт глубокий разбор — шлюз пропущен, чтобы не грузить GPU дважды.")
            return 0
        scope_judge = None
        scope_mode = "off"
        if args.gate_agent:
            try:
                llm, lifecycle, resolver = _start_geo_agent(config)
            except LocalAIError as exc:
                # Cloud endpoint may be unset or temporarily down. The rules
                # still work, and the nightly pass must not stop before review.
                print(f"Гео-агент недоступен: {exc}")
                print("Продолжаю шлюз только по правилам.")
                log.warning("Гео-агент недоступен, шлюз только по правилам: %s", exc)
            else:
                if config.scope_mode != "off":
                    from tender_bot.scope import ScopeJudge

                    scope_judge = ScopeJudge(llm, cache=db)
                    scope_mode = config.scope_mode
        elif config.scope_mode != "off":
            print(
                "SCOPE_MODE задан, но --gate-agent не указан: "
                "ИИ-классификатор профиля не запускаю."
            )

        rules = GateRules.load(config.root / "config" / "gate.json")
        gate = TenderGate(
            rules,
            geo_resolver=resolver,
            scope_judge=scope_judge,
            scope_mode=scope_mode,
        )
        result = sync_pass(db, gate=gate, window_days=config.lookback_days)
        stats = db.review_queue_stats()

        print()
        print("=" * 68)
        print(
            f"Шлюз v2 — синхронизация, окно {config.lookback_days} дн."
            f"{' (с гео-агентом)' if resolver else ' (только правила)'}"
            f"{f', профиль ИИ: {scope_mode}' if scope_judge else ''}"
        )
        print("=" * 68)
        print(f"Проверено: {result.total}")
        print(f"  прошли       : {result.passed}")
        print(f"  на проверку  : {result.checks}")
        print(f"  отсеяно      : {result.rejected}")
        print(f"  поставлено в очередь: {result.queued}")
        print(f"  уже были в очереди  : {result.already_queued}")
        if scope_judge is not None:
            print(
                f"  ИИ-профиль          : да {result.scope_yes}, "
                f"нет {result.scope_no}, "
                f"спорных {result.scope_borderline}, "
                f"ошибок {result.scope_unknown}"
            )
            if scope_mode == "shadow":
                print(
                    f"  shadow              : правила отсеяли бы "
                    f"{result.scope_would_pass} тендер(ов), которые ИИ считает "
                    f"нашими; пропустили бы {result.scope_would_reject}, "
                    f"которые ИИ считает чужими"
                )
        print(
            "Очередь разбора: "
            f"ожидают {stats.get('pending', 0)}, "
            f"в работе {stats.get('running', 0)}, "
            f"готово {stats.get('done', 0)}, "
            f"ошибок {stats.get('error', 0)}"
        )
        pending = db.review_queue_items("pending", limit=10)
        if pending:
            print("\nПервые в очереди:")
            for item in pending:
                row = db.conn.execute(
                    "SELECT title, deadline, price_byn FROM tenders "
                    "WHERE source = ? AND external_id = ?",
                    (item["source"], item["external_id"]),
                ).fetchone()
                title = (row["title"] if row else "") or ""
                deadline = (row["deadline"] if row else "") or ""
                price = row["price_byn"] if row else None
                price_text = f"{price:,.2f} BYN" if price else "—"
                print(
                    f"  [{item['priority']:5.1f}] {deadline:>10}  "
                    f"{price_text:>16}  {title[:60]}"
                )
        print("=" * 68)
        return 0
    except Exception:
        log.exception("Ошибка синхронизации шлюза")
        return 1
    finally:
        if lifecycle is not None:
            lifecycle.stop()
        if llm is not None:
            llm.close()
        db.close()


def _run_gate_dry_run(config: Config, args: argparse.Namespace) -> int:
    """Evaluate the v2 gate over stored tenders without changing anything."""
    from tender_bot.gate import GateRules, TenderGate, dry_run

    db = Database(config.db_path)
    rules = GateRules.load(config.root / "config" / "gate.json")
    llm = None
    lifecycle = None
    resolver = None
    try:
        db.init()
        scope_judge = None
        scope_mode = "off"
        if args.gate_agent:
            try:
                llm, lifecycle, resolver = _start_geo_agent(config)
            except LocalAIError as exc:
                # Cloud endpoint may be unset or temporarily down. The rules
                # still work, and the nightly pass must not stop before review.
                print(f"Гео-агент недоступен: {exc}")
                print("Продолжаю шлюз только по правилам.")
                log.warning("Гео-агент недоступен, шлюз только по правилам: %s", exc)
            else:
                if config.scope_mode != "off":
                    from tender_bot.scope import ScopeJudge

                    scope_judge = ScopeJudge(llm, cache=db)
                    scope_mode = config.scope_mode
        elif config.scope_mode != "off":
            print(
                "SCOPE_MODE задан, но --gate-agent не указан: "
                "ИИ-классификатор профиля не запускаю."
            )

        gate = TenderGate(
            rules,
            geo_resolver=resolver,
            scope_judge=scope_judge,
            scope_mode=scope_mode,
        )
        result = dry_run(db, gate=gate, window_days=config.lookback_days)

        print()
        print("=" * 68)
        print(
            f"Шлюз v2 — сухой прогон, окно {config.lookback_days} дн."
            f"{' (с гео-агентом)' if resolver else ' (только правила)'}"
            f"{f', профиль ИИ: {scope_mode}' if scope_judge else ''}"
        )
        print("=" * 68)
        print(f"Проверено: {result.total}")
        print(f"  пройдут на разбор : {len(result.passed)}")
        print(f"  на проверку       : {len(result.checks)}")
        print(f"  отсеяно           : {len(result.rejected)}")
        if resolver is None:
            print(f"  (мини-агенту нужно: {result.agent_needed})")
        if scope_judge is not None:
            print(
                f"  ИИ-профиль        : да {result.scope_yes}, "
                f"нет {result.scope_no}, "
                f"спорных {result.scope_borderline}, "
                f"ошибок {result.scope_unknown}"
            )
            if scope_mode == "shadow":
                print(
                    f"  shadow            : правила отсеяли бы "
                    f"{result.scope_would_pass}, ИИ считает нашими; "
                    f"пропустили бы {result.scope_would_reject}, ИИ считает чужими"
                )
        print(f"Итого за проход: {result.daily_passed}")

        if result.reject_reasons:
            print("\nПричины отсева:")
            for reason, count in sorted(
                result.reject_reasons.items(), key=lambda kv: -kv[1]
            ):
                print(f"  {count:5}  {reason}")

        if result.passed:
            print(f"\nПройдут ({len(result.passed)}):")
            for tender, decision in result.passed[:40]:
                print(
                    f"  [{decision.days_left} дн.] "
                    f"{tender.display_price:>14}  "
                    f"{tender.okrb or '—':<14} "
                    f"{(tender.title or '')[:80]}"
                )
            if len(result.passed) > 40:
                print(f"  … ещё {len(result.passed) - 40}")

        if result.checks:
            print(f"\nНа проверку ({len(result.checks)}):")
            for tender, decision in result.checks[:20]:
                print(
                    f"  [{decision.days_left} дн.] {tender.external_id}  "
                    f"{(tender.delivery_place or '—')[:50]}  "
                    f"{(tender.title or '')[:60]}"
                )
            if len(result.checks) > 20:
                print(f"  … ещё {len(result.checks) - 20}")
        print("=" * 68)
        return 0
    except Exception:
        log.exception("Ошибка сухого прогона шлюза")
        return 1
    finally:
        if lifecycle is not None:
            lifecycle.stop()
        if llm is not None:
            llm.close()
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
        from tender_bot.licensing import license_status

        print(f"Лицензия: {license_status(config).message}")
        print(f"Модель: {'облако' if config.is_cloud_model else 'локальная'}")
        ok = service.check()
        try:
            import psutil

            total_gb = psutil.virtual_memory().total / 1024**3
            if config.is_cloud_model:
                print(f"RAM: {total_gb:.0f} ГБ (для облачной модели хватает)")
            elif total_gb < 24:
                print(
                    f"RAM: {total_gb:.0f} ГБ — для глубокого разбора Qwen "
                    "нужен GPU с 8+ ГБ VRAM или 32 ГБ RAM (модель ~17 ГБ)"
                )
            else:
                print(f"RAM: {total_gb:.0f} ГБ")
        except Exception:  # noqa: BLE001 - a diagnostic must not fail the check
            pass
        return 0 if ok else 1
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
    from tender_bot.licensing import feature_allowed

    allowed, message = feature_allowed(config, "deep_review")
    if not allowed:
        print(message)
        return 3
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
            not args.deep_no_autostart
            and args.deep_url is None
            and config.effective_model_mode == "local"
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


def _action_name(args: argparse.Namespace) -> str:
    """Name the main action for the remote control gate."""
    for name in (
        "collect",
        "review",
        "digest",
        "digest_live",
        "deep",
        "worker",
        "worker_once",
        "once",
        "daemon",
    ):
        if getattr(args, name, False):
            return name
    if getattr(args, "gate_sync", False):
        return "gate_agent" if getattr(args, "gate_agent", False) else "gate_sync"
    return "other"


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
            args.gate_dry_run,
            args.gate_sync,
            args.review,
            args.collect,
            args.price_check,
            args.price_scan,
            args.search_check,
            args.doctor,
            args.backup,
            args.demo_digest,
            args.gui,
            args.control_check,
            args.license,
            args.license_install,
            args.update_check,
            args.update,
            args.update_auto,
            args.update_rollback,
            args.digest,
            args.digest_live,
            args.export_outcomes is not None,
            args.init_client,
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

    setup_logging(
        config.logs_dir,
        config.log_retention_days,
        verbose=args.verbose,
        # The button worker runs for days and must not compete with the
        # scheduled cycle for the same rotating log file on Windows.
        filename="worker.log" if (args.worker or args.worker_once) else "tender_bot.log",
    )
    log.info("tender_bot %s", __version__)

    from tender_bot.control import gate_action

    action = _action_name(args)
    blocked, control_message = gate_action(config, action)
    if blocked:
        print(control_message)
        log.warning("Действие %s заблокировано: %s", action, control_message)
        return 4

    if args.control_check:
        from tender_bot.control import refresh_control, status_text

        print(f"Список управления: {refresh_control(config)}")
        print(status_text(config))
        return 0
    if args.gui:
        from tender_bot.gui import run_gui

        return run_gui(config)
    if args.update_auto:
        from tender_bot.updates import auto_update

        log.info("Автообновление: %s", auto_update(config))
        return 0
    if args.update_check or args.update:
        from tender_bot.updates import UpdateError, run_update

        try:
            status, result = run_update(
                config, args.update_url, apply=bool(args.update)
            )
        except UpdateError as exc:
            print(f"Обновление: {exc}")
            return 2
        print(status.message)
        if result is not None:
            print(
                f"Обновлено {result.from_version} → {result.to_version}: "
                f"файлов {len(result.changed_files)}, бэкап {result.backup}"
            )
            print("Перезапустите задачи или программу, чтобы загрузить новую версию.")
        return 0
    if args.update_rollback:
        from tender_bot.updates import UpdateError, rollback

        try:
            path = rollback(config)
        except UpdateError as exc:
            print(f"Откат: {exc}")
            return 2
        print(f"Откат выполнен из {path}. Перезапустите задачи.")
        return 0
    if args.license:
        from tender_bot.control import status_text as control_text
        from tender_bot.licensing import status_text

        print(status_text(config))
        print()
        print(control_text(config))
        return 0
    if args.license_install:
        from tender_bot.licensing import LicenseError, install_license

        try:
            info = install_license(config, args.license_install)
        except LicenseError as exc:
            print(f"Лицензия не установлена: {exc}")
            return 2
        print(
            f"Лицензия установлена: {info.company or '—'}, "
            f"действует до {info.expires or 'бессрочно'}."
        )
        return 0
    if args.doctor:
        from tender_bot.doctor import run_doctor

        return run_doctor(config)
    if args.backup:
        from pathlib import Path

        from tender_bot.backup import run_backup

        out_dir = Path(args.backup_dir) if args.backup_dir else None
        return run_backup(config, out_dir)
    if args.demo_digest:
        from tender_bot.demo import write_demo

        path = write_demo(config)
        print(f"Демонстрационный дайджест: {path}")
        print("Данные вымышленные, база клиента не используется.")
        return 0
    if args.init_client:
        return _run_init_client(config, args)
    if args.stats:
        return _run_stats(config)
    if args.export_outcomes is not None:
        return _run_export_outcomes(config, args)
    if args.status:
        return _run_status(config)
    if args.test_telegram:
        return _run_test_telegram(config)
    if args.check:
        return _run_check(config)
    if args.gate_dry_run:
        return _run_gate_dry_run(config, args)
    if args.collect:
        return _run_collect(config, args)
    if args.gate_sync:
        return _run_gate_sync(config, args)
    if args.review:
        return _run_review(config, args)
    if args.price_check:
        return _run_price_check(config, args.price_check)
    if args.price_scan:
        return _run_price_scan(config)
    if args.search_check:
        return _run_search_check(config, args.search_check)
    if args.digest_live:
        return _run_digest_live(config, args)
    if args.digest:
        return _run_digest(config, args)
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
