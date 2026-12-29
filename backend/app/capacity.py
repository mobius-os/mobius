"""Multi-domain storage capacity: per-domain attribution + /data alert ladder.

``resource_pressure`` answers "how much headroom on the data_dir MOUNT" with one
cheap ``shutil.disk_usage``. During the 2026-09-01 incident that number
correctly went critical, but it could not tell an operator WHICH domain ate the
volume — the culprit was an inactive Codex telemetry DB under ``/data/cli-auth``,
and the file-explorer ``du`` (routes/fs.py) deliberately deny-lists cli-auth, so
nothing attributed it.

This module adds, WITHOUT forking the resource_pressure seam:

* mount-level facts for the two in-container mounts that matter — host ``/`` (the
  overlay a loop image would grow INTO during recovery) and the data_dir mount —
  reusing ``resource_status`` so the threshold logic stays single-sourced;
* bounded, SIZE-ONLY per-domain attribution under ``/data`` (db + sidecars,
  provider telemetry, chat media, agent-scratch, build cache, ...) so the
  offender becomes a line item. cli-auth is sized by a dedicated, non-following
  ``du`` pass (with a ``scandir``/``stat`` fallback): byte totals ONLY, never a
  content read. This does not relax the file explorer's privacy deny-list;
* an absolute 8 / 5 / 2 GiB free ALERT LADDER on ``/data``, layered on the same
  disk fact, for early operator warning before the turn-workspace reserve;
* the same ladder on the system disk (``/``) when it is a separate filesystem.
  Temporary files, provider CLIs and tools write there, and a full one fails
  them while ``/data`` still looks healthy. It only warns: admission and the
  storage guard read the data volume alone, so a full system disk never pauses
  chats or deletes anything;

Sizing is bounded (time budget, no symlink follow) and best-effort;
it is for the monitor under disk pressure and the owner's capacity view
(``capacity_attribution`` decides when), NOT the hot per-turn admission or
per-probe readiness path.
"""

from __future__ import annotations

import os
import stat
import subprocess
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable

from app.resource_pressure import GIB, resource_status

# GNU du walks all named domains in one bounded native pass. On the deployed
# 45-GiB volume this obtains every exact total in ~11 seconds; the former Python
# fixed-order walker spent its whole 8-second budget before reaching contrib.
_DU_TIME_BUDGET_S = 15.0
_DU_PER_DOMAIN_ENTRY_CAP = 100_000

# Free-byte alert ladder for /data, ordered least→most severe. This is
# ADDITIONAL to resource_pressure's proportional admission thresholds, not a
# replacement: it fires before admission's critical floor (5% of the volume,
# at most 1 GiB) refuses turns. Each tier is the smaller of an absolute amount
# and a share of the volume. Absolute bands alone suit a large volume but left a
# small one permanently inside a tier it had already announced, so a disk that
# then ran out raised no alert at all.
DATA_ALERT_TIERS: tuple[tuple[int, float, str], ...] = (
  (8 * GIB, 0.30, "notice"),
  (5 * GIB, 0.20, "warning"),
  (2 * GIB, 0.10, "critical"),
)

TIER_RANK: dict[str, int] = {"none": 0, "notice": 1, "warning": 2, "critical": 3}


def data_alert_ladder(total_bytes: int | None) -> dict[str, int]:
  """Each tier's free-byte threshold for a volume of ``total_bytes``."""
  ladder = {}
  for absolute, fraction, label in DATA_ALERT_TIERS:
    threshold = absolute
    if isinstance(total_bytes, int) and total_bytes > 0:
      threshold = min(absolute, int(total_bytes * fraction))
    ladder[label] = threshold
  return ladder


def data_alert_tier(
  free_bytes: int | None, total_bytes: int | None = None,
) -> str | None:
  """Most severe ladder tier whose threshold ``free_bytes`` falls below."""
  if not isinstance(free_bytes, int):
    return None
  tier = None
  for label, threshold in data_alert_ladder(total_bytes).items():
    if free_bytes < threshold:
      tier = label
  return tier


def _same_filesystem(first: str | Path, second: str | Path) -> bool:
  """Whether two paths live on one filesystem (the same device)."""
  try:
    return os.stat(first).st_dev == os.stat(second).st_dev
  except OSError:
    return False


# What free space may change by between the two mount reads of one snapshot.
_SAME_DISK_FREE_SLACK = 256 * 1024 * 1024


