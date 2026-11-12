"""One-off: normalize goszakupki external_ids that were stored short (auc + 7).

OVERTIGHT 6 rows had length(external_id)=10 (old icetrade mapping without
zero-padding). If the zero-padded counterpart exists — the short row is a
duplicate and is removed; otherwise the id is padded in place (and any
icetrade_cards mapping is updated). Usage: python scripts/migrate_goszakupki_ids.py
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tender_bot.config import Config  # noqa: E402
from tender_bot.db import Database  # noqa: E402

config = Config.load()
db = Database(config.db_path)
db.init()

short_rows = db.conn.execute(
    "SELECT external_id FROM tenders WHERE source='goszakupki' AND length(external_id)=10 "
    "ORDER BY external_id"
).fetchall()
print("до: строк goszakupki с length=10:", len(short_rows))

removed = 0
padded = 0
for row in short_rows:
    short = row["external_id"]
    digits = short[3:]
    padded_id = "auc" + digits.rjust(10, "0")
    counterpart = db.conn.execute(
        "SELECT 1 FROM tenders WHERE source='goszakupki' AND external_id=?", (padded_id,)
    ).fetchone()
    if counterpart:
        db.conn.execute(
            "DELETE FROM tenders WHERE source='goszakupki' AND external_id=?", (short,)
        )
        db.conn.execute(
            "DELETE FROM icetrade_cards WHERE source='goszakupki' AND external_id=?",
            (short,),
        )
        removed += 1
    else:
        db.conn.execute(
            "UPDATE tenders SET external_id=? WHERE source='goszakupki' AND external_id=?",
            (padded_id, short),
        )
        db.conn.execute(
            "UPDATE icetrade_cards SET external_id=? WHERE source='goszakupki' AND external_id=?",
            (padded_id, short),
        )
        padded += 1
db.conn.commit()

after = db.conn.execute(
    "SELECT COUNT(*) AS n FROM tenders WHERE source='goszakupki' AND length(external_id)=10"
).fetchone()["n"]
total_gz = db.conn.execute(
    "SELECT COUNT(*) FROM tenders WHERE source='goszakupki'"
).fetchone()[0]
print("после: length=10 =", after, "| удалено дублей:", removed, "| дополнено нулями:", padded)
print("всего goszakupki:", total_gz)
db.close()