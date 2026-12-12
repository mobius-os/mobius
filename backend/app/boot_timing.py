"""Boot stopwatch: where the seconds of one restart go.

A restart takes tens of seconds and only the memory checkpoints said anything
about it. The stopwatch times every startup task and every lifespan phase up to
readiness, writes one bounded JSON line per boot, and logs one summary line, so
the next change to boot can be judged against numbers instead of a feeling.

Each ``lap`` names the step that just finished and measures from the previous
lap, so the steps partition the boot: they add up to the total and no second is
counted twice. The stopwatch only observes. It is cheap, and neither a lap nor
``finish`` can fail a boot.
"""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Sequence

from app.jsonl_ring import append_capped_jsonl, read_jsonl_records
from app.memory_observability import process_memory_snapshot

log = logging.getLogger(__name__)

# Boots are rare and each line is about 2 KB, so a short ring spans weeks.
_TIMINGS_HIGH_WATER = 120
_TIMINGS_TRIM_TARGET = 100
_SLOWEST_STEPS_LOGGED = 5
# The platform boot log is capped at 200 records, a handful per boot.
_BOOT_LOG_RECORDS_READ = 50


def boot_timings_path(data_dir: str | Path) -> Path:
  return Path(data_dir) / "logs" / "boot-timings.jsonl"


class BootStopwatch:
  """Laps for one boot, plus how old the process already was when it began."""

  def __init__(self, *, process_age_seconds: float | None = None) -> None:
    self.process_age_seconds = process_age_seconds
    # Fixed now: the age is this moment's, and the record is written at the end.
    self._process_started_at = (
      None if process_age_seconds is None else time.time() - process_age_seconds
    )
    self.laps: list[tuple[str, float]] = []
    self._origin = self._mark = time.monotonic()

  @classmethod
  def started_in_this_process(cls) -> BootStopwatch:
    """A stopwatch that knows how long this process lived before it began."""
    try:
      age = process_memory_snapshot().get("uptime_seconds")
    except Exception:  # Only a missing figure; never a reason to fail a boot.
      age = None
    return cls(process_age_seconds=age)

  def lap(self, name: str) -> float:
    """Record the step that just finished and return how long it took."""
    now = time.monotonic()
    seconds = now - self._mark
    self.laps.append((name, seconds))
    self._mark = now
    return seconds

  @property
  def total_seconds(self) -> float:
    return self._mark - self._origin

  def record(
    self, *, boot_id: str, outcome: str, failed_tasks: Sequence[str] = (),
  ) -> dict[str, Any]:
    return {
      "at": datetime.now(UTC).isoformat(timespec="seconds"),
      "boot_id": boot_id,
      "outcome": outcome,
      "total_seconds": round(self.total_seconds, 3),
      "process_age_seconds": _rounded(self.process_age_seconds),
      "boot_checks_seconds": _rounded(
        boot_checks_seconds_before_process(boot_id, self._process_started_at)
      ),
      "failed_tasks": list(failed_tasks),
      "steps": [[name, round(seconds, 3)] for name, seconds in self.laps],
    }

  def finish(
    self,
    data_dir: str | Path,
    *,
    boot_id: str,
    outcome: str,
    failed_tasks: Sequence[str] = (),
  ) -> dict[str, Any] | None:
    """Persist and log this boot's timings; ``None`` if that was not possible."""
    try:
      record = self.record(boot_id=boot_id, outcome=outcome, failed_tasks=failed_tasks)
      append_capped_jsonl(
        boot_timings_path(data_dir), record,
        high_water=_TIMINGS_HIGH_WATER, trim_target=_TIMINGS_TRIM_TARGET,
      )
      log.info("%s", summary_line(record))
      return record
    except Exception:  # A stopwatch must never be the reason a boot fails.
      log.warning("boot timing could not be recorded", exc_info=True)
      return None


def summary_line(record: dict[str, Any]) -> str:
  """One log line: outcome, total, what came before the lifespan, slowest steps."""
  slowest = sorted(record["steps"], key=lambda step: step[1], reverse=True)
  parts = [
    f"boot timing: outcome={record['outcome']} total={record['total_seconds']}s",
    f"process_age_at_lifespan={record['process_age_seconds']}s",
    f"boot_checks_before_process={record['boot_checks_seconds']}s",
    "slowest: " + "; ".join(
      f"{name} {seconds}s" for name, seconds in slowest[:_SLOWEST_STEPS_LOGGED]
    ),
  ]
  return " ".join(parts)


def boot_checks_seconds_before_process(
  boot_id: str, process_started_at: float | None,
) -> float | None:
  """How long this boot's checks ran before the server process was started.

  The entrypoint's boot transaction (activate, guard, admit, starting) appends
  to the platform boot log under this boot's id with whole-second timestamps, so
  the earliest record dates the start of the checks to the second. Time the
  entrypoint spent before its first check is not recorded anywhere and is not
  counted here.
  """
  if process_started_at is None:
    return None
  try:
    from app.platform_boot import BOOT_LOG

    started = [
      datetime.fromisoformat(record["at"]).timestamp()
      for record in read_jsonl_records(BOOT_LOG, limit=_BOOT_LOG_RECORDS_READ)
      if record.get("boot_id") == boot_id
    ]
  except (KeyError, TypeError, ValueError):
    return None
  if not started:
    return None
  return max(0.0, process_started_at - min(started))


def _rounded(value: float | None) -> float | None:
  return None if value is None else round(value, 3)
