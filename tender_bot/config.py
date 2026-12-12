from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent

# Qwen used by the deep-analysis worker. The port is appended from DEEP_AI_URL,
# so it is deliberately not part of the default argument list.
DEFAULT_DEEP_LLAMA_ARGS = (
    "-hf",
    "unsloth/Qwen3.6-35B-A3B-MTP-GGUF:UD-IQ4_XS",
    "-ngl",
    "all",
    "-ncmoe",
    "40",
    "--moe-cache-mib",
    "2048",
    "-c",
    "16384",
    "-fa",
    "on",
    "-ctk",
    "q8_0",
    "-ctv",
    "q8_0",
    "-np",
    "1",
    "--spec-type",
    "draft-mtp",
    "--spec-draft-n-max",
    "2",
)


def _bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "y", "on"}


def _int(value: str | None, default: int) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _float(value: str | None, default: float) -> float:
    try:
        return float(str(value).strip().replace(",", "."))
    except (TypeError, ValueError):
        return default


def _list(value: str | None) -> tuple[str, ...]:
    if not value:
        return ()
    return tuple(part.strip().lower() for part in value.split(",") if part.strip())


def _words(value: str | None) -> tuple[str, ...]:
    if not value:
        return ()
    return tuple(part for part in value.split() if part)


def _path(value: str | None, default: Path) -> Path:
    if not value:
        return default
    path = Path(value.strip())
    if not path.is_absolute():
        path = ROOT / path
    return path


