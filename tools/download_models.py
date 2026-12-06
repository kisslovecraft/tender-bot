"""Download the two local GGUF models used by TenderBot.

Run through ``install_models.bat`` for a normal installation. The script keeps
the default file layout under ``data/models`` and prints the values to put into
``config.env``. It does not start llama-server.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

GEMMA_REPO = "ggml-org/gemma-4-E4B-it-GGUF"
GEMMA_PATTERN = "*Q4_0*.gguf"
QWEN_REPO = "unsloth/Qwen3.6-35B-A3B-MTP-GGUF"
QWEN_PATTERN = "*IQ4_XS*.gguf"
QWEN4_REPO = "unsloth/Qwen4-35B-A3B-GGUF"
QWEN4_PATTERNS = [
    "UD-IQ4_XS/*.gguf",
    "MTP/mtp-Qwen4-35B-A3B-Q8_0.gguf",
]


def _download(repo: str, pattern: str | list[str], dest: Path) -> None:
    # Xet was much slower than the regular CDN on a 30 GB split model and
    # could stall with zero sockets; plain HTTP resumes and is predictable.
    os.environ.setdefault("HF_HUB_DISABLE_XET", "1")
    try:
        from huggingface_hub import snapshot_download
    except ImportError:
        raise SystemExit(
            "Нет huggingface_hub. Установите: "
            ".venv\\Scripts\\python.exe -m pip install huggingface_hub"
        )
    patterns = [pattern] if isinstance(pattern, str) else pattern
    print(f"Скачиваю {repo} ({', '.join(patterns)}) в {dest} ...")
    try:
        snapshot_download(
            repo_id=repo,
            allow_patterns=patterns,
            local_dir=str(dest),
        )
    except Exception as exc:  # noqa: BLE001 - gated repos need a token
        raise SystemExit(
            "Не удалось скачать модель. Если репозиторий закрыт лицензией, "
            "примите условия на huggingface.co и выполните "
            "`huggingface-cli login` (или задайте HF_TOKEN).\n"
            f"Ошибка: {exc}"
        )


def _find(dest: Path, pattern: str) -> list[Path]:
    return sorted(dest.rglob(pattern))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Скачать GGUF-модели TenderBot")
    parser.add_argument("--dest", default="data/models", help="куда скачивать")
    parser.add_argument("--skip-gemma", action="store_true")
    parser.add_argument(
        "--with-qwen",
        action="store_true",
        help="скачать Qwen заранее (иначе llama-server скачает его сам по -hf)",
    )
    parser.add_argument(
        "--qwen4",
        action="store_true",
        help="скачать Qwen4-35B-A3B UD-IQ4_XS (две части, ~30 ГБ) в <dest>/Qwen4-35B-A3B",
    )
    parser.add_argument(
        "--write-config",
        action="store_true",
        help="прописать LLAMACPP_MODEL_PATH в config.env",
    )
    args = parser.parse_args(argv)
    dest = Path(args.dest)
    dest.mkdir(parents=True, exist_ok=True)

    if not args.skip_gemma:
        _download(GEMMA_REPO, GEMMA_PATTERN, dest / "gemma")
    if args.with_qwen:
        _download(QWEN_REPO, QWEN_PATTERN, dest / "qwen")
    if args.qwen4:
        _download(QWEN4_REPO, QWEN4_PATTERNS, dest / "Qwen4-35B-A3B")

    print()
    gemma = [path.resolve() for path in _find(dest, "*Q4_0*.gguf")]
    qwen = [path.resolve() for path in _find(dest, "*IQ4_XS*.gguf")]
    qwen4 = [
        path.resolve()
        for path in _find(dest, "*Qwen4-35B-A3B-UD-IQ4_XS*.gguf")
        if "00002-of-00002" not in path.name
    ]
    if gemma:
        print(f"LLAMACPP_MODEL_PATH={gemma[0]}")
    if qwen:
        print("Qwen deep model: llama-server найдёт его по -hf, путь не нужен.")
    if qwen4:
        print(f"Qwen4 (first shard): {qwen4[0]}")
    print()
    if args.write_config and gemma:
        env_path = Path("config.env")
        if not env_path.exists():
            print("config.env не найден — пропишите LLAMACPP_MODEL_PATH вручную.")
            return 0
        lines = env_path.read_text(encoding="utf-8-sig").splitlines()
        output = []
        replaced = False
        for line in lines:
            if line.startswith("LLAMACPP_MODEL_PATH="):
                output.append(f"LLAMACPP_MODEL_PATH={gemma[0]}")
                replaced = True
            else:
                output.append(line)
        if not replaced:
            output.append(f"LLAMACPP_MODEL_PATH={gemma[0]}")
        env_path.write_text("\n".join(output) + "\n", encoding="utf-8")
        print(f"config.env обновлён: {gemma[0]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
