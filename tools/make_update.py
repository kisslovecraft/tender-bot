"""Build a signed update archive and ``version.json`` for TenderBot.

Upload both files to the seller's hosting and point the customer installations
at the manifest::

    python tools/make_update.py --version 1.1.1 --notes "fix goszakupki markup"

The archive contains only runtime files: no config, no database, no logs and
never the license private key.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import zipfile
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tender_bot import __version__
from tender_bot.updates import (
    UpdateError,
    sign_manifest,
    verify_manifest_document,
)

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
    "config.env",
    "config/client.json",
    "config/gate.json",
    "config/license.key",
    "criteria.txt",
    "build_installer.bat",
    "pytest.ini",
    "requirements-dev.txt",
    "tools/make_control.py",
    "tools/make_license.py",
    "tools/make_update.py",
    "license.key",
    "license_private.pem",
    "vm_license.key",
    "wrong.key",
}


def _skip_dir(part: str) -> bool:
    return part in SKIP_DIRS or part.startswith("dist")


def build_archive(root: Path, target: Path) -> list[str]:
    included: list[str] = []
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(root.rglob("*")):
            if not path.is_file():
                continue
            relative = path.relative_to(root).as_posix()
            if any(_skip_dir(part) for part in path.relative_to(root).parts):
                continue
            if relative in SKIP_FILES or path.name.startswith("config.env."):
                continue
            archive.write(path, relative)
            included.append(relative)
    return included


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=f"Сборка подписанного обновления TenderBot (текущая {__version__})"
    )
    parser.add_argument("--version", default="", help="версия обновления")
    parser.add_argument(
        "--inspect",
        metavar="FILE",
        default="",
        help="проверить подпись и содержимое готового version.json",
    )
    parser.add_argument("--notes", default="", help="что изменилось")
    parser.add_argument(
        "--url",
        default="",
        help="адрес архива (по умолчанию имя файла рядом с version.json)",
    )
    parser.add_argument("--min-version", default="", help="минимальная версия")
    parser.add_argument("--root", default=str(ROOT), help="корень проекта")
    parser.add_argument("--out-dir", default="dist", help="куда положить файлы")
    parser.add_argument(
        "--private-key",
        default=str(ROOT / "license_private.pem"),
        help="приватный ключ подписи",
    )
    parser.add_argument("--zip-name", default="", help="имя архива")
    args = parser.parse_args(argv)

    if args.inspect:
        path = Path(args.inspect)
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
            manifest = verify_manifest_document(document)
        except (OSError, ValueError, UpdateError) as exc:
            print(f"Манифест не прошёл проверку: {exc}")
            return 1
        print("Подпись: OK")
        print(f"Версия:  {manifest.version}")
        print(f"Архив:   {manifest.url}")
        print(f"SHA-256: {manifest.sha256}")
        print(f"Заметки: {manifest.notes or '—'}")
        return 0

    if not args.version:
        parser.error("--version обязателен (или укажите --inspect FILE)")

    root = Path(args.root).resolve()
    out_dir = (root / args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    zip_name = args.zip_name or f"tenderbot-{args.version}.zip"
    archive_path = out_dir / zip_name

    included = build_archive(root, archive_path)
    if any(name.startswith(("config.env", "license_private")) for name in included):
        raise SystemExit("В архив попали секреты — сборка остановлена.")
    digest = sha256_file(archive_path)
    payload = {
        "version": args.version,
        "url": args.url or zip_name,
        "sha256": digest,
        "notes": args.notes,
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "min_version": args.min_version,
    }
    private_key = Path(args.private_key)
    if not private_key.exists():
        raise SystemExit(f"Нет приватного ключа {private_key}")
    manifest = sign_manifest(payload, private_key.read_bytes())
    manifest_path = out_dir / "version.json"
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    print(f"Архив:    {archive_path}")
    print(f"Файлов:   {len(included)}")
    print(f"Размер:   {archive_path.stat().st_size / 1024**2:.2f} МБ")
    print(f"SHA-256:  {digest}")
    print(f"Манифест: {manifest_path}")
    print(f"Версия:   {args.version}")
    print()
    print("Загрузите оба файла на хостинг и пропишите у клиентов:")
    print(f"  UPDATE_URL=https://<сайт>/<путь>/{manifest_path.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