@dataclass(frozen=True)
class Config:
    root: Path
    base_url: str
    request_delay: float
    request_timeout: float
    max_retries: int
    max_pages_per_query: int
    max_pages_per_keyword: int
    vitebsk_region_id: int
    extra_keywords: tuple[str, ...]
    positive_keywords: tuple[str, ...]
    negative_keywords: tuple[str, ...]
    skip_status_keywords: tuple[str, ...]

    ollama_url: str
    ollama_model: str
    ollama_wait_seconds: float
    ollama_wait_interval: float
    ollama_autostart: bool
    ollama_stop_after_run: bool
    ollama_executable: str
    ai_backend: str
    llamacpp_url: str
    llamacpp_model_path: str
    llamacpp_executable: str
    llamacpp_gpu_layers: int
    llamacpp_autostart: bool
    llamacpp_stop_after_run: bool
    llamacpp_wait_seconds: float
    llamacpp_wait_interval: float
    llamacpp_backend_path: str
    llamacpp_reasoning: str
    llamacpp_extra_args: tuple[str, ...]
    ai_min_score: int
    ai_num_ctx: int
    ai_num_predict: int
    ai_timeout: float
    ai_retries: int
    ai_keep_alive: str
    ai_detail_recheck: bool
    ai_max_candidates: int
    prefilter_enabled: bool
    icetrade_enabled: bool
    icetrade_max_pages: int

    fetch_details: bool
    detail_min_score: int

    report_dir: Path
    report_top_n: int
    open_report: bool

    telegram_enabled: bool
    telegram_bot_token: str
    telegram_chat_id: str
    telegram_min_score: int
    telegram_top_n: int
    telegram_send_report: str
    telegram_alert_thread_id: int
    telegram_topics_enabled: bool
    telegram_thread_railway: int
    telegram_thread_construction: int
    telegram_thread_equipment: int

    heartbeat_stale_hours: int
    ai_error_alert_rate: float
    ai_error_alert_min_sample: int
    listing_drop_ratio: float
    listing_drop_min_baseline: int
    zero_tenders_weekdays_only: bool

    schedule_interval_minutes: int
    lookback_days: int
    log_retention_days: int

    data_dir: Path
    logs_dir: Path
    db_path: Path
    criteria_path: Path

    # Deep analysis (financial + legal agents). Defaults keep existing configs
    # and tests working without new environment variables.
    deep_dir: Path = field(default_factory=lambda: ROOT / "data" / "deep")
    deep_reports_dir: Path = field(default_factory=lambda: ROOT / "reports" / "deep")
    deep_prices_path: Path = field(default_factory=lambda: ROOT / "data" / "prices.json")
    # Cloud is the default product. ``local`` enables the separately sold
    # on-premise model add-on (see ``local_model/``); ``auto`` keeps old
    # configs working by inferring the mode from the endpoint.
    model_mode: str = "auto"
    deep_ai_url: str = ""
    deep_model_hint: str = "qwen"
    # Remote/cloud OpenAI-compatible endpoint for the deep model.
    deep_ai_key: str = ""
    deep_model_name: str = ""
    # Main/gate endpoint can also require a key (cloud fallback).
    llamacpp_api_key: str = ""
    llamacpp_model_name: str = ""
    deep_min_score: int = 6
    deep_max_documents: int = 12
    deep_max_file_mb: int = 40
    deep_max_chars_per_doc: int = 60000
    deep_max_total_chars: int = 600000
    digest_live_cache_hours: float = 1.0
    deep_max_prompt_tokens: int = 9000
    deep_distill: bool = True
    deep_ttl_days: int = 7
    deep_timeout: float = 3600.0
    deep_num_predict: int = 4000
    deep_alert_thread_id: int = 0
    deep_vision: bool = True
    deep_ocr: bool = True
    deep_ocr_engine: str = "auto"
    deep_ocr_max_pages: int = 25
    deep_ocr_dpi: int = 300
    deep_ocr_languages: tuple[str, ...] = ("ru", "en-US")
    deep_ocr_psm: int = 3
    deep_tesseract_exe: str = ""
    deep_tessdata_dir: Path = field(
        default_factory=lambda: ROOT / "data" / "tessdata"
    )
    # Web prices for the estimator agent (see config/price_sources.json).
    deep_price_web: bool = True
    deep_price_sources_path: Path = field(
        default_factory=lambda: ROOT / "config" / "price_sources.json"
    )
    deep_price_cache_hours: float = 24.0
    deep_price_llm_estimate: bool = True
    # Yandex Search API: looks up prices for positions the catalog and the
    # supplier pages could not price. Requires a billing account and the
    # yc.search-api.execute key scope.
    # Signed source updates: URL of version.json on the seller's hosting.
    update_url: str = ""
    update_check_minutes: int = 60
    # Signed control list (suspension). Empty = derive from UPDATE_URL.
    control_url: str = ""
    # Offline license: enforce = trial/deep-review gating, off = seller machine.
    license_mode: str = "enforce"
    license_path: Path = field(
        default_factory=lambda: ROOT / "config" / "license.key"
    )
    search_web: bool = True
    # auto = Yandex when its key is set, otherwise SerpApi.
    search_provider: str = "auto"
    serper_api_key: str = ""
    serpapi_key: str = ""
    yandex_search_api_key: str = ""
    yandex_search_folder_id: str = ""
    search_web_max_results: int = 3
    search_web_cache_hours: float = 168.0
    search_web_timeout: float = 30.0

    # Shared AI lock and the Telegram button worker. These have defaults so
    # existing configs and tests keep working without new env variables.
    ai_lock_wait_seconds: float = 3600.0
    ai_lock_poll_seconds: float = 5.0
    deep_autostart: bool = True
    deep_stop_after_job: bool = True
    deep_llama_executable: str = "llama"
    deep_llama_args: tuple[str, ...] = DEFAULT_DEEP_LLAMA_ARGS
    deep_llama_log: Path = field(
        default_factory=lambda: ROOT / "logs" / "qwen_deep.log"
    )
    deep_start_timeout: float = 180.0
    deep_lock_wait_seconds: float = 7200.0
    deep_button_cooldown_minutes: int = 60
    deep_button_max_age_hours: int = 0
    deep_worker_poll_timeout: int = 25
    deep_worker_queue_interval: float = 3.0
    deep_job_stale_hours: int = 6
    # off = rules only; shadow = ask the model but keep the rules decision;
    # on = use the AI scope verdict together with the deterministic facts.
    scope_mode: str = "off"
    # Human-readable collection region for logs and listing labels. The id
    # comes from goszakupki's own region filter (VITEBSK_REGION_ID/REGION_ID).
    region_name: str = "Витебская область"

    @classmethod
    def load(cls, env_path: str | Path | None = None) -> "Config":
        env_file = Path(env_path) if env_path else ROOT / "config.env"
        load_dotenv(env_file, override=False)

        data_dir = _path(os.getenv("DATA_DIR"), ROOT / "data")
        logs_dir = _path(os.getenv("LOGS_DIR"), ROOT / "logs")
        report_dir = _path(os.getenv("REPORT_DIR"), ROOT / "reports")

        # New installs get MODEL_MODE=cloud from config.example.env. Missing
        # MODEL_MODE means an old config: infer the mode so existing local
        # installations keep working after an update.
        model_mode = (
            os.getenv("MODEL_MODE", "auto").strip().lower() or "auto"
        )
        cloud_model = model_mode == "cloud"

        deep_ai_url = os.getenv("DEEP_AI_URL", "").strip().rstrip("/")
        deep_ai_key = os.getenv("DEEP_AI_KEY", "").strip()
        deep_model_name = os.getenv("DEEP_MODEL_NAME", "").strip()
        deep_host = (urlsplit(deep_ai_url).hostname or "").lower()
        remote_deep = bool(deep_ai_key) or deep_host not in {
            "",
            "localhost",
            "127.0.0.1",
            "::1",
        }
        default_hint = "" if (cloud_model or remote_deep) else "qwen"
        # One cloud endpoint can serve both the gate and the deep review.
        # Separate LLAMACPP_* values still win when the gate needs another model.
        cloud_endpoint = cloud_model or remote_deep
        llamacpp_url = os.getenv("LLAMACPP_URL", "").strip().rstrip("/")
        if not llamacpp_url:
            llamacpp_url = deep_ai_url if cloud_endpoint else "http://127.0.0.1:8080"
        llamacpp_api_key = os.getenv("LLAMACPP_API_KEY", "").strip() or (
            deep_ai_key if cloud_endpoint else ""
        )
        llamacpp_model_name = os.getenv("LLAMACPP_MODEL_NAME", "").strip() or (
            deep_model_name if cloud_endpoint else ""
        )

        return cls(
            root=ROOT,
            base_url=os.getenv("GOSZAKUPKI_BASE_URL", "https://goszakupki.by").rstrip("/"),
            request_delay=_float(os.getenv("REQUEST_DELAY_SECONDS"), 1.0),
            request_timeout=_float(os.getenv("REQUEST_TIMEOUT_SECONDS"), 40.0),
            max_retries=_int(os.getenv("MAX_RETRIES"), 3),
            max_pages_per_query=_int(os.getenv("MAX_PAGES_PER_QUERY"), 300),
            max_pages_per_keyword=_int(os.getenv("MAX_PAGES_PER_KEYWORD"), 10),
            vitebsk_region_id=_int(
                os.getenv("REGION_ID") or os.getenv("VITEBSK_REGION_ID"), 2
            ),
            region_name=os.getenv("REGION_NAME", "Витебская область").strip(),
            extra_keywords=_list(os.getenv("EXTRA_KEYWORDS")),
            positive_keywords=_list(os.getenv("POSITIVE_KEYWORDS")),
            negative_keywords=_list(os.getenv("NEGATIVE_KEYWORDS")),
            skip_status_keywords=_list(os.getenv("SKIP_STATUS_KEYWORDS")),
            ollama_url=os.getenv("OLLAMA_URL", "http://localhost:11434").rstrip("/"),
            ollama_model=os.getenv("OLLAMA_MODEL", "qwen2.5:7b").strip(),
            ollama_wait_seconds=_float(os.getenv("OLLAMA_WAIT_SECONDS"), 120.0),
            ollama_wait_interval=_float(os.getenv("OLLAMA_WAIT_INTERVAL_SECONDS"), 5.0),
            ollama_autostart=(
                False if cloud_model else _bool(os.getenv("OLLAMA_AUTOSTART"), True)
            ),
            ollama_stop_after_run=_bool(os.getenv("OLLAMA_STOP_AFTER_RUN"), True),
            ollama_executable=os.getenv("OLLAMA_EXECUTABLE", "ollama").strip() or "ollama",
            ai_backend=(
                "llamacpp"
                if cloud_model
                else os.getenv("AI_BACKEND", "ollama").strip().lower() or "ollama"
            ),
            llamacpp_url=llamacpp_url,
            llamacpp_model_path=os.getenv("LLAMACPP_MODEL_PATH", "").strip(),
            llamacpp_executable=(
                os.getenv("LLAMACPP_EXECUTABLE", "llama-server").strip()
                or "llama-server"
            ),
            llamacpp_gpu_layers=_int(os.getenv("LLAMACPP_GPU_LAYERS"), 99),
            llamacpp_autostart=(
                False if cloud_model else _bool(os.getenv("LLAMACPP_AUTOSTART"), True)
            ),
            llamacpp_stop_after_run=_bool(
                os.getenv("LLAMACPP_STOP_AFTER_RUN"), True
            ),
            llamacpp_wait_seconds=_float(
                os.getenv("LLAMACPP_WAIT_SECONDS"), 180.0
            ),
            llamacpp_wait_interval=_float(
                os.getenv("LLAMACPP_WAIT_INTERVAL_SECONDS"), 2.0
            ),
            llamacpp_backend_path=os.getenv("LLAMACPP_BACKEND_PATH", "").strip(),
            llamacpp_reasoning=(
                os.getenv("LLAMACPP_REASONING", "off").strip().lower() or "off"
            ),
            llamacpp_extra_args=_words(os.getenv("LLAMACPP_EXTRA_ARGS")),
            ai_min_score=_int(os.getenv("AI_MIN_SCORE"), 6),
            ai_num_ctx=_int(os.getenv("AI_NUM_CTX"), 8192),
            ai_num_predict=_int(os.getenv("AI_NUM_PREDICT"), 400),
            ai_timeout=_float(os.getenv("AI_TIMEOUT_SECONDS"), 300.0),
            ai_retries=_int(os.getenv("AI_RETRIES"), 2),
            ai_keep_alive=os.getenv("AI_KEEP_ALIVE", "10m").strip(),
            ai_detail_recheck=_bool(os.getenv("AI_DETAIL_RECHECK"), False),
            ai_max_candidates=_int(os.getenv("AI_MAX_CANDIDATES"), 0),
            prefilter_enabled=_bool(os.getenv("PREFILTER_ENABLED"), True),
            icetrade_enabled=_bool(os.getenv("ICE_TRADE_ENABLED"), False),
            icetrade_max_pages=_int(os.getenv("ICE_TRADE_MAX_PAGES"), 15),
            fetch_details=_bool(os.getenv("FETCH_DETAILS"), True),
            detail_min_score=_int(os.getenv("DETAIL_MIN_SCORE"), 6),
            report_dir=report_dir,
            report_top_n=_int(os.getenv("REPORT_TOP_N"), 50),
            open_report=_bool(os.getenv("OPEN_REPORT"), False),
            telegram_enabled=_bool(os.getenv("TELEGRAM_ENABLED"), False),
            telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
            telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID", "").strip(),
            telegram_min_score=_int(os.getenv("TELEGRAM_MIN_SCORE"), 7),
            telegram_top_n=_int(os.getenv("TELEGRAM_TOP_N"), 20),
            telegram_send_report=os.getenv("TELEGRAM_SEND_REPORT", "changes").strip().lower(),
            telegram_alert_thread_id=_int(os.getenv("TELEGRAM_ALERT_THREAD_ID"), 0),
            telegram_topics_enabled=_bool(os.getenv("TELEGRAM_TOPICS_ENABLED"), False),
            telegram_thread_railway=_int(os.getenv("TELEGRAM_THREAD_RAILWAY"), 0),
            telegram_thread_construction=_int(os.getenv("TELEGRAM_THREAD_CONSTRUCTION"), 0),
            telegram_thread_equipment=_int(os.getenv("TELEGRAM_THREAD_EQUIPMENT"), 0),
            heartbeat_stale_hours=_int(os.getenv("HEARTBEAT_STALE_HOURS"), 12),
            ai_error_alert_rate=_float(os.getenv("AI_ERROR_ALERT_RATE"), 0.10),
            ai_error_alert_min_sample=_int(os.getenv("AI_ERROR_ALERT_MIN_SAMPLE"), 10),
            listing_drop_ratio=_float(os.getenv("LISTING_DROP_RATIO"), 0.5),
            listing_drop_min_baseline=_int(os.getenv("LISTING_DROP_MIN_BASELINE"), 20),
            zero_tenders_weekdays_only=_bool(os.getenv("ZERO_TENDERS_WEEKDAYS_ONLY"), True),
            schedule_interval_minutes=_int(os.getenv("SCHEDULE_INTERVAL_MINUTES"), 240),
            lookback_days=_int(os.getenv("LOOKBACK_DAYS"), 2),
            log_retention_days=_int(os.getenv("LOG_RETENTION_DAYS"), 30),
            data_dir=data_dir,
            logs_dir=logs_dir,
            db_path=_path(os.getenv("DB_PATH"), data_dir / "tender_bot.sqlite3"),
            criteria_path=_path(os.getenv("CRITERIA_PATH"), ROOT / "criteria.txt"),
            deep_dir=_path(os.getenv("DEEP_DIR"), data_dir / "deep"),
            deep_reports_dir=_path(os.getenv("DEEP_REPORTS_DIR"), report_dir / "deep"),
            deep_prices_path=_path(os.getenv("DEEP_PRICES_PATH"), data_dir / "prices.json"),
            model_mode=model_mode,
            deep_ai_url=deep_ai_url,
            deep_model_hint=os.getenv("DEEP_MODEL_HINT", default_hint).strip(),
            deep_ai_key=deep_ai_key,
            deep_model_name=deep_model_name,
            llamacpp_api_key=llamacpp_api_key,
            llamacpp_model_name=llamacpp_model_name,
            deep_min_score=_int(os.getenv("DEEP_MIN_SCORE"), 6),
            deep_max_documents=_int(os.getenv("DEEP_MAX_DOCUMENTS"), 12),
            deep_max_file_mb=_int(os.getenv("DEEP_MAX_FILE_MB"), 40),
            deep_max_chars_per_doc=_int(os.getenv("DEEP_MAX_CHARS_PER_DOC"), 60000),
            deep_max_total_chars=_int(os.getenv("DEEP_MAX_TOTAL_CHARS"), 600000),
        digest_live_cache_hours=_float(os.getenv("DIGEST_LIVE_CACHE_HOURS"), 1.0),
            deep_max_prompt_tokens=_int(os.getenv("DEEP_MAX_PROMPT_TOKENS"), 9000),
            deep_distill=_bool(os.getenv("DEEP_DISTILL"), True),
            deep_ttl_days=_int(os.getenv("DEEP_TTL_DAYS"), 7),
            # ``DEEP_TIMEOUT`` is the old, silently ignored spelling; keep it as a
        # fallback so an existing config.env does not lose its timeout.
        deep_timeout=_float(
            os.getenv("DEEP_TIMEOUT_SECONDS") or os.getenv("DEEP_TIMEOUT"), 3600.0
        ),
            deep_num_predict=_int(os.getenv("DEEP_NUM_PREDICT"), 4000),
            deep_alert_thread_id=_int(
                os.getenv("DEEP_ALERT_THREAD_ID"),
                _int(os.getenv("TELEGRAM_ALERT_THREAD_ID"), 0),
            ),
            deep_vision=_bool(os.getenv("DEEP_VISION"), True),
            deep_ocr=_bool(os.getenv("DEEP_OCR"), True),
            deep_ocr_engine=(
                os.getenv("DEEP_OCR_ENGINE", "auto").strip().lower() or "auto"
            ),
            deep_ocr_max_pages=_int(os.getenv("DEEP_OCR_MAX_PAGES"), 25),
            deep_ocr_dpi=_int(os.getenv("DEEP_OCR_DPI"), 300),
            deep_ocr_languages=(
                tuple(_list(os.getenv("DEEP_OCR_LANGUAGES"))) or ("ru", "en-US")
            ),
            deep_ocr_psm=_int(os.getenv("DEEP_OCR_PSM"), 3),
            deep_tesseract_exe=os.getenv("DEEP_TESSERACT_EXE", "").strip(),
            deep_tessdata_dir=_path(
                os.getenv("DEEP_TESSDATA_DIR"), data_dir / "tessdata"
            ),
            deep_price_web=_bool(os.getenv("DEEP_PRICE_WEB"), True),
            deep_price_sources_path=_path(
                os.getenv("DEEP_PRICE_SOURCES"), ROOT / "config" / "price_sources.json"
            ),
            deep_price_cache_hours=_float(
                os.getenv("DEEP_PRICE_CACHE_HOURS"), 24.0
            ),
            deep_price_llm_estimate=_bool(
                os.getenv("DEEP_PRICE_LLM_ESTIMATE"), True
            ),
            update_url=os.getenv("UPDATE_URL", "").strip(),
            update_check_minutes=_int(os.getenv("UPDATE_CHECK_MINUTES"), 60),
            control_url=os.getenv("CONTROL_URL", "").strip(),
            license_mode=(
                os.getenv("LICENSE_MODE", "enforce").strip().lower() or "enforce"
            ),
            license_path=_path(
                os.getenv("LICENSE_PATH"), ROOT / "config" / "license.key"
            ),
            search_web=_bool(os.getenv("SEARCH_WEB_ENABLED"), True),
            search_provider=(
                os.getenv("SEARCH_PROVIDER", "auto").strip().lower() or "auto"
            ),
            serper_api_key=os.getenv("SERPER_API_KEY", "").strip(),
            serpapi_key=os.getenv("SERPAPI_KEY", "").strip(),
            yandex_search_api_key=os.getenv("YANDEX_SEARCH_API_KEY", "").strip(),
            yandex_search_folder_id=os.getenv(
                "YANDEX_SEARCH_FOLDER_ID", ""
            ).strip(),
            search_web_max_results=_int(os.getenv("SEARCH_WEB_MAX_RESULTS"), 3),
            search_web_cache_hours=_float(
                os.getenv("SEARCH_WEB_CACHE_HOURS"), 168.0
            ),
            search_web_timeout=_float(os.getenv("SEARCH_WEB_TIMEOUT"), 30.0),
            ai_lock_wait_seconds=_float(
                os.getenv("AI_LOCK_WAIT_SECONDS"), 3600.0
            ),
            ai_lock_poll_seconds=_float(os.getenv("AI_LOCK_POLL_SECONDS"), 5.0),
            deep_autostart=(
                False if cloud_model else _bool(os.getenv("DEEP_AUTOSTART"), True)
            ),
            deep_stop_after_job=_bool(os.getenv("DEEP_STOP_AFTER_JOB"), True),
            deep_llama_executable=(
                os.getenv("DEEP_LLAMA_EXECUTABLE", "llama").strip() or "llama"
            ),
            deep_llama_args=(
                _words(os.getenv("DEEP_LLAMA_ARGS")) or DEFAULT_DEEP_LLAMA_ARGS
            ),
            deep_llama_log=_path(
                os.getenv("DEEP_LLAMA_LOG"), logs_dir / "qwen_deep.log"
            ),
            deep_start_timeout=_float(os.getenv("DEEP_START_TIMEOUT_SECONDS"), 180.0),
            deep_lock_wait_seconds=_float(
                os.getenv("DEEP_LOCK_WAIT_SECONDS"), 7200.0
            ),
            deep_button_cooldown_minutes=_int(
                os.getenv("DEEP_BUTTON_COOLDOWN_MINUTES"), 60
            ),
            deep_button_max_age_hours=_int(
                os.getenv("DEEP_BUTTON_MAX_AGE_HOURS"), 0
            ),
            deep_worker_poll_timeout=_int(
                os.getenv("DEEP_WORKER_POLL_TIMEOUT"), 25
            ),
            deep_worker_queue_interval=_float(
                os.getenv("DEEP_WORKER_QUEUE_INTERVAL"), 3.0
            ),
            deep_job_stale_hours=_int(os.getenv("DEEP_JOB_STALE_HOURS"), 6),
            scope_mode=(
                os.getenv("SCOPE_MODE", "off").strip().lower() or "off"
            ),
        )

    def validate(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self.report_dir.mkdir(parents=True, exist_ok=True)
        if not self.criteria_path.exists():
            raise FileNotFoundError(f"Не найден файл критериев: {self.criteria_path}")
        if not self.criteria_path.read_text(encoding="utf-8").strip():
            raise ValueError(f"Файл критериев пуст: {self.criteria_path}")
        if self.telegram_enabled and (not self.telegram_bot_token or not self.telegram_chat_id):
            raise ValueError(
                "TELEGRAM_ENABLED=true, но не заданы TELEGRAM_BOT_TOKEN и/или TELEGRAM_CHAT_ID"
            )
        if self.schedule_interval_minutes < 1:
            raise ValueError("SCHEDULE_INTERVAL_MINUTES должен быть >= 1")
        if self.lookback_days < 0:
            raise ValueError("LOOKBACK_DAYS должен быть >= 0")
        if self.max_pages_per_query < 1:
            raise ValueError("MAX_PAGES_PER_QUERY должен быть >= 1")
        if self.max_pages_per_keyword < 1:
            raise ValueError("MAX_PAGES_PER_KEYWORD должен быть >= 1")
        if self.report_top_n < 1:
            raise ValueError("REPORT_TOP_N должен быть >= 1")
        if self.ai_max_candidates < 0:
            raise ValueError("AI_MAX_CANDIDATES должен быть >= 0")
        if not 0 <= self.ai_min_score <= 10:
            raise ValueError("AI_MIN_SCORE должен быть от 0 до 10")
        if not 0 <= self.detail_min_score <= 10:
            raise ValueError("DETAIL_MIN_SCORE должен быть от 0 до 10")
        if not 0 <= self.telegram_min_score <= 10:
            raise ValueError("TELEGRAM_MIN_SCORE должен быть от 0 до 10")
        if self.telegram_send_report not in {"always", "changes", "daily"}:
            raise ValueError(
                "TELEGRAM_SEND_REPORT должен быть always, changes или daily; "
                f"получено: {self.telegram_send_report!r}"
            )
        if self.request_delay < 0:
            raise ValueError("REQUEST_DELAY_SECONDS должен быть >= 0")
        if self.max_retries < 1:
            raise ValueError("MAX_RETRIES должен быть >= 1")
        if self.ai_retries < 1:
            raise ValueError("AI_RETRIES должен быть >= 1")
        if self.ollama_wait_seconds < 0:
            raise ValueError("OLLAMA_WAIT_SECONDS должен быть >= 0")
        if self.ollama_wait_interval <= 0:
            raise ValueError("OLLAMA_WAIT_INTERVAL_SECONDS должен быть > 0")
        if not self.ollama_executable:
            raise ValueError("OLLAMA_EXECUTABLE не должен быть пустым")
        if self.model_mode not in {"auto", "cloud", "local"}:
            raise ValueError(
                "MODEL_MODE должен быть auto, cloud или local; "
                f"получено: {self.model_mode!r}"
            )
        if self.model_mode == "cloud" and self.ai_backend != "llamacpp":
            raise ValueError(
                "MODEL_MODE=cloud требует AI_BACKEND=llamacpp: "
                "облачный endpoint вызывается по OpenAI-совместимому протоколу"
            )
        if self.model_mode == "cloud" and self.deep_autostart:
            raise ValueError(
                "MODEL_MODE=cloud: DEEP_AUTOSTART должен быть false, "
                "иначе бот запустит локальную модель"
            )
        if self.model_mode == "cloud" and self.llamacpp_autostart:
            raise ValueError(
                "MODEL_MODE=cloud: LLAMACPP_AUTOSTART должен быть false, "
                "иначе бот запустит локальную модель шлюза"
            )
        if self.model_mode == "cloud" and self.ollama_autostart:
            raise ValueError(
                "MODEL_MODE=cloud: OLLAMA_AUTOSTART должен быть false, "
                "иначе бот запустит локальную Ollama"
            )
        if self.ai_backend not in {"llamacpp", "ollama"}:
            raise ValueError(
                "AI_BACKEND должен быть llamacpp или ollama; "
                f"получено: {self.ai_backend!r}"
            )
        if self.llamacpp_reasoning not in {"off", "on", "auto"}:
            raise ValueError(
                "LLAMACPP_REASONING должен быть off, on или auto; "
                f"получено: {self.llamacpp_reasoning!r}"
            )
        if self.llamacpp_gpu_layers < 0:
            raise ValueError("LLAMACPP_GPU_LAYERS должен быть >= 0")
        if self.llamacpp_wait_seconds < 0:
            raise ValueError("LLAMACPP_WAIT_SECONDS должен быть >= 0")
        if self.llamacpp_wait_interval <= 0:
            raise ValueError("LLAMACPP_WAIT_INTERVAL_SECONDS должен быть > 0")
        if self.ai_backend == "llamacpp" and self.llamacpp_autostart:
            if not self.llamacpp_model_path:
                raise ValueError(
                    "AI_BACKEND=llamacpp и LLAMACPP_AUTOSTART=true, но "
                    "LLAMACPP_MODEL_PATH не задан"
                )
        if not 0 <= self.deep_min_score <= 10:
            raise ValueError("DEEP_MIN_SCORE должен быть от 0 до 10")
        if self.deep_max_documents < 1:
            raise ValueError("DEEP_MAX_DOCUMENTS должен быть >= 1")
        if self.deep_max_file_mb < 1:
            raise ValueError("DEEP_MAX_FILE_MB должен быть >= 1")
        if self.deep_max_chars_per_doc < 500:
            raise ValueError("DEEP_MAX_CHARS_PER_DOC должен быть >= 500")
        if self.deep_max_total_chars < 1000:
            raise ValueError("DEEP_MAX_TOTAL_CHARS должен быть >= 1000")
        if self.digest_live_cache_hours <= 0:
            raise ValueError("DIGEST_LIVE_CACHE_HOURS должен быть > 0")
        if self.deep_max_prompt_tokens < 2000:
            raise ValueError("DEEP_MAX_PROMPT_TOKENS должен быть >= 2000")
        if self.deep_ttl_days < 1:
            raise ValueError("DEEP_TTL_DAYS должен быть >= 1")
        if self.deep_timeout <= 0:
            raise ValueError("DEEP_TIMEOUT_SECONDS должен быть > 0")
        if self.deep_num_predict < 200:
            raise ValueError("DEEP_NUM_PREDICT должен быть >= 200")
        if self.deep_alert_thread_id < 0:
            raise ValueError("DEEP_ALERT_THREAD_ID должен быть >= 0")
        if self.deep_ocr_max_pages < 1:
            raise ValueError("DEEP_OCR_MAX_PAGES должен быть >= 1")
        if not 50 <= self.deep_ocr_dpi <= 600:
            raise ValueError("DEEP_OCR_DPI должен быть от 50 до 600")
        if self.deep_ocr and not self.deep_ocr_languages:
            raise ValueError("DEEP_OCR_LANGUAGES не должен быть пустым")
        if self.deep_ocr_engine not in {"auto", "tesseract", "windows"}:
            raise ValueError(
                "DEEP_OCR_ENGINE должен быть auto, tesseract или windows; "
                f"получено: {self.deep_ocr_engine!r}"
            )
        if not 0 <= self.deep_ocr_psm <= 13:
            raise ValueError("DEEP_OCR_PSM должен быть от 0 до 13")
        if self.ai_lock_wait_seconds < 0:
            raise ValueError("AI_LOCK_WAIT_SECONDS должен быть >= 0")
        if self.ai_lock_poll_seconds <= 0:
            raise ValueError("AI_LOCK_POLL_SECONDS должен быть > 0")
        if self.deep_start_timeout < 0:
            raise ValueError("DEEP_START_TIMEOUT_SECONDS должен быть >= 0")
        if self.deep_lock_wait_seconds < 0:
            raise ValueError("DEEP_LOCK_WAIT_SECONDS должен быть >= 0")
        if self.deep_button_cooldown_minutes < 0:
            raise ValueError("DEEP_BUTTON_COOLDOWN_MINUTES должен быть >= 0")
        if self.deep_button_max_age_hours < 0:
            raise ValueError("DEEP_BUTTON_MAX_AGE_HOURS должен быть >= 0")
        if self.deep_worker_poll_timeout < 0:
            raise ValueError("DEEP_WORKER_POLL_TIMEOUT должен быть >= 0")
        if self.deep_worker_queue_interval <= 0:
            raise ValueError("DEEP_WORKER_QUEUE_INTERVAL должен быть > 0")
        if self.deep_job_stale_hours < 1:
            raise ValueError("DEEP_JOB_STALE_HOURS должен быть >= 1")
        if self.scope_mode not in {"off", "shadow", "on"}:
            raise ValueError(
                "SCOPE_MODE должен быть off, shadow или on; "
                f"получено: {self.scope_mode!r}"
            )
        if self.deep_autostart:
            if not self.deep_llama_executable:
                raise ValueError("DEEP_LLAMA_EXECUTABLE не должен быть пустым")
            if not self.deep_llama_args:
                raise ValueError("DEEP_LLAMA_ARGS не должен быть пустым")
        if self.heartbeat_stale_hours < 1:
            raise ValueError("HEARTBEAT_STALE_HOURS должен быть >= 1")
        if not 0 <= self.ai_error_alert_rate <= 1:
            raise ValueError("AI_ERROR_ALERT_RATE должен быть от 0 до 1")
        if self.ai_error_alert_min_sample < 1:
            raise ValueError("AI_ERROR_ALERT_MIN_SAMPLE должен быть >= 1")
        if not 0 < self.listing_drop_ratio <= 1:
            raise ValueError("LISTING_DROP_RATIO должен быть больше 0 и не больше 1")
        if self.listing_drop_min_baseline < 1:
            raise ValueError("LISTING_DROP_MIN_BASELINE должен быть >= 1")

    @property
    def criteria_text(self) -> str:
        return self.criteria_path.read_text(encoding="utf-8").strip()

    @property
    def effective_model_mode(self) -> str:
        """``cloud`` or ``local``; resolves the legacy ``auto`` mode.

        Old configs have no ``MODEL_MODE``. A remote endpoint or an API key
        means cloud; otherwise the old local llama.cpp setup is assumed.
        """
        if self.model_mode in {"cloud", "local"}:
            return self.model_mode
        url = self.deep_ai_url or self.llamacpp_url
        host = (urlsplit(url).hostname or "").lower()
        if self.deep_ai_key or host not in {"", "localhost", "127.0.0.1", "::1"}:
            return "cloud"
        return "local"

    @property
    def is_cloud_model(self) -> bool:
        return self.effective_model_mode == "cloud"

    @property
    def ai_model_name(self) -> str:
        """Human-readable model name for reports and DB rows."""
        if self.ai_backend == "llamacpp":
            return (
                self.llamacpp_model_name
                or Path(self.llamacpp_model_path).name
                or ("облако" if self.is_cloud_model else "llama.cpp")
            )
        return self.ollama_model

    @property
    def ai_wait_seconds(self) -> float:
        if self.ai_backend == "llamacpp":
            return self.llamacpp_wait_seconds
        return self.ollama_wait_seconds

    @property
    def ai_wait_interval(self) -> float:
        if self.ai_backend == "llamacpp":
            return self.llamacpp_wait_interval
        return self.ollama_wait_interval
