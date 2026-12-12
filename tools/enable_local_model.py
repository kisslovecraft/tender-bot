"""Switch TenderBot between the cloud default and the local model add-on.

The local model is a separately sold module: this tool only flips config.env
and fills the paths that ``install_llama.bat`` / ``install_models.bat`` put on
disk. It never downloads or deletes model files.

Usage (normally through ``local_model\\install.bat``)::

    .venv\\Scripts\\python.exe tools\\enable_local_model.py --enable
    .venv\\Scripts\\python.exe tools\\enable_local_model.py --enable --qwen4
    .venv\\Scripts\\python.exe tools\\enable_local_model.py --disable
"""

from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tender_bot.config import DEFAULT_DEEP_LLAMA_ARGS  # noqa: E402

LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


def _ensure_env(root: Path) -> Path:
    path = root / "config.env"
    if not path.exists():
        example = root / "config.example.env"
        if not example.exists():
            raise SystemExit(
                f"Нет {path} и {example}: сначала запустите install.bat."
            )
        shutil.copyfile(example, path)
        print(f"Создан {path} из config.example.env.")
    return path


def _read_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError:
        return values
    for line in text.splitlines():
        if "=" not in line or line.lstrip().startswith("#"):
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip()
    return values


def _write_env(path: Path, values: dict[str, str]) -> None:
    """Replace existing keys in place and append the missing ones."""
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except OSError as exc:
        raise SystemExit(f"Не найден {path}: {exc}") from exc
    output: list[str] = []
    seen: set[str] = set()
    for line in lines:
        stripped = line.lstrip()
        if "=" in line and not stripped.startswith("#"):
            key = line.split("=", 1)[0].strip()
            if key in values:
                output.append(f"{key}={values[key]}")
                seen.add(key)
                continue
        output.append(line)
    for key, value in values.items():
        if key not in seen:
            output.append(f"{key}={value}")
    path.write_text("\n".join(output) + "\n", encoding="utf-8")


def _first(paths: list[Path]) -> Path | None:
    return paths[0] if paths else None


def _arg_path(path: Path, root: Path) -> str:
    """Relative paths avoid quoting problems in ``DEEP_LLAMA_ARGS``."""
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return str(path)


def _find_models(root: Path) -> tuple[Path | None, Path | None, Path | None]:
    models = root / "data" / "models"
    gemma = _first(sorted(models.rglob("*Q4_0*.gguf")))
    qwen = _first(sorted((models / "qwen").rglob("*IQ4_XS*.gguf")))
    qwen4 = _first(
        sorted(models.rglob("*Qwen4-35B-A3B-UD-IQ4_XS-00001-of-00002.gguf"))
    )
    return gemma, qwen, qwen4


def _qwen4_args(root: Path, model: Path) -> list[str]:
    args = [
        "-m",
        _arg_path(model, root),
        "--load-mode",
        "mmap",
        "--lazy-mode",
        "on",
        "-ot",
        "per_layer_token_embd=CPU",
        "-ngl",
        "999",
        "-ncmoe",
        "34",
        "--moe-cache-mib",
        "2048",
        "-t",
        "6",
        "-fa",
        "on",
        "-c",
        "32768",
        "--cache-type-k",
        "q8_0",
        "--cache-type-v",
        "q8_0",
    ]
    mtp = _first(
        sorted(
            (root / "data" / "models").rglob("mtp-Qwen4-35B-A3B-Q8_0.gguf")
        )
    )
    if mtp is not None:
        args.extend(
            [
                "--spec-type",
                "draft-mtp",
                "--spec-draft-model",
                _arg_path(mtp, root),
                "--spec-draft-n-max",
                "2",
            ]
        )
    return args


def _qwen36_args(model: Path, root: Path) -> list[str]:
    return [
        "-m",
        _arg_path(model, root),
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
    ]


def _is_local(url: str) -> bool:
    return (urlsplit(url).hostname or "").lower() in LOCAL_HOSTS


