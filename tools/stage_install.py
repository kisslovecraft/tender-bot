"""Stage the runtime tree for the Inno Setup installer.

Copies only what a customer needs: source, scripts, docs and example config.
Never copies config.env, the database, logs, tests, .venv or the private key.
"""

from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

SKIP_DIRS = {
    ".git",
    ".venv",
    "archive",
    "backups",
    "data",
    "dist",
    "installer",
    "logs",
    "reports",
    "tests",
    "updates",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
}
SKIP_FILES = {
    "AGENTS.md",
    ".gitignore",
    "build_installer.bat",
    "config.env",
    "config/client.json",
    "config/gate.json",
    "config/license.key",
    "criteria.txt",
    "license.key",
    "license_private.pem",
    "pytest.ini",
    "requirements-dev.txt",
    "tools/make_control.py",
    "tools/make_license.py",
    "tools/make_update.py",
    "vm_license.key",
    "wrong.key",
}


def _skip_dir(part: str) -> bool:
    return part in SKIP_DIRS or part.startswith("dist")


def stage(root: Path, target: Path) -> list[str]:
    target = target.resolve()
    if target.exists():
        shutil.rmtree(target)
    copied: list[str] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(root)
        if any(_skip_dir(part) for part in relative.parts):
            continue
        posix = relative.as_posix()
        if posix in SKIP_FILES or path.name.startswith("config.env."):
            continue
        destination = target / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, destination)
        copied.append(posix)
    forbidden = [
        name
        for name in copied
        if name.startswith(("config.env", "license_private"))
    ]
    if forbidden:
        raise SystemExit(f"В установку попали секреты: {forbidden}")
    return copied


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Подготовить файлы для установщика")
    parser.add_argument("--root", default=str(ROOT))
    parser.add_argument("--out", default="dist/installer_src")
    args = parser.parse_args(argv)
    root = Path(args.root).resolve()
    target = Path(args.out)
    if not target.is_absolute():
        target = root / target
    copied = stage(root, target)
    print(f"Файлов для установщика: {len(copied)}")
    print(f"Папка: {target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
