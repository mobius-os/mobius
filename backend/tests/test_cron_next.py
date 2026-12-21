"""Next-fire evaluation of crontab lines, including the zone-local gates."""

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.cron_next import (
  crontab_lines,
  next_fire,
  next_wall_clock_fire,
  parse_cron_expression,
)


def utc(*parts: int) -> datetime:
  return datetime(*parts, tzinfo=UTC)


def fire(expression: str, after: datetime, zone=UTC) -> datetime | None:
  return next_fire(parse_cron_expression(expression), after, zone)


def test_every_minute_line_is_due_at_the_next_whole_minute():
  assert fire("* * * * *", utc(2026, 12, 8, 12, 0, 30)) == utc(2026, 12, 8, 12, 1)
  assert fire("* * * * *", utc(2026, 12, 8, 23, 59, 59)) == utc(2026, 12, 9, 0, 0)


def test_the_minute_it_is_asked_at_is_never_returned_so_a_run_in_progress_is_not_due_again():
  assert fire("*/5 * * * *", utc(2026, 12, 8, 12, 5, 0)) == utc(2026, 12, 8, 12, 10)
  assert fire("*/5 * * * *", utc(2026, 12, 8, 12, 5, 59)) == utc(2026, 12, 8, 12, 10)


def test_every_five_minutes_steps_through_the_hour_and_over_midnight():
  assert fire("*/5 * * * *", utc(2026, 12, 8, 12, 2)) == utc(2026, 12, 8, 12, 5)
  assert fire("*/5 * * * *", utc(2026, 12, 8, 12, 57, 10)) == utc(2026, 12, 8, 13, 0)
  assert fire("*/5 * * * *", utc(2026, 12, 8, 23, 56)) == utc(2026, 12, 9, 0, 0)


@pytest.mark.parametrize("after, expected_minute", [
  (utc(2026, 12, 8, 12, 0, 0), 15),
  (utc(2026, 12, 8, 12, 15, 0), 30),
  (utc(2026, 12, 8, 12, 44, 59), 45),
])
def test_every_fifteen_minutes_lands_on_the_quarter_hour(after, expected_minute):
  result = fire("*/15 * * * *", after)
  assert result.minute == expected_minute
  assert result - after <= timedelta(minutes=15)


def test_ranges_with_and_without_a_step_select_only_their_members():
  assert fire("0 9-11 * * *", utc(2026, 12, 8, 11, 30)) == utc(2026, 12, 9, 9, 0)
  assert fire("0 9-11 * * *", utc(2026, 12, 8, 9, 30)) == utc(2026, 12, 8, 10, 0)
  stamps = []
  moment = utc(2026, 12, 8, 12, 0)
  for _ in range(4):
    moment = fire("10-20/5 * * * *", moment)
    stamps.append(moment.minute)
  assert stamps == [10, 15, 20, 10]


def test_lists_may_mix_values_ranges_and_steps():
  schedule = parse_cron_expression("5,30-31,*/20 0,12 * * *")
  assert schedule.minutes == frozenset({0, 5, 20, 30, 31, 40})
  assert schedule.hours == frozenset({0, 12})
  assert next_fire(schedule, utc(2026, 12, 8, 0, 31, 30)) == utc(2026, 12, 8, 0, 40)
  assert next_fire(schedule, utc(2026, 12, 8, 0, 40)) == utc(2026, 12, 8, 12, 0)


def test_weekday_ranges_skip_the_weekend():
  friday_evening = utc(2026, 12, 4, 17, 0)
  assert friday_evening.isoweekday() == 5
  assert fire("0 9 * * 1-5", friday_evening) == utc(2026, 12, 7, 9, 0)


def test_cron_counts_sunday_as_both_zero_and_seven():
  saturday = utc(2026, 12, 5, 12, 0)
  assert fire("0 9 * * 0", saturday) == utc(2026, 12, 6, 9, 0)
  assert fire("0 9 * * 7", saturday) == utc(2026, 12, 6, 9, 0)
  assert parse_cron_expression("0 9 * * 5-7").weekdays == frozenset({5, 6, 0})


def test_month_and_weekday_names_are_understood():
  assert parse_cron_expression("0 9 * * mon-fri").weekdays == frozenset({1, 2, 3, 4, 5})
  assert fire("0 0 1 JAN,mar *", utc(2026, 12, 8, 0, 0)) == utc(2027, 1, 1, 0, 0)
  assert fire("0 0 1 jan,mar *", utc(2027, 1, 1, 0, 0)) == utc(2027, 3, 1, 0, 0)


