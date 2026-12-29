"""What the sleep meter reads from the instance, and how it files it."""

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import broadcast as broadcast_module
from app import instance_idle, models, platform_auto_update, sleep_signals
from app.broadcast import SystemBroadcast
from app.platform_auto_schedule import AutoUpdateSchedule
from app.runner_registry import registry
from app.sleep_signals import (
  CrontabCache,
  LiveState,
  capture_live_state,
  collect_signals,
  running_raw_cron_jobs,
)
from app.timeutil import now_naive_utc

NOW = datetime(2026, 12, 8, 12, 0, 30, tzinfo=UTC)


def quiet_live(**changes) -> LiveState:
  fields = dict(
    live_chat_ids=frozenset(), client_streams=0, reporting_shells=0,
    visible_app_tabs=0, connect_streams=0, connect_commands=0, change_streams=0,
  )
  return LiveState(**{**fields, **changes})


@pytest.fixture
def isolated_instance(tmp_path, monkeypatch):
  """No update schedule, no cron children, no locks: a quiet instance."""
  monkeypatch.setattr(platform_auto_update, "STATE_PATH", tmp_path / "auto-update.json")
  monkeypatch.setattr(sleep_signals, "running_raw_cron_jobs", lambda: ())
  monkeypatch.setattr(sleep_signals, "cron_daemon_started", lambda: None)
  monkeypatch.setattr(instance_idle, "busy_reasons", lambda data_dir, *, live_chat_ids: (
    ("agent turn",) if live_chat_ids else ()
  ))
  return tmp_path


# --- cron children in /proc ---

def write_process(
  proc: Path, pid: int, parent: int, name: str, argv: list[str] | None = None,
  start_ticks: int | None = None,
) -> None:
  folder = proc / str(pid)
  folder.mkdir(parents=True)
  # Fields 3-9 are written; 10-21 are zeros before 22, the start in clock ticks.
  start = "" if start_ticks is None else " 0" * 12 + f" {start_ticks}"
  (folder / "stat").write_text(f"{pid} ({name}) S {parent} {pid} 0 0 -1 4194560{start}\n")
  (folder / "cmdline").write_bytes(b"\0".join(word.encode() for word in (argv or [name])) + b"\0")


def test_raw_cron_jobs_are_found_by_their_place_under_the_cron_daemon(tmp_path):
  write_process(tmp_path, 1, 0, "init")
  write_process(tmp_path, 10, 1, "cron")  # the daemon
  write_process(tmp_path, 11, 10, "cron")  # its fork for one job
  write_process(tmp_path, 12, 11, "sh", [
    "/bin/sh", "-c",
    "TOKEN=hunter2 /data/apps/_self-reminders/job.sh --secret abc",
  ])
  write_process(tmp_path, 13, 10, "cron")  # a supervised app job
  write_process(tmp_path, 14, 13, "sh", [
    "/bin/sh", "-c",
    "API_BASE_URL=http://x python3 /app/scripts/app-job-runner.py --scheduled 9 /data/apps/k/job.sh",
  ])
  write_process(tmp_path, 20, 1, "claude")  # unrelated work

  jobs = running_raw_cron_jobs(tmp_path)

  assert jobs == ("_self-reminders/job.sh",)


@pytest.mark.parametrize("command", [
  "rsync -a /data /backup/app-job-runner.py",
  "/bin/tar czf /backup/app-job-runner.py.tgz /data",
  "python3 /data/apps/x/job.py --note app-job-runner.py",
])
def test_a_file_named_like_the_runner_does_not_hide_a_raw_job(tmp_path, command):
  write_process(tmp_path, 1, 0, "init")
  write_process(tmp_path, 10, 1, "cron")
  write_process(tmp_path, 11, 10, "cron")
  write_process(tmp_path, 12, 11, "sh", ["/bin/sh", "-c", command])

  assert running_raw_cron_jobs(tmp_path) != ()


def test_an_unrelated_script_with_the_runners_basename_is_still_a_raw_job(tmp_path):
  write_process(tmp_path, 1, 0, "init")
  write_process(tmp_path, 10, 1, "cron")
  write_process(tmp_path, 11, 10, "cron")
  write_process(tmp_path, 12, 11, "sh", [
    "/bin/sh", "-c", "python3 /backup/app-job-runner.py --scheduled 9 /data/apps/k/job.sh",
  ])

  assert running_raw_cron_jobs(tmp_path) == ("backup/app-job-runner.py",)