def _system_disk_is_data_disk(
  data_dir: str | Path, root: dict[str, Any], data: dict[str, Any],
) -> bool:
  """Whether the system disk is the data volume's disk, so one alert covers both.

  The same device answers directly. Otherwise equal sizes and free space mean
  one disk too: a container's overlay root and a Docker volume on the host's
  root disk have different device ids but both report that host disk.
  """
  if _same_filesystem("/", data_dir):
    return True
  root_free, data_free = root.get("free_bytes"), data.get("free_bytes")
  root_total = root.get("total_bytes")
  return (isinstance(root_total, int) and root_total == data.get("total_bytes")
          and isinstance(root_free, int) and isinstance(data_free, int)
          and abs(root_free - data_free) <= _SAME_DISK_FREE_SLACK)


_MOUNTINFO = Path("/proc/self/mountinfo")

# Filesystems whose reported size is the volume's own fixed size, so a change
# in it means the volume was resized. Pooled filesystems such as ZFS report a
# size that moves as other datasets in the pool write, and an unknown type
# proves nothing, so neither marks its size as fixed.
_FIXED_SIZE_FILESYSTEMS = frozenset({"ext2", "ext3", "ext4", "xfs"})


def _mount_id(path: str | Path) -> int | None:
  """The kernel's id for the mount that serves ``path``, from its open fd.

  This is the mount a lookup of ``path`` actually reaches, so a mount stacked
  over a parent directory that hides an earlier child mount is the answer,
  whatever mount-point strings mountinfo still lists.
  """
  try:
    fd = os.open(path, getattr(os, "O_PATH", os.O_RDONLY) | os.O_CLOEXEC)
  except OSError:
    return None
  try:
    info = Path(f"/proc/self/fdinfo/{fd}").read_text(encoding="utf-8")
  except (OSError, ValueError):
    return None
  finally:
    os.close(fd)
  for line in info.splitlines():
    key, _, value = line.partition(":")
    if key == "mnt_id":
      try:
        return int(value.strip())
      except ValueError:
        return None
  return None


def _filesystem_type(path: str | Path) -> str | None:
  """The type of the filesystem that serves ``path``, or None if unknown.

  Matched by mount id, not by the longest mount-point string: mountinfo keeps
  listing a child mount after another mount covers its parent directory.
  """
  mount_id = _mount_id(path)
  if mount_id is None:
    return None
  try:
    lines = _MOUNTINFO.read_text(encoding="utf-8").splitlines()
  except (OSError, ValueError):
    return None
  for line in lines:
    fields = line.split()
    if not fields or fields[0] != str(mount_id) or "-" not in fields:
      continue
    sep = fields.index("-")
    return fields[sep + 1] if sep + 1 < len(fields) else None
  return None


def _size_is_fixed(path: str | Path) -> bool:
  """Whether the reported size of ``path``'s volume changes only on a resize."""
  return _filesystem_type(path) in _FIXED_SIZE_FILESYSTEMS


def _db_paths() -> list[Path]:
  """The SQLite database file and its WAL/SHM sidecars, if SQLite."""
  from app.config import get_settings

  url = get_settings().database_url
  if not url.startswith("sqlite:////"):
    return []
  db = Path(url.replace("sqlite:////", "/"))
  return [db, db.with_name(db.name + "-wal"), db.with_name(db.name + "-shm")]


def _files_size(paths: list[Path]) -> dict[str, Any]:
  total = 0
  present = 0
  truncated = False
  for p in paths:
    try:
      total += p.stat().st_blocks * 512
      present += 1
    except FileNotFoundError:
      continue
    except OSError:
      truncated = True
  return {"exists": present > 0, "bytes": total, "entries": present, "truncated": truncated}


def _domain_root(path: Path) -> bool | None:
  """Whether a domain root is present, distinguishing absent from unreadable.

  A symlink counts as absent because it is never followed. Any other entry,
  including a regular file where a directory is expected, is present and must
  be measured rather than ranked as a complete zero.
  """
  try:
    return not stat.S_ISLNK(path.lstat().st_mode)
  except FileNotFoundError:
    return False
  except OSError:
    return None


