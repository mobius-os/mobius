"""Current resource facts and their pressure interpretation.

This module deliberately stops before policy.  It answers two questions:

* facts: what capacity exists and how much of it is currently in use;
* pressure: whether those facts describe normal, constrained, or critical
  headroom.

Callers decide what to do.  Keeping observation and interpretation free of
job, app, notification, hosting-provider, and pricing knowledge gives later
policy and communication work one small, stable seam to consume.
"""

from __future__ import annotations

import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable

from app.memory_observability import cgroup_memory_snapshot, cgroup_tasks_snapshot


MIB = 1024 * 1024
GIB = 1024 * MIB

# Disk thresholds combine a useful absolute floor on small volumes with a
# bounded proportional margin on larger ones.  The caps prevent a large
# self-hosted disk from being labelled constrained merely because ten percent
# of it is many gigabytes.
_DISK_CONSTRAINED_FRACTION = 0.10
_DISK_CONSTRAINED_FLOOR = 64 * MIB
_DISK_CONSTRAINED_CEILING = 2 * GIB
_DISK_CRITICAL_FRACTION = 0.05
_DISK_CRITICAL_FLOOR = 32 * MIB
_DISK_CRITICAL_CEILING = 1 * GIB
# Below this the volume is about to refuse writes outright. The storage guard
# then releases the recovery reserve (app.disk_reserve) so the database can
# still commit. It is not a separate pressure state: consumers that only care
# about admission keep reading "critical".
_DISK_EXHAUSTED_FRACTION = 0.0075
_DISK_EXHAUSTED_FLOOR = 16 * MIB
_DISK_EXHAUSTED_CEILING = 64 * MIB

# memory.current includes reclaimable file cache, so pressure is based on the
# existing cgroup working-set estimate.  PSI catches sustained contention that
# a single ratio snapshot can miss.  PSI averages are percentages of wall time.
_MEMORY_CONSTRAINED_RATIO = 0.75
_MEMORY_CRITICAL_RATIO = 0.90
_MEMORY_CONSTRAINED_SOME_AVG60 = 1.0
_MEMORY_CONSTRAINED_FULL_AVG60 = 0.5
_MEMORY_CRITICAL_SOME_AVG60 = 10.0
_MEMORY_CRITICAL_FULL_AVG60 = 2.0

# Memory kept for the owner once background agent work is held. Helper,
# delegated, scheduled and automatic turns stop starting this far below the
# critical line, so the owner can still send a message, stop work, or recover
# when helpers have filled the rest. The need is about one agent CLI with its
# tools, an absolute size, so it is the same on every machine except a small
# one, where a fixed share keeps helpers from being held almost from the start.
OWNER_TURN_MEMORY_BYTES = 1 * GIB
_OWNER_RESERVE_MAX_FRACTION = 0.20


def owner_memory_reserve_bytes(limit_bytes: int) -> int:
  """Memory held back from background turns for the owner's own work."""
  return min(OWNER_TURN_MEMORY_BYTES, int(limit_bytes * _OWNER_RESERVE_MAX_FRACTION))


def background_memory_line_bytes(limit_bytes: int) -> int:
  """Working set at which background work stops starting: helper and
  scheduled turns, and heavy local test runs, all share this one line."""
  return int(limit_bytes * _MEMORY_CRITICAL_RATIO) - owner_memory_reserve_bytes(limit_bytes)

# Every thread in the container counts against the cgroup task cap. A new agent
# turn adds a CLI with dozens of threads plus its tools, and running turns keep
# spawning, so admission stops short of the cap rather than at it.
_TASKS_CONSTRAINED_RATIO = 0.70
_TASKS_CRITICAL_RATIO = 0.85

_STATE_RANK = {
  "unknown": -1,
  "normal": 0,
  "constrained": 1,
  "critical": 2,
}


def _bounded_headroom(
  total_bytes: int,
  *,
  fraction: float,
  floor_bytes: int,
  ceiling_bytes: int,
) -> int:
  """Return a capacity-relative threshold bounded for tiny and large disks."""
  threshold = max(floor_bytes, int(total_bytes * fraction))
  return min(total_bytes, threshold, ceiling_bytes)


