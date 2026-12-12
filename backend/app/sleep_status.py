"""Whether the instance could sleep right now: a judgement over plain data.

``sleep_signals`` reads the process, the database and the files; this module
only decides. Nothing here sleeps, stops or skips anything: the verdict is an
observation, kept so the owner can see how much of a day an instance could have
spent asleep before any host acts on it.

Two verdicts come from one look. ``could_sleep`` is the rule as stated:
nothing busy, no open connection, idle for ``IDLE_BEFORE_SLEEP``, nothing due
within ``DUE_HORIZON``. ``could_sleep_ignoring_schedules`` is the same rule
with scheduled app jobs set aside, as if every app declared that it need not
wake the instance. A crontab with jobs every few minutes keeps the first false
all day; the second still accounts for owner-written cron, owners and agents.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

# An owner closing a tab, an agent pausing between tool calls and a chat's last
# turn all end within this, so a host acting on the verdict would not flap.
IDLE_BEFORE_SLEEP = timedelta(minutes=30)
# A cold boot takes tens of seconds; a sleep shorter than this horizon gains
# little and risks a late wake for whatever falls due.
DUE_HORIZON = timedelta(minutes=10)


@dataclass(frozen=True)
class DueItem:
  """Something that will need the instance awake at ``at``."""

  kind: str  # "chat wait", "provider park", "automatic update", "cron job"
  at: datetime  # UTC; now or earlier means already due
  detail: str  # which one, never text the owner wrote


@dataclass(frozen=True)
class SleepSignals:
  """What one look at the instance found. Reasons are short phrases."""

  # Needs the instance awake whatever the crontab says: live turns, a build,
  # open connections, an update step in progress.
  work_busy: tuple[str, ...] = ()
  # Managed app jobs running or just run.
  schedule_busy: tuple[str, ...] = ()
  # The soonest chat wait, provider park and automatic update.
  work_due: tuple[DueItem, ...] = ()
  # The soonest managed app job fire.
  schedule_due: tuple[DueItem, ...] = ()
  # Counts and names the report shows; the verdict never reads them.
  facts: dict[str, Any] = field(default_factory=dict)
  last_turn_end: datetime | None = None  # a turn may finish between looks


@dataclass(frozen=True)
class IdleClock:
  """The last moments anything was busy. A process start counts as busy: the
  instance was awake to start it."""

  busy_at: datetime  # anything at all, scheduled jobs included
  work_busy_at: datetime  # anything but scheduled jobs

  def seen(self, signals: SleepSignals, now: datetime) -> IdleClock:
    turn_end = signals.last_turn_end
    busy_at = max(self.busy_at, turn_end) if turn_end is not None else self.busy_at
    work_at = max(self.work_busy_at, turn_end) if turn_end is not None else self.work_busy_at
    return IdleClock(
      busy_at=max(busy_at, now) if signals.work_busy or signals.schedule_busy else busy_at,
      work_busy_at=max(work_at, now) if signals.work_busy else work_at,
    )


@dataclass(frozen=True)
class SleepVerdict:
  could_sleep: bool
  could_sleep_ignoring_schedules: bool
  reasons: tuple[str, ...]  # why not could_sleep; empty when it could
  reasons_ignoring_schedules: tuple[str, ...]
  idle_since: datetime  # the last time anything was busy
  next_due: DueItem | None  # the soonest due item, however far off

  @property
  def state(self) -> tuple[bool, bool]:
    """What a transition record compares: either verdict changing is news."""
    return self.could_sleep, self.could_sleep_ignoring_schedules


def assess(signals: SleepSignals, clock: IdleClock, now: datetime) -> SleepVerdict:
  """The verdict for ``signals`` seen at ``now``; ``clock`` has already seen them."""
  work = (*signals.work_busy, *_due_soon(signals.work_due, now))
  schedule = (*signals.schedule_busy, *_due_soon(signals.schedule_due, now))
  ignoring = work or _idle_shortfall(clock.work_busy_at, now)
  strict = (*work, *schedule) or _idle_shortfall(clock.busy_at, now)
  due = (*signals.work_due, *signals.schedule_due)
  return SleepVerdict(
    could_sleep=not strict,
    could_sleep_ignoring_schedules=not ignoring,
    reasons=strict,
    reasons_ignoring_schedules=ignoring,
    idle_since=clock.busy_at,
    next_due=min(due, key=lambda item: item.at, default=None),
  )


def _due_soon(items: tuple[DueItem, ...], now: datetime) -> tuple[str, ...]:
  return tuple(
    f"{item.kind} due {_in_words(item.at - now)}: {item.detail}"
    for item in items
    if item.at - now <= DUE_HORIZON
  )


def _in_words(wait: timedelta) -> str:
  seconds = wait.total_seconds()
  if seconds <= 0:
    return "now"
  if seconds < 60:
    return "in under a minute"
  return f"in {round(seconds / 60)} min"


def _idle_shortfall(since: datetime, now: datetime) -> tuple[str, ...]:
  """The residual reason: only said when nothing else blocks, so a busy
  instance is not also reported as not idle long enough."""
  idle = now - since
  if idle >= IDLE_BEFORE_SLEEP:
    return ()
  needs = int(IDLE_BEFORE_SLEEP.total_seconds() // 60)
  return (f"idle for {int(idle.total_seconds() // 60)} min, needs {needs}",)