def _dir_size(
  root: Path,
  *,
  deadline: float | None = None,
  entry_cap: int = _DU_PER_DOMAIN_ENTRY_CAP,
) -> dict[str, Any]:
  """Bounded, symlink-safe recursive byte total for one subtree.

  Never follows symlinks (no cycles, no escaping the subtree), never reads file
  contents (``stat`` only, so it is safe over cli-auth), and stops at the time
  budget or entry cap — reporting ``truncated: True`` rather than silently
  undercounting.
  """
  exists = _domain_root(root)
  if not exists:
    return {"exists": False, "bytes": 0, "entries": 0, "truncated": exists is None}
  try:
    root_stat = root.lstat()
  except OSError:
    return {"exists": True, "bytes": 0, "entries": 0, "truncated": True}
  if not stat.S_ISDIR(root_stat.st_mode):
    return {"exists": True, "bytes": root_stat.st_blocks * 512, "entries": 1, "truncated": False}
  total = 0
  entries = 0
  truncated = False
  deadline = deadline or (time.monotonic() + _DU_TIME_BUDGET_S)
  if entry_cap <= 0 or time.monotonic() > deadline:
    return {"exists": True, "bytes": 0, "entries": 0, "truncated": True}
  stack: list[Path] = [root]
  while stack:
    current = stack.pop()
    try:
      with os.scandir(current) as it:
        for entry in it:
          entries += 1
          if entries > entry_cap or time.monotonic() > deadline:
            truncated = True
            stack = []
            break
          try:
            if entry.is_symlink():
              continue
            if entry.is_dir(follow_symlinks=False):
              stack.append(Path(entry.path))
            elif entry.is_file(follow_symlinks=False):
              total += entry.stat(follow_symlinks=False).st_blocks * 512
          except OSError:
            truncated = True
    except OSError:
      truncated = True
  return {"exists": True, "bytes": total, "entries": entries, "truncated": truncated}


def _du_domain_sizes(paths: dict[str, Path]) -> dict[str, dict[str, Any]]:
  """Return exact allocated totals from one bounded, non-following du pass."""
  # An absent optional root must not make the entire pass fail. A present
  # non-directory (say a regular file) is still a du operand: du measures it
  # without following, exactly as it would a directory.
  # Never run du with no operands: that would measure the working directory.
  result = {}
  roots = []
  for name, path in paths.items():
    exists = _domain_root(path)
    if exists:
      roots.append(str(path))
    else:
      result[name] = {"exists": False, "bytes": 0, "entries": None, "truncated": exists is None}
  if not roots:
    return result
  skipped = list(result)
  # -l makes each domain independent of operand order when Git has hard-links
  # across roots. Summed domain totals may therefore exceed physical volume
  # use; each individual figure is the domain's reclaim footprint.
  argv = [
    "du", "-sxl", "-B1", "--", *roots,
  ]
  process = subprocess.Popen(
    argv,
    stdout=subprocess.PIPE,
    stderr=subprocess.PIPE,
    text=True,
  )
  timed_out = False
  try:
    stdout, errors = process.communicate(timeout=_DU_TIME_BUDGET_S)
  except subprocess.TimeoutExpired:
    timed_out = True
    process.kill()
    stdout, errors = process.communicate()

  by_path: dict[str, int] = {}
  for line in stdout.splitlines():
    raw_size, separator, raw_path = line.partition("\t")
    if not separator:
      continue
    try:
      by_path[raw_path] = int(raw_size)
    except ValueError:
      continue
  # du can emit a subtotal even for a directory it could not finish.
  # Without per-root diagnostics no subtotal from a failed pass is certain.
  # A timeout does not prove our kill ended du: it may already have exited
  # on an error. Only a signal death leaves the printed subtotals complete,
  # and only if du reported no error before it.
  failed = process.returncode > 0 or bool(errors)
  for name, path in paths.items():
    if name in result:
      continue
    missing = str(path) not in by_path
    result[name] = {
      "exists": True,
      "bytes": by_path.get(str(path), 0),
      "entries": None,
      "truncated": failed or missing,
      **({"timed_out": True} if timed_out and missing else {}),
    }
  # A root that appeared or became unreadable while du ran was never
  # measured, so its zero is not a complete total.
  for name in skipped:
    exists = _domain_root(paths[name])
    if exists is not False:
      result[name] = {**result[name], "exists": bool(exists), "truncated": True}
  return result


