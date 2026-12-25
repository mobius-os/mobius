#!/usr/bin/env python3
"""Give the database's free pages back to the filesystem, by hand.

Möbius normally does this by itself (``app/database_compaction.py``): once in a
restart the owner asked for, then in small steps while it serves. This script is
for the cases that skips: a database too large for the restart's time budget, a
volume that had too little room at the time, or less to reclaim than a longer
restart is worth.

A VACUUM blocks every other connection for its whole run (minutes on a
multi-gigabyte database) and needs about twice the compacted database free, so
this runs it only when all of these hold:

* the service is stopped. Two gates, both required: nothing answers the health
  URL (the same fail-safe gate as ``backup-data.py``; a hung server counts as
  running), and this script's own connection can take SQLite's exclusive lock,
  which fails while any other connection is open, the service's idle one
  included. The lock is then kept until the script ends, so a service that
  starts meanwhile waits (or fails its boot) instead of finding a half-written
  file;
* the volume has the room VACUUM needs; and
* there is something worth reclaiming: at least 64 MiB and 5% of the file.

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
import importlib.util
import os
import sqlite3
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import backup_lib as lib  # noqa: E402

# Loaded by path: importing the ``app`` package runs its startup hooks, which
# may be exactly what is broken when this runs from Recovery.
_SPEC = importlib.util.spec_from_file_location("database_compaction", os.path.join(
  os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app", "database_compaction.py"))
compaction = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(compaction)
MIB = compaction.MIB
free_bytes = compaction.free_bytes
hold_the_database = compaction.hold_the_database
keep_temporary_copy_beside = compaction.keep_temporary_copy_beside

WORTH_MIN_BYTES = 64 * MIB
WORTH_MIN_FRACTION = 0.05


def default_database() -> str:
  url = os.environ.get("DATABASE_URL", "")
  if url.startswith("sqlite:////"):
    return url.replace("sqlite:////", "/", 1)
  return os.path.join(os.environ.get("DATA_DIR", "/data"), "db", "ultimate.db")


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
    sizes = compaction.measure(connection)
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
    sizes, free = compaction.measure(connection), free_bytes(args.database)
    if free < sizes["needed"]:
      print(f"not enough free space: {free} bytes free, about {sizes['needed']} needed", file=sys.stderr)
      return 3
    before, started = compaction.file_bytes(args.database), time.monotonic()
    compaction.vacuum(connection)
    print(f"vacuumed in {time.monotonic() - started:.1f}s: {before} -> {compaction.file_bytes(args.database)} bytes")
    return 0
  finally:
    connection.close()


if __name__ == "__main__":
  sys.exit(main())
