"""Whether the instance is doing work that cache housekeeping must not disturb.

Agent turns, scheduled app jobs and JavaScript builds are the three things that
read many files in a burst and then expect them to stay cheap to read again.
Anything that evicts page cache wholesale asks here first.

Jobs and builds are told apart by the advisory locks they already hold for
their whole run (``run/app-job-locks/<app>.lock``, ``run/build.lock``). The
kernel's lock table is read rather than the locks being tried: a probe that
took a lock, even briefly, would make a job starting at that moment skip its
run, since the job runner never waits for its slot.
"""

from __future__ import annotations

import os
from collections.abc import Collection, Iterable
from pathlib import Path

PROC_LOCKS = Path("/proc/locks")

_LockIdentity = tuple[int, int, int]


def busy_reasons(
  data_dir: str | Path, *, live_chat_ids: Collection[str],
) -> tuple[str, ...]:
  """Why the instance is busy; empty when it is idle.

  ``live_chat_ids`` is the runner registry's alive set. The registry belongs to
  the event loop, so the caller reads it there and passes the snapshot in.
  """
  reasons = ["agent turn"] if live_chat_ids else []
  held = held_flock_identities()
  if held is None:
    # Without the lock table a running job or build cannot be ruled out.
    return (*reasons, "lock table unreadable")
  run_dir = Path(data_dir) / "run"
  if _any_held(held, [run_dir / "build.lock"]):
    reasons.append("build")
  if _any_held(held, (run_dir / "app-job-locks").glob("*.lock")):
    reasons.append("app job")
  return tuple(reasons)


def held_flock_identities(proc_locks: Path = PROC_LOCKS) -> set[_LockIdentity] | None:
  """``(major, minor, inode)`` of every file with a ``flock`` held, or ``None``.

  A line reads ``36: FLOCK  ADVISORY  WRITE 251936 e6:1bd0:1474569 0 EOF``.
  Waiters (``->``) and other lock kinds are skipped: a waiter implies a holder
  with its own line.
  """
  try:
    lines = proc_locks.read_text().splitlines()
  except OSError:
    return None
  held: set[_LockIdentity] = set()
  for line in lines:
    fields = line.split()
    if len(fields) < 6 or fields[1] != "FLOCK":
      continue
    try:
      major, minor, inode = fields[5].split(":")
      held.add((int(major, 16), int(minor, 16), int(inode)))
    except ValueError:
      continue
  return held


def _any_held(held: set[_LockIdentity], lock_files: Iterable[Path]) -> bool:
  for path in lock_files:
    try:
      status = path.stat()
    except OSError:
      continue
    if (os.major(status.st_dev), os.minor(status.st_dev), status.st_ino) in held:
      return True
  return False