def test_two_restricted_day_fields_match_on_either_but_a_star_makes_both_required():
  # 2026-12-01 is a Tuesday; 2026-12-07 is the next Monday.
  before = utc(2026, 11, 30, 12, 0)
  assert fire("0 0 1 * 1", before) == utc(2026, 12, 1, 0, 0)
  assert fire("0 0 1 * 1", utc(2026, 12, 1, 0, 0)) == utc(2026, 12, 7, 0, 0)
  # "*/2" begins with a star, so the day of month AND the weekday must match.
  every_other_monday = fire("0 0 */2 * 1", utc(2026, 12, 8, 0, 0))
  assert every_other_monday.isoweekday() == 1
  assert every_other_monday.day % 2 == 1


@pytest.mark.parametrize("name, expression", [
  ("@hourly", "0 * * * *"),
  ("@daily", "0 0 * * *"),
  ("@midnight", "0 0 * * *"),
  ("@weekly", "0 0 * * 0"),
  ("@monthly", "0 0 1 * *"),
  ("@yearly", "0 0 1 1 *"),
  ("@annually", "0 0 1 1 *"),
])
def test_the_at_names_mean_what_cron_says(name, expression):
  assert parse_cron_expression(name) == parse_cron_expression(expression)


def test_a_line_that_cannot_match_within_the_horizon_has_no_due_time():
  assert fire("0 0 31 2 *", utc(2026, 12, 8)) is None


def test_a_leap_day_line_is_found_years_ahead():
  assert fire("0 0 29 2 *", utc(2026, 3, 1)) == utc(2028, 2, 29, 0, 0)


@pytest.mark.parametrize("expression", [
  "",
  "* * * *",
  "* * * * * *",
  "60 * * * *",
  "* 24 * * *",
  "* * 0 * *",
  "* * 32 * *",
  "* * * 13 *",
  "* * * * 8",
  "5-1 * * * *",
  "*/0 * * * *",
  "5/10 * * * *",
  "a * * * *",
  "1,,2 * * * *",
  "٠ * * * *",
  "@sometimes",
])
def test_malformed_expressions_are_refused(expression):
  with pytest.raises(ValueError):
    parse_cron_expression(expression)


def test_a_naive_time_is_refused_rather_than_read_in_the_hosts_zone():
  with pytest.raises(ValueError):
    next_fire(parse_cron_expression("* * * * *"), datetime(2026, 12, 8, 12, 0))


def test_plain_lines_follow_the_wall_clock_of_the_servers_zone_through_a_clock_change():
  belgrade = ZoneInfo("Europe/Belgrade")
  # 09:00 local is 08:00 UTC in winter and 07:00 UTC in summer.
  assert fire("0 9 * * *", utc(2026, 3, 28, 12, 0), belgrade) == utc(2026, 3, 29, 7, 0)
  assert fire("0 9 * * *", utc(2026, 3, 27, 12, 0), belgrade) == utc(2026, 3, 28, 8, 0)
  assert fire("0 9 * * *", utc(2026, 10, 24, 12, 0), belgrade) == utc(2026, 10, 25, 8, 0)


@pytest.mark.parametrize(("after", "line", "expected"), [
  # Chatham skips from 02:44 to 03:45 in spring and repeats from 02:45 in autumn.
  (utc(2026, 9, 26, 13, 30), "50 3 * * *", utc(2026, 9, 26, 14, 5)),
  # A wildcard line runs again in the repeated hour, at its second 02:50.
  (utc(2026, 4, 4, 13, 30), "*/10 2 * * *", utc(2026, 4, 4, 14, 5)),
  (utc(2026, 4, 4, 13, 30), "50 * * * *", utc(2026, 4, 4, 14, 5)),
])
def test_plain_lines_find_the_partial_hour_after_a_clock_change(after, line, expected):
  assert fire(line, after, ZoneInfo("Pacific/Chatham")) == expected


