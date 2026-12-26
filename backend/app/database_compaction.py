"""Give the database's free pages back to the filesystem while Möbius serves.

Deleting rows or dropping a column leaves free pages inside ``ultimate.db``.
SQLite reuses them, but the file keeps its high-water mark. In
``auto_vacuum=INCREMENTAL`` mode ``release_free_pages`` returns them about a
megabyte at a time and lets other writers in between, so a write waits a
fraction of a second at most.

New databases start in that mode (``prepare_new_database``). An existing
database enters it only through a full ``VACUUM``, which blocks every other
connection and needs about twice the compacted database free, so Möbius never
runs one on a database with data: the owner does, with
``scripts/compact-database.py --vacuum``.
"""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from pathlib import Path

from app import sqlite_policy

MIB = 1024 * 1024
INCREMENTAL = 2  # what ``PRAGMA auto_vacuum`` reports for that mode

# Leave some free pages for ordinary reuse, so a busy database does not shrink
# and grow the same megabytes every hour.
KEEP_FREE_BYTES = 32 * MIB
RELEASE_STEP_BYTES = MIB
RELEASE_PAUSE_SECONDS = 0.2
RELEASE_SECONDS = 60


def _pragma(connection: sqlite3.Connection, name: str) -> int:
  return connection.execute(f"PRAGMA {name}").fetchone()[0]


def prepare_new_database(path: str | Path) -> bool:
  """Put a database that has no tables yet into incremental mode."""
  connection = sqlite3.connect(path, timeout=5, isolation_level=None)
  try:
    if connection.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()[0]:
      return False
    if _pragma(connection, "auto_vacuum") == INCREMENTAL:
      return False
    connection.execute("PRAGMA auto_vacuum=INCREMENTAL")
    # An earlier connection may already have written the header page (switching
    # to WAL does), and from then on only a VACUUM changes the mode.
    connection.execute("VACUUM")
    return True
  finally:
    connection.close()


def release_free_pages(path: str | Path, stop: threading.Event) -> dict:
  """Return free pages in small committed steps while Möbius keeps serving.

  Bounded by ``RELEASE_SECONDS`` and ended early by ``stop``; the next pass continues where this one
  stopped. A no-op on a database that is not in incremental mode.
  """
  if not os.path.isfile(path):
    return {"status": "absent", "released_bytes": 0}
  connection = sqlite3.connect(path, timeout=5, isolation_level=None)
  released = 0
  try:
    for pragma in sqlite_policy.connection_pragmas():
      connection.execute(pragma).close()
    if _pragma(connection, "auto_vacuum") != INCREMENTAL:
      return {"status": "not_incremental", "released_bytes": 0}
    page_size = _pragma(connection, "page_size")
    keep = KEEP_FREE_BYTES // page_size
    step = max(1, RELEASE_STEP_BYTES // page_size)
    pages = _pragma(connection, "page_count")
    deadline = time.monotonic() + RELEASE_SECONDS
    while True:
      free = _pragma(connection, "freelist_count")
      if free <= keep:
        return {"status": "completed", "released_bytes": released}
      if stop.is_set() or time.monotonic() > deadline:
        return {"status": "incomplete", "released_bytes": released}
      # The statement steps once per page, so it must be run to its end.
      connection.execute(f"PRAGMA incremental_vacuum({min(step, free - keep)})").fetchall()
      # Counted from the page count, which also loses the pages that indexed
      # them. The file itself shrinks at the next complete WAL checkpoint.
      left = _pragma(connection, "page_count")
      released += max(0, pages - left) * page_size
      pages = left
      stop.wait(RELEASE_PAUSE_SECONDS)
  except sqlite3.OperationalError as exc:
    if "locked" not in str(exc).lower() and "busy" not in str(exc).lower():
      raise
    return {"status": "busy", "released_bytes": released}
  finally:
    connection.close()
