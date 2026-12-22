"""When the owner's automatic platform update is due.

Pure calendar arithmetic over the saved schedule: no I/O, so the runner and
Settings agree on the same instants. Times are wall-clock times in the
owner's own time zone, so a 03:00 schedule stays at 03:00 across daylight
saving changes.
"""

from __future__ import annotations

from calendar import monthrange
from datetime import UTC, date, datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


# A run missed while the server was down still runs if the server returns
# within this window; later than that, the next scheduled time is kept, so an
# update never starts in the middle of the owner's working day by surprise.
LATE_START_LIMIT = timedelta(hours=6)
# The longest a monthly schedule can wait between two runs, plus a margin.
_SEARCH_DAYS = 62


class AutoUpdateSchedule(BaseModel):
  """The owner's saved choices: when to run. Off by default: updating stays
  the owner's decision until they turn it on. What a run does on overlap, restart
  and container is fixed: an agent (the background agent) merges overlaps, the
  restart waits until no chat is working, and container updates run too.

  Earlier versions also saved choices for those three and a chosen agent.
  A schedule that declined something a run now does (``container: "ask"`` or
  ``on_conflict: "stop"``) reads as off, so the owner decides again under the
  fixed behaviour; the other old choices are ignored. They also allowed
  several weekdays; a saved list now reads as its first day."""

  model_config = ConfigDict(extra="ignore")

  enabled: bool = False
  frequency: Literal["daily", "weekly", "monthly"] = "weekly"
  # Monday is 0, as in ``date.weekday()``.
  weekday: int = Field(default=6, ge=0, le=6)
  # A month without this day (the 31st in April, the 30th in February) runs
  # on its last day, so the update still happens once that month.
  day_of_month: int = Field(default=1, ge=1, le=31)
  time: str = Field(default="03:00", pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
  timezone: str = Field(default="UTC", min_length=1, max_length=64)

  @model_validator(mode="before")
  @classmethod
  def _declined_choices_stay_off(cls, data: object) -> object:
    """An earlier version's "no" is never read as a "yes": the saved file and
    a form from a tab still running the old Settings both land here."""
    if isinstance(data, dict) and (data.get("container") == "ask" or data.get("on_conflict") == "stop"):
      return {**data, "enabled": False}
    return data

  @model_validator(mode="before")
  @classmethod
  def _one_weekday(cls, data: object) -> object:
    if not isinstance(data, dict) or "weekday" in data or "weekdays" not in data:
      return data
    days = data["weekdays"]
    rest = {key: value for key, value in data.items() if key != "weekdays"}
    if not isinstance(days, list) or not days:
      return rest
    if not all(type(day) is int and 0 <= day <= 6 for day in days):
      raise ValueError("invalid saved weekdays")
    return {**rest, "weekday": min(days)}

  @field_validator("timezone")
  @classmethod
  def _known_timezone(cls, value: str) -> str:
    try:
      ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError) as exc:
      raise ValueError("unknown time zone") from exc
    return value


def _runs_on(schedule: AutoUpdateSchedule, day: date) -> bool:
  match schedule.frequency:
    case "daily":
      return True
    case "weekly":
      return day.weekday() == schedule.weekday
    case _:
      return day.day == min(schedule.day_of_month, monthrange(day.year, day.month)[1])


def _slot_on(schedule: AutoUpdateSchedule, day: date) -> datetime:
  hour, minute = (int(part) for part in schedule.time.split(":"))
  local = datetime.combine(day, time(hour, minute), tzinfo=ZoneInfo(schedule.timezone))
  return local.astimezone(UTC)


def _slots_around(schedule: AutoUpdateSchedule, now: datetime, step: int):
  today = now.astimezone(ZoneInfo(schedule.timezone)).date()
  for offset in range(-1, _SEARCH_DAYS + 1):
    day = today + timedelta(days=offset * step)
    if _runs_on(schedule, day):
      yield _slot_on(schedule, day)


def latest_slot(schedule: AutoUpdateSchedule, now: datetime) -> datetime | None:
  """The most recent scheduled instant at or before ``now``."""
  return max((slot for slot in _slots_around(schedule, now, -1) if slot <= now), default=None)


def next_slot(schedule: AutoUpdateSchedule, now: datetime) -> datetime | None:
  """The first scheduled instant after ``now``; None while turned off."""
  if not schedule.enabled:
    return None
  return min((slot for slot in _slots_around(schedule, now, 1) if slot > now), default=None)


def due_slot(
  schedule: AutoUpdateSchedule, now: datetime, last_handled: datetime | None,
) -> datetime | None:
  """The scheduled instant to run now, if one is owed and not too late."""
  if not schedule.enabled:
    return None
  slot = latest_slot(schedule, now)
  if slot is None or (last_handled is not None and slot <= last_handled):
    return None
  return slot if now - slot <= LATE_START_LIMIT else None