@pytest.mark.parametrize("after", [
  utc(2026, 4, 4, 13, 30),  # 03:15, after the first 02:50 (13:05 UTC) ran
  utc(2026, 4, 4, 13, 56),  # 03:41, just before the clock goes back
  utc(2026, 4, 4, 14, 1),  # 02:46 again, inside the repeated hour
])
def test_a_fixed_time_line_is_not_due_again_in_the_hour_the_clock_repeats(after):
  # Debian cron does not rerun a fixed-time job when the clock is set back.
  chatham = ZoneInfo("Pacific/Chatham")
  assert fire("50 2 * * *", after, chatham) == utc(2026, 4, 5, 14, 5)
  assert fire("50 2 * * *", utc(2026, 4, 4, 13, 0), chatham) == utc(2026, 4, 4, 13, 5)


# Belgrade sets 03:00 CEST back to 02:00 CET at 01:00 UTC on 25 October 2026;
# its second 02:45 is 01:45 UTC.
@pytest.mark.parametrize(("cron_started", "expected"), [
  (None, utc(2026, 10, 26, 1, 45)),  # unknown: taken to have seen the change
  (utc(2026, 10, 20, 8, 0), utc(2026, 10, 26, 1, 45)),  # running all week
  (utc(2026, 10, 25, 0, 59), utc(2026, 10, 26, 1, 45)),  # 02:59 CEST, just before
  (utc(2026, 10, 25, 1, 0), utc(2026, 10, 25, 1, 45)),  # the second 02:00
  (utc(2026, 10, 25, 1, 1), utc(2026, 10, 25, 1, 45)),  # the second 02:01
])
def test_a_daemon_started_inside_the_repeated_hour_runs_a_fixed_time_line_there(
  cron_started, expected,
):
  # Debian cron starts its clock at the current minute, so a daemon started
  # after the clock went back never saw it and runs 02:45 on its usual tick.
  schedule = parse_cron_expression("45 2 * * *")
  belgrade = ZoneInfo("Europe/Belgrade")
  after = utc(2026, 10, 25, 1, 40)
  assert next_fire(schedule, after, belgrade, cron_started) == expected


def test_a_start_inside_another_years_repeated_hour_does_not_count():
  schedule = parse_cron_expression("45 2 * * *")
  belgrade = ZoneInfo("Europe/Belgrade")
  last_year = utc(2025, 10, 26, 1, 1)  # inside 2025's repeated hour
  assert next_fire(schedule, utc(2026, 10, 25, 1, 40), belgrade, last_year) == utc(2026, 10, 26, 1, 45)


def test_repeated_hour_runs_counts_the_second_pass_whatever_the_start():
  # For a daemon whose start is unknown to the caller (one already replaced).
  schedule = parse_cron_expression("45 2 * * *")
  belgrade = ZoneInfo("Europe/Belgrade")
  after = utc(2026, 10, 25, 1, 40)
  for started in (None, utc(2026, 10, 18, 9, 0)):
    assert next_fire(schedule, after, belgrade, started) == utc(2026, 10, 26, 1, 45)
    assert next_fire(
      schedule, after, belgrade, started, repeated_hour_runs=True,
    ) == utc(2026, 10, 25, 1, 45)


def test_a_chatham_daemon_started_in_the_repeated_hour_runs_the_second_0250():
  # Chatham repeats 02:45-03:45 from 14:00 UTC; a start at 14:01 is inside.
  chatham = ZoneInfo("Pacific/Chatham")
  schedule = parse_cron_expression("50 2 * * *")
  started = utc(2026, 4, 4, 14, 1)
  assert next_fire(schedule, utc(2026, 4, 4, 14, 1), chatham, started) == utc(2026, 4, 4, 14, 5)
  assert next_fire(schedule, utc(2026, 4, 4, 14, 5), chatham, started) == utc(2026, 4, 5, 14, 5)


def test_the_zone_decides_the_calendar_day_not_utc():
  auckland = ZoneInfo("Pacific/Auckland")
  # 22:00 UTC on the 8th is already the 9th, 11:00, in Auckland (UTC+13 in summer).
  assert fire("0 9 * * *", utc(2026, 12, 8, 22, 0), auckland) == utc(2026, 12, 9, 20, 0)


# --- zone-local wall-clock declarations (the platform's job gates) ---

def test_a_wall_clock_job_is_due_at_its_zone_time_every_day():
  berlin = "Europe/Berlin"
  assert next_wall_clock_fire("30 5 * * *", berlin, utc(2026, 12, 8, 4, 29)) == utc(2026, 12, 8, 4, 30)
  assert next_wall_clock_fire("30 5 * * *", berlin, utc(2026, 12, 8, 4, 30)) == utc(2026, 12, 9, 4, 30)
  assert next_wall_clock_fire("30 5 * * *", berlin, utc(2026, 12, 8, 4, 30, 40)) == utc(2026, 12, 9, 4, 30)