def _memory_facts(snapshot: dict[str, Any]) -> dict[str, Any]:
  """Select the stable cgroup facts used by pressure and future consumers."""
  keys = (
    "available",
    "current_bytes",
    "working_set_bytes",
    "limit_bytes",
    "swap_current_bytes",
    "anon_bytes",
    "file_bytes",
    "inactive_file_bytes",
    "active_file_bytes",
    "kernel_bytes",
    "slab_bytes",
    "pressure",
  )
  return {key: snapshot.get(key) for key in keys if key in snapshot}


def _disk_facts(
  data_dir: str | Path, disk_usage: Callable[[str | Path], Any],
) -> dict[str, Any]:
  try:
    usage = disk_usage(data_dir)
  except OSError:
    return {"available": False, "path": str(data_dir)}
  return {
    "available": True,
    "path": str(data_dir),
    "total_bytes": int(usage.total),
    "used_bytes": int(usage.used),
    "free_bytes": int(usage.free),
  }


def resource_facts(
  data_dir: str | Path,
  *,
  disk_usage: Callable[[str | Path], Any] = shutil.disk_usage,
  memory: dict[str, Any] | None = None,
  processes: dict[str, Any] | None = None,
) -> dict[str, Any]:
  """Read one cheap point-in-time capacity snapshot.

  ``memory`` lets an existing caller reuse a cgroup snapshot it already read.
  No directory walk, process inventory, heap traversal, or sampling loop is
  implied by this function.
  """
  captured_at = datetime.now(UTC).isoformat()
  disk = _disk_facts(data_dir, disk_usage)

  memory_snapshot = (
    cgroup_memory_snapshot() if memory is None else memory
  )
  return {
    "captured_at": captured_at,
    "disk": disk,
    "memory": _memory_facts(memory_snapshot),
    "processes": cgroup_tasks_snapshot() if processes is None else processes,
  }


def _disk_pressure(disk: dict[str, Any]) -> dict[str, Any]:
  if not disk.get("available"):
    return {
      "state": "unknown",
      "reason": {
        "resource": "disk",
        "code": "disk_facts_unavailable",
      },
    }
  try:
    total = int(disk["total_bytes"])
    free = int(disk["free_bytes"])
  except (KeyError, TypeError, ValueError):
    return {
      "state": "unknown",
      "reason": {
        "resource": "disk",
        "code": "disk_facts_unavailable",
      },
    }
  if total <= 0 or free < 0:
    return {
      "state": "unknown",
      "reason": {
        "resource": "disk",
        "code": "disk_facts_unavailable",
      },
    }

  constrained_below = _bounded_headroom(
    total,
    fraction=_DISK_CONSTRAINED_FRACTION,
    floor_bytes=_DISK_CONSTRAINED_FLOOR,
    ceiling_bytes=_DISK_CONSTRAINED_CEILING,
  )
  critical_below = _bounded_headroom(
    total,
    fraction=_DISK_CRITICAL_FRACTION,
    floor_bytes=_DISK_CRITICAL_FLOOR,
    ceiling_bytes=_DISK_CRITICAL_CEILING,
  )
  exhausted_below = _bounded_headroom(
    total,
    fraction=_DISK_EXHAUSTED_FRACTION,
    floor_bytes=_DISK_EXHAUSTED_FLOOR,
    ceiling_bytes=_DISK_EXHAUSTED_CEILING,
  )
  state = "normal"
  reason = None
  if free < critical_below:
    state = "critical"
    reason = {
      "resource": "disk",
      "code": "disk_free_below_critical",
      "observed_bytes": free,
      "threshold_bytes": critical_below,
    }
  elif free < constrained_below:
    state = "constrained"
    reason = {
      "resource": "disk",
      "code": "disk_free_below_constrained",
      "observed_bytes": free,
      "threshold_bytes": constrained_below,
    }
  return {
    "state": state,
    "free_ratio": free / total,
    "constrained_below_bytes": constrained_below,
    "critical_below_bytes": critical_below,
    "exhausted_below_bytes": exhausted_below,
    "reason": reason,
  }


def _float(value: Any) -> float:
  try:
    return float(value)
  except (TypeError, ValueError):
    return 0.0


