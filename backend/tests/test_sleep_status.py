"""The sleep verdict: which observations block it, and for how long."""

from datetime import UTC, datetime, timedelta

from app.sleep_status import (
  DUE_HORIZON,
  IDLE_BEFORE_SLEEP,
  DueItem,
  IdleClock,
  SleepSignals,
  assess,
)

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
LONG_AGO = NOW - IDLE_BEFORE_SLEEP - timedelta(minutes=1)


def idle_clock(since: datetime = LONG_AGO) -> IdleClock:
  return IdleClock(busy_at=since, work_busy_at=since)


def due(kind: str, minutes: float, detail: str = "x") -> DueItem:
  return DueItem(kind, NOW + timedelta(minutes=minutes), detail)


def test_an_idle_instance_with_nothing_due_could_sleep():
  verdict = assess(SleepSignals(), idle_clock(), NOW)

  assert verdict.could_sleep and verdict.could_sleep_ignoring_schedules
  assert verdict.reasons == () and verdict.next_due is None


def test_idle_must_last_the_full_threshold_not_one_second_less():
  just_short = NOW - IDLE_BEFORE_SLEEP + timedelta(seconds=1)
  exactly = NOW - IDLE_BEFORE_SLEEP

  short = assess(SleepSignals(), idle_clock(just_short), NOW)
  enough = assess(SleepSignals(), idle_clock(exactly), NOW)

  assert not short.could_sleep
  assert short.reasons == ("idle for 29 min, needs 30",)
  assert enough.could_sleep


def test_anything_due_within_the_horizon_blocks_even_exactly_at_its_edge():
  inside = SleepSignals(work_due=(due("chat wait", DUE_HORIZON.total_seconds() / 60),))
  outside = SleepSignals(work_due=(due("chat wait", DUE_HORIZON.total_seconds() / 60 + 0.1),))

  assert not assess(inside, idle_clock(), NOW).could_sleep
  assert assess(outside, idle_clock(), NOW).could_sleep


def test_work_that_is_overdue_counts_as_due_now():
  overdue = SleepSignals(work_due=(due("provider park", -45, "restart"),))

  verdict = assess(overdue, idle_clock(), NOW)

  assert verdict.reasons == ("provider park due now: restart",)


def test_each_busy_phrase_blocks_and_is_carried_into_the_reasons():
  signals = SleepSignals(
    work_busy=("agent turn", "open shell connections: 2"),
    schedule_busy=("app job",),
  )

  verdict = assess(signals, idle_clock(NOW), NOW)

  assert not verdict.could_sleep
  assert verdict.reasons == ("agent turn", "open shell connections: 2", "app job")


def test_a_busy_instance_is_not_also_reported_as_not_idle_long_enough():
  verdict = assess(SleepSignals(work_busy=("build",)), idle_clock(NOW), NOW)

  assert verdict.reasons == ("build",)


def test_scheduled_work_alone_blocks_only_the_strict_verdict():
  signals = SleepSignals(
    schedule_busy=("cron job running: contribute/job.sh",),
    schedule_due=(due("cron job", 3, "railway-monitor/job.py"),),
  )

  verdict = assess(signals, idle_clock(), NOW)

  assert not verdict.could_sleep
  assert verdict.could_sleep_ignoring_schedules
  assert verdict.reasons == (
    "cron job running: contribute/job.sh",
    "cron job due in 3 min: railway-monitor/job.py",
  )
  assert verdict.reasons_ignoring_schedules == ()


def test_waits_and_parks_block_both_verdicts_because_they_resume_real_work():
  signals = SleepSignals(work_due=(due("chat wait", 4, "command"),))

  verdict = assess(signals, idle_clock(), NOW)

  assert not verdict.could_sleep
  assert not verdict.could_sleep_ignoring_schedules


def test_each_verdict_measures_idleness_from_its_own_clock():
  # A scheduled job ran a minute ago; the owner left an hour ago.
  clock = IdleClock(busy_at=NOW - timedelta(minutes=1), work_busy_at=NOW - timedelta(hours=1))

  verdict = assess(SleepSignals(), clock, NOW)

  assert not verdict.could_sleep
  assert verdict.could_sleep_ignoring_schedules
  assert verdict.idle_since == NOW - timedelta(minutes=1)


def test_the_clock_restarts_on_work_and_on_scheduled_jobs_separately():
  clock = idle_clock()

  after_job = clock.seen(SleepSignals(schedule_busy=("app job",)), NOW)
  after_work = clock.seen(SleepSignals(work_busy=("agent turn",)), NOW)
  after_quiet = clock.seen(SleepSignals(work_due=(due("chat wait", 1),)), NOW)

  assert after_job == IdleClock(busy_at=NOW, work_busy_at=LONG_AGO)
  assert after_work == IdleClock(busy_at=NOW, work_busy_at=NOW)
  assert after_quiet == clock


def test_the_next_due_item_is_the_soonest_of_all_kinds_however_far_off():
  signals = SleepSignals(
    work_due=(due("chat wait", 600), due("automatic update", 900)),
    schedule_due=(due("cron job", 120, "memory/job.sh"),),
  )

  verdict = assess(signals, idle_clock(), NOW)

  assert verdict.could_sleep
  assert verdict.next_due == due("cron job", 120, "memory/job.sh")


def test_either_verdict_changing_changes_the_state_a_record_compares():
  strict_only = assess(SleepSignals(schedule_busy=("app job",)), idle_clock(), NOW)
  neither = assess(SleepSignals(work_busy=("build",)), idle_clock(), NOW)

  assert strict_only.state == (False, True)
  assert neither.state == (False, False)
