"""Live resource metrics for the local (self-hosted) Möbius container.

The account service reports CPU, memory, storage and network for managed
Railway deployments. A self-hosted "This Möbius" has no Railway instance, so
these readings come from the container's own cgroup, ``/proc`` and data volume
instead, shaped into the same contract the Settings › Möbius meters render
(see ``_railway_metrics_contract``).

CPU and network are rates: each reading is the change since the previous poll,
so the first call takes one short CPU sample to avoid a blank meter and reports
no network yet. The last sample is cached per worker process between requests.
"""
from __future__ import annotations

import os
import shutil
import threading
import time
from pathlib import Path

from app.config import get_settings

_CGROUP = Path("/sys/fs/cgroup")
_MIN_SAMPLE_S = 0.1

# Last reading per worker, guarded because several chats can poll at once.
_lock = threading.Lock()
_last: dict[str, tuple[float, float] | tuple[float, int, int]] = {}


def _read_text(path: Path | str) -> str | None:
  try:
    return Path(path).read_text()
  except OSError:
    return None


def _read_int(path: Path | str) -> int | None:
  text = _read_text(path)
  if text is None:
    return None
  try:
    return int(text.strip())
  except ValueError:
    return None


def _cpu_usage_usec() -> int | None:
  """Cumulative CPU time the container has used, in microseconds."""
  text = _read_text(_CGROUP / "cpu.stat")  # cgroup v2
  if text is not None:
    for line in text.splitlines():
      if line.startswith("usage_usec"):
        try:
          return int(line.split()[1])
        except (IndexError, ValueError):
          break
  nanos = _read_int("/sys/fs/cgroup/cpu,cpuacct/cpuacct.usage")  # cgroup v1
  return nanos // 1000 if nanos is not None else None


def _cpu_limit_cores() -> float:
  """vCPU the container may use: its cgroup quota, else the host core count."""
  text = _read_text(_CGROUP / "cpu.max")  # cgroup v2: "<quota|max> <period>"
  if text is not None:
    parts = text.split()
    if len(parts) == 2 and parts[0] != "max":
      try:
        quota, period = int(parts[0]), int(parts[1])
        if quota > 0 and period > 0:
          return quota / period
      except ValueError:
        pass
  return float(os.cpu_count() or 1)


def _host_mem_total() -> int | None:
  text = _read_text("/proc/meminfo")
  if text is None:
    return None
  for line in text.splitlines():
    if line.startswith("MemTotal:"):
      try:
        return int(line.split()[1]) * 1024
      except (IndexError, ValueError):
        return None
  return None


def _mem_current() -> int | None:
  current = _read_int(_CGROUP / "memory.current")  # cgroup v2
  if current is not None:
    return current
  return _read_int("/sys/fs/cgroup/memory/memory.usage_in_bytes")  # cgroup v1


def _mem_limit() -> int | None:
  text = _read_text(_CGROUP / "memory.max")  # cgroup v2
  host = _host_mem_total()
  if text is not None and text.strip() != "max":
    try:
      limit = int(text.strip())
      # A cgroup limit above host RAM is effectively unlimited.
      return limit if host is None or limit <= host else host
    except ValueError:
      pass
  v1 = _read_int("/sys/fs/cgroup/memory/memory.limit_in_bytes")  # cgroup v1
  if v1 is not None and host is not None and v1 <= host:
    return v1
  return host


def _net_totals() -> tuple[int, int] | None:
  """Bytes received and transmitted across real interfaces (loopback aside)."""
  text = _read_text("/proc/net/dev")
  if text is None:
    return None
  rx = tx = 0
  for line in text.splitlines():
    if ":" not in line:
      continue
    name, rest = line.split(":", 1)
    if name.strip() == "lo":
      continue
    fields = rest.split()
    if len(fields) < 9:
      continue
    try:
      rx += int(fields[0])
      tx += int(fields[8])
    except ValueError:
      continue
  return rx, tx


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


def _fmt_mb(value: int) -> str:
  return f"{round(value / 1024 ** 2)} MB"


def _percent(used: float | None, limit: float | None) -> str:
  if not used or not limit or limit <= 0:
    return ""
  return f"{max(0, min(100, round(used / limit * 100)))}%"


def _cpu_section() -> dict:
  limit = _cpu_limit_cores()
  usage = _cpu_usage_usec()
  cores: float | None = None
  if usage is not None:
    now = time.monotonic()
    with _lock:
      prev = _last.get("cpu")
      if prev is None:
        # No prior reading: sample briefly so the first meter is not blank.
        time.sleep(_MIN_SAMPLE_S)
        later = _cpu_usage_usec()
        now2 = time.monotonic()
        if later is not None and now2 > now:
          cores = ((later - usage) / 1e6) / (now2 - now)
        _last["cpu"] = (now2, later if later is not None else usage)
      else:
        prev_t, prev_usage = prev
        dt = now - prev_t
        if dt > 0 and usage >= prev_usage:
          cores = ((usage - prev_usage) / 1e6) / dt
        _last["cpu"] = (now, usage)
  return {
    "label": f"{cores:.2f} vCPU" if cores is not None else "",
    "limit_label": f"{_trim(limit)} vCPU",
    "percent": _percent(cores, limit),
  }


def _memory_section() -> dict:
  used = _mem_current()
  limit = _mem_limit()
  return {
    "label": _fmt_bytes(used),
    "limit_label": _fmt_bytes(limit),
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


def _network_section() -> dict:
  totals = _net_totals()
  rx = tx = 0
  if totals is not None:
    now = time.monotonic()
    with _lock:
      prev = _last.get("net")
      if isinstance(prev, tuple) and len(prev) == 3 and now > prev[0]:
        rx = max(0, totals[0] - prev[1])
        tx = max(0, totals[1] - prev[2])
      _last["net"] = (now, totals[0], totals[1])
  return {"rx_label": _fmt_mb(rx), "tx_label": _fmt_mb(tx), "percent": ""}


def collect_local_metrics() -> dict:
  """Live metrics for this self-hosted container, in the meter contract shape.

  Runs blocking sysfs reads and one short CPU sample, so callers invoke it in a
  threadpool. Every field degrades to an empty string when its source is
  unavailable, which the meters render as a dash rather than failing.
  """
  return {
    "runtime": {
      "status_label": "Online and ready",
      "region_label": "Self-hosted",
      "latest_deployment_at": "",
      "data_status": "",
    },
    "cpu": _cpu_section(),
    "memory": _memory_section(),
    "volume": _volume_section(),
    "network": _network_section(),
  }
