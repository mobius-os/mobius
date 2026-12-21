"""The transition record: what is written, how it is capped, how it is summed."""

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from app import sleep_history
from app.sleep_history import (
  last_recorded_state,
  read_transitions,
  record_transition,
  summarize,
  transition_record,
  transitions_path,
)
from app.sleep_status import DueItem, SleepVerdict

BERLIN = ZoneInfo("Europe/Berlin")  # UTC+1 in winter


def utc(*parts: int) -> datetime:
  return datetime(*parts, tzinfo=UTC)


def verdict(strict: bool, ignoring: bool, reasons=(), due=None) -> SleepVerdict:
  return SleepVerdict(
    could_sleep=strict,
    could_sleep_ignoring_schedules=ignoring,
    reasons=tuple(reasons),
    reasons_ignoring_schedules=tuple(reasons),
    idle_since=utc(2026, 12, 8, 6, 0),
    next_due=due,
  )


def line(at: datetime, strict: bool, ignoring: bool | None = None) -> dict:
  return {
    "ts": at.timestamp(),
    "could_sleep": strict,
    "could_sleep_ignoring_schedules": strict if ignoring is None else ignoring,
  }


# --- the record ---

def test_a_record_carries_the_new_state_its_reasons_and_what_is_due_next():
  due = DueItem("cron job", utc(2026, 12, 8, 7, 5), "contribute/job.sh")

  record = transition_record(
    verdict(False, True, ["cron job due in 4 min: contribute/job.sh"], due),
    utc(2026, 12, 8, 7, 1, 7),
  )

  assert record["could_sleep"] is False
  assert record["could_sleep_ignoring_schedules"] is True
  assert record["reasons"] == ["cron job due in 4 min: contribute/job.sh"]
  assert record["idle_since"] == "2026-12-08T06:00:00+00:00"
  assert record["next_due"] == {
    "kind": "cron job", "at": "2026-12-08T07:05:00+00:00", "detail": "contribute/job.sh",
  }
  assert record["ts"] == utc(2026, 12, 8, 7, 1, 7).timestamp()


def test_a_record_stays_small_however_many_things_block_the_instance():
  reasons = [f"reason {number}: " + "x" * 500 for number in range(20)]

  record = transition_record(verdict(False, False, reasons), utc(2026, 12, 8))

  assert len(record["reasons"]) == sleep_history._MAX_REASONS
  assert all(len(reason) <= sleep_history._MAX_REASON_CHARS for reason in record["reasons"])


# --- the file ---

def test_the_file_is_capped_by_dropping_its_oldest_lines(tmp_path, monkeypatch):
  monkeypatch.setattr(sleep_history, "HIGH_WATER_LINES", 8)
  monkeypatch.setattr(sleep_history, "TRIM_TARGET_LINES", 5)
  start = utc(2026, 12, 8)

  for minute in range(30):
    assert record_transition(tmp_path, line(start + timedelta(minutes=minute), minute % 2 == 0))

  kept = read_transitions(tmp_path)
  assert 5 <= len(kept) <= 8
  assert kept[-1]["ts"] == (start + timedelta(minutes=29)).timestamp()


def test_a_failed_write_is_reported_not_raised(tmp_path):
  blocked = tmp_path / "logs"
  blocked.write_text("a file where the folder should be")

  assert record_transition(tmp_path, line(utc(2026, 12, 8), True)) is False


def test_the_last_recorded_state_is_the_newest_line_or_nothing(tmp_path):
  now = utc(2026, 12, 8, 2)
  assert last_recorded_state(tmp_path, now) is None

  record_transition(tmp_path, line(utc(2026, 12, 8, 1), True, False))
  record_transition(tmp_path, line(utc(2026, 12, 8, 2), False, True))

  assert last_recorded_state(tmp_path, now) == (False, True)
  assert transitions_path(tmp_path).name == "sleep-transitions.jsonl"


def test_restart_matches_record_precision_and_keeps_last_tie(tmp_path):
  now = utc(2026, 12, 8, 2).replace(microsecond=89000)
  record_transition(tmp_path, transition_record(verdict(True, True), now))
  record_transition(tmp_path, transition_record(verdict(False, False), now))
  assert last_recorded_state(tmp_path, now) == (False, False)


# --- the summary ---

def test_a_stretch_over_local_midnight_is_split_between_the_two_days():
  # 23:30 to 01:30 Berlin time is 22:30 to 00:30 UTC.
  records = [
    line(utc(2026, 12, 7, 12, 0), False),
    line(utc(2026, 12, 7, 22, 30), True),
    line(utc(2026, 12, 8, 0, 30), False),
  ]

  summary = summarize(records, utc(2026, 12, 8, 12, 0), BERLIN, days=14)

  minutes = {day["date"]: day["could_sleep"]["minutes"] for day in summary["days"]}
  assert minutes == {"2026-12-07": 30.0, "2026-12-08": 90.0}
  assert summary["totals"]["could_sleep"]["minutes"] == 120.0