def test_only_a_job_the_runner_invokes_is_left_to_its_own_lock(tmp_path):
  write_process(tmp_path, 1, 0, "init")
  write_process(tmp_path, 10, 1, "cron")
  write_process(tmp_path, 11, 10, "cron")
  write_process(tmp_path, 12, 11, "sh", [
    "/bin/sh", "-c", "python3 /app/scripts/app-job-runner.py --scheduled 9 /data/apps/k/job.sh",
  ])
  write_process(tmp_path, 13, 10, "cron")
  write_process(tmp_path, 14, 13, "python3", [  # the shell exec'd the runner directly
    "python3", "/app/scripts/app-job-runner.py", "--wall-clock", "UTC", "0 3 * * *", "9", "/data/apps/k/job.sh",
  ])

  assert running_raw_cron_jobs(tmp_path) == ()


def test_a_process_name_with_spaces_and_brackets_does_not_confuse_the_parent_lookup(tmp_path):
  write_process(tmp_path, 1, 0, "init")
  write_process(tmp_path, 10, 1, "cron")
  write_process(tmp_path, 11, 10, "cron")
  write_process(tmp_path, 12, 11, "my (odd) job", ["/bin/bash", "/data/apps/x/run.sh"])

  assert running_raw_cron_jobs(tmp_path) == ("x/run.sh",)


def test_an_idle_cron_daemon_or_a_missing_proc_has_no_raw_jobs(tmp_path):
  write_process(tmp_path, 1, 0, "init")
  write_process(tmp_path, 10, 1, "cron")

  assert running_raw_cron_jobs(tmp_path) == ()
  assert running_raw_cron_jobs(tmp_path / "absent") == ()


def test_the_cron_daemon_start_is_read_from_its_process_and_the_boot_time(tmp_path):
  ticks = os.sysconf("SC_CLK_TCK")
  boot = int(datetime(2026, 10, 25, 0, 0, tzinfo=UTC).timestamp())
  (tmp_path / "stat").write_text(f"cpu  1 2 3 4\nbtime {boot}\nprocesses 9\n")
  write_process(tmp_path, 1, 0, "init", start_ticks=0)
  write_process(tmp_path, 10, 1, "cron", start_ticks=61 * 60 * ticks)  # the daemon
  write_process(tmp_path, 11, 10, "cron", start_ticks=99 * 60 * ticks)  # a job fork

  assert sleep_signals.cron_daemon_started(tmp_path) == datetime(2026, 10, 25, 1, 1, tzinfo=UTC)


def test_no_cron_daemon_or_no_boot_time_means_an_unknown_start(tmp_path):
  no_boot_time, no_daemon = tmp_path / "a", tmp_path / "b"
  write_process(no_boot_time, 10, 1, "cron", start_ticks=100)
  write_process(no_daemon, 1, 0, "init", start_ticks=0)
  (no_daemon / "stat").write_text("btime 1790000000\n")

  assert sleep_signals.cron_daemon_started(no_boot_time) is None
  assert sleep_signals.cron_daemon_started(no_daemon) is None
  assert sleep_signals.cron_daemon_started(tmp_path / "missing") is None


@pytest.mark.parametrize("argv, label", [
  (["/bin/sh", "-c", "A=1 B=2 /data/apps/x/job.sh --token s3cret"], "x/job.sh"),
  (["/bin/bash", "/data/apps/y/job.sh", "--token", "s3cret"], "y/job.sh"),
  (["python3", "/data/apps/z/job.py"], "z/job.py"),
  (["/bin/sh", "-c", "unterminated 'quote"], "unknown job"),
  (["sh"], "unknown job"),
  (["node", "-e", "/fixture/inline-argument"], "unknown job"),
  (["/bin/sh", "-c", "python3 -c /fixture/inline-argument"], "unknown job"),
  (["/bin/bash", "-lc", "/fixture/inline-argument"], "unknown job"),
  (["nohup", "/fixture/inline-argument"], "unknown job"),
])
def test_a_job_label_is_its_own_path_and_never_its_arguments(argv, label):
  assert sleep_signals._job_label(argv) == label


# --- the crontab cache ---

def test_the_crontab_is_read_once_per_refresh_period_but_a_failed_read_is_retried():
  reads = []
  now = [0.0]
  answers = iter([None, "* * * * * x\n", "changed\n"])

  def read():
    reads.append(now[0])
    return next(answers)

  cache = CrontabCache(read, max_age_secs=600, clock=lambda: now[0])

  assert cache.text() is None  # failed: not remembered
  assert cache.text() == "* * * * * x\n"
  now[0] = 599
  assert cache.text() == "* * * * * x\n"
  now[0] = 601
  assert cache.text() == "changed\n"
  assert reads == [0.0, 0.0, 601]


