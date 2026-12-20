"""The record of when the instance could have slept, and its daily summary.

Only changes are written: one line when either verdict flips, so the file grows
with how often the state changes rather than with how long the process runs,
and it is capped regardless. A recording therefore reads as a sequence of
states: each line holds from its time until the next line's. The first line of a
recording marks where it began; a stretch still open is counted up to now.

Time while the process was stopped counts as sleepable when the verdict was true
as it stopped, and as not sleepable otherwise: the next process closes the open
stretch when it first looks, since the instance was awake to start.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta, tzinfo
from pathlib import Path
from typing import Any, NamedTuple

from app.jsonl_ring import append_capped_jsonl, read_jsonl_records
from app.sleep_status import SleepVerdict

TRANSITIONS_FILE = "sleep-transitions.jsonl"
# Hysteresis allows at most a couple of dozen flips a day, so this holds weeks.
HIGH_WATER_LINES = 3000
TRIM_TARGET_LINES = 2000
_MAX_REASONS = 6
_MAX_REASON_CHARS = 160
_LONGEST_STRETCHES = 5
VERDICTS = ("could_sleep", "could_sleep_ignoring_schedules")


def transitions_path(data_dir: str | Path) -> Path:
  return Path(data_dir) / "logs" / TRANSITIONS_FILE


def transition_record(verdict: SleepVerdict, now: datetime) -> dict[str, Any]:
  """One line: the new state, why, and what the instance is waiting for."""
  due = verdict.next_due
  return {
    "ts": round(now.timestamp(), 1),
    "at": now.isoformat(timespec="seconds"),
    "could_sleep": verdict.could_sleep,
    "could_sleep_ignoring_schedules": verdict.could_sleep_ignoring_schedules,
    "reasons": _bounded(verdict.reasons),
    "reasons_ignoring_schedules": _bounded(verdict.reasons_ignoring_schedules),
    "idle_since": verdict.idle_since.isoformat(timespec="seconds"),
    "next_due": None if due is None else {
      "kind": due.kind, "at": due.at.isoformat(timespec="seconds"), "detail": due.detail,
    },
  }


def _bounded(reasons: tuple[str, ...]) -> list[str]:
  return [reason[:_MAX_REASON_CHARS] for reason in reasons[:_MAX_REASONS]]


def record_transition(data_dir: str | Path, record: dict[str, Any]) -> bool:
  """Append one record to the capped file; False when the write failed."""
  return append_capped_jsonl(
    transitions_path(data_dir), record,
    high_water=HIGH_WATER_LINES, trim_target=TRIM_TARGET_LINES,
  )


def read_transitions(data_dir: str | Path) -> list[dict[str, Any]]:
  return read_jsonl_records(transitions_path(data_dir))


def _transition_time(record: dict[str, Any]) -> datetime | None:
  """Only complete boolean verdicts can start or end a stretch."""
  if not isinstance(record, dict) or isinstance(record.get("ts"), bool):
    return None
  if not all(isinstance(record.get(key), bool) for key in VERDICTS):
    return None
  return _record_time(record)


def last_recorded_state(data_dir: str | Path, now: datetime) -> tuple[bool, bool] | None:
  """Resume in time order, even after a clock correction. Last append wins ties."""
  cutoff = round(now.timestamp(), 1)
  latest = None
  state = None
  for record in read_transitions(data_dir):
    at = _transition_time(record)
    if at is not None and at.timestamp() <= cutoff and (latest is None or at >= latest):
      latest = at
      state = record["could_sleep"], record["could_sleep_ignoring_schedules"]
  return state


# --- the summary ---

class _Stretch(NamedTuple):
  start: datetime
  end: datetime
  ongoing: bool


def summarize(
  records: list[dict[str, Any]], now: datetime, zone: tzinfo, days: int,
) -> dict[str, Any]:
  """Minutes per local day that each verdict held, and its longest stretches."""
  ordered = sorted(
    filter(_transition_time, records),
    key=_record_time,
  )
  # A clock correction can leave transitions after the requested instant.
  # Compare at the same precision used by transition_record.
  cutoff = round(now.timestamp(), 1)
  while ordered and _record_time(ordered[-1]).timestamp() > cutoff:
    ordered.pop()
  summary: dict[str, Any] = {
    "timezone": str(zone), "recording_since": None, "transitions": len(ordered),
    "observed_minutes": 0.0, "days": [], "totals": {}, "longest_stretches": {},
  }
  if not ordered:
    return summary
  recording_since = _record_time(ordered[0])
  today = now.astimezone(zone).date()
  first_day = today - timedelta(days=days - 1)
  window_start = max(_day_bounds(first_day, zone)[0], recording_since)
  observed = _overlap_minutes(window_start, now, window_start, now)
  by_verdict = {
    key: _clip(_stretches(ordered, key, now), window_start, now) for key in VERDICTS
  }
  summary.update(
    recording_since=recording_since.isoformat(timespec="seconds"),
    observed_minutes=round(observed, 1),
    days=_day_rows(by_verdict, window_start, now, first_day, today, zone),
    totals={key: _totals(by_verdict[key], observed) for key in VERDICTS},
    longest_stretches={key: _longest(by_verdict[key]) for key in VERDICTS},
  )
  return summary


def _record_time(record: dict[str, Any]) -> datetime | None:
  try:
    return datetime.fromtimestamp(float(record["ts"]), UTC)
  except (KeyError, TypeError, ValueError, OverflowError, OSError):
    return None


def _stretches(ordered: list[dict[str, Any]], key: str, now: datetime) -> list[_Stretch]:
  """Periods during which ``key`` held, from consecutive records."""
  stretches: list[_Stretch] = []
  start: datetime | None = None
  for record in ordered:
    at = _record_time(record)
    if record.get(key) and start is None:
      start = at
    elif not record.get(key) and start is not None:
      stretches.append(_Stretch(start, at, ongoing=False))
      start = None
  if start is not None:
    stretches.append(_Stretch(start, now, ongoing=True))
  return stretches


def _clip(stretches: list[_Stretch], window_start: datetime, now: datetime) -> list[_Stretch]:
  clipped = []
  for stretch in stretches:
    start, end = max(stretch.start, window_start), min(stretch.end, now)
    if end > start:
      clipped.append(_Stretch(start, end, stretch.ongoing))
  return clipped


def _day_bounds(day: date, zone: tzinfo) -> tuple[datetime, datetime]:
  """The UTC instants of a local day's two midnights (a day is 23 to 25 hours
  long where clocks change)."""
  start = datetime.combine(day, time.min, tzinfo=zone).astimezone(UTC)
  end = datetime.combine(day + timedelta(days=1), time.min, tzinfo=zone).astimezone(UTC)
  return start, end


def _overlap_minutes(
  start: datetime, end: datetime, window_start: datetime, window_end: datetime,
) -> float:
  seconds = (min(end, window_end) - max(start, window_start)).total_seconds()
  return max(seconds, 0.0) / 60


def _day_rows(
  by_verdict: dict[str, list[_Stretch]],
  window_start: datetime,
  now: datetime,
  first_day: date,
  today: date,
  zone: tzinfo,
) -> list[dict[str, Any]]:
  rows = []
  for offset in range((today - first_day).days + 1):
    day = first_day + timedelta(days=offset)
    day_start, day_end = _day_bounds(day, zone)
    observed = _overlap_minutes(window_start, now, day_start, day_end)
    if observed <= 0:
      continue
    row: dict[str, Any] = {"date": day.isoformat(), "observed_minutes": round(observed, 1)}
    for key in VERDICTS:
      overlaps = [
        _overlap_minutes(s.start, s.end, day_start, day_end) for s in by_verdict[key]
      ]
      row[key] = {"minutes": round(sum(overlaps), 1), "longest_minutes": round(max(overlaps, default=0.0), 1)}
    rows.append(row)
  return rows


def _totals(stretches: list[_Stretch], observed: float) -> dict[str, float]:
  minutes = sum((s.end - s.start).total_seconds() for s in stretches) / 60
  return {
    "minutes": round(minutes, 1),
    "share": round(minutes / observed, 3) if observed else 0.0,
  }


def _longest(stretches: list[_Stretch]) -> list[dict[str, Any]]:
  ranked = sorted(stretches, key=lambda s: s.end - s.start, reverse=True)
  return [
    {
      "start": s.start.isoformat(timespec="seconds"),
      "end": s.end.isoformat(timespec="seconds"),
      "minutes": round((s.end - s.start).total_seconds() / 60, 1),
      "ongoing": s.ongoing,
    }
    for s in ranked[:_LONGEST_STRETCHES]
  ]