def test_a_stretch_still_open_runs_to_now_and_says_so():
  records = [line(utc(2026, 12, 8, 0, 0), False), line(utc(2026, 12, 8, 6, 0), True)]

  summary = summarize(records, utc(2026, 12, 8, 9, 30), UTC, days=7)

  (longest,) = summary["longest_stretches"]["could_sleep"]
  assert longest["minutes"] == 210.0 and longest["ongoing"] is True
  assert summary["days"][-1]["could_sleep"]["longest_minutes"] == 210.0


def test_observed_time_begins_where_the_recording_began():
  records = [line(utc(2026, 12, 8, 18, 0), False)]

  summary = summarize(records, utc(2026, 12, 8, 23, 0), UTC, days=7)

  assert summary["recording_since"] == "2026-12-08T18:00:00+00:00"
  assert summary["observed_minutes"] == 300.0
  assert [day["observed_minutes"] for day in summary["days"]] == [300.0]
  assert summary["totals"]["could_sleep"] == {"minutes": 0.0, "share": 0.0}


def test_the_share_is_minutes_slept_over_minutes_observed():
  records = [line(utc(2026, 12, 8, 0, 0), False), line(utc(2026, 12, 8, 8, 0), True)]

  summary = summarize(records, utc(2026, 12, 8, 16, 0), UTC, days=7)

  assert summary["totals"]["could_sleep"] == {"minutes": 480.0, "share": 0.5}


def test_the_two_verdicts_are_summed_separately():
  records = [
    line(utc(2026, 12, 8, 0, 0), False, False),
    line(utc(2026, 12, 8, 2, 0), False, True),
    line(utc(2026, 12, 8, 4, 0), True, True),
    line(utc(2026, 12, 8, 5, 0), False, False),
  ]

  summary = summarize(records, utc(2026, 12, 8, 6, 0), UTC, days=7)

  assert summary["totals"]["could_sleep"]["minutes"] == 60.0
  assert summary["totals"]["could_sleep_ignoring_schedules"]["minutes"] == 180.0
  (row,) = summary["days"]
  assert row["could_sleep_ignoring_schedules"] == {"minutes": 180.0, "longest_minutes": 180.0}


def test_the_longest_stretches_are_ranked_and_the_window_drops_older_days():
  records = [
    line(utc(2026, 12, 1, 0, 0), True),
    line(utc(2026, 12, 1, 9, 0), False),  # nine hours, outside a two-day window
    line(utc(2026, 12, 8, 1, 0), True),
    line(utc(2026, 12, 8, 2, 0), False),  # one hour
    line(utc(2026, 12, 8, 3, 0), True),
    line(utc(2026, 12, 8, 6, 0), False),  # three hours
  ]

  summary = summarize(records, utc(2026, 12, 8, 12, 0), UTC, days=2)

  ranked = summary["longest_stretches"]["could_sleep"]
  assert [stretch["minutes"] for stretch in ranked] == [180.0, 60.0]
  assert [day["date"] for day in summary["days"]] == ["2026-12-07", "2026-12-08"]


def test_a_day_with_a_clock_change_has_the_hours_it_really_had():
  records = [line(utc(2026, 3, 27, 0, 0), False)]

  summary = summarize(records, utc(2026, 3, 30, 12, 0), ZoneInfo("Europe/Berlin"), days=5)

  observed = {day["date"]: day["observed_minutes"] for day in summary["days"]}
  assert observed["2026-03-28"] == 1440.0
  assert observed["2026-03-29"] == 1380.0  # 23 hours: 02:00 jumped to 03:00


def test_garbled_lines_are_ignored_and_no_record_means_no_summary():
  records = [
    {"could_sleep": True},
    {"ts": "not a time", "could_sleep": True},
    line(utc(2026, 12, 8, 0, 0), False),
  ]

  assert summarize([], utc(2026, 12, 8), UTC, days=7)["days"] == []
  assert summarize(records, utc(2026, 12, 8, 1, 0), UTC, days=7)["transitions"] == 1


def test_a_future_transition_cannot_close_a_current_stretch():
  now = utc(2026, 12, 8, 12)
  records = [line(now - timedelta(hours=1), True), line(now + timedelta(hours=1), False)]
  current = summarize(records, now, UTC, days=1)
  assert current["longest_stretches"]["could_sleep"][0]["ongoing"] is True
  assert current["transitions"] == 1
  later = summarize(records, now + timedelta(hours=1), UTC, days=1)
  assert later["transitions"] == 2
  assert later["longest_stretches"]["could_sleep"][0]["ongoing"] is False


def test_future_only_history_has_not_started():
  now = utc(2026, 12, 8, 12)
  assert summarize([line(now + timedelta(hours=1), True)], now, UTC, days=1) == (
    summarize([], now, UTC, days=1)
  )


def test_transition_written_in_the_current_tenth_is_not_future():
  now = utc(2026, 12, 8, 12).replace(microsecond=89000)
  record = transition_record(verdict(True, True), now)
  assert summarize([record], now, UTC, days=1)["transitions"] == 1
