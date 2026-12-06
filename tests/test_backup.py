from __future__ import annotations

import sqlite3
import zipfile

from tender_bot.backup import create_backup
from tender_bot.db import Database


def test_backup_contains_database_and_config(config):
    database = Database(config.db_path)
    database.init()
    database.close()
    (config.root / "config").mkdir(exist_ok=True)
    (config.root / "config" / "client.json").write_text(
        '{"company": "Тест"}', encoding="utf-8"
    )
    (config.root / "config.env").write_text(
        "TELEGRAM_BOT_TOKEN=secret\n", encoding="utf-8"
    )

    path = create_backup(config)

    assert path.exists()
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
    assert f"data/{config.db_path.name}" in names
    assert "config/client.json" in names
    assert "config.env" in names
    assert "backup.json" in names


def test_backup_database_is_a_valid_sqlite_copy(config, tmp_path):
    database = Database(config.db_path)
    database.init()
    database.close()

    path = create_backup(config)

    with zipfile.ZipFile(path) as archive:
        archive.extract(f"data/{config.db_path.name}", tmp_path)
    copy = tmp_path / "data" / config.db_path.name
    conn = sqlite3.connect(copy)
    try:
        count = conn.execute("SELECT COUNT(*) FROM tenders").fetchone()[0]
    finally:
        conn.close()
    assert count == 0