def _memory_pressure(memory: dict[str, Any]) -> dict[str, Any]:
  if not memory.get("available"):
    return {
      "state": "unknown",
      "reason": {
        "resource": "memory",
        "code": "memory_facts_unavailable",
      },
    }
  try:
    working_set = int(memory["working_set_bytes"])
    limit = int(memory["limit_bytes"])
  except (KeyError, TypeError, ValueError):
    return {
      "state": "unknown",
      "reason": {
        "resource": "memory",
        "code": "memory_limit_unavailable",
      },
    }
  if working_set < 0 or limit <= 0:
    return {
      "state": "unknown",
      "reason": {
        "resource": "memory",
        "code": "memory_limit_unavailable",
      },
    }

  ratio = working_set / limit
  pressure = memory.get("pressure")
  pressure = pressure if isinstance(pressure, dict) else {}
  some = pressure.get("some")
  full = pressure.get("full")
  some = some if isinstance(some, dict) else {}
  full = full if isinstance(full, dict) else {}
  some_avg60 = _float(some.get("avg60"))
  full_avg60 = _float(full.get("avg60"))

  # Name each tripped signal so downstream refusals can say WHY instead of
  # reciting all three values. A gate message that printed generous headroom
  # while refusing on a PSI spike sent a debugging session in the wrong
  # direction; the owner of the thresholds is the right place to know which
  # comparison actually fired.
  def _signals(ratio_at: float, some_at: float, full_at: float) -> list[str]:
    tripped = []
    if ratio >= ratio_at:
      tripped.append(
        f"unreclaimable footprint is {ratio:.0%} of the limit"
        f" (threshold {ratio_at:.0%})"
      )
    if some_avg60 >= some_at:
      tripped.append(
        f"PSI some avg60 {some_avg60:.1f} >= {some_at:.1f}"
      )
    if full_avg60 >= full_at:
      tripped.append(
        f"PSI full avg60 {full_avg60:.1f} >= {full_at:.1f}"
      )
    return tripped

  state = "normal"
  reason = None
  critical_signals = _signals(
    _MEMORY_CRITICAL_RATIO,
    _MEMORY_CRITICAL_SOME_AVG60,
    _MEMORY_CRITICAL_FULL_AVG60,
  )
  constrained_signals = _signals(
    _MEMORY_CONSTRAINED_RATIO,
    _MEMORY_CONSTRAINED_SOME_AVG60,
    _MEMORY_CONSTRAINED_FULL_AVG60,
  )
  if critical_signals:
    state = "critical"
    reason = {
      "resource": "memory",
      "code": "memory_pressure_critical",
      "signals": critical_signals,
      "working_set_ratio": ratio,
      "some_avg60": some_avg60,
      "full_avg60": full_avg60,
    }
  elif constrained_signals:
    state = "constrained"
    reason = {
      "resource": "memory",
      "code": "memory_pressure_constrained",
      "signals": constrained_signals,
      "working_set_ratio": ratio,
      "some_avg60": some_avg60,
      "full_avg60": full_avg60,
    }
  return {
    "state": state,
    "working_set_ratio": ratio,
    "headroom_bytes": max(0, limit - working_set),
    "some_avg60": some_avg60,
    "full_avg60": full_avg60,
    "constrained_at_ratio": _MEMORY_CONSTRAINED_RATIO,
    "critical_at_ratio": _MEMORY_CRITICAL_RATIO,
    "background_at_ratio": background_memory_line_bytes(limit) / limit,
    "reason": reason,
  }


def _process_pressure(processes: dict[str, Any]) -> dict[str, Any]:
  """Assess the cgroup task cap; uncapped or unreadable telemetry is unknown."""
  current = processes.get("current_tasks")
  limit = processes.get("limit_tasks")
  if (
    not processes.get("available")
    or not isinstance(current, int)
    or not isinstance(limit, int)
    or limit <= 0
  ):
    return {
      "state": "unknown",
      "reason": {"resource": "processes", "code": "process_limit_unavailable"},
    }
  ratio = current / limit
  state = (
    "critical" if ratio >= _TASKS_CRITICAL_RATIO
    else "constrained" if ratio >= _TASKS_CONSTRAINED_RATIO
    else "normal"
  )
  result = {
    "state": state,
    "tasks_ratio": ratio,
    "current_tasks": current,
    "limit_tasks": limit,
    "constrained_at_ratio": _TASKS_CONSTRAINED_RATIO,
    "critical_at_ratio": _TASKS_CRITICAL_RATIO,
    "reason": None,
  }
  if state != "normal":
    result["reason"] = {
      "resource": "processes",
      "code": f"process_pressure_{state}",
      "tasks_ratio": ratio,
    }
  return result


