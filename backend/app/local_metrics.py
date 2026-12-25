"""Live resource metrics for the local (self-hosted) Möbius container.

The account service reports CPU, memory, storage and network for managed
Railway deployments. A self-hosted "This Möbius" has no Railway instance, so
these readings come from the container's own cgroup, ``/proc`` and data volume
instead, shaped into the same contract the Settings › Möbius meters render
(see ``_railway_metrics_contract``).

CPU and network are rates: each reading is the change since the previous poll,
so the first call takes one short sample to avoid a blank meter. The last sample
is cached per worker process between requests.
"""
from __future__ import annotations

import os
import shutil
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from app.config import get_settings
from app.memory_observability import (
  _cgroup_path_levels,
  _read_int,
  _read_text,
  cgroup_memory_stat,
  cgroup_working_set_bytes,
)

_PROC = Path("/proc")
_CGROUP = Path("/sys/fs/cgroup")
_MIN_SAMPLE_S = 0.1


@dataclass(frozen=True)
class _Sample:
  at: float  # time.monotonic()
  cpu_usec: int | None
  net: tuple[int, int] | None  # bytes received, transmitted


# Last sample per worker, guarded because several chats can poll at once.
_lock = threading.Lock()
_last: _Sample | None = None


def _v1_controller_dirs(controller: str) -> list[Path]:
  """One cgroup v1 controller's directory for this process, then its ancestors.

  ``/proc/self/cgroup`` names the controller's path from the hierarchy's root.
  When that path is visible under the mount (a host cgroup namespace with the
  whole hierarchy mounted) it is the container's own group; when it is not
  (Docker mounts the container's group as the controller root), the mount
  itself is the container's group.
  """
  membership = _read_text(_PROC / "self" / "cgroup") or ""
  for line in membership.splitlines():
    parts = line.split(":", 2)
    if len(parts) != 3 or controller not in parts[1].split(","):
      continue
    # A combined v1 CPU mount can list its controllers in the opposite
    # order to /proc/self/cgroup. Prefer the actual membership spelling.
    names = [parts[1], controller]
    if parts[1] in ("cpu,cpuacct", "cpuacct,cpu"):
      names.append(",".join(reversed(parts[1].split(","))))
    for name in names:
      mount = _CGROUP / name
      if mount.is_dir():
        leaf = mount / parts[2].lstrip("/")
        if not leaf.is_dir():
          leaf = mount
        return [leaf, *(p for p in leaf.parents if p.is_relative_to(mount))]
  return []


def _container_cgroups() -> dict[str, list[Path]]:
  """This container's own cgroup, then its ancestors, for CPU and memory.

  Usage is read from the first (the container's own group); a limit is the
  tightest one set on it or any visible ancestor. Reading the top of the
  hierarchy instead would report an ancestor's usage under a host or nested
  cgroup namespace.
  """
  if (_CGROUP / "cgroup.controllers").exists():  # cgroup v2: one hierarchy
    levels = _cgroup_path_levels(proc_root=_PROC, cgroup_root=_CGROUP)
    return {"cpu": levels, "cpuacct": levels, "memory": levels}
  return {name: _v1_controller_dirs(name) for name in ("cpu", "cpuacct", "memory")}


def _cpu_usage_usec(groups: dict[str, list[Path]]) -> int | None:
  """Cumulative CPU time the container has used, in microseconds."""
  if not groups["cpuacct"]:
    return None
  leaf = groups["cpuacct"][0]
  text = _read_text(leaf / "cpu.stat")  # cgroup v2
  if text is not None:
    for line in text.splitlines():
      if line.startswith("usage_usec"):
        try:
          return int(line.split()[1])
        except (IndexError, ValueError):
          return None
  nanos = _read_int(leaf / "cpuacct.usage")  # cgroup v1
  return nanos // 1000 if nanos is not None else None


def _cpu_quota_cores(groups: dict[str, list[Path]]) -> float | None:
  """The tightest CPU quota on the container's group or an ancestor, in vCPU."""
  limits = []
  for level in groups["cpu"]:
    text = _read_text(level / "cpu.max")  # cgroup v2: "<quota|max> <period>"
    if text is not None:
      parts = text.split()
      quota, period = (parts + ["", ""])[:2]
    else:  # cgroup v1: a quota of -1 means none
      quota = (_read_text(level / "cpu.cfs_quota_us") or "").strip()
      period = (_read_text(level / "cpu.cfs_period_us") or "").strip()
    try:
      quota_us, period_us = int(quota), int(period)
    except ValueError:
      continue
    if quota_us > 0 and period_us > 0:
      limits.append(quota_us / period_us)
  return min(limits) if limits else None


