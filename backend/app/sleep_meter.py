"""The sleep meter: a read-only recorder of when the instance could have slept.

``observe_sleep_state`` is called from a loop the server already runs once a
minute (the wedged-run sweep in ``runtime_supervisors``); the meter owns no
timer of its own and so wakes nothing more often than the server already wakes.
Each look reads the instance (``sleep_signals``), judges it (``sleep_status``)
and appends a line only when a verdict changed (``sleep_history``).

Nothing here puts the instance to sleep, stops it or skips work. The owner reads
the result through ``GET /api/debug/sleep-status`` and ``/sleep-history``.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta, tzinfo
from zoneinfo import ZoneInfo

from app import cron_tz, sleep_history
from app.config import get_settings
from app.sleep_signals import capture_live_state, collect_signals
from app.sleep_status import (
  DUE_HORIZON,
  IDLE_BEFORE_SLEEP,
  DueItem,
  IdleClock,
  SleepSignals,
  SleepVerdict,
  assess,
)

log = logging.getLogger("mobius.sleep_meter")

# The host loop ticks about every 60 s; a little under that, so timer jitter
# never skips a tick and doubles the interval, while a faster caller is held to
# about one look a minute.
MIN_GAP_BETWEEN_LOOKS = timedelta(seconds=45)
# A look that hangs (a locked database, a stuck ``crontab -l``) or a history
# write that stalls must not hold the sweep it rides on. Collection never
# records, so a late result is dropped; a stalled write is left to finish alone.
LOOK_TIMEOUT_SECS = 20.0


class LookUnavailable(RuntimeError):
  """A reading was refused because an earlier one is still running."""


# Collection runs on a worker of its own, one at a time, so a stalled reading can
# never take a thread from the pool the rest of the server shares. A timeout
# ends the wait, not the worker: the slot is freed only when the worker exits,
# and the periodic look and the owner's fresh read ask for it the same way.
_collector = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sleep-meter")
_collecting = threading.Lock()


def collection_in_flight() -> bool:
  return _collecting.locked()


def _start_collection(live, now: datetime, since: datetime | None) -> asyncio.Future:
  """Start one reading, or refuse while an earlier one has not finished."""
  if not _collecting.acquire(blocking=False):
    raise LookUnavailable("an earlier sleep reading is still running")
  try:
    future = _collector.submit(collect_signals, live, now, since)
  except BaseException:
    _collecting.release()
    raise
  future.add_done_callback(lambda _done: _collecting.release())
  return asyncio.wrap_future(future)


class SleepMeter:
  """Process-lifetime state: the idle clock and the state last written down."""

  def __init__(self, started_at: datetime) -> None:
    self._lock = threading.Lock()  # in-memory state only; never held over file I/O
    self._writing = threading.Lock()  # at most one history read or write at a time
    self._clock = IdleClock(busy_at=started_at, work_busy_at=started_at)
    self._looked_at: datetime | None = None
    self._recorded: tuple[bool, bool] | None = None
    self._recorded_loaded = False

  @property
  def looked_at(self) -> datetime | None:
    return self._looked_at

  def due_for_look(self, now: datetime) -> bool:
    return self._looked_at is None or now - self._looked_at >= MIN_GAP_BETWEEN_LOOKS

  def preview(self, signals: SleepSignals, now: datetime) -> SleepVerdict:
    """The verdict as it would be judged now, changing nothing."""
    with self._lock:
      return assess(signals, self._clock.seen(signals, now), now)

  def observe(self, signals: SleepSignals, now: datetime) -> SleepVerdict | None:
    """Judge a look, advance the clock and write the line if a verdict changed."""
    with self._lock:
      if self._looked_at is not None and now <= self._looked_at:
        return None
      self._clock = self._clock.seen(signals, now)
      self._looked_at = now
      verdict = assess(signals, self._clock, now)
    self._record(verdict, now)
    return verdict

  def _record(self, verdict: SleepVerdict, now: datetime) -> None:
    """Write the line when the verdict changed. While an earlier read or write is
    still in flight (stalled storage) this look skips it rather than queueing
    another; the next look writes whatever state is then current."""
    if not self._writing.acquire(blocking=False):
      return
    try:
      data_dir = get_settings().data_dir
      if not self._recorded_loaded:
        self._recorded = sleep_history.last_recorded_state(data_dir)
        self._recorded_loaded = True
      if verdict.state != self._recorded:
        record = sleep_history.transition_record(verdict, now)
        if sleep_history.record_transition(data_dir, record):
          self._recorded = verdict.state
    finally:
      self._writing.release()


_meter = SleepMeter(datetime.now(UTC))


async def observe_sleep_state() -> None:
  """One look for the host loop; it never raises, so the loop's own work cannot
  depend on the meter. Skips the look when the last one was under a minute ago."""
  now = datetime.now(UTC)
  if not _meter.due_for_look(now):
    return
  try:
    meter = _meter
    live = capture_live_state()
    async with asyncio.timeout(LOOK_TIMEOUT_SECS):
      signals = await _start_collection(live, now, meter.looked_at)
      await asyncio.to_thread(meter.observe, signals, now)
  except asyncio.CancelledError:
    raise
  except LookUnavailable:
    log.debug("sleep meter look skipped: an earlier reading is still running")
  except Exception:
    log.warning("sleep meter look failed", exc_info=True)


async def current_status() -> dict:
  """A fresh look for the owner, without recording it or advancing the clock."""
  now = datetime.now(UTC)
  live = capture_live_state()

  try:
    async with asyncio.timeout(LOOK_TIMEOUT_SECS):
      signals = await _start_collection(live, now, _meter.looked_at)
  except TimeoutError as exc:
    raise LookUnavailable("the sleep reading timed out") from exc
  return status_payload(signals, _meter.preview(signals, now), now, _meter.looked_at)


async def history(days: int, zone_name: str | None) -> dict:
  """The recorded transitions folded into minutes per local day."""
  zone = _zone(zone_name)
  records = await asyncio.to_thread(
    sleep_history.read_transitions, get_settings().data_dir,
  )
  return sleep_history.summarize(records, datetime.now(UTC), zone, days)


def _zone(name: str | None) -> tzinfo:
  """The requested zone, else the server's: the day a person means is theirs."""
  if name is None:
    return ZoneInfo(cron_tz.server_timezone_name())
  if not cron_tz.valid_timezone(name):
    raise ValueError(f"Unknown IANA timezone: {name!r}")
  return ZoneInfo(name)