# --- the crontab as signals ---

def test_an_unreadable_crontab_cannot_rule_out_a_job_so_it_blocks():
  reading = sleep_signals._cron_reading(None, NOW, None)

  assert reading.raw.busy == ("crontab unreadable",) and reading.raw.due == ()


def test_a_crontab_yields_its_soonest_fire_and_names_lines_it_cannot_read():
  text = "*/15 * * * * /data/apps/contribute/job.sh\n7 * * * * /data/apps/tidy/job.sh\n61 * * * * /data/apps/bad/job.sh\n"

  reading = sleep_signals._cron_reading(text, NOW, None)

  assert reading.raw.due[0].kind == "cron job"
  assert reading.raw.due[0].detail == "tidy/job.sh"
  assert reading.raw.due[0].at == datetime(2026, 12, 8, 12, 7, tzinfo=UTC)
  assert reading.raw.busy == ("crontab line not understood: bad/job.sh",)
  assert reading.lines == 3


def test_a_job_that_fired_between_two_looks_counts_as_busy_even_though_it_finished_unseen():
  text = "*/5 * * * * /data/apps/monitor/job.py\n"
  previous_look = NOW - timedelta(seconds=60)  # 11:59:30; the 12:00 fire falls inside

  fired = sleep_signals._cron_reading(text, NOW, previous_look)
  first_look = sleep_signals._cron_reading(text, NOW, None)
  between_fires = sleep_signals._cron_reading(text, NOW + timedelta(minutes=2), NOW)

  assert fired.raw.busy == ("scheduled job ran since the last check: monitor/job.py",)
  assert first_look.raw.busy == ()
  assert between_fires.raw.busy == ()


# --- the database ---

# Belgrade repeats 02:00-03:00 from 01:00 UTC on 25 October 2026.
@pytest.mark.parametrize(("cron_started", "due"), [
  (datetime(2026, 10, 25, 1, 1, tzinfo=UTC), datetime(2026, 10, 25, 1, 45, tzinfo=UTC)),
  (datetime(2026, 10, 24, 9, 0, tzinfo=UTC), datetime(2026, 10, 26, 1, 45, tzinfo=UTC)),
])
def test_a_daemon_started_after_the_clock_went_back_still_runs_a_fixed_time_job(
  monkeypatch, cron_started, due,
):
  monkeypatch.setattr(sleep_signals.cron_tz, "server_timezone_name", lambda: "Europe/Belgrade")
  text = "45 2 * * * /scripts/backup.sh\n"
  look = datetime(2026, 10, 25, 1, 40, tzinfo=UTC)

  ahead = sleep_signals._cron_reading(text, look, None, cron_started)
  sample = sleep_signals._cron_reading(text, look + timedelta(minutes=6), look, cron_started)

  assert ahead.raw.due[0].at == due
  ran = due < look + timedelta(minutes=6)
  assert sample.raw.busy == (("scheduled job ran since the last check: scripts/backup.sh",) if ran else ())


# Belgrade's repeated 02:59 is 01:59 UTC. The look-back owes the run to
# whichever daemon was running at the time, not to the one running now.
@pytest.mark.parametrize(("line", "since", "cron_started", "now", "ran"), [
  # Cron (started at 01:01 UTC, inside the repeated hour) ran 02:59 at 01:59
  # UTC and was replaced just after 02:00 UTC: the replacement's start does
  # not show that no run happened.
  ("59 2", (1, 58, 59), (2, 0, 30), (2, 1), True),
  # The same daemon, running since the day before, saw the clock go back.
  ("59 2", (1, 58, 59), None, (2, 1), False),
  # Replaced before the change: the replacement saw it and skipped 01:30 UTC.
  ("30 2", (0, 50), (0, 55), (2, 5), False),
])
def test_a_cron_replaced_between_looks_does_not_hide_a_run_of_its_predecessor(
  monkeypatch, line, since, cron_started, now, ran,
):
  monkeypatch.setattr(sleep_signals.cron_tz, "server_timezone_name", lambda: "Europe/Belgrade")
  def at(parts):
    return datetime(2026, 10, 25, *parts, tzinfo=UTC)
  started = at(cron_started) if cron_started else datetime(2026, 10, 24, 9, 0, tzinfo=UTC)

  sample = sleep_signals._cron_reading(f"{line} * * * /scripts/backup.sh\n", at(now), at(since), started)

  assert sample.raw.busy == (("scheduled job ran since the last check: scripts/backup.sh",) if ran else ())


