"""When a crontab line fires next: the due time cron never stores.

Cron keeps no schedule. It asks "does this minute match?" once a minute, so
the only way to know when the next job is due is to evaluate the line here.

Plain five-field lines (and the ``@daily`` family) are evaluated on the server
clock's own zone, as the daemon does. The platform's zone-local wall-clock jobs
are a different shape: their crontab line is an every-minute gate, and the real
schedule is the wall time declared in the gate's arguments, which ``cron_tz``
already evaluates under its explicit daylight-saving policy. A gate line
therefore reports that occurrence and never its every-minute cadence.

Nothing here starts, changes or reads a job; it only answers "when".
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo

from app import app_cron, cron_tz

# Far enough for the rarest line a person writes, a leap day.
SEARCH_HORIZON = timedelta(days=366 * 4)
_MINUTE = timedelta(minutes=1)
_WEEK_OF_DAYS = 8  # a weekday list repeats within a week; one more for "after now"

_MACROS = {
  "@yearly": "0 0 1 1 *",
  "@annually": "0 0 1 1 *",
  "@monthly": "0 0 1 * *",
  "@weekly": "0 0 * * 0",
  "@daily": "0 0 * * *",
  "@midnight": "0 0 * * *",
  "@hourly": "0 * * * *",
}


@dataclass(frozen=True)
class _FieldSpec:
  low: int
  high: int
  names: tuple[str, ...] = ()
  first_name_value: int = 0


_MINUTES = _FieldSpec(0, 59)
_HOURS = _FieldSpec(0, 23)
_DAYS_OF_MONTH = _FieldSpec(1, 31)
_MONTHS = _FieldSpec(
  1, 12,
  ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"),
  first_name_value=1,
)
# Cron numbers Sunday as both 0 and 7.
_WEEKDAYS = _FieldSpec(0, 7, ("sun", "mon", "tue", "wed", "thu", "fri", "sat"))


@dataclass(frozen=True)
class CronSchedule:
  """The minutes a five-field expression selects."""

  minutes: frozenset[int]
  hours: frozenset[int]
  days_of_month: frozenset[int]
  months: frozenset[int]
  weekdays: frozenset[int]  # Sunday is 0; cron's 7 is folded into it
  every_day_of_month: bool  # the field begins with "*"
  every_weekday: bool
  # Neither the minute nor the hour field begins with "*". Debian cron runs
  # such a job once per wall time, so it skips the hour a clock repeats.
  fixed_time: bool

  def runs_on(self, day: date) -> bool:
    if day.month not in self.months:
      return False
    in_month = day.day in self.days_of_month
    in_week = day.isoweekday() % 7 in self.weekdays
    # Cron's one irregular rule: when both day fields are restricted, a day
    # matches if EITHER does; with a leading "*" in either, both must.
    if self.every_day_of_month or self.every_weekday:
      return in_month and in_week
    return in_month or in_week


def parse_cron_expression(expression: str) -> CronSchedule:
  """Parse five fields (or an ``@daily``-style name); ``ValueError`` if invalid."""
  text = _MACROS.get(expression.strip().lower(), expression)
  fields = text.split()
  if len(fields) != 5:
    raise ValueError(f"a cron expression has five fields, got {len(fields)}")
  minute, hour, day_of_month, month, weekday = fields
  return CronSchedule(
    minutes=_parse_field(minute, _MINUTES),
    hours=_parse_field(hour, _HOURS),
    days_of_month=_parse_field(day_of_month, _DAYS_OF_MONTH),
    months=_parse_field(month, _MONTHS),
    weekdays=frozenset(day % 7 for day in _parse_field(weekday, _WEEKDAYS)),
    every_day_of_month=day_of_month.startswith("*"),
    every_weekday=weekday.startswith("*"),
    fixed_time=not (minute.startswith("*") or hour.startswith("*")),
  )


def _parse_field(text: str, spec: _FieldSpec) -> frozenset[int]:
  values: set[int] = set()
  for part in text.split(","):
    values.update(_expand_part(part, spec))
  return frozenset(values)


def _expand_part(part: str, spec: _FieldSpec) -> range:
  """``*``, ``a``, ``a-b``, each with an optional ``/step``."""
  span, has_step, step_text = part.partition("/")
  step = _whole_number(step_text) if has_step else 1
  if step < 1:
    raise ValueError(f"a step must be at least 1 in {part!r}")
  if span == "*":
    low, high = spec.low, spec.high
  else:
    first, has_range, last = span.partition("-")
    if has_step and not has_range:
      raise ValueError(f"a step needs * or a range in {part!r}")
    low = _field_value(first, spec)
    high = _field_value(last, spec) if has_range else low
  if high < low:
    raise ValueError(f"descending range {part!r}")
  return range(low, high + 1, step)


def _whole_number(text: str) -> int:
  if not (text.isascii() and text.isdigit()):
    raise ValueError(f"not a number: {text!r}")
  return int(text)


def _field_value(text: str, spec: _FieldSpec) -> int:
  lowered = text.lower()
  if lowered in spec.names:
    value = spec.names.index(lowered) + spec.first_name_value
  else:
    value = _whole_number(text)
  if not spec.low <= value <= spec.high:
    raise ValueError(f"{text!r} is outside {spec.low}-{spec.high}")
  return value


def next_fire(
  schedule: CronSchedule, after: datetime, zone: tzinfo = UTC,
  cron_started: datetime | None = None, *, repeated_hour_runs: bool = False,
) -> datetime | None:
  """The first matching minute strictly after ``after``, in UTC.

  ``None`` when nothing matches within ``SEARCH_HORIZON`` (``0 0 31 2 *``).
  Fields are matched against the wall clock of ``zone``; stepping through UTC
  and reading the zone each time keeps the answer right across a clock change
  without a case for it. When the clock is set back, a fixed-time line is not
  due again in the repeated span, as a daemon that saw the clock go back does
  not rerun it there. A daemon started inside that span (``cron_started``)
  never saw it, so it runs the line as usual; an unknown start is taken to be
  before the change. ``repeated_hour_runs`` counts the second pass anyway, for a
  daemon whose start cannot be known. When the clock jumps forward, the daemon runs skipped
  fixed-time jobs at the jump and this estimate does not: it is a due-time
  estimate, not a runner.
  """
  moment = _whole_minute(after) + _MINUTE
  end = moment + SEARCH_HORIZON
  while moment < end:
    local = moment.astimezone(zone)
    if not schedule.runs_on(local.date()):
      # Never step backwards: a clock set back at midnight can map "tomorrow
      # 00:00" to an instant already behind us.
      moment = max(_start_of_next_day(local), moment + _MINUTE)
    elif local.hour not in schedule.hours:
      boundary = moment + timedelta(minutes=60 - local.minute)
      # A clock change inside this hour can expose matching minutes before
      # the projected boundary. Only skip the hour on a stable offset.
      if boundary.astimezone(zone).utcoffset() == local.utcoffset():
        moment = boundary
      else:
        moment += _MINUTE
    elif local.minute not in schedule.minutes:
      moment += _MINUTE
    elif schedule.fixed_time and local.fold and not repeated_hour_runs and not (
      _started_in_this_fold(cron_started, moment, local, zone)
    ):
      # The second pass of a repeated wall time: Debian cron runs only the
      # wildcard jobs there, because the fixed-time ones already ran.
      moment += _MINUTE
    else:
      return moment
  return None


def next_wall_clock_fire(
  zone_cron: str, tz_name: str, after: datetime,
) -> datetime | None:
  """The next instant ``cron_tz`` claims a zone-local wall-clock job.

  Uses ``cron_tz.wall_clock_occurrence``, so a nonexistent local time runs at
  the first valid minute after the gap and an ambiguous one at its first
  occurrence, exactly as the job gate decides it. ``ValueError`` for a
  declaration ``cron_tz`` rejects.
  """
  if not cron_tz.valid_timezone(tz_name):
    raise ValueError(f"Unknown IANA timezone: {tz_name!r}")
  moment = _whole_minute(after)
  first_day = moment.astimezone(ZoneInfo(tz_name)).date()
  for offset in range(_WEEK_OF_DAYS):
    occurrence = cron_tz.wall_clock_occurrence(
      first_day + timedelta(days=offset), zone_cron, tz_name,
    )
    if occurrence is not None and occurrence > moment:
      return occurrence
  return None


def _started_in_this_fold(
  started: datetime | None, moment: datetime, local: datetime, zone: tzinfo,
) -> bool:
  """Whether cron started in the same repeated span as ``moment``'s second pass.

  Debian cron sets its clock to the current minute at startup, so a daemon
  started after the clock went back runs every job on its usual ticks.
  """
  if started is None:
    return False
  repeat = moment - local.replace(fold=0).astimezone(UTC)  # the clock's step back
  return started.astimezone(zone).fold == 1 and abs(moment - started) < repeat


def _whole_minute(moment: datetime) -> datetime:
  if moment.tzinfo is None:
    raise ValueError("a time must be timezone-aware")
  return moment.astimezone(UTC).replace(second=0, microsecond=0)


def _start_of_next_day(local: datetime) -> datetime:
  midnight = datetime.combine(
    local.date() + timedelta(days=1), time.min, tzinfo=local.tzinfo,
  )
  return midnight.astimezone(UTC)


@dataclass(frozen=True)
class CronLine:
  """One crontab job line as the sleep meter understands it."""

  label: str  # what it runs, without arguments (which can carry secrets)
  schedule: CronSchedule | None = None
  # (zone name, zone-local cron) when the line is a platform wall-clock gate.
  wall_clock: tuple[str, str] | None = None
  zone: tzinfo = UTC
  # Why the line cannot be evaluated; its due time is then unknown, not never.
  problem: str | None = None
  managed_app_job: bool = False
  # When the cron daemon started, if known; see ``next_fire``.
  cron_started: datetime | None = None

  def next_fire(self, after: datetime, *, repeated_hour_runs: bool = False) -> datetime | None:
    """Next due instant after ``after``; ``None`` for ``@reboot`` and a bad line.

    ``repeated_hour_runs``: see ``next_fire``; it ignores ``cron_started``.
    """
    if self.wall_clock is not None:
      tz_name, zone_cron = self.wall_clock
      return next_wall_clock_fire(zone_cron, tz_name, after)
    if self.schedule is not None:
      return next_fire(
        self.schedule, after, self.zone, self.cron_started,
        repeated_hour_runs=repeated_hour_runs,
      )
    return None


# ``NAME=value``, and ``NAME = value``, which cron also accepts: a first word
# followed by optional blanks and ``=`` is a setting, never a schedule.
_SETTING = re.compile(r"[^\s=]+\s*=")


def crontab_lines(
  text: str, zone: tzinfo = UTC, cron_started: datetime | None = None,
) -> list[CronLine]:
  """Every job line of a crontab; comments and variable settings are skipped."""
  jobs = []
  for raw in text.splitlines():
    line = raw.strip()
    if not line or line.startswith("#") or _SETTING.match(line):
      continue
    job = replace(_parse_job_line(line, zone), cron_started=cron_started)
    jobs.append(replace(job, managed_app_job=True) if app_cron.is_installed_runner_entry(line) else job)
  return jobs


def _parse_job_line(line: str, zone: tzinfo) -> CronLine:
  label = _label(line)
  first = line.split(None, 1)[0]
  if first.lower() == "@reboot":
    return CronLine(label)
  if first.startswith("@"):
    expression, command = first, line[len(first):].strip()
  else:
    parts = line.split(None, 5)
    if len(parts) < 6:
      return CronLine(label, problem="incomplete crontab line")
    expression, command = " ".join(parts[:5]), parts[5]
  if app_cron.is_installed_wall_clock_gate(line):
    return _wall_clock_gate(label, command)
  try:
    return CronLine(label, schedule=parse_cron_expression(expression), zone=zone)
  except ValueError as error:
    return CronLine(label, problem=str(error))


def _wall_clock_gate(label: str, command: str) -> CronLine:
  """The ``--wall-clock ZONE 'm h * * d'`` arguments of a platform job gate."""
  try:
    tokens = shlex.split(command, comments=True)
    index = tokens.index("--wall-clock")
    tz_name, zone_cron = tokens[index + 1:index + 3]
  except ValueError:
    return CronLine(label, problem="wall-clock gate without a zone and time")
  if not cron_tz.valid_timezone(tz_name) or cron_tz.parse_wall_clock_cron(zone_cron) is None:
    return CronLine(label, problem="wall-clock gate with an invalid declaration")
  return CronLine(label, wall_clock=(tz_name, zone_cron))


def _label(line: str) -> str:
  """The job's own path (its last two parts), never its arguments."""
  path = app_cron.crontab_command_path(line)
  if not path:
    return "unknown command"
  return "/".join(Path(path).parts[-2:])