def status_payload(
  signals: SleepSignals, verdict: SleepVerdict, now: datetime, looked_at: datetime | None,
) -> dict:
  """The report's shape: the verdict first, then everything behind it."""
  idle = now - verdict.idle_since
  return {
    "now": now.isoformat(timespec="seconds"),
    "could_sleep": verdict.could_sleep,
    "could_sleep_ignoring_schedules": verdict.could_sleep_ignoring_schedules,
    "reasons": list(verdict.reasons),
    "reasons_ignoring_schedules": list(verdict.reasons_ignoring_schedules),
    "idle_since": verdict.idle_since.isoformat(timespec="seconds"),
    "idle_minutes": round(idle.total_seconds() / 60, 1),
    "next_due": _due_payload(verdict.next_due, now),
    "due": [
      _due_payload(item, now) for item in (*signals.work_due, *signals.schedule_due)
    ],
    "busy": {
      "work": list(signals.work_busy),
      "schedules": list(signals.schedule_busy),
    },
    **signals.facts,
    "rules": {
      "idle_before_sleep_minutes": IDLE_BEFORE_SLEEP.total_seconds() / 60,
      "due_horizon_minutes": DUE_HORIZON.total_seconds() / 60,
    },
    "recording": {
      "last_look_at": looked_at.isoformat(timespec="seconds") if looked_at else None,
      "transitions_file": str(sleep_history.transitions_path(get_settings().data_dir)),
    },
  }


def _due_payload(item: DueItem | None, now: datetime) -> dict | None:
  if item is None:
    return None
  return {
    "kind": item.kind,
    "at": item.at.isoformat(timespec="seconds"),
    "in_seconds": round((item.at - now).total_seconds()),
    "detail": item.detail,
  }