def test_the_whole_look_uses_the_cron_daemons_start(isolated_instance, monkeypatch):
  monkeypatch.setattr(sleep_signals.cron_tz, "server_timezone_name", lambda: "Europe/Belgrade")
  monkeypatch.setattr(
    sleep_signals, "cron_daemon_started", lambda: datetime(2026, 10, 25, 1, 1, tzinfo=UTC),
  )
  look = datetime(2026, 10, 25, 1, 40, tzinfo=UTC)

  crontab = CrontabCache(lambda: "45 2 * * * /scripts/backup.sh\n")

  signals = collect_signals(quiet_live(), look, None, crontab)

  assert [item.at for item in signals.work_due] == [datetime(2026, 10, 25, 1, 45, tzinfo=UTC)]


def test_the_soonest_armed_wait_is_the_one_that_is_due_and_a_restart_card_is_not_a_clock_wait(chat, db):
  now = now_naive_utc()
  for wait_id, kind, minutes in (
    ("far", "timer", 600), ("near", "command", 20), ("card", "platform_activation", 1),
  ):
    db.add(models.ChatWait(
      id=wait_id, chat_id=chat.id, description="private text", kind=kind,
      interval_secs=300, deadline_at=now + timedelta(days=1),
      next_check_at=now + timedelta(minutes=minutes), status="armed",
    ))
  db.commit()

  item = sleep_signals._soonest_chat_wait(db, NOW)

  assert item.kind == "chat wait" and item.detail == "command wait"
  assert item.at.tzinfo is UTC
  assert "private text" not in repr(item)


def test_a_resume_still_owed_makes_a_wait_due_now(chat, db):
  now = now_naive_utc()
  db.add(models.ChatWait(
    id="owed", chat_id=chat.id, description="d", kind="timer", interval_secs=300,
    deadline_at=now, next_check_at=now, status="met",
  ))
  db.commit()

  item = sleep_signals._soonest_chat_wait(db, NOW)

  assert item.at == NOW and item.detail == "resume owed"


@pytest.mark.parametrize("blocked_by", ["stopped_goal", "exhausted_retry"])
def test_a_wait_that_needs_the_owner_does_not_hide_the_next_wait(chat, db, blocked_by):
  now = now_naive_utc()
  goal_id = None
  if blocked_by == "stopped_goal":
    goal_id = "held-goal"
    db.add(models.ChatGoal(id=goal_id, chat_id=chat.id, objective="Held", status="stopped"))
  else:
    db.add_all([
      models.ChatRun(id=f"wait-resume-owed{suffix}", chat_id=chat.id,
                     status="failed", provider="claude")
      for suffix in ("", ".retry")
    ])
  db.add_all([
    models.ChatWait(id="owed", chat_id=chat.id, goal_id=goal_id, description="d",
                    kind="timer", interval_secs=300, deadline_at=now,
                    next_check_at=now, status="met"),
    models.ChatWait(id="next", chat_id=chat.id, description="d",
                    kind="timer", interval_secs=300, deadline_at=now + timedelta(days=1),
                    next_check_at=now + timedelta(minutes=5), status="armed"),
  ])
  db.commit()

  assert sleep_signals._soonest_chat_wait(db, NOW).detail == "timer wait"

  db.get(models.ChatWait, "next").status = "met"
  db.commit()
  assert sleep_signals._soonest_chat_wait(db, NOW).detail == "resume owed"


def test_a_wait_blocked_by_an_owner_question_is_not_due_until_answered(chat, db):
  now = now_naive_utc()
  chat.pending_question_id = "question"
  db.add(models.ChatWait(
    id="owed", chat_id=chat.id, description="d", kind="timer", interval_secs=300,
    deadline_at=now, next_check_at=now, status="met",
  ))
  db.add(models.ChatWait(
    id="next", chat_id=chat.id, description="d", kind="command", interval_secs=300,
    deadline_at=now + timedelta(days=1), next_check_at=now + timedelta(minutes=5),
    status="armed",
  ))
  db.commit()

  assert sleep_signals._soonest_chat_wait(db, NOW).detail == "command wait"

  chat.pending_question_id = None
  db.commit()
  assert sleep_signals._soonest_chat_wait(db, NOW).detail == "resume owed"