def test_a_wall_clock_job_keeps_its_local_time_when_summer_time_starts():
  # Berlin moves its clocks forward on 2026-03-29, so 09:00 is 08:00 UTC before
  # and 07:00 UTC after: the instant moves, the wall time does not.
  assert next_wall_clock_fire("0 9 * * *", "Europe/Berlin", utc(2026, 3, 28, 9, 0)) == utc(2026, 3, 29, 7, 0)
  assert next_wall_clock_fire("0 9 * * *", "Europe/Berlin", utc(2026, 3, 27, 9, 0)) == utc(2026, 3, 28, 8, 0)


def test_a_wall_time_that_does_not_exist_runs_at_the_first_minute_after_the_gap():
  # 02:30 never happens in Berlin on 2026-03-29 (02:00 jumps to 03:00).
  noon_before = utc(2026, 3, 28, 12, 0)
  assert next_wall_clock_fire("30 2 * * *", "Europe/Berlin", noon_before) == utc(2026, 3, 29, 1, 0)
  assert next_wall_clock_fire("30 2 * * *", "Europe/Berlin", utc(2026, 3, 29, 1, 0)) == utc(2026, 3, 30, 0, 30)


def test_an_ambiguous_wall_time_is_due_once_at_its_first_occurrence():
  # 02:30 happens twice in Berlin on 2026-10-25 (03:00 CEST falls back to 02:00 CET).
  noon_before = utc(2026, 10, 24, 12, 0)
  first = next_wall_clock_fire("30 2 * * *", "Europe/Berlin", noon_before)
  assert first == utc(2026, 10, 25, 0, 30)
  # The repeat at 01:30 UTC is not a second due time: the next one is the 26th.
  assert next_wall_clock_fire("30 2 * * *", "Europe/Berlin", first) == utc(2026, 10, 26, 1, 30)


def test_a_wall_clock_weekday_list_skips_days_in_the_zones_calendar():
  friday_noon = utc(2026, 12, 4, 12, 0)
  assert next_wall_clock_fire("0 9 * * 1-5", "Europe/Berlin", friday_noon) == utc(2026, 12, 7, 8, 0)
  # 09:00 Tokyo on Monday is Sunday 00:00 UTC.
  assert next_wall_clock_fire("0 9 * * 1", "Asia/Tokyo", utc(2026, 12, 6, 0, 0)) == utc(2026, 12, 7, 0, 0)


def test_a_declaration_cron_tz_would_reject_is_refused():
  with pytest.raises(ValueError):
    next_wall_clock_fire("*/5 9 * * *", "Europe/Berlin", utc(2026, 12, 8))
  with pytest.raises(ValueError):
    next_wall_clock_fire("0 9 * * *", "Not/AZone", utc(2026, 12, 8))


# --- crontab text ---

GATE = (
  "* * * * * API_BASE_URL=http://localhost:8080 python3 "
  "/app/scripts/app-job-runner.py --scheduled --wall-clock "
  r"Europe/Berlin 30\ 5\ \*\ \*\ \* 3 /data/apps/memory/job.sh"
)
SUPERVISED = (
  "*/15 * * * * API_BASE_URL=http://localhost:8080 python3 "
  "/app/scripts/app-job-runner.py --scheduled 10 "
  "/data/apps/contribute/job.sh"
)
CRONTAB = "\n".join([
  "PATH=/usr/local/bin:/usr/bin:/bin",
  "# a comment",
  "",
  "*/5 * * * * SECRET=hunter2 /data/apps/_self-reminders/job.sh --token abc",
  SUPERVISED,
  GATE,
  "@reboot /data/apps/boot/start.sh",
  "@daily /data/apps/tidy/job.sh",
  "5 4 * *",
  "61 * * * * /data/apps/bad/job.sh",
])


def test_crontab_text_yields_one_line_per_job_and_skips_settings_and_comments():
  lines = crontab_lines(CRONTAB)

  assert [line.label for line in lines] == [
    "_self-reminders/job.sh",
    "contribute/job.sh",
    "memory/job.sh",
    "boot/start.sh",
    "tidy/job.sh",
    "unknown command",
    "bad/job.sh",
  ]


