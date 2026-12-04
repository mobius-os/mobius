"""Give back the page cache that finished work and the database leave behind.

Railway bills a container's page cache as memory. The settled-turn, app-job and
boot cleanups advise exact tool paths and git packs; this pass is the periodic
one, run on the capacity monitor's tick. It does two things:

* Always: the existing accumulated-cache pass (tool binaries and git packs),
  which is safe beside a running agent.
* Only while the instance is idle (``instance_idle``): every large file the
  instance itself wrote or fetched, and nothing else. Idle matters because a
  turn, job or build that reads those files next would otherwise pay to read
  them back while it waits.

The image's own program files are deliberately not swept. Measured on a live
Railway instance, advising every file under ``/usr``, ``/opt`` and ``/app``
left the same 1.1 GB of Codex, Claude, Chrome and package pages resident, even
for binaries nothing here executes: the lower image layers share one host page
cache with every other container running this image, so those pages are
neither ours to evict nor, mostly, ours to pay for. A cold file this container
reads itself is charged to it and evicted fine, which is what the exact-path
tool passes already rely on. The same measurement found nothing to gain from
files under 64 KB (about 35 MB across 138,000 of them).

The main database joins the idle sweep only after a long idle stretch. Its hot
pages are cheap to keep and costly to refault under a query, but its cache
swings from 0.1 to 1.2 GB on a busy instance, and a long idle stretch is the one
time evicting it cannot slow anything.

Every pass is logged with the cgroup's anon/file/kernel split before and after,
so whether the sweep achieves anything is visible in the log rather than argued.
Advice is not reclaim: concurrent work moves the same counters.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Collection
from pathlib import Path
from typing import Any

from app import file_cache
from app.database import reclaim_database_file_cache
from app.instance_idle import busy_reasons
from app.memory_observability import cgroup_memory_snapshot, record_memory_checkpoint_once

log = logging.getLogger(__name__)

# Below this a file is not worth an open and a syscall per pass.
SWEEP_MIN_FILE_BYTES = 64 * 1024
# Walking the data volume visits a few hundred thousand entries, so the list of
# large files is rebuilt once an hour; each pass in between advises the
# remembered files, which costs one open and one syscall apiece.
CANDIDATE_REFRESH_SECONDS = 60 * 60
DATABASE_IDLE_SECONDS = 30 * 60


# Work the instance itself wrote: checkouts, scratch, app and project trees,
# shared documents, caches. An allowlist, so a new kind of owner data or
# credential store under the data volume is left alone until someone decides it
# belongs here. The same trees the capacity monitor already attributes, minus
# credentials, logs and browser profiles (which have their own pass); the
# database has its own policy below.
_DATA_DIRS_SWEPT = (
  "agent-scratch", "app-runtime", "apps", "chats", "compiled", "contrib",
  "platform", "projects", "shared", "work", "worktrees", ".cache",
)


def sweep_roots(data_dir: str | Path) -> tuple[Path, ...]:
  """Where this instance's own large files live; image files are not among them."""
  home = Path.home()
  return (
    *(Path(data_dir) / name for name in _DATA_DIRS_SWEPT),
    Path("/tmp"), Path("/var"), home / ".cache", home / ".npm",
  )


class IdleCacheSweeper:
  """The capacity tick's cache pass, with the state it carries between ticks."""

  def __init__(self, data_dir: str | Path) -> None:
    self._data_dir = data_dir
    self._candidates: list[Path] = []
    self._listed_at: float | None = None
    self._idle_since: float | None = None

  def run(self, live_chat_ids: Collection[str]) -> dict[str, Any] | None:
    """One pass, blocking: call it from a worker thread.

    Returns what was logged, or ``None`` when the file cache is under the floor
    (or unreadable) and the pass did nothing.
    """
    now = time.monotonic()
    reasons = busy_reasons(self._data_dir, live_chat_ids=live_chat_ids)
    self._idle_since = None if reasons else (
      now if self._idle_since is None else self._idle_since
    )
    before = cgroup_memory_snapshot()
    advice = file_cache.reclaim_accumulated_cache(self._data_dir)
    if advice is None:
      log.debug("periodic cache pass skipped: file cache under the floor or unreadable")
      return None
    report: dict[str, Any] = {
      "idle": not reasons,
      "busy": list(reasons),
      "tool_pack_drop_bytes": advice["observed_drop_bytes"],
    }
    if not reasons:
      report.update(self._sweep_instance_files(now))
    report["cgroup_before"], report["cgroup_after"] = before, cgroup_memory_snapshot()
    log.info("%s", pass_summary(report))
    return report

  def _sweep_instance_files(self, now: float) -> dict[str, Any]:
    record_memory_checkpoint_once("idle_cache_sweep_first_before")
    started = time.monotonic()
    result = file_cache.reclaim_file_cache(self._candidate_files(now))
    database = self._database_advice(now)
    record_memory_checkpoint_once("idle_cache_sweep_first_after")
    return {
      "files": result["files"],
      "advised_bytes": result["advised_file_bytes"],
      "skipped_mapped": result["skipped_mapped"],
      "errors": result["errors"],
      "candidates": len(self._candidates),
      "database_advised_bytes": database,
      "duration_ms": round((time.monotonic() - started) * 1000, 1),
    }

  def _candidate_files(self, now: float) -> list[Path]:
    if self._listed_at is None or now - self._listed_at >= CANDIDATE_REFRESH_SECONDS:
      self._candidates = file_cache.files_at_least(
        sweep_roots(self._data_dir), SWEEP_MIN_FILE_BYTES,
      )
      self._listed_at = now
    return self._candidates

  def _database_advice(self, now: float) -> int | None:
    """Bytes advised for the database file, or ``None`` if it was left alone."""
    if self._idle_since is None or now - self._idle_since < DATABASE_IDLE_SECONDS:
      return None
    result = reclaim_database_file_cache()
    return result["advised_file_bytes"] if result else None


def pass_summary(report: dict[str, Any]) -> str:
  """One INFO line: idle or busy, the cgroup split either side, what was advised."""
  before, after = report["cgroup_before"], report["cgroup_after"]
  parts = [
    "periodic cache pass:",
    f"idle={report['idle']}",
    *([f"busy={'+'.join(report['busy'])}"] if report["busy"] else []),
    *(f"{name}={before.get(key)}->{after.get(key)}" for name, key in (
      ("file", "file_bytes"), ("anon", "anon_bytes"), ("kernel", "kernel_bytes"),
    )),
    f"tool_pack_drop={report['tool_pack_drop_bytes']}",
    *(f"{key}={report[key]}" for key in (
      "files", "advised_bytes", "skipped_mapped", "errors", "candidates",
      "database_advised_bytes", "duration_ms",
    ) if key in report),
  ]
  return " ".join(parts)