def test_waits_that_have_delivered_or_ended_are_not_due(chat, db):
  now = now_naive_utc()
  db.add_all([
    models.ChatWait(
      id="delivered", chat_id=chat.id, description="d", kind="timer",
      interval_secs=300, deadline_at=now, next_check_at=now, status="met",
      resume_delivered_at=now,
    ),
    models.ChatWait(
      id="cancelled", chat_id=chat.id, description="d", kind="timer",
      interval_secs=300, deadline_at=now, next_check_at=now, status="cancelled",
    ),
  ])
  db.commit()

  assert sleep_signals._soonest_chat_wait(db, NOW) is None


def test_the_soonest_park_is_reported_with_its_reason(chat, db):
  now = now_naive_utc()
  db.add_all([
    models.ChatRun(
      id="later", root_run_id="later", chat_id=chat.id, status="parked",
      parked_until=now + timedelta(hours=5), park_reason="rate_limit",
    ),
    models.ChatRun(
      id="sooner", root_run_id="sooner", chat_id=chat.id, status="resume_pending",
      parked_until=now + timedelta(minutes=3), park_reason="restart",
    ),
    models.ChatRun(
      id="finished", root_run_id="finished", chat_id=chat.id, status="completed",
      parked_until=now + timedelta(minutes=1), park_reason="rate_limit",
    ),
  ])
  db.commit()

  item = sleep_signals._soonest_chat_park(db)

  assert item.kind == "chat park" and item.detail == "restart"
  assert item.at - now.replace(tzinfo=UTC) == timedelta(minutes=3)


def test_a_running_turn_row_the_registry_does_not_know_is_reported(chat, db):
  db.add(models.ChatRun(id="orphan", root_run_id="orphan", chat_id=chat.id, status="running"))
  db.commit()

  assert sleep_signals._durable_turn_reasons(db, quiet_live()) == ("agent turn (database row only)",)
  known = quiet_live(live_chat_ids=frozenset({chat.id}))
  assert sleep_signals._durable_turn_reasons(db, known) == ()


# --- the automatic update ---

def test_an_automatic_update_in_progress_is_busy_and_its_next_slot_is_due(tmp_path, monkeypatch):
  state_path = tmp_path / "state.json"
  monkeypatch.setattr(platform_auto_update, "STATE_PATH", state_path)
  schedule = AutoUpdateSchedule(enabled=True, frequency="daily", time="03:00", timezone="UTC")
  platform_auto_update.write_state({
    "schedule": schedule,
    "last_handled": datetime(2026, 12, 8, 3, 0, tzinfo=UTC).isoformat(),
    "pending": {"stage": "restart", "target_sha": None, "since": NOW.isoformat(), "chat_id": None},
  })

  busy, due = sleep_signals._automatic_update(NOW)

  assert busy == ("automatic update in progress: restart",)
  assert due.kind == "automatic update"
  assert due.at == datetime(2026, 12, 9, 3, 0, tzinfo=UTC)


def test_a_missed_slot_that_will_still_run_is_due_now(tmp_path, monkeypatch):
  monkeypatch.setattr(platform_auto_update, "STATE_PATH", tmp_path / "state.json")
  schedule = AutoUpdateSchedule(enabled=True, frequency="daily", time="09:00", timezone="UTC")
  platform_auto_update.write_state({
    "schedule": schedule, "last_handled": datetime(2026, 12, 7, 9, 0, tzinfo=UTC).isoformat(),
  })
  just_after = datetime(2026, 12, 8, 9, 20, tzinfo=UTC)

  busy, due = sleep_signals._automatic_update(just_after)

  assert busy == () and due.at == just_after


def test_a_turned_off_schedule_is_neither_busy_nor_due(isolated_instance):
  assert sleep_signals._automatic_update(NOW) == ((), None)


# --- live memory ---

def test_open_streams_are_told_apart_by_whether_they_stand_for_a_client(monkeypatch):
  bus = SystemBroadcast()
  monkeypatch.setattr(broadcast_module, "get_system_broadcast", lambda: bus)
  monkeypatch.setattr(registry, "all_alive_chat_ids", lambda: {"chat-1"})
  bus.subscribe(internal=True)  # a supervisor loop's waiter
  bus.subscribe(internal=True)
  hidden_or_chat = bus.subscribe()
  showing_app = bus.subscribe()
  installed_app_stream = bus.subscribe()  # never reports
  bus.report_visible_apps(hidden_or_chat.id, 1, frozenset())
  bus.report_visible_apps(showing_app.id, 1, frozenset({"7"}))

  live = capture_live_state()

  assert live.client_streams == 3
  assert live.reporting_shells == 2
  assert live.visible_app_tabs == 1
  assert live.live_chat_ids == frozenset({"chat-1"})
  assert installed_app_stream in bus.client_subscriptions()


