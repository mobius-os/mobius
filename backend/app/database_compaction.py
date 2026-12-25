"""Give the database's free pages back to the filesystem.

Deleting rows or dropping a column leaves free pages inside ``ultimate.db``.
SQLite reuses them, but the file keeps its high-water mark. Two mechanisms
return them, and they are deliberately different:

* ``release_free_pages`` runs while Möbius serves. It needs a database in
  ``auto_vacuum=INCREMENTAL`` mode, commits about a megabyte at a time and lets
  other writers in between, so a write waits a fraction of a second at most.
* ``compact_at_restart`` runs one full ``VACUUM``, which is also the only way to
  put an existing database into that mode. A VACUUM blocks every other
  connection for its whole run and needs about twice the compacted database
  free, so it happens at most once per database: inside a restart
  requested in Möbius (by the owner or an update), before anything else has the database open, and only when a large
  part of the file is empty, the volume has the room, and it fits a time budget.
  A database already in incremental mode never needs it again.

New databases start in incremental mode (``prepare_new_database``) and never
need the VACUUM at all. A VACUUM that fails, is cut off or is killed leaves the
database intact.

``scripts/compact-database.py`` is the owner's manual form of the same VACUUM.
It loads this file by path, so nothing here may import ``app`` at module level:
the script must work from Recovery when the served app does not.
"""

from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path

MIB = 1024 * 1024
INCREMENTAL = 2  # what ``PRAGMA auto_vacuum`` reports for that mode

# Measured VACUUM peak: exactly twice the compacted size (the rewritten copy
# goes through the WAL, and SQLite keeps a temporary copy of the same size).
# The margin covers WAL and temp-file slack.
HEADROOM_BYTES = 128 * MIB
# How long the exclusive-lock gate waits for another connection to let go.
LOCK_WAIT_MS = 1000

# The restart VACUUM must earn the longer restart: at least this much, and at
# least a quarter of the file.
RESTART_MIN_BYTES = 128 * MIB
RESTART_MIN_FRACTION = 0.25
# Room left over while it runs, beyond what the VACUUM itself needs, for
# whatever else boot writes.
RESTART_SPARE_BYTES = 512 * MIB
# The restart screen waits about five minutes. On a busy disk a 3.2 GB result
# took 125 s to rewrite and 50 s to copy back. This bounds the VACUUM's rewrite
# into its temporary copy; copying that back (a similar amount of plain
# sequential writing) cannot be interrupted and follows it.
RESTART_REWRITE_SECONDS = 150
# An attempt that did not finish is not repeated at every restart.
RETRY_AFTER_SECONDS = 7 * 24 * 60 * 60
# SQLite virtual-machine steps between two looks at the clock.
# Copying a row takes about five, so this looks every 200 rows or so.
_PROGRESS_STEPS = 1_000

# Online release: leave some free pages for ordinary reuse, so a busy database
# does not shrink and grow the same megabytes every hour.
KEEP_FREE_BYTES = 32 * MIB
RELEASE_STEP_BYTES = MIB
RELEASE_PAUSE_SECONDS = 0.2
RELEASE_SECONDS = 60


def free_bytes(path: str | Path) -> int:
  stat = os.statvfs(os.path.dirname(os.path.abspath(path)))
  return stat.f_bavail * stat.f_frsize


def file_bytes(path: str | Path) -> int:
  return sum(
    os.path.getsize(f"{path}{suffix}")
    for suffix in ("", "-wal") if os.path.exists(f"{path}{suffix}")
  )


def _pragma(connection: sqlite3.Connection, name: str) -> int:
  return connection.execute(f"PRAGMA {name}").fetchone()[0]


def measure(connection: sqlite3.Connection) -> dict:
  page_size = _pragma(connection, "page_size")
  pages = _pragma(connection, "page_count")
  free = _pragma(connection, "freelist_count")
  return {"file": pages * page_size, "reclaimable": free * page_size,
          "needed": 2 * (pages - free) * page_size + HEADROOM_BYTES}


def hold_the_database(connection: sqlite3.Connection) -> bool:
  """Take SQLite's exclusive lock and keep it for this connection's life.

  Returns False when another connection holds the database, idle ones included.
  It also makes a process that opens the database later wait or fail rather
  than work beside a VACUUM.
  """
  connection.execute(f"PRAGMA busy_timeout={LOCK_WAIT_MS}")
  try:
    connection.execute("PRAGMA locking_mode=EXCLUSIVE")
    connection.execute("BEGIN IMMEDIATE")
    connection.execute("COMMIT")
  except sqlite3.OperationalError as exc:
    if "locked" not in str(exc).lower():
      raise
    return False
  return True


