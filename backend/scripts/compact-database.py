#!/usr/bin/env python3
"""Give the database's free pages back to the filesystem. Explicit, never automatic.

Dropping a column (migration 0123 drops ``chats.messages``) or deleting chats
leaves free pages inside ``ultimate.db``; SQLite keeps the file at its
high-water mark until a ``VACUUM`` rewrites it. A VACUUM blocks every writer
for its whole run (minutes on a multi-gigabyte database) and, in WAL mode,
needs about twice the compacted database free while it runs (measured 2.00x:
the rewritten copy goes through the WAL, and SQLite keeps a temporary copy of
the same size, which this script keeps beside the database so the estimate
holds). So Möbius never runs it by itself, and this script runs it only when
all of these hold:

* the service is stopped. Two gates, both required: nothing answers the health
  URL (the same fail-safe gate as ``backup-data.py``; a hung server counts as
  running), and this script's own connection can take SQLite's exclusive lock,
  which fails while any other connection is open, the service's idle one
  included. The lock is then kept until the script ends, so a service that
  starts meanwhile waits (or fails its boot) instead of finding a half-written
  file;
* the volume has the room VACUUM needs; and
* there is something worth reclaiming: at least 64 MiB and 5% of the file.

The VACUUM also switches the database to incremental mode, in which Möbius
returns later free pages itself (``app/database_compaction.py``).

The report is read-only and safe to run while the service is up (an agent may);
``--vacuum`` is for the owner, from Recovery or a host shell with the service
stopped.

  python3 compact-database.py            # report what a run would do
  python3 compact-database.py --vacuum   # do it (service stopped)

Exit status: 0 done, or nothing to do; 2 the service is running or holds the
database; 3 not enough free space. A failed or killed VACUUM leaves the
database as it was.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import backup_lib as lib  # noqa: E402

MIB = 1024 * 1024
# Measured peak: exactly twice the compacted size (WAL plus temporary copy).
# The margin covers WAL and temp-file slack.
HEADROOM_BYTES = 128 * MIB
WORTH_MIN_BYTES = 64 * MIB
WORTH_MIN_FRACTION = 0.05
# How long the exclusive-lock gate waits for another connection to let go.
LOCK_WAIT_MS = 1000


def default_database() -> str:
  url = os.environ.get("DATABASE_URL", "")
  if url.startswith("sqlite:////"):
    return url.replace("sqlite:////", "/", 1)
  return os.path.join(os.environ.get("DATA_DIR", "/data"), "db", "ultimate.db")


def free_bytes(path: str) -> int:
  stat = os.statvfs(os.path.dirname(os.path.abspath(path)))
  return stat.f_bavail * stat.f_frsize


def file_bytes(path: str) -> int:
  return sum(os.path.getsize(path + suffix) for suffix in ("", "-wal") if os.path.exists(path + suffix))


def measure(connection: sqlite3.Connection) -> dict:
  page_size = connection.execute("PRAGMA page_size").fetchone()[0]
  pages = connection.execute("PRAGMA page_count").fetchone()[0]
  free = connection.execute("PRAGMA freelist_count").fetchone()[0]
  return {"file": pages * page_size, "reclaimable": free * page_size,
          "needed": 2 * (pages - free) * page_size + HEADROOM_BYTES}


def hold_the_database(connection: sqlite3.Connection) -> bool:
  """Take SQLite's exclusive lock and keep it for this connection's life.

  Returns False when another connection holds the database. Unlike the health
  probe this does not depend on a port or an environment variable, and it also
  stops a service that starts after it.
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


def keep_temporary_copy_beside(connection: sqlite3.Connection, path: str) -> bool:
  """Make SQLite's temporary VACUUM copy land beside the database, on the
  volume the free-space estimate is measured on, not wherever TMPDIR points.

  Returns whether it took. The ``SQLITE_TMPDIR`` variable would do it, but
  SQLite reads it when the library loads, before a script can set it, so this
  uses the pragma (deprecated, working in the pinned SQLite build; read back
  here in case a build ignores it).
  """
  directory = os.path.dirname(os.path.abspath(path))
  connection.execute("PRAGMA temp_store_directory='" + directory.replace("'", "''") + "'")
  return connection.execute("PRAGMA temp_store_directory").fetchall() == [(directory,)]


def worth_reclaiming(sizes: dict) -> bool:
  return sizes["reclaimable"] >= max(WORTH_MIN_BYTES, WORTH_MIN_FRACTION * sizes["file"])


def main(argv: list[str] | None = None) -> int:
  parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
  parser.add_argument("--vacuum", action="store_true", help="reclaim the space (default: only report)")
  parser.add_argument("--database", default=default_database())
  parser.add_argument("--health-url", default=os.environ.get(
    "MOBIUS_BACKUP_HEALTH_URL", f"http://127.0.0.1:{os.environ.get('PORT', '8000')}/api/health"))
  args = parser.parse_args(argv)
  if not os.path.isfile(args.database):
    print(f"no database at {args.database}", file=sys.stderr)
    return 2

  # Autocommit, as VACUUM cannot run inside a transaction.
  connection = sqlite3.connect(args.database, timeout=5, isolation_level=None)
  try:
    connection.execute("PRAGMA busy_timeout=5000")
    sizes = measure(connection)
    free = free_bytes(args.database)
    print(f"database {sizes['file']} bytes, {sizes['reclaimable']} reclaimable; "
          f"a VACUUM needs about {sizes['needed']} bytes free, {free} are")
    if not worth_reclaiming(sizes):
      print("nothing worth reclaiming")
      return 0
    if not args.vacuum:
      if free < sizes["needed"]:
        print(f"not enough free space: the current estimate needs about "
              f"{sizes['needed'] - free} more bytes free before reclaiming")
      else:
        print("run again with --vacuum, with the service stopped, to reclaim it")
      return 0
    if lib.server_responding(args.health_url):
      print(f"the service is responding at {args.health_url}; a VACUUM blocks every writer, "
            "so stop it first", file=sys.stderr)
      return 2
    if not hold_the_database(connection):
      print("another process has the database open; stop the service first (a VACUUM "
            "needs it to itself)", file=sys.stderr)
      return 2
    if not keep_temporary_copy_beside(connection, args.database):
      print("cannot place SQLite's temporary copy beside the database, so the free-space "
            "estimate would not hold; start this script with SQLITE_TMPDIR set to the "
            "database's directory", file=sys.stderr)
      return 3
    # Fold the WAL in first: it is part of what the volume holds and what the
    # estimate above measured.
    connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    sizes, free = measure(connection), free_bytes(args.database)
    if free < sizes["needed"]:
      print(f"not enough free space: {free} bytes free, about {sizes['needed']} needed", file=sys.stderr)
      return 3
    before, started = file_bytes(args.database), time.monotonic()
    connection.execute("PRAGMA auto_vacuum=INCREMENTAL")
    connection.execute("VACUUM")
    connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    print(f"vacuumed in {time.monotonic() - started:.1f}s: {before} -> {file_bytes(args.database)} bytes")
    return 0
  finally:
    connection.close()


if __name__ == "__main__":
  sys.exit(main())