def test_connect_and_project_streams_are_counted_from_their_owners(monkeypatch):
  from app.routes import connect, project_change_stream

  monkeypatch.setattr(connect, "_channels", {"host-a": object(), "host-b": object()})
  monkeypatch.setattr(connect, "_commands", {
    "host-a": {"1": SimpleNamespace(result=None), "2": SimpleNamespace(result={"exit_code": 0})},
  })
  monkeypatch.setattr(project_change_stream, "_open", {("p", "alice"): 2, ("q", "bob"): 1})
  monkeypatch.setattr(broadcast_module, "get_system_broadcast", lambda: SystemBroadcast())

  live = capture_live_state()

  assert (live.connect_streams, live.connect_commands, live.change_streams) == (2, 1, 3)


# --- the whole look ---

def test_a_quiet_instance_with_no_crontab_entries_has_nothing_busy_and_nothing_due(isolated_instance):
  signals = collect_signals(quiet_live(), NOW, None, CrontabCache(lambda: ""))

  assert signals.work_busy == () and signals.schedule_busy == ()
  assert signals.work_due == () and signals.schedule_due == ()
  assert signals.facts["shell"]["visibility"] == "unknown"


def test_locks_connections_and_cron_are_filed_as_work_or_schedule(isolated_instance, monkeypatch):
  monkeypatch.setattr(instance_idle, "busy_reasons", lambda data_dir, *, live_chat_ids: (
    "agent turn", "build", "app job",
  ))
  monkeypatch.setattr(sleep_signals, "running_raw_cron_jobs", lambda: ("_self-reminders/job.sh",))
  live = quiet_live(
    live_chat_ids=frozenset({"c"}), client_streams=2, reporting_shells=1,
    visible_app_tabs=1, connect_streams=1, change_streams=1,
  )

  signals = collect_signals(live, NOW, None, CrontabCache(lambda: "5 * * * * /data/apps/x/job.sh\n"))

  assert signals.work_busy == (
    "agent turn", "build", "open shell connections: 2", "Connect streams: 1",
    "shared-project change streams: 1", "cron job running: _self-reminders/job.sh",
  )
  assert signals.schedule_busy == ("app job",)
  assert [item.detail for item in signals.work_due] == ["x/job.sh"]
  assert signals.facts["shell"] == {
    "streams": 2, "reporting_shells": 1, "visible_app_tabs": 1, "visibility": "unknown",
  }
  assert signals.facts["cron_jobs_running"] == ["_self-reminders/job.sh"]

def test_a_turn_that_ends_between_looks_resets_both_idle_clocks(chat, db, isolated_instance):
  from app.sleep_status import IdleClock, assess

  before = NOW - timedelta(hours=2)
  previous = NOW - timedelta(minutes=1)
  end = NOW - timedelta(seconds=20)
  db.add(models.ChatRun(
    id="between-looks", chat_id=chat.id, status="completed",
    started_at=(NOW - timedelta(seconds=35)).replace(tzinfo=None),
    ended_at=end.replace(tzinfo=None),
  ))
  db.commit()

  signals = collect_signals(quiet_live(), NOW, previous, CrontabCache(lambda: ""))
  clock = IdleClock(before, before).seen(signals, NOW)
  verdict = assess(signals, clock, NOW)

  assert clock.busy_at == clock.work_busy_at == end
  assert verdict.state == (False, False)


@pytest.mark.parametrize("source", ["running", "recent", "due"])
def test_hand_written_cron_still_blocks_the_app_jobs_only_comparison(isolated_instance, monkeypatch, source):
  from app.sleep_status import IdleClock, assess

  monkeypatch.setattr(sleep_signals.cron_tz, "server_timezone_name", lambda: "UTC")
  previous = NOW - timedelta(minutes=1)
  text = {
    "running": "",
    "recent": "0 12 * * * /scripts/backup.sh",
    "due": "5 12 * * * /scripts/backup.sh",
  }[source]
  if source == "running":
    monkeypatch.setattr(sleep_signals, "running_raw_cron_jobs", lambda: ("scripts/backup.sh",))
  signals = collect_signals(quiet_live(), NOW, previous, CrontabCache(lambda: text))
  old = NOW - timedelta(hours=2)
  assert assess(signals, IdleClock(old, old).seen(signals, NOW), NOW).state == (False, False)
