"""Diagnostics bundle for support: hardware, config and logs without secrets."""

from __future__ import annotations

import json
import logging
import os
import platform
import shutil
import sqlite3
import subprocess
import sys
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from . import __version__

log = logging.getLogger(__name__)

SENSITIVE = (
    "TOKEN",
    "KEY",
    "SECRET",
    "PASSWORD",
    "CHAT_ID",
    "PHONE",
    "API_ID",
    "API_HASH",
)
LOG_TAIL_LINES = 400
MIN_RAM_GB = 16.0
MIN_DEEP_RAM_GB = 32.0
MIN_DEEP_VRAM_GB = 8.0
MIN_FREE_DISK_GB = 40.0


def mask_secrets(text: str) -> str:
    """Hide values of token/key/password lines, keep the key names."""
    lines: list[str] = []
    for line in str(text or "").splitlines():
        stripped = line.lstrip()
        if "=" in line and not stripped.startswith("#"):
            name, _value = line.split("=", 1)
            if any(word in name.upper() for word in SENSITIVE):
                lines.append(f"{name}=***")
                continue
        lines.append(line)
    return "\n".join(lines)


def _run(command: list[str], timeout: float = 10.0) -> str:
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    raw = result.stdout or b""
    # Windows console tools write OEM code page bytes, not UTF-8.
    for encoding in ("utf-8", "cp866", "cp1251"):
        try:
            return raw.decode(encoding).strip()
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace").strip()


def total_ram_gb() -> float:
    if os.name == "nt":
        try:
            import ctypes

            class MemoryStatus(ctypes.Structure):
                _fields_ = [
                    ("length", ctypes.c_ulong),
                    ("memory_load", ctypes.c_ulong),
                    ("total_phys", ctypes.c_ulonglong),
                    ("avail_phys", ctypes.c_ulonglong),
                    ("total_page_file", ctypes.c_ulonglong),
                    ("avail_page_file", ctypes.c_ulonglong),
                    ("total_virtual", ctypes.c_ulonglong),
                    ("avail_virtual", ctypes.c_ulonglong),
                    ("avail_extended_virtual", ctypes.c_ulonglong),
                ]

            status = MemoryStatus()
            status.length = ctypes.sizeof(MemoryStatus)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                return round(status.total_phys / 1024**3, 1)
        except (AttributeError, OSError):
            pass
        return 0.0
    try:
        pages = os.sysconf("SC_PHYS_PAGES")
        page_size = os.sysconf("SC_PAGE_SIZE")
        return round(pages * page_size / 1024**3, 1)
    except (AttributeError, ValueError, OSError):
        return 0.0


def gpu_info() -> tuple[str, float]:
    """(name, VRAM GB) from nvidia-smi; empty name when there is no NVIDIA."""
    output = _run(
        [
            "nvidia-smi",
            "--query-gpu=name,memory.total",
            "--format=csv,noheader,nounits",
        ]
    )
    if not output:
        return "", 0.0
    first = output.splitlines()[0]
    parts = [part.strip() for part in first.split(",")]
    if len(parts) < 2:
        return first, 0.0
    try:
        vram = round(float(parts[1]) / 1024, 1)
    except ValueError:
        vram = 0.0
    return parts[0], vram


def _task_status(name: str) -> str:
    output = _run(["schtasks", "/Query", "/TN", name, "/FO", "LIST"], timeout=8)
    if not output:
        return "не найдена"
    for line in output.splitlines():
        if line.lower().startswith(("status:", "состояние:")):
            return line.split(":", 1)[1].strip()
    return "есть"


def _db_summary(path: Path) -> dict:
    summary = {"exists": path.exists(), "size_mb": 0.0, "tenders": None, "queue": None}
    if not path.exists():
        return summary
    summary["size_mb"] = round(path.stat().st_size / 1024**2, 1)
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    except sqlite3.Error:
        return summary
    try:
        for key, table, where in (
            ("tenders", "tenders", ""),
            ("queue", "review_queue", " WHERE state = 'pending'"),
        ):
            try:
                row = conn.execute(f"SELECT COUNT(*) FROM {table}{where}").fetchone()
                summary[key] = int(row[0]) if row else 0
            except sqlite3.Error:
                summary[key] = None
    finally:
        conn.close()
    return summary