def assess_memory_pressure(
  memory: dict[str, Any] | None = None,
) -> dict[str, Any]:
  """Assess memory alone, for callers that must not react to disk pressure.

  Without a cgroup limit there is nothing to be constrained relative to, so
  the result is ``unknown`` and callers fail open rather than treating missing
  telemetry as pressure.
  """
  snapshot = cgroup_memory_snapshot() if memory is None else memory
  return _memory_pressure(_memory_facts(snapshot))


def assess_resource_pressure(facts: dict[str, Any]) -> dict[str, Any]:
  """Interpret resource facts without deciding what the platform should do."""
  disk = _disk_pressure(
    facts.get("disk") if isinstance(facts.get("disk"), dict) else {},
  )
  memory = _memory_pressure(
    facts.get("memory") if isinstance(facts.get("memory"), dict) else {},
  )
  processes = _process_pressure(
    facts.get("processes") if isinstance(facts.get("processes"), dict) else {},
  )
  assessments = (disk, memory, processes)
  known = [
    assessment["state"]
    for assessment in assessments
    if assessment["state"] != "unknown"
  ]
  state = (
    max(known, key=lambda value: _STATE_RANK[value])
    if known else "unknown"
  )
  reasons = [
    assessment["reason"]
    for assessment in assessments
    if assessment.get("reason") is not None
  ]
  return {
    "state": state,
    "reasons": reasons,
    "disk": disk,
    "memory": memory,
    "processes": processes,
  }


def resource_status(
  data_dir: str | Path,
  *,
  disk_usage: Callable[[str | Path], Any] = shutil.disk_usage,
  memory: dict[str, Any] | None = None,
  processes: dict[str, Any] | None = None,
) -> dict[str, Any]:
  """Return the stable facts/pressure seam future policy can consume."""
  facts = resource_facts(
    data_dir,
    disk_usage=disk_usage,
    memory=memory,
    processes=processes,
  )
  return {
    "facts": facts,
    "pressure": assess_resource_pressure(facts),
  }


def disk_status(
  data_dir: str | Path,
  *,
  disk_usage: Callable[[str | Path], Any] = shutil.disk_usage,
) -> dict[str, Any]:
  """The data volume's facts and pressure alone, shaped like one resource of
  :func:`resource_status`.

  It reads one ``statvfs`` and no cgroup file, so it is cheap enough to ask
  every second and before anything writes: the storage guard, startup (the
  recovery reserve) and a scheduled app job's launch.
  """
  disk = _disk_facts(data_dir, disk_usage)
  return {"facts": disk, "pressure": _disk_pressure(disk)}


def disk_has_room_for(
  data_dir: str | Path,
  needed_bytes: int,
  *,
  disk_usage: Callable[[str | Path], Any] = shutil.disk_usage,
) -> bool:
  """Whether ``needed_bytes`` more still leave the data volume above its
  constrained line. Unknown facts count as room: nothing is refused on a
  guess, and a write that truly does not fit still fails on its own."""
  status = disk_status(data_dir, disk_usage=disk_usage)
  pressure = status["pressure"]
  if pressure["state"] == "unknown":
    return True
  return int(status["facts"]["free_bytes"]) - needed_bytes >= int(pressure["constrained_below_bytes"])


def disk_is_critical(
  data_dir: str | Path,
  *,
  disk_usage: Callable[[str | Path], Any] = shutil.disk_usage,
) -> bool:
  """Whether the data volume is below its critical free-space line."""
  return disk_status(data_dir, disk_usage=disk_usage)["pressure"]["state"] == "critical"
