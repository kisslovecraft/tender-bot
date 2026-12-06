"""Local backup of the database and the customer configuration.

The archive contains secrets from ``config.env``: it is meant for the
customer's own storage, not for sending to support (use ``--doctor`` for that).
"""

from __future__ import annotations

import json
import logging
import sqlite3
import tempfile
import zipfile
from datetime import datetime
from pathlib import Path

from . import __version__

log = logging.getLogger(__name__)

CONFIG_FILES = (
    "config.env",
    "config/client.json",
    "config/gate.json",
    "config/price_sources.json",
    "config/license.key",
    "criteria.txt",
)


def _copy_database(source: Path, target: Path) -> bool:
    if not source.exists():
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
    source_conn = sqlite3.connect(f"file:{source}?mode=ro", uri=True, timeout=10)
    try:
        target_conn = sqlite3.connect(target)
        try:
            source_conn.backup(target_conn)
        finally:
            target_conn.close()
    finally:
        source_conn.close()
    return True


def create_backup(config, out_dir: Path | None = None) -> Path:
    """Zip the database snapshot and the config files; return the archive path."""
    root = Path(getattr(config, "root", Path.cwd()))
    out_dir = Path(out_dir or root / "backups").resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    target = out_dir / f"tenderbot_{stamp}.zip"
    db_path = Path(getattr(config, "db_path", root / "data" / "tender_bot.sqlite3"))

    with tempfile.TemporaryDirectory() as tmp:
        snapshot = Path(tmp) / db_path.name
        has_db = _copy_database(db_path, snapshot)
        with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
            if has_db:
                archive.write(snapshot, f"data/{db_path.name}")
            for name in CONFIG_FILES:
                path = root / name
                if path.exists():
                    archive.write(path, name)
            archive.writestr(
                "backup.json",
                json.dumps(
                    {
                        "tender_bot": __version__,
                        "created_at": datetime.now().isoformat(timespec="seconds"),
                        "database": str(db_path),
                        "has_database": has_db,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
            )
    return target


def run_backup(config, out_dir: Path | None = None) -> int:
    target = create_backup(config, out_dir)
    size_mb = target.stat().st_size / 1024**2
    print(f"Резервная копия: {target} ({size_mb:.1f} МБ)")
    print(
        "В архиве есть config.env с токенами — храните его в защищённом месте, "
        "для поддержки используйте --doctor."
    )
    return 0