def _model_paths(config) -> list[Path]:
    paths: list[Path] = []
    root = Path(getattr(config, "root", Path.cwd()))
    models_dir = root / "data" / "models"
    if models_dir.exists():
        paths.extend(sorted(models_dir.rglob("*.gguf")))
    explicit = [
        str(getattr(config, "llamacpp_model_path", "") or ""),
        *[str(arg) for arg in (getattr(config, "deep_llama_args", ()) or ())],
    ]
    for text in explicit:
        if text.lower().endswith(".gguf"):
            candidate = Path(text)
            if candidate not in paths:
                paths.append(candidate)
    return paths


@dataclass
class DoctorReport:
    lines: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    versions: dict = field(default_factory=dict)

    def add(self, text: str = "") -> None:
        self.lines.append(text)

    def problem(self, text: str) -> None:
        self.problems.append(text)
        self.lines.append(f"  [!] {text}")

    def text(self) -> str:
        body = "\n".join(self.lines)
        if self.problems:
            body += "\n\nПроблемы:\n" + "\n".join(f"- {item}" for item in self.problems)
        else:
            body += "\n\nПроблемы: не найдены."
        return body


def build_report(config, *, db_path: Path | None = None) -> DoctorReport:
    report = DoctorReport()
    root = Path(getattr(config, "root", Path.cwd()))
    db_path = Path(db_path or getattr(config, "db_path", root / "data" / "tender_bot.sqlite3"))
    ram = total_ram_gb()
    gpu, vram = gpu_info()
    venv_python = root / ".venv" / "Scripts" / "python.exe"
    cloud = bool(getattr(config, "is_cloud_model", False))
    executable = str(getattr(config, "deep_llama_executable", "") or "")
    models = [] if cloud else _model_paths(config)

    report.add(f"TenderBot {__version__} — диагностика")
    report.add(f"Время: {datetime.now().strftime('%Y-%m-%d %H:%M')}")
    report.add(f"ОС: {platform.platform()}")
    report.add(f"Python: {platform.python_version()} ({sys.executable})")
    report.add(f".venv: {'есть' if venv_python.exists() else 'НЕТ'}")
    report.add(f"Память: {ram:.1f} ГБ" if ram else "Память: не определена")
    report.add(f"GPU: {gpu}, {vram:.1f} ГБ VRAM" if gpu else "GPU: NVIDIA не найден")

    try:
        usage = shutil.disk_usage(root)
        free_gb = usage.free / 1024**3
        report.add(f"Диск: свободно {free_gb:.1f} ГБ")
    except OSError:
        free_gb = 0.0
        report.add("Диск: не удалось определить")

    report.add(f"Модель: {'облако' if cloud else 'локальная'}")
    if cloud:
        deep_url = str(getattr(config, "deep_ai_url", "") or "").strip()
        gate_url = str(getattr(config, "llamacpp_url", "") or "").strip()
        report.add(f"Глубокий разбор: {deep_url or 'DEEP_AI_URL не задан'}")
        report.add(f"Шлюз: {gate_url or 'LLAMACPP_URL не задан'}")
        if not deep_url:
            report.problem(
                "DEEP_AI_URL не задан — глубокий разбор не запустится, "
                "пока не указан облачный endpoint"
            )
    else:
        report.add(f"llama-server: {executable or 'не задан'}")
        if executable and not Path(executable).exists():
            report.problem(f"llama-server не найден: {executable}")
        existing = [path for path in models if path.exists()]
        if existing:
            total = sum(path.stat().st_size for path in existing)
            report.add(f"Модели: {len(existing)} файл(ов), {total / 1024**3:.1f} ГБ")
            for path in existing[:6]:
                report.add(f"  {path} ({path.stat().st_size / 1024**3:.1f} ГБ)")
        else:
            report.add("Модели: не найдены")
            report.problem("GGUF-модели не найдены — глубокий разбор не запустится")
        for path in models:
            if not path.exists():
                report.problem(f"путь к модели не существует: {path}")

    config_path = root / "config.env"
    client_path = root / "config" / "client.json"
    report.add(f"config.env: {'есть' if config_path.exists() else 'НЕТ'}")
    report.add(f"config/client.json: {'есть' if client_path.exists() else 'НЕТ'}")
    if not config_path.exists():
        report.problem("нет config.env — запустите install.bat")
    if not str(getattr(config, "telegram_bot_token", "") or "").strip():
        report.problem("не задан TELEGRAM_BOT_TOKEN — дайджест не отправится")
    has_search = any(
        str(getattr(config, name, "") or "").strip()
        for name in ("serper_api_key", "serpapi_key", "yandex_search_api_key")
    )
    if not has_search:
        report.add("Поиск цен: ключей нет, только каталог/поставщики/оценка модели")

    from .licensing import license_status

    report.add(f"Лицензия: {license_status(config).message}")

    summary = _db_summary(db_path)
    if summary["exists"]:
        report.add(
            f"База: {summary['size_mb']} МБ, тендеров {summary['tenders']}, "
            f"в очереди разбора {summary['queue']}"
        )
    else:
        report.add("База: ещё не создана")

    if os.name == "nt":
        tasks = {
            name: _task_status(name)
            for name in ("TenderBotCollect", "TenderBotReview", "TenderBotDigestLive")
        }
        report.add("Задачи: " + ", ".join(f"{k} — {v}" for k, v in tasks.items()))
        for name, status in tasks.items():
            if status == "не найдена":
                report.problem(f"задача {name} не зарегистрирована")

    if ram and ram < MIN_RAM_GB:
        report.problem(f"меньше {MIN_RAM_GB:.0f} ГБ RAM — шлюзу может не хватить памяти")
    if not cloud and vram and vram < MIN_DEEP_VRAM_GB and ram and ram < MIN_DEEP_RAM_GB:
        report.problem(
            "для глубокого разбора нужно 8+ ГБ VRAM или 32 ГБ RAM — "
            "на этой машине разбор будет очень медленным"
        )
    if not cloud and free_gb and free_gb < MIN_FREE_DISK_GB:
        report.problem(
            f"свободно {free_gb:.0f} ГБ — моделям нужно около "
            f"{MIN_FREE_DISK_GB:.0f} ГБ"
        )

    report.versions = {
        "tender_bot": __version__,
        "model_mode": "cloud" if cloud else "local",
        "python": platform.python_version(),
        "platform": platform.platform(),
        "ram_gb": ram,
        "gpu": gpu,
        "vram_gb": vram,
        "free_disk_gb": round(free_gb, 1),
        "models": [str(path) for path in models],
        "db": summary,
    }
    return report


