"""Give back the page cache that finished work and the database leave behind.

Railway bills a container's page cache as memory. The settled-turn, app-job and
boot cleanups advise exact tool paths and git packs; this pass is the periodic
one, run on the capacity monitor's tick. What it may advise depends on what
reading the pages back costs. Measured on a live Railway instance, a cold read
from the data volume ran at about 70 MB/s (0.8 ms per random page), while a
cold read of an image file came from the host's cache at 1 to 3 GB/s.

* Every pass: the accumulated-cache pass (tool binaries and git packs); the
  cold data on the volume, which is written once or appended and read back
  rarely and never as a working set (chat media, the agent CLIs' session
  transcripts, logs); and the image's programs and libraries (the Python
  install the platform runs from, ``/usr/lib``, ``/usr/local/bin``), which
  refault from the host's cache.
* Only while the instance is idle (``instance_idle``), or the file cache has
  grown past a bulge mark: every other large file the instance itself wrote or
  fetched. A pass that cannot bring the cache back under the mark moves the mark
  up to what it left, so a host that simply keeps a large cache does not pay for
  a full walk on every tick. Idle matters because a turn, job or build that
  reads those files next would otherwise pay the volume's price to read them
  back while it waits; but a cache past the mark is no working set a turn would
  miss, it is what a test run, build or scan left behind, and holding it for
  hours is what the bill charges for.
* The main database is the largest single holder: a scan leaves a gigabyte of
  clean pages that nothing reads again. Its working set is cheap to keep and
  costly to refault, so it is advised away only when more than a budget of it is
  cached (scan residue, whether or not the instance is busy), or once per long
  idle stretch. "Idle" here means no agent turn, build or app job; the owner may
  still be reading chats, so the pass is not free, and it is not repeated every
  tick of the stretch: pages read back after it are the working set and stay.

The rest of the image is deliberately not swept. Measured on a live Railway
instance, advising every file under ``/usr/bin``, ``/usr/share``, ``/opt`` and
``/app`` released under 5 MB a pass: the lower image layers share one host page
cache with every other container running this image, so those pages are neither
ours to evict nor, mostly, ours to pay for. The programs above are the part
this container's own tools fault in again and again. A cold file this container
reads itself is charged to it and evicted fine, which is what the exact-path
tool passes already rely on. The same measurement found nothing to gain from
files under 64 KB (about 35 MB across 138,000 of them).

Every pass is logged with the cgroup's anon/file/kernel split before and after,
so whether the sweep achieves anything is visible in the log rather than argued.
Advice is not reclaim: concurrent work moves the same counters.
"""

from __future__ import annotations

import logging
import sysconfig
import time
from collections.abc import Collection
from pathlib import Path
from typing import Any

from app import file_cache
from app.database import database_file_cache_bytes, reclaim_database_file_cache
from app.instance_idle import busy_reasons
from app.memory_observability import cgroup_memory_snapshot, record_memory_checkpoint_once
from app.resource_pressure import MIB

log = logging.getLogger(__name__)

# Below this a file is not worth an open and a syscall per pass.
SWEEP_MIN_FILE_BYTES = 64 * 1024
# Walking the data volume visits hundreds of thousands of entries, or over a
# million, so a child process rebuilds the list of large files once an hour;
# each pass in between advises the remembered files, which costs one open and
# one syscall apiece. It is rebuilt sooner only when files created since may be
# what is holding the cache: on a new bulge, and on the first idle pass after a
# busy one.
CANDIDATE_REFRESH_SECONDS = 60 * 60
DATABASE_IDLE_SECONDS = 30 * 60
# Busy or not, a file cache this large is mostly residue (a typical busy
# instance holds well under it), so the working files are advised too. What a
# bulge pass leaves behind is not this pass's to release (small files, pages in
# use), so the next one waits until the cache has grown this much again.
BUSY_BULGE_BYTES = 1024 * MIB
# The database's steady working set is a fraction of this; more than this
# cached means a scan left it behind. Past it the file is advised away at the
# next pass even though a refault costs the volume's price, because the same
# pages would otherwise stay billable for hours.
DATABASE_RESIDENT_BUDGET_BYTES = 256 * MIB

# Written once or appended, read back rarely: chat media and uploads, the agent
# CLIs' session transcripts, platform logs. ``cli-auth`` also holds credentials;
# advising opens a file read-only and never reads it.
_COLD_DATA_DIRS = ("chats", "cli-auth", "logs")
# Never walked. The database has its own policy above; the rest hold secrets,
# lock files or the disk reserve, nothing a pass could usefully release.
_DATA_DIRS_LEFT_ALONE = ("db", "run", "app-secrets", ".vault", "identity-broker")


def sweep_roots(data_dir: str | Path) -> dict[str, tuple[Path, ...]]:
  """Where the files worth advising away live, grouped by when that is safe.

  Everything else under the data volume is a working tree or owner data a turn
  may read next, so it joins the idle group by default: a new top-level folder
  is released too, rather than silently never.
  """
  data, home = Path(data_dir), Path.home()
  skipped = {*_COLD_DATA_DIRS, *_DATA_DIRS_LEFT_ALONE}
  try:
    own_data = sorted(entry for entry in data.iterdir() if entry.name not in skipped)
  except OSError:
    own_data = []
  return {
    "cold": tuple(data / name for name in _COLD_DATA_DIRS),
    "programs": (
      Path(sysconfig.get_path("stdlib")), Path("/usr/lib"), Path("/usr/local/bin"),
    ),
    "working": (*own_data, Path("/tmp"), Path("/var"), home / ".cache", home / ".npm"),
  }