def test_labels_never_carry_arguments_or_environment_values():
  for line in crontab_lines(CRONTAB):
    assert "hunter2" not in line.label and "abc" not in line.label


def test_plain_and_supervised_lines_report_their_own_cadence():
  after = utc(2026, 12, 8, 12, 2, 0)
  by_label = {line.label: line for line in crontab_lines(CRONTAB)}

  assert by_label["_self-reminders/job.sh"].next_fire(after) == utc(2026, 12, 8, 12, 5)
  assert by_label["contribute/job.sh"].next_fire(after) == utc(2026, 12, 8, 12, 15)
  assert by_label["tidy/job.sh"].next_fire(after) == utc(2026, 12, 9, 0, 0)


def test_a_wall_clock_gate_reports_its_zone_time_not_its_every_minute_cadence():
  gate = next(line for line in crontab_lines(CRONTAB) if line.label == "memory/job.sh")

  assert gate.wall_clock == ("Europe/Berlin", "30 5 * * *")
  assert gate.next_fire(utc(2026, 12, 8, 12, 0)) == utc(2026, 12, 9, 4, 30)


def test_reboot_lines_never_come_due_by_the_clock():
  boot = next(line for line in crontab_lines(CRONTAB) if line.label == "boot/start.sh")

  assert boot.problem is None
  assert boot.next_fire(utc(2026, 12, 8)) is None


def test_lines_that_cannot_be_read_say_so_instead_of_vanishing():
  by_label = {line.label: line for line in crontab_lines(CRONTAB)}

  assert by_label["unknown command"].problem == "incomplete crontab line"
  assert "outside 0-59" in by_label["bad/job.sh"].problem
  assert by_label["bad/job.sh"].next_fire(utc(2026, 12, 8)) is None


def test_a_gate_with_a_broken_declaration_is_a_problem_not_an_every_minute_job():
  broken = GATE.replace(r"30\ 5\ \*\ \*\ \*", r"99\ 5\ \*\ \*\ \*")

  (line,) = crontab_lines(broken)

  assert line.problem == "wall-clock gate with an invalid declaration"


def test_the_servers_zone_applies_to_every_plain_line_of_a_crontab():
  belgrade = ZoneInfo("Europe/Belgrade")
  (line,) = crontab_lines("0 9 * * * /data/apps/x/job.sh", belgrade)

  assert line.next_fire(utc(2026, 7, 1, 0, 0)) == utc(2026, 7, 1, 7, 0)


def test_an_empty_crontab_has_no_lines():
  assert crontab_lines("") == []


@pytest.mark.parametrize("setting", [
  'MAILTO=""', 'MAILTO = ""', "MAILTO= x@example.com", "SHELL =/bin/bash", "PATH\t=\t/usr/bin",
])
def test_a_variable_setting_is_skipped_with_or_without_spaces_around_the_equals_sign(setting):
  lines = crontab_lines(f"{setting}\n0 0 * * * /data/apps/tidy/job.sh\n")

  assert [(line.label, line.problem) for line in lines] == [("tidy/job.sh", None)]


def test_a_job_line_that_is_really_unreadable_is_still_reported_not_taken_for_a_setting():
  lines = crontab_lines("5 4 * *\n0 0 * * * bad = value\nnot a schedule = at all\n")

  assert [bool(line.problem) for line in lines] == [True, False, True]


def test_only_the_installed_runner_marks_a_job_as_a_managed_app_job():
  from app import app_jobs

  live = str(app_jobs.runner_script())
  impostor = "/backup/app-job-runner.py"
  text = "\n".join(
    f"0 12 * * * python3 {runner} --scheduled 9 /data/apps/k/job.sh"
    for runner in (live, "/app/scripts/app-job-runner.py", impostor, "scripts/app-job-runner.py")
  )

  assert [line.managed_app_job for line in crontab_lines(text)] == [True, True, False, False]


def test_a_look_alike_wall_clock_gate_is_not_read_as_a_platform_gate():
  gate = "* * * * * python3 /backup/app-job-runner.py --scheduled --wall-clock UTC 0\\ 3\\ *\\ *\\ * 9 /data/apps/k/job.sh"

  (line,) = crontab_lines(gate)

  assert not line.managed_app_job and line.wall_clock is None
