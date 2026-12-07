"""Per-folder sizes of the data volume, measured only when someone can use them.

Sizing every folder under ``/data`` walks a few hundred thousand entries, and the
kernel keeps a name-cache entry and an inode for each entry it touches, which the
container's memory meter counts. Free space alone (one ``statvfs``) drives the
alert ladder and the forecast, so the breakdown is worth its walk in two cases:

* the disk is at the ``notice`` tier or worse, or has just fallen to a worse tier
  than the one the last measurement saw: the alert should name the folder that
  fills the disk now. The monitor then measures about as often as it always did;
* the owner opens the capacity view, which accepts a measurement a few minutes old
  unless it asks to refresh.

Every snapshot carries ``domains_status`` saying which of ``measured`` (walked
just now), ``cached`` (a measurement inside its window) or ``skipped`` (left alone
on purpose, ``domains`` holding the last measurement if there is one, with its
age) it got, so a reused or missing breakdown is never mistaken for a fresh one.
"""

from __future__ import annotations

import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable, NamedTuple

from app.capacity import TIER_RANK, data_domains

# Under disk pressure the monitor re-measures about as often as it always did.
TICK_MAX_AGE_SECONDS = 30 * 60
# An owner opening the view wants numbers that follow what they just cleaned up.
VIEW_MAX_AGE_SECONDS = 5 * 60


class _Measurement(NamedTuple):
  data_dir: str
  taken_at: float  # monotonic, for age
  measured_at: str  # wall clock, for the reader
  tier_rank: int
  domains: dict[str, dict[str, Any]]


# The walk takes seconds: a second caller waits for it, then reuses its result.
_WALK_LOCK = threading.Lock()
_last: _Measurement | None = None


def _remembered(data_dir: str | Path) -> _Measurement | None:
  last = _last
  return last if last is not None and last.data_dir == str(data_dir) else None


def _fields(
  measurement: _Measurement | None, state: str, reason: str | None = None,
) -> dict[str, Any]:
  """The two snapshot fields: the folder sizes and how they were obtained."""
  status: dict[str, Any] = {
    "state": state, "reason": reason, "measured_at": None, "age_seconds": None,
  }
  if measurement is None:
    return {"domains": {}, "domains_status": status}
  status["measured_at"] = measurement.measured_at
  status["age_seconds"] = round(time.monotonic() - measurement.taken_at)
  return {"domains": measurement.domains, "domains_status": status}


def domains_not_measured(data_dir: str | Path, reason: str) -> dict[str, Any]:
  """The snapshot fields for a breakdown left alone, with the last one if any."""
  return _fields(_remembered(data_dir), "skipped", reason)


def measure_domains(
  data_dir: str | Path,
  *,
  tier: str | None,
  max_age_seconds: float,
  force: bool = False,
  reader: Callable[[str | Path], dict[str, dict[str, Any]]] | None = None,
) -> dict[str, Any]:
  """Walk the folders, or reuse a measurement younger than ``max_age_seconds``.

  A ``tier`` worse than the one the last measurement saw walks again however
  young it is, so the alert that tier raises names the folder filling the disk
  now. ``force`` always walks.
  """
  global _last
  rank = TIER_RANK.get(tier or "none", 0)
  with _WALK_LOCK:
    last = _remembered(data_dir)
    if (
      not force and last is not None and rank <= last.tier_rank
      and time.monotonic() - last.taken_at < max_age_seconds
    ):
      return _fields(last, "cached")
    domains = (reader or data_domains)(data_dir)
    _last = _Measurement(
      str(data_dir), time.monotonic(), datetime.now(UTC).isoformat(), rank, domains,
    )
    return _fields(_last, "measured")