def cpu_quota_cores() -> float | None:
  """The container's CPU allowance in cores, or None when it has none."""
  return _cpu_quota_cores(_container_cgroups())


def _cpu_limit(groups: dict[str, list[Path]]) -> tuple[float, bool]:
  """vCPU the container may use, and whether that is the whole host.

  The cores it may run on (a cpuset, such as ``--cpuset-cpus``) and its quota
  both cap it; the tighter one wins. With neither, the container can use every
  core of the machine, so the meter compares against the host and says so
  rather than calling it a limit.
  """
  host = float(os.cpu_count() or 1)
  try:
    usable = float(len(os.sched_getaffinity(0)) or host)
  except (AttributeError, OSError):  # no affinity call on this platform
    usable = host
  quota = _cpu_quota_cores(groups)
  limit = min(usable, quota) if quota is not None else usable
  return limit, limit >= host


def _host_mem_total() -> int | None:
  text = _read_text(_PROC / "meminfo")
  if text is None:
    return None
  for line in text.splitlines():
    if line.startswith("MemTotal:"):
      try:
        return int(line.split()[1]) * 1024
      except (IndexError, ValueError):
        return None
  return None


def _mem_current(groups: dict[str, list[Path]]) -> int | None:
  """Memory the container is using, without the file cache it can drop.

  Raw usage counts page cache that greps, tests and builds fill quickly, so an
  idle container would read nearly full. The working set is what the
  platform's own memory pressure check uses too.
  """
  if not groups["memory"]:
    return None
  leaf = groups["memory"][0]
  current = _read_int(leaf / "memory.current")  # cgroup v2
  if current is None:
    current = _read_int(leaf / "memory.usage_in_bytes")  # cgroup v1
  if current is None:
    return None
  return cgroup_working_set_bytes(current, cgroup_memory_stat(leaf))


def _mem_limit(groups: dict[str, list[Path]]) -> tuple[int | None, bool]:
  """The tightest memory limit on the container's group or an ancestor, and
  whether that is the host's RAM.

  A limit at or above host RAM (cgroup v1 reports "no limit" as a huge number,
  v2 as ``max``) is effectively unlimited, so the meter compares against host
  RAM and says so rather than calling it a limit.
  """
  host = _host_mem_total()
  limits = []
  for level in groups["memory"]:
    for name in ("memory.max", "memory.limit_in_bytes"):  # cgroup v2, v1
      value = _read_int(level / name)
      if value is not None:
        limits.append(value)
        break
    # cgroup v1 also reports the tightest cap inherited from ancestors, which
    # matters when only the container's own group is mounted and its parents
    # cannot be read.
    inherited = cgroup_memory_stat(level).get("hierarchical_memory_limit")
    if inherited is not None:
      limits.append(inherited)
  if limits and (host is None or min(limits) < host):
    return min(limits), False
  return host, True


def _net_totals() -> tuple[int, int] | None:
  """Bytes received and transmitted across real interfaces (loopback aside)."""
  text = _read_text(_PROC / "net" / "dev")
  if text is None:
    return None
  rx = tx = 0
  saw_interface = False
  for line in text.splitlines():
    if ":" not in line:
      continue
    name, rest = line.rsplit(":", 1)
    saw_interface = True
    if name.strip() == "lo":
      continue
    # A partial sum would turn the missing bytes into a spike on the next poll.
    fields = rest.split()
    try:
      received, sent = int(fields[0]), int(fields[8])
    except (IndexError, ValueError):
      return None
    if received < 0 or sent < 0:
      return None
    rx += received
    tx += sent
  return (rx, tx) if saw_interface else None


def _take_sample(groups: dict[str, list[Path]]) -> _Sample:
  return _Sample(time.monotonic(), _cpu_usage_usec(groups), _net_totals())


def _trim(value: float) -> str:
  return f"{value:.2f}".rstrip("0").rstrip(".")


