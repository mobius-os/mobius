#!/usr/bin/env python3
"""Give the database's free pages back to the filesystem. Explicit, never automatic.

Dropping a column (migration 0119 drops ``chats.messages``) or deleting chats
leaves free pages inside ``ultimate.db``; SQLite keeps the file at its
high-water mark until a ``VACUUM`` rewrites it. A VACUUM blocks every writer
for its whole run (minutes on a multi-gigabyte database) and, in WAL mode,
needs about twice the compacted database free while it runs (measured 2.00x:
the rewritten copy goes through the WAL, and SQLite keeps a temporary copy of
the same size in its temp directory, which the estimate assumes is the same
volume). So Möbius never runs it by itself, and this script runs it only when
all of these hold:

* the service is stopped: nothing answers the health URL (the same fail-safe
  cold gate as ``backup-data.py``; a hung server counts as running);
* the volume has the room VACUUM needs; and
* there is something worth reclaiming: at least 64 MiB and 5% of the file.

  python3 compact-database.py            # report what a run would do
  python3 compact-database.py --vacuum   # do it (service stopped)

Exit status: 0 done, or nothing to do; 2 the service is running; 3 not enough
free space. A failed or killed VACUUM leaves the database as it was.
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
      print("run again with --vacuum, with the service stopped, to reclaim it")
      return 0
    if lib.server_responding(args.health_url):
      print(f"the service is responding at {args.health_url}; a VACUUM blocks every writer, "
            "so stop it first", file=sys.stderr)
      return 2
    # Fold the WAL in first: it is part of what the volume holds and what the
    # estimate above measured.
    connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    sizes, free = measure(connection), free_bytes(args.database)
    if free < sizes["needed"]:
      print(f"not enough free space: {free} bytes free, about {sizes['needed']} needed", file=sys.stderr)
      return 3
    before, started = file_bytes(args.database), time.monotonic()
    connection.execute("VACUUM")
    connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    print(f"vacuumed in {time.monotonic() - started:.1f}s: {before} -> {file_bytes(args.database)} bytes")
    return 0
  finally:
    connection.close()


if __name__ == "__main__":
  sys.exit(main())
