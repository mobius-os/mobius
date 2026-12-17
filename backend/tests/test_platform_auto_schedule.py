"""When an automatic platform update is due (``platform_auto_schedule``).

Times are the owner's wall-clock times: a run never starts at a surprising
hour, a missed run is caught up only shortly after, and turning the schedule
off means nothing is ever due.
"""

import json
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from app import platform_auto_update as record
from app.platform_auto_schedule import AutoUpdateSchedule, due_slot, latest_slot, next_slot

BERLIN = "Europe/Berlin"


def _weekly(**fields) -> AutoUpdateSchedule:
  return AutoUpdateSchedule(**{"enabled": True, "frequency": "weekly", "weekday": 6,
                               "time": "03:00", "timezone": BERLIN, **fields})


def test_schedule_is_off_by_default_so_nothing_is_ever_due():
  schedule = AutoUpdateSchedule()
  moment = datetime(2026, 12, 6, 2, 1, tzinfo=UTC)

  assert schedule.enabled is False
  assert next_slot(schedule, moment) is None
  assert due_slot(schedule, moment, None) is None


def test_weekly_next_run_is_the_next_sunday_at_local_time():
  tuesday = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)

  # 03:00 in Berlin is 02:00 UTC in winter.
  assert next_slot(_weekly(), tuesday) == datetime(2026, 12, 6, 2, 0, tzinfo=UTC)


def test_wall_clock_time_survives_daylight_saving_change():
  # Summer time: 03:00 in Berlin is 01:00 UTC.
  july = datetime(2026, 7, 1, 12, 0, tzinfo=UTC)

  assert next_slot(_weekly(), july) == datetime(2026, 7, 5, 1, 0, tzinfo=UTC)


def test_monthly_and_a_midweek_day():
  moment = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)
  monthly = AutoUpdateSchedule(enabled=True, frequency="monthly", day_of_month=15,
                               time="04:30", timezone="UTC")
  midweek = _weekly(weekday=2)

  assert next_slot(monthly, moment) == datetime(2026, 12, 15, 4, 30, tzinfo=UTC)
  assert next_slot(midweek, moment) == datetime(2026, 12, 2, 2, 0, tzinfo=UTC)


def test_a_day_a_month_lacks_runs_on_its_last_day():
  monthly = AutoUpdateSchedule(enabled=True, frequency="monthly", day_of_month=31,
                               time="03:00", timezone="UTC")

  assert next_slot(monthly, datetime(2027, 2, 1, tzinfo=UTC)) == datetime(2027, 2, 28, 3, 0, tzinfo=UTC)
  assert next_slot(monthly, datetime(2028, 2, 1, tzinfo=UTC)) == datetime(2028, 2, 29, 3, 0, tzinfo=UTC)
  assert next_slot(monthly, datetime(2027, 3, 1, tzinfo=UTC)) == datetime(2027, 3, 31, 3, 0, tzinfo=UTC)


def test_missed_run_is_caught_up_only_shortly_after_its_time():
  slot = datetime(2026, 12, 6, 2, 0, tzinfo=UTC)

  assert due_slot(_weekly(), slot + timedelta(hours=1), None) == slot
  assert due_slot(_weekly(), slot + timedelta(hours=7), None) is None


def test_a_handled_run_is_never_repeated():
  slot = datetime(2026, 12, 6, 2, 0, tzinfo=UTC)

  assert due_slot(_weekly(), slot + timedelta(minutes=5), slot) is None
  assert latest_slot(_weekly(), slot + timedelta(minutes=5)) == slot


def test_invalid_choices_are_refused():
  with pytest.raises(ValidationError):
    AutoUpdateSchedule(timezone="Mars/Olympus")
  with pytest.raises(ValidationError):
    AutoUpdateSchedule(weekday=7)
  with pytest.raises(ValidationError):
    AutoUpdateSchedule(time="25:00")
  with pytest.raises(ValidationError):
    AutoUpdateSchedule(day_of_month=32)


_OLD_CHOICES = {
  "restart": "at_time", "agent": {"provider": "claude", "model": "claude-opus-4-8"},
}


@pytest.mark.parametrize("declined", [{"container": "ask"}, {"on_conflict": "stop"},
                                      {"container": "ask", "on_conflict": "stop"}])
def test_a_schedule_that_declined_what_a_run_now_does_reads_as_off(declined):
  # An owner who said "wait for me" must not have the container replaced or an
  # agent started by a schedule that carried over from an earlier version.
  schedule = AutoUpdateSchedule.model_validate(
    _weekly().model_dump() | _OLD_CHOICES | declined | {"enabled": True},
  )

  assert schedule.enabled is False
  assert next_slot(schedule, datetime(2026, 12, 6, 2, 1, tzinfo=UTC)) is None


def test_other_choices_saved_by_earlier_versions_are_ignored_and_keep_it_on():
  schedule = AutoUpdateSchedule.model_validate(_weekly().model_dump() | _OLD_CHOICES | {
    "on_conflict": "agent", "container": "automatic",
  })

  assert schedule.enabled is True
  assert not hasattr(schedule, "on_conflict")


@pytest.mark.parametrize("saved", [None, [], "broken"])
def test_non_object_record_reads_as_off_and_can_be_replaced(tmp_path, saved):
  path = tmp_path / "auto.json"
  path.write_text(json.dumps(saved))
  assert not record.view(path)["schedule"]["enabled"]
  record.save_schedule(_weekly(), path)
  assert record.read_state(path)["schedule"] == _weekly()


@pytest.mark.parametrize("days", [[1, None], [2, 9]])
def test_invalid_legacy_weekdays_do_not_start_an_update(tmp_path, days):
  path = tmp_path / "auto.json"
  path.write_text(json.dumps({"schedule": {"enabled": True, "weekdays": days}, "last_run": None}))
  state = record.read_state(path)
  assert not state["schedule"].enabled
  assert "last_run" in state


def test_several_weekdays_saved_by_earlier_versions_read_as_the_first():
  schedule = AutoUpdateSchedule.model_validate({"enabled": True, "frequency": "weekly", "weekdays": [4, 2]})

  assert schedule.weekday == 2
  assert "weekdays" not in schedule.model_dump()
