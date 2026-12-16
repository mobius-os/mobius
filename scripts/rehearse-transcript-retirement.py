"""Rehearse migration 0123 (retiring ``chats.messages``) on a database copy.

  python3 scripts/rehearse-transcript-retirement.py /tmp/copy.db > result.json

Never point it at a live database: it converts any chat still without rows
and drops the legacy column, exactly as the next boot would. Copy the
database with ``sqlite3 live.db ".backup /tmp/copy.db"`` (the copy needs
about the live file's size free). Prints one JSON report: how many chats the
migration converted and kept as damage, its wall time, the bytes it wrote to
the WAL, and the pages it freed for reuse (the file itself shrinks only after
a VACUUM, which the migration never runs).
"""

import json
import os
import sqlite3
import sys
import time
from pathlib import Path


def _facts(path: Path) -> dict:
  with sqlite3.connect(path) as conn:
    columns = {row[1] for row in conn.execute("PRAGMA table_info(chats)")}
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    facts = {
      "page_size": conn.execute("PRAGMA page_size").fetchone()[0],
      "pages": conn.execute("PRAGMA page_count").fetchone()[0],
      "free_pages": conn.execute("PRAGMA freelist_count").fetchone()[0],
      "chats": conn.execute("SELECT COUNT(*) FROM chats").fetchone()[0],
      "legacy_column": "messages" in columns,
      "damage_rows": conn.execute("SELECT COUNT(*) FROM chat_transcript_damage").fetchone()[0]
      if "chat_transcript_damage" in tables else 0,
    }
    if facts["legacy_column"]:
      facts["legacy_bytes"] = conn.execute(
        "SELECT COALESCE(SUM(length(CAST(messages AS BLOB))), 0) FROM chats").fetchone()[0]
      facts["unconverted"] = conn.execute(
        "SELECT COUNT(*) FROM chats c WHERE NOT EXISTS "
        "(SELECT 1 FROM chat_transcript_state s WHERE s.chat_id = c.id)").fetchone()[0] \
        if "chat_transcript_state" in tables else facts["chats"]
  return facts


def main(path: str) -> dict:
  database = Path(path)
  wal = Path(f"{path}-wal")
  from sqlalchemy import create_engine, event
  from app.schema_migrations import _retire_transcript_mirror

  engine = create_engine(f"sqlite:///{database}")

  @event.listens_for(engine, "connect")
  def _pragmas(conn, _record):
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA wal_autocheckpoint=0")  # Measure the WAL the migration writes.

  with engine.connect() as conn:
    conn.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)")
  before = _facts(database)
  started = time.monotonic()
  _retire_transcript_mirror(engine)
  seconds = time.monotonic() - started
  wal_bytes = wal.stat().st_size if wal.exists() else 0
  with engine.connect() as conn:
    conn.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)")
  engine.dispose()
  after = _facts(database)
  return {
    "database": str(database), "before": before, "after": after,
    "seconds": round(seconds, 2), "wal_bytes": wal_bytes,
    "freed_bytes": (after["free_pages"] - before["free_pages"]) * after["page_size"],
    "damage_rows_added": after["damage_rows"] - before["damage_rows"],
  }


if __name__ == "__main__":
  # The app's own engine must never name the live database, even unused.
  os.environ["DATABASE_URL"] = f"sqlite:///{Path(sys.argv[1]).resolve()}"
  os.environ.setdefault("SECRET_KEY", "rehearsal-only-key-0123456789abcdef")
  print(json.dumps(main(sys.argv[1]), indent=2))