def _tail(path: Path, lines: int = LOG_TAIL_LINES) -> str:
    if not path.exists():
        return ""
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            return "".join(handle.readlines()[-lines:])
    except OSError:
        return ""


def write_bundle(config, out_dir: Path | None = None) -> Path:
    """Write a zip with the report, redacted config and log tails."""
    root = Path(getattr(config, "root", Path.cwd()))
    out_dir = Path(out_dir or getattr(config, "report_dir", root / "reports"))
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    target = out_dir / f"doctor_{stamp}.zip"

    report = build_report(config)
    config_text = ""
    config_path = root / "config.env"
    if config_path.exists():
        config_text = mask_secrets(
            config_path.read_text(encoding="utf-8-sig", errors="replace")
        )

    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("report.txt", report.text() + "\n")
        archive.writestr(
            "versions.json",
            json.dumps(report.versions, ensure_ascii=False, indent=2),
        )
        if config_text:
            archive.writestr("config.redacted.env", config_text)
        for name in ("tender_bot.log", "worker.log", "qwen_deep.log"):
            tail = _tail(Path(getattr(config, "logs_dir", root / "logs")) / name)
            if tail:
                archive.writestr(f"logs/{name}", tail)
    return target


def run_doctor(config) -> int:
    report = build_report(config)
    print(report.text())
    target = write_bundle(config)
    print(f"\nАрхив для поддержки: {target}")
    return 0