def keep_temporary_copy_beside(connection: sqlite3.Connection, path: str | Path) -> bool:
  """Make SQLite's temporary VACUUM copy land beside the database, on the
  volume the free-space estimate is measured on, not wherever TMPDIR points.

  Returns whether it took. The ``SQLITE_TMPDIR`` variable would do it, but
  SQLite reads it when the library loads, before Python can set it, so this
  uses the pragma (deprecated, working in the pinned SQLite build; read back
  here in case a build ignores it). The setting belongs to the whole process:
  a process that goes on to serve must call ``forget_temporary_directory``.
  """
  directory = os.path.dirname(os.path.abspath(path))
  connection.execute("PRAGMA temp_store_directory='" + directory.replace("'", "''") + "'")
  return connection.execute("PRAGMA temp_store_directory").fetchall() == [(directory,)]


def forget_temporary_directory(connection: sqlite3.Connection) -> None:
  connection.execute("PRAGMA temp_store_directory=''")


def vacuum(connection: sqlite3.Connection) -> None:
  """Rewrite the held database without free pages, in incremental mode."""
  connection.execute("PRAGMA auto_vacuum=INCREMENTAL")
  connection.execute("VACUUM")
  connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")


def prepare_new_database(path: str | Path) -> bool:
  """Put a database that has no tables yet into incremental mode."""
  connection = sqlite3.connect(path, timeout=5, isolation_level=None)
  try:
    if connection.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()[0]:
      return False
    if _pragma(connection, "auto_vacuum") == INCREMENTAL:
      return False
    # An earlier connection may already have written the header page (switching
    # to WAL does), and from then on only a VACUUM changes the mode.
    vacuum(connection)
    return True
  finally:
    connection.close()


def _attempt_path(path: str | Path) -> Path:
  return Path(f"{path}.compaction-attempt")


def _attempted_recently(path: str | Path) -> bool:
  try:
    started = _attempt_path(path).stat().st_mtime
  except FileNotFoundError:
    return False
  return time.time() - started < RETRY_AFTER_SECONDS


def compact_at_restart(path: str | Path) -> dict:
  """Shrink the database once, if it is worth a longer restart.

  Call only during a boot nothing external is timing, before any other
  database user has started. ``status`` says what happened; every status other
  than ``compacted`` left the database as it was.
  """
  if not os.path.isfile(path):
    return {"status": "absent"}
  # Autocommit, as VACUUM cannot run inside a transaction.
  connection = sqlite3.connect(path, timeout=5, isolation_level=None)
  try:
    if _pragma(connection, "auto_vacuum") == INCREMENTAL:
      # Includes a VACUUM killed after it committed, whose record is still here.
      _attempt_path(path).unlink(missing_ok=True)
      return {"status": "incremental"}
    sizes = measure(connection)
    if sizes["reclaimable"] < max(RESTART_MIN_BYTES, RESTART_MIN_FRACTION * sizes["file"]):
      return {"status": "not_worth_it"}
    if _attempted_recently(path):
      return {"status": "attempted_recently"}
    if not hold_the_database(connection):
      return {"status": "in_use"}
    # Fold the WAL in first: it is part of what the volume holds.
    connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    sizes, free = measure(connection), free_bytes(path)
    needed = sizes["needed"] + RESTART_SPARE_BYTES
    if free < needed:
      return {"status": "no_room", "free_bytes": free, "needed_bytes": needed}
    # Recorded before the work, removed only by success: a boot that dies here
    # must not die here again.
    _attempt_path(path).touch()
    before, started = file_bytes(path), time.monotonic()
    placed = keep_temporary_copy_beside(connection, path)
    deadline = started + RESTART_REWRITE_SECONDS
    connection.set_progress_handler(
      lambda: int(time.monotonic() > deadline), _PROGRESS_STEPS,
    )
    try:
      if not placed:
        return {"status": "no_temporary_directory"}
      vacuum(connection)
    except sqlite3.OperationalError as exc:
      if "interrupted" not in str(exc).lower():
        raise
      return {"status": "too_slow", "seconds": round(time.monotonic() - started, 1)}
    finally:
      connection.set_progress_handler(None, 0)
      forget_temporary_directory(connection)
    _attempt_path(path).unlink(missing_ok=True)
    return {
      "status": "compacted",
      "before_bytes": before,
      "after_bytes": file_bytes(path),
      "seconds": round(time.monotonic() - started, 1),
    }
  finally:
    connection.close()


def release_free_pages(path: str | Path) -> dict:
  """Return free pages in small committed steps while Möbius keeps serving.

  Bounded by ``RELEASE_SECONDS``; the next pass continues where this one
  stopped. A no-op on a database that is not in incremental mode.
  """
  from app import sqlite_policy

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
      if time.monotonic() > deadline:
        return {"status": "incomplete", "released_bytes": released}
      # The statement steps once per page, so it must be run to its end.
      connection.execute(f"PRAGMA incremental_vacuum({min(step, free - keep)})").fetchall()
      # Counted from the file, which also loses the pages that indexed them.
      left = _pragma(connection, "page_count")
      released += max(0, pages - left) * page_size
      pages = left
      time.sleep(RELEASE_PAUSE_SECONDS)
  except sqlite3.OperationalError as exc:
    if "locked" not in str(exc).lower() and "busy" not in str(exc).lower():
      raise
    return {"status": "busy", "released_bytes": released}
  finally:
    connection.close()
