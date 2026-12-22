r"""Writes seed.db: the companies already checked, without any emails or conversations.

    .venv\Scripts\python scripts\make_seed.py

A new server copies it on its first start, so the page is not empty."""
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
seed = ROOT / "seed.db"
seed.unlink(missing_ok=True)
old, new = sqlite3.connect(ROOT / "data" / "leads.db"), sqlite3.connect(seed)
old.backup(new)
for table in ("drafts", "sends", "cases", "case_events", "bookings", "crm"):
    new.execute(f"DELETE FROM {table}")
new.commit()
new.execute("VACUUM")
print("seed.db:", new.execute("SELECT COUNT(*) FROM companies").fetchone()[0], "companies")
new.close()
old.close()