def data_domains(
  data_dir: str | Path,
  *,
  dir_sizer: Callable[[Path], dict[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
  """Size-only per-domain attribution under ``data_dir``.

  Provider telemetry (cli-auth/codex, cli-auth/claude) is byte totals ONLY — no
  filename or content is read or returned — honoring the cli-auth boundary while
  still making the incident's culprit class attributable.
  """
  data = Path(data_dir)
  paths = {
    "provider_telemetry_codex": data / "cli-auth" / "codex",
    "provider_telemetry_claude": data / "cli-auth" / "claude",
    "chats": data / "chats",
    "agent_scratch": data / "agent-scratch",
    "browser_profiles": data / "agent-browser-profiles",
    "contributions": data / "contrib",
    "work": data / "work",
    "worktrees": data / "worktrees",
    "compiled": data / "compiled",
    "apps": data / "apps",
    "shared": data / "shared",
    "platform": data / "platform",
    # The parked update merge copy, a sibling of the clone
    # (platform_update._overlay_candidate_path).
    "platform_update_candidate": data / "platform-update-candidate",
    "logs": data / "logs",
    "app_secrets": data / "app-secrets",
  }
  domains: dict[str, dict[str, Any]] = {"database": _files_size(_db_paths())}
  if dir_sizer is not None:
    domains.update({name: dir_sizer(path) for name, path in paths.items()})
    return domains

  try:
    domains.update(_du_domain_sizes(paths))
  except (OSError, subprocess.SubprocessError):
    # Minimal/dev images may lack GNU du. Keep the safe Python fallback, but
    # divide the aggregate wall-clock budget so every domain is attempted.
    slice_seconds = _DU_TIME_BUDGET_S / max(1, len(paths))
    for name, path in paths.items():
      domains[name] = _dir_size(
        path,
        deadline=time.monotonic() + slice_seconds,
        entry_cap=_DU_PER_DOMAIN_ENTRY_CAP,
      )
  return domains


def _mount_facts(
  path: str,
  *,
  status_reader: Callable[..., dict[str, Any]],
) -> dict[str, Any]:
  status = status_reader(path)
  status = status if isinstance(status, dict) else {}
  facts = status.get("facts") if isinstance(status.get("facts"), dict) else {}
  pressure = status.get("pressure") if isinstance(status.get("pressure"), dict) else {}
  disk_facts = facts.get("disk") if isinstance(facts.get("disk"), dict) else {}
  disk_pressure = pressure.get("disk") if isinstance(pressure.get("disk"), dict) else {}
  return {
    "path": disk_facts.get("path", path),
    "available": disk_facts.get("available", False),
    "free_bytes": disk_facts.get("free_bytes"),
    "total_bytes": disk_facts.get("total_bytes"),
    "used_bytes": disk_facts.get("used_bytes"),
    "state": disk_pressure.get("state", "unknown"),
    "free_ratio": disk_pressure.get("free_ratio"),
    "constrained_below_bytes": disk_pressure.get("constrained_below_bytes"),
    "critical_below_bytes": disk_pressure.get("critical_below_bytes"),
  }


def capacity_snapshot(
  data_dir: str | Path,
  *,
  status_reader: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
  """A point-in-time capacity snapshot for monitoring / deploy / operators.

  Mount reads only, so it is cheap anywhere. The per-folder breakdown is a walk
  and is attached by its callers through ``capacity_attribution``, only when
  someone can use it.
  """
  reader = status_reader or resource_status
  mounts = {
    "host_root": _mount_facts("/", status_reader=reader),
    "data": _mount_facts(str(data_dir), status_reader=reader),
  }
  data_free = mounts["data"].get("free_bytes")
  data_total = mounts["data"].get("total_bytes")
  data_total = data_total if isinstance(data_total, int) else None
  tier = data_alert_tier(
    data_free if isinstance(data_free, int) else None, data_total,
  )
  # A system disk shared with /data is already covered by the data tier.
  system_tier = None
  root = mounts["host_root"]
  if not _system_disk_is_data_disk(data_dir, root, mounts["data"]):
    root_free, root_total = root.get("free_bytes"), root.get("total_bytes")
    system_tier = data_alert_tier(
      root_free if isinstance(root_free, int) else None,
      root_total if isinstance(root_total, int) else None,
    )
  snapshot: dict[str, Any] = {
    "captured_at": datetime.now(UTC).isoformat(),
    "mounts": mounts,
    "data_free_bytes": data_free if isinstance(data_free, int) else None,
    "data_total_bytes": mounts["data"].get("total_bytes"),
    "data_size_fixed": _size_is_fixed(data_dir),
    "alert_tier": tier,
    "alert_ladder": data_alert_ladder(data_total),
    "system_alert_tier": system_tier,
  }
  from app.storage_guard import reserve_report
  snapshot["recovery_reserve"] = reserve_report(data_dir)
  return snapshot


# Last snapshot computed by the periodic monitor. Operator reads (debug route)
# consume this cached value so a status probe never triggers a synchronous
# subtree walk — keeping the endpoint cheap as the incident lesson requires
# (readiness/status must not become a new outage vector under disk pressure).
_LATEST_LOCK = threading.Lock()
_LATEST_SNAPSHOT: dict[str, Any] | None = None


def set_latest_snapshot(snapshot: dict[str, Any] | None) -> None:
  global _LATEST_SNAPSHOT
  with _LATEST_LOCK:
    _LATEST_SNAPSHOT = snapshot


def latest_snapshot() -> dict[str, Any] | None:
  with _LATEST_LOCK:
    return _LATEST_SNAPSHOT
