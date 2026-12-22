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
  """A meter read was refused because an earlier one is still running."""


class _Lane:
  """A worker of the meter's own with room for one job at a time.

  Meter file and process reads never borrow a thread from the pool the rest of
  the server shares, so a stalled read cannot starve chat-wait recovery. A
  timeout ends the caller's wait, not the worker: the slot is freed only when
  the worker exits, and a job asked for while it is taken is refused, not queued.
  """

  def __init__(self, name: str) -> None:
    self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix=name)
    self._slot = threading.Lock()

  def busy(self) -> bool:
    return self._slot.locked()

  def start(self, fn, *args) -> asyncio.Future:
    if not self._slot.acquire(blocking=False):
      raise LookUnavailable("an earlier sleep meter read is still running")
    try:
      future = self._pool.submit(fn, *args)
    except BaseException:
      self._slot.release()
      raise
    future.add_done_callback(lambda _done: self._slot.release())
    return asyncio.wrap_future(future)


# One lane reads the instance, one only writes the history and one only reads it
# for the owner: reading the report must never keep the recorder from writing it.
_collection = _Lane("sleep-meter-look")
_history_writes = _Lane("sleep-meter-record")
_history_reads = _Lane("sleep-meter-history")


class SleepMeter:
  """Process-lifetime state: the idle clock and the state last written down."""

  def __init__(self, started_at: datetime) -> None:
    self._lock = threading.Lock()  # in-memory state only; never held over file I/O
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

  def advance(self, signals: SleepSignals, now: datetime) -> SleepVerdict | None:
    """Judge a look and advance the clock, in memory only; None for a look that
    is not newer than the last one."""
    with self._lock:
      if self._looked_at is not None and now <= self._looked_at:
        return None
      self._clock = self._clock.seen(signals, now)
      self._looked_at = now
      return assess(signals, self._clock, now)

  def record(self, verdict: SleepVerdict, now: datetime) -> None:
    """Write the line when the verdict changed: the only part that touches the
    history file. The caller runs one at a time, so a look that finds one still
    in flight (stalled storage) skips it and the next look writes the then
    current state."""
    data_dir = get_settings().data_dir
    if not self._recorded_loaded:
      self._recorded = sleep_history.last_recorded_state(data_dir, now)
      self._recorded_loaded = True
    if verdict.state != self._recorded:
      record = sleep_history.transition_record(verdict, now)
      if sleep_history.record_transition(data_dir, record):
        self._recorded = verdict.state

  def observe(self, signals: SleepSignals, now: datetime) -> SleepVerdict | None:
    """Judge a look, advance the clock and write the line if a verdict changed."""
    verdict = self.advance(signals, now)
    if verdict is not None:
      self.record(verdict, now)
    return verdict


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
      signals = await _collection.start(collect_signals, live, now, meter.looked_at)
      verdict = meter.advance(signals, now)
      if verdict is not None:
        await _history_writes.start(meter.record, verdict, now)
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
      signals = await _collection.start(collect_signals, live, now, _meter.looked_at)
  except TimeoutError as exc:
    raise LookUnavailable("the sleep reading timed out") from exc
  return status_payload(signals, _meter.preview(signals, now), now, _meter.looked_at)


async def history(days: int, zone_name: str | None) -> dict:
  """The recorded transitions folded into minutes per local day."""
  zone = _zone(zone_name)
  try:
    async with asyncio.timeout(LOOK_TIMEOUT_SECS):
      records = await _history_reads.start(
        sleep_history.read_transitions, get_settings().data_dir,
      )
  except TimeoutError as exc:
    raise LookUnavailable("the sleep history read timed out") from exc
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