def enable(root: Path, *, qwen4: bool = False) -> int:
    env_path = _ensure_env(root)
    current = _read_env(env_path)
    gemma, qwen, qwen4_model = _find_models(root)
    server = root / "bin" / "llama" / "llama-server.exe"

    values: dict[str, str] = {
        "MODEL_MODE": "local",
        "AI_BACKEND": "llamacpp",
        "LLAMACPP_URL": "http://127.0.0.1:8080",
        "LLAMACPP_AUTOSTART": "true",
        "OLLAMA_AUTOSTART": "false",
        "DEEP_AI_URL": "http://127.0.0.1:8081",
        "DEEP_AUTOSTART": "true",
        "DEEP_MODEL_HINT": "qwen",
        "DEEP_TIMEOUT_SECONDS": current.get("DEEP_TIMEOUT_SECONDS", "3600"),
    }
    if server.exists():
        values["LLAMACPP_EXECUTABLE"] = str(server)
        values["DEEP_LLAMA_EXECUTABLE"] = str(server)
    if gemma is not None:
        values["LLAMACPP_MODEL_PATH"] = str(gemma)

    if qwen4 and qwen4_model is not None:
        values["DEEP_LLAMA_ARGS"] = " ".join(_qwen4_args(root, qwen4_model))
    elif qwen is not None:
        values["DEEP_LLAMA_ARGS"] = " ".join(_qwen36_args(qwen, root))
    else:
        # No local Qwen file yet: llama-server downloads it from ``-hf`` on
        # first start. The add-on installer normally pre-downloads it.
        values["DEEP_LLAMA_ARGS"] = " ".join(DEFAULT_DEEP_LLAMA_ARGS)

    _write_env(env_path, values)
    print("Локальный модуль включён: MODEL_MODE=local")
    if gemma is None:
        print("  [!] Gemma не найдена в data/models — шлюз не запустится.")
    if qwen4 and qwen4_model is not None:
        print(f"  глубокий разбор: Qwen4 {qwen4_model}")
    elif qwen is not None:
        print(f"  глубокий разбор: Qwen3.6 {qwen}")
    else:
        print("  глубокий разбор: модель будет скачана по -hf при первом запуске")
    if not server.exists():
        print("  [!] bin\\llama\\llama-server.exe не найден — запустите install_llama.bat.")
    print("Проверка: .venv\\Scripts\\python.exe run.py --check")
    return 0


def disable(root: Path) -> int:
    env_path = _ensure_env(root)
    current = _read_env(env_path)
    values: dict[str, str] = {
        "MODEL_MODE": "cloud",
        "LLAMACPP_AUTOSTART": "false",
        "OLLAMA_AUTOSTART": "false",
        "DEEP_AUTOSTART": "false",
        "DEEP_MODEL_HINT": "",
    }
    if _is_local(current.get("DEEP_AI_URL", "")):
        values["DEEP_AI_URL"] = ""
    if _is_local(current.get("LLAMACPP_URL", "")):
        values["LLAMACPP_URL"] = ""
    _write_env(env_path, values)
    print("Локальный модуль выключен: MODEL_MODE=cloud")
    print("Укажите облачные DEEP_AI_URL / DEEP_AI_KEY / DEEP_MODEL_NAME.")
    print("Проверка: .venv\\Scripts\\python.exe run.py --check")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Включить или выключить локальную модель")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--enable", action="store_true", help="MODEL_MODE=local")
    mode.add_argument("--disable", action="store_true", help="MODEL_MODE=cloud")
    parser.add_argument("--qwen4", action="store_true", help="использовать Qwen4")
    parser.add_argument("--root", default=str(ROOT), help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    root = Path(args.root).resolve()
    if args.disable:
        return disable(root)
    return enable(root, qwen4=args.qwen4)


if __name__ == "__main__":
    raise SystemExit(main())