class IdleCacheSweeper:
  """The capacity tick's cache pass, with the state it carries between ticks."""

  def __init__(self, data_dir: str | Path) -> None:
    self._data_dir = data_dir
    self._candidates: dict[str, list[Path]] = {}
    self._listed_at: float | None = None
    self._idle_since: float | None = None
    self._database_advised_this_stretch = False
    self._was_busy = False
    self._bulge_mark = BUSY_BULGE_BYTES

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
    if reasons:
      self._database_advised_this_stretch = False
    before = cgroup_memory_snapshot()
    advice = file_cache.reclaim_accumulated_cache(self._data_dir)
    if advice is None:
      self._bulge_mark = self._next_bulge_mark(file_cache.cached_file_bytes(), bulged=False)
      log.debug("periodic cache pass skipped: file cache under the floor or unreadable")
      return None
    bulged = advice["file_cache_before_bytes"] > self._bulge_mark
    new_files_likely = bulged or (not reasons and self._was_busy)
    self._was_busy = bool(reasons)
    report: dict[str, Any] = {
      "idle": not reasons,
      "busy": list(reasons),
      "tool_pack_drop_bytes": advice["observed_drop_bytes"],
      **self._release_files(
        now, sweep_working=not reasons or bulged, relist=new_files_likely,
      ),
    }
    self._bulge_mark = self._next_bulge_mark(file_cache.cached_file_bytes(), bulged=bulged)
    report["cgroup_before"], report["cgroup_after"] = before, cgroup_memory_snapshot()
    log.info("%s", pass_summary(report))
    return report

  def _next_bulge_mark(self, remaining: int | None, *, bulged: bool) -> int:
    """How large the cache must be for the next pass to call it a bulge."""
    if remaining is None:
      return self._bulge_mark
    if remaining <= BUSY_BULGE_BYTES:
      return BUSY_BULGE_BYTES
    above_remaining = remaining + BUSY_BULGE_BYTES
    # A pass that swept sets the mark; between sweeps it only follows the cache down.
    return above_remaining if bulged else min(self._bulge_mark, above_remaining)

  def _release_files(
    self, now: float, *, sweep_working: bool, relist: bool,
  ) -> dict[str, Any]:
    record_memory_checkpoint_once("idle_cache_sweep_first_before")
    started = time.monotonic()
    candidates = self._candidate_files(now, relist=relist)
    advised = [
      file_cache.reclaim_file_cache(candidates["cold"]),
      # Mapped files are not skipped: the kernel keeps the pages a live process
      # has in its page tables and releases only the rest of the file.
      file_cache.reclaim_file_cache(candidates["programs"], skip_mapped=False),
    ]
    if sweep_working:
      advised.append(file_cache.reclaim_file_cache(candidates["working"]))
    database = self._database_advice(now)
    record_memory_checkpoint_once("idle_cache_sweep_first_after")
    return {
      "working_swept": sweep_working,
      "files": sum(result["files"] for result in advised),
      "advised_bytes": sum(result["advised_file_bytes"] for result in advised),
      "skipped_mapped": sum(result["skipped_mapped"] for result in advised),
      "errors": sum(result["errors"] for result in advised),
      "candidates": sum(len(files) for files in candidates.values()),
      **database,
      "duration_ms": round((time.monotonic() - started) * 1000, 1),
    }

  def _candidate_files(self, now: float, *, relist: bool) -> dict[str, list[Path]]:
    if (
      relist
      or self._listed_at is None
      or now - self._listed_at >= CANDIDATE_REFRESH_SECONDS
    ):
      roots = sweep_roots(self._data_dir)
      listed = file_cache.files_at_least_in_child(roots, SWEEP_MIN_FILE_BYTES)
      # A failed walk keeps the last list and waits for the next hour like a good one.
      self._candidates = listed or self._candidates or {group: [] for group in roots}
      self._listed_at = now
    return self._candidates

  def _database_advice(self, now: float) -> dict[str, int | None]:
    """What the database held, and what was advised (``None``: left alone)."""
    cached = database_file_cache_bytes()
    long_idle = (
      self._idle_since is not None
      and now - self._idle_since >= DATABASE_IDLE_SECONDS
      and not self._database_advised_this_stretch
    )
    scanned = cached is not None and cached > DATABASE_RESIDENT_BUDGET_BYTES
    result = reclaim_database_file_cache() if long_idle or scanned else None
    if long_idle:
      self._database_advised_this_stretch = True
    return {
      "database_cached_bytes": cached,
      "database_advised_bytes": result["advised_file_bytes"] if result else None,
    }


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
      "working_swept", "files", "advised_bytes", "skipped_mapped", "errors", "candidates",
      "database_cached_bytes", "database_advised_bytes", "duration_ms",
    ) if key in report),
  ]
  return " ".join(parts)