def _fmt_bytes(value: int | None) -> str:
  if value is None:
    return ""
  gb = value / 1024 ** 3
  if gb >= 1:
    return f"{_trim(gb)} GB"
  mb = value / 1024 ** 2
  if mb >= 1:
    return f"{round(mb)} MB"
  kb = value / 1024
  if kb >= 1:
    return f"{round(kb)} KB"
  return f"{value} B"


def _fmt_rate(bytes_per_second: float) -> str:
  return f"{_fmt_bytes(round(bytes_per_second))}/s"


def _percent(used: float | None, limit: float | None) -> str:
  if not used or not limit or limit <= 0:
    return ""
  return f"{max(0, min(100, round(used / limit * 100)))}%"


def _cpu_section(groups: dict[str, list[Path]], prev: _Sample, now: _Sample) -> dict:
  limit, host = _cpu_limit(groups)
  cores: float | None = None
  if prev.cpu_usec is not None and now.cpu_usec is not None and now.cpu_usec >= prev.cpu_usec:
    cores = ((now.cpu_usec - prev.cpu_usec) / 1e6) / (now.at - prev.at)
  return {
    "label": f"{cores:.2f} vCPU" if cores is not None else "",
    "limit_label": f"{_trim(limit)} {'host ' if host else ''}vCPU",
    "percent": _percent(cores, limit),
  }


def _memory_section(groups: dict[str, list[Path]]) -> dict:
  used = _mem_current(groups)
  limit, host = _mem_limit(groups)
  return {
    "label": _fmt_bytes(used),
    "limit_label": f"{_fmt_bytes(limit)} host" if host and limit else _fmt_bytes(limit),
    "percent": _percent(used, limit),
  }


def _volume_section() -> dict:
  try:
    usage = shutil.disk_usage(get_settings().data_dir)
  except OSError:
    return {"used_label": "", "allocated_label": "", "percent": ""}
  return {
    "used_label": _fmt_bytes(usage.used),
    "allocated_label": _fmt_bytes(usage.total),
    "percent": _percent(usage.used, usage.total),
  }


def _network_section(prev: _Sample, now: _Sample) -> dict:
  """Receive and transmit rates over the time between the two samples.

  A rate does not depend on how often the card polls. An unreadable source or
  a counter that went backwards (an interface reset) is unknown, not zero.
  """
  rx = tx = ""
  if prev.net is not None and now.net is not None:
    seconds = now.at - prev.at
    received, sent = now.net[0] - prev.net[0], now.net[1] - prev.net[1]
    if received >= 0 and sent >= 0:
      rx, tx = _fmt_rate(received / seconds), _fmt_rate(sent / seconds)
  return {"rx_label": rx, "tx_label": tx, "percent": ""}


def _sample_pair(groups: dict[str, list[Path]]) -> tuple[_Sample, _Sample]:
  """The previous sample and a new one at least ``_MIN_SAMPLE_S`` after it.

  The new sample is taken while holding the lock, so samples are stored in the
  order they were read and a slower request can never put back an older
  baseline. With no previous sample (the first poll), or one taken a moment
  ago by another tab, it waits out the short window so the rates are not blank
  or noise.
  """
  global _last
  with _lock:
    sample = _take_sample(groups)
    prev = sample if _last is None else _last
    wait = _MIN_SAMPLE_S - (sample.at - prev.at)
    if wait > 0:
      time.sleep(wait)
      sample = _take_sample(groups)
    _last = sample
  return prev, sample


def collect_local_metrics() -> dict:
  """Live metrics for this self-hosted container, in the meter contract shape.

  Runs blocking sysfs reads and, on a first poll, one short sample, so
  callers invoke it in a threadpool. Every field degrades to an empty string
  when its source is unavailable, which the meters render as a dash rather
  than failing.
  """
  groups = _container_cgroups()
  prev, now = _sample_pair(groups)
  return {
    # The card already says it is self-hosted and Active; an empty runtime
    # line is left out rather than repeating that.
    "runtime": {
      "status_label": "",
      "region_label": "",
      "latest_deployment_at": "",
      "data_status": "",
    },
    "cpu": _cpu_section(groups, prev, now),
    "memory": _memory_section(groups),
    "volume": _volume_section(),
    "network": _network_section(prev, now),
  }
