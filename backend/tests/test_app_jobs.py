"""Revocable process-group leases for scheduled and on-demand app jobs."""

import importlib.util
import json
import os
import signal
import shutil
import subprocess
import sys
import time
import types
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import jwt

from app import app_cron, app_jobs, models, resource_pressure
from app.config import get_settings


@pytest.fixture(autouse=True)
def background_cache_advice(monkeypatch):
  """Runner tests record cache advice instead of advising real host tools."""
  import app.file_cache as file_cache
  calls = []
  monkeypatch.setattr(
    file_cache, "reclaim_background_work_cache",
    lambda data_dir: calls.append(Path(data_dir)),
  )
  return calls


def _accepted_context(source, app_id=57):
  runtime = source.parent.parent / "app-runtime" / str(app_id) / ("a" * 64)
  shutil.copytree(source, runtime, dirs_exist_ok=True)
  return {"source_dir": str(source), "runtime_dir": str(runtime)}


def test_cron_parser_resolves_supervised_command_to_real_job():
  line = (
    "30 5 * * * python3 /app/scripts/app-job-runner.py "
    "--scheduled 57 /data/apps/memory/memory-job.sh"
  )
  assert app_cron.crontab_command_path(line) == (
    "/data/apps/memory/memory-job.sh"
  )


def test_cron_parser_resolves_wall_clock_gate_to_real_job():
  line = (
    "* * * * * python3 /app/scripts/app-job-runner.py "
    "--scheduled --wall-clock Europe/Belgrade 30\\ 2\\ \\*\\ \\*\\ \\* "
    "57 /data/apps/memory/memory-job.sh"
  )
  assert app_cron.crontab_command_path(line) == (
    "/data/apps/memory/memory-job.sh"
  )


@pytest.mark.parametrize("runner", [
  "/app/scripts/app-job-runner.py",
  "/data/platform/backend/scripts/app-job-runner.py",
])
@pytest.mark.parametrize("prefix", [
  "API_BASE_URL=http://backend python3",
  "/usr/bin/env API_BASE_URL=http://backend /usr/bin/python3",
  "",
])
def test_cron_parser_structurally_recognizes_supervised_runner(runner, prefix):
  job = "/data/apps/memory/memory-job.sh"
  command = f"{prefix} {runner}".strip()
  line = f"30 5 * * * {command} --scheduled 57 {job}"
  assert app_cron.is_supervised_crontab_entry(line)
  assert app_cron.crontab_command_path(line) == job


def test_cron_parser_rejects_runner_text_used_as_an_argument_or_comment():
  deceptive = (
    "30 5 * * * echo /app/scripts/app-job-runner.py ignored "
    "/data/apps/memory/memory-job.sh"
  )
  comment = "30 5 * * * echo job # /app/scripts/app-job-runner.py"
  assert not app_cron.is_supervised_crontab_entry(deceptive)
  assert not app_cron.is_supervised_crontab_entry(comment)


def test_cron_parser_obeys_shell_comment_and_quoting_semantics():
  runner = "/app/scripts/app-job-runner.py"
  ordinary = (
    f"30 5 * * * python3 {runner} --scheduled 57 "
    "/data/apps/memory/job.sh # harmless trailing comment"
  )
  quoted_hash = (
    f"30 5 * * * python3 {runner} --scheduled 57 "
    "'/data/apps/mem#ory/job.sh'"
  )
  assert app_cron.crontab_command_path(ordinary) == "/data/apps/memory/job.sh"
  assert app_cron.crontab_command_path(quoted_hash) == "/data/apps/mem#ory/job.sh"


@pytest.mark.parametrize("argv", [
  "--unknown 57 /data/apps/memory/job.sh",
  "--scheduled /data/apps/memory/job.sh",
  "--scheduled 57 /data/apps/memory/job.sh extra",
  "--scheduled --wall-clock Europe/Belgrade 57 /data/apps/memory/job.sh",
  "--scheduled --wall-clock Europe/Belgrade '30 2 * * *' 57",
  "57 /data/apps/memory/job.sh /app/scripts/app-job-runner.py",
])
def test_cron_parser_rejects_invalid_runner_cli(argv):
  line = f"30 5 * * * python3 /app/scripts/app-job-runner.py {argv}"
  assert not app_cron.is_supervised_crontab_entry(line)


def test_initialization_commands_request_a_readiness_wait():
  job = Path("/data/apps/memory/memory-job.sh")

  assert app_jobs.runner_command(57, job, wait_for_ready=True)[-3:] == [
    "--wait-for-ready", "57", str(job),
  ]
  assert app_jobs.runner_command(57, job)[-2:] == ["57", str(job)]


def test_direct_launch_passes_the_configured_backend_address(monkeypatch, tmp_path):
  source = tmp_path / "memory"
  source.mkdir()
  calls = []
  monkeypatch.setattr(
    app_jobs.subprocess, "Popen", lambda *args, **kwargs: calls.append((args, kwargs)),
  )

  app_jobs.launch_app_job(57, source / "fetch.sh", source)

  assert calls[0][1]["env"]["API_BASE_URL"] == get_settings().api_base_url


def test_terminate_verifies_start_ticks_before_signalling(monkeypatch):
  data_dir = Path(get_settings().data_dir)
  leases = data_dir / "run" / "app-jobs" / "57"
  leases.mkdir(parents=True)
  (leases / "live.json").write_text(json.dumps({
    "pid": 123,
    "start_ticks": 999,
  }))
  (leases / "reused.json").write_text(json.dumps({
    "pid": 456,
    "start_ticks": 111,
  }))
  ticks = {123: 999, 456: 222}
  monkeypatch.setattr(app_jobs, "_start_ticks", lambda pid: ticks.get(pid))
  signals = []
  monkeypatch.setattr(
    app_jobs.os, "killpg", lambda pid, sig: signals.append((pid, sig)),
  )

  assert app_jobs.terminate_app_jobs(57, grace_seconds=0) == 1
  assert signals == [(123, signal.SIGTERM), (123, signal.SIGKILL)]
  assert not (leases / "reused.json").exists()


def test_terminate_does_not_kill_reused_pid_after_term(monkeypatch):
  data_dir = Path(get_settings().data_dir)
  leases = data_dir / "run" / "app-jobs" / "58"
  leases.mkdir(parents=True)
  lease = leases / "job.json"
  lease.write_text(json.dumps({"pid": 789, "start_ticks": 10}))
  observed = iter((10, 20, 20))
  monkeypatch.setattr(app_jobs, "_start_ticks", lambda _pid: next(observed, 20))
  signals = []
  monkeypatch.setattr(
    app_jobs.os, "killpg", lambda pid, sig: signals.append((pid, sig)),
  )

  assert app_jobs.terminate_app_jobs(58, grace_seconds=0.1) == 1

  assert signals == [(789, signal.SIGTERM)]
  assert not lease.exists()


def _load_runner():
  path = Path(__file__).resolve().parent.parent / "scripts" / "app-job-runner.py"
  spec = importlib.util.spec_from_file_location("app_job_runner", path)
  module = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(module)
  return module


def _utc(*moment):
  return datetime(*moment, tzinfo=timezone.utc)


@pytest.fixture
def wall_clock_gate(monkeypatch, tmp_path):
  """The runner's claim, at an injected instant, with state kept in tmp_path."""
  runner = _load_runner()
  state_dir = tmp_path / "state"
  monkeypatch.setattr(runner, "WALL_CLOCK_STATE_DIR", state_dir)
  monkeypatch.setattr(runner, "SCHEDULES_DIR", tmp_path / "schedules")
  job = tmp_path / "memory" / "fetch.sh"

  def gate(now, zone_cron="0 9 * * *", tz_name="Europe/Berlin"):
    return runner._claim_wall_clock_run(57, job, tz_name, zone_cron, now=now)

  gate.state_path = state_dir / "57.json"
  gate.schedule_dir = tmp_path / "schedules" / "57"
  gate.state = lambda: json.loads(gate.state_path.read_text())
  # A schedule that has been running: its per-date claim and the activation
  # the upgrade migration (or its registration) recorded long ago.
  gate.seed = lambda local_date, zone_cron="0 9 * * *": (
    state_dir.mkdir(parents=True, exist_ok=True),
    gate.state_path.write_text(json.dumps({
      "app_id": 57, "job": str(job), "local_date": local_date,
      "schema": 1, "timezone": "Europe/Berlin", "zone_cron": zone_cron,
    })),
    _load_activation().ensure_activation(
      gate.schedule_dir, job.name, "Europe/Berlin", zone_cron,
      _utc(2026, 1, 1),
    ),
  )
  return gate


def test_wall_clock_claim_is_once_per_identity_and_local_date(
  wall_clock_gate,
):
  # 02:30 on the fall-back day is 00:30 UTC; the repeated 02:30 is 01:30 UTC.
  first_pass = _utc(2026, 10, 25, 0, 30)

  def claim(_index):
    return wall_clock_gate(
      first_pass, "30 2 * * *", "Europe/Belgrade",
    )

  with ThreadPoolExecutor(max_workers=8) as pool:
    claims = list(pool.map(claim, range(8)))

  assert claims.count(True) == 1
  assert claims.count(False) == 7
  # An explicit schedule change is a new identity, not a duplicate tick: its
  # own occurrence minute runs.
  assert wall_clock_gate(
    _utc(2026, 10, 25, 0, 45), "45 2 * * *", "Europe/Belgrade",
  ) is True


def test_restart_that_covers_the_occurrence_minute_still_runs_the_day_once(
  wall_clock_gate,
):
  # The state is a live file written before catch-up existed: it must still
  # count as "yesterday's run is done".
  wall_clock_gate.seed("2026-12-07")
  covered = _utc(2026, 12, 8, 8, 0)  # 09:00 Berlin, inside the restart

  assert wall_clock_gate(covered + timedelta(minutes=20)) is True
  assert wall_clock_gate(covered + timedelta(minutes=21)) is False
  assert wall_clock_gate(covered + timedelta(hours=4)) is False
  assert wall_clock_gate.state()["local_date"] == "2026-12-08"


def test_on_time_run_is_not_repeated_by_the_catch_up_window(wall_clock_gate):
  wall_clock_gate.seed("2026-12-07")
  on_time = _utc(2026, 12, 8, 8, 0)

  assert wall_clock_gate(on_time) is True
  assert not any(
    wall_clock_gate(on_time + timedelta(minutes=minute))
    for minute in range(1, 361)
  )


@pytest.mark.parametrize("late_minutes, runs", [(360, True), (361, False)])
def test_a_run_later_than_the_catch_up_limit_is_skipped_not_run_late(
  wall_clock_gate, late_minutes, runs,
):
  wall_clock_gate.seed("2026-12-07")
  due = _utc(2026, 12, 8, 8, 0)

  assert wall_clock_gate(due + timedelta(minutes=late_minutes)) is runs
  assert wall_clock_gate.state()["local_date"] == (
    "2026-12-08" if runs else "2026-12-07"
  )
  # The skipped day never makes the next one late.
  assert wall_clock_gate(due + timedelta(days=1)) is True


def test_catch_up_after_midnight_claims_the_date_that_was_missed(
  wall_clock_gate,
):
  wall_clock_gate.seed("2026-12-07", "30 23 * * *")

  assert wall_clock_gate(
    _utc(2026, 12, 9, 1, 0), "30 23 * * *",
  ) is True  # 02:00 Berlin: the 23:30 run of the 8th
  assert wall_clock_gate.state()["local_date"] == "2026-12-08"
  assert wall_clock_gate(
    _utc(2026, 12, 9, 22, 30), "30 23 * * *",
  ) is True  # and the 9th still runs on its own day


def test_spring_forward_day_runs_once_when_the_minute_is_covered(
  wall_clock_gate,
):
  # 02:30 does not exist on 2026-03-29; the run moves to 03:00 CEST (01:00 UTC).
  wall_clock_gate.seed("2026-03-28", "30 2 * * *")

  assert wall_clock_gate(_utc(2026, 3, 29, 0, 59), "30 2 * * *") is False
  assert wall_clock_gate(_utc(2026, 3, 29, 1, 40), "30 2 * * *") is True
  assert wall_clock_gate(_utc(2026, 3, 29, 1, 41), "30 2 * * *") is False
  assert wall_clock_gate(_utc(2026, 3, 30, 0, 30), "30 2 * * *") is True


def test_fall_back_repeated_hour_does_not_run_a_second_time(wall_clock_gate):
  wall_clock_gate.seed("2026-10-24", "30 2 * * *")

  assert wall_clock_gate(_utc(2026, 10, 25, 0, 30), "30 2 * * *") is True
  assert wall_clock_gate(_utc(2026, 10, 25, 1, 30), "30 2 * * *") is False


def test_fall_back_catch_up_inside_the_repeated_hour_runs_once(wall_clock_gate):
  wall_clock_gate.seed("2026-10-24", "30 2 * * *")

  # A restart covered 00:30 UTC; the first gate afterwards is 02:10 CET.
  assert wall_clock_gate(_utc(2026, 10, 25, 1, 10), "30 2 * * *") is True
  assert wall_clock_gate(_utc(2026, 10, 25, 1, 30), "30 2 * * *") is False


def test_fresh_schedule_does_not_run_an_occurrence_that_predates_it(
  wall_clock_gate,
):
  installed_after_nine = _utc(2026, 12, 8, 10, 0)

  assert wall_clock_gate(installed_after_nine) is False
  assert wall_clock_gate.state()["local_date"] == "2026-12-08"
  assert wall_clock_gate(installed_after_nine + timedelta(minutes=1)) is False
  # The settled day only covers itself: tomorrow's covered minute runs.
  assert wall_clock_gate(_utc(2026, 12, 9, 8, 20)) is True


def test_fresh_schedule_runs_at_its_own_first_occurrence_minute(
  wall_clock_gate,
):
  assert wall_clock_gate(_utc(2026, 12, 8, 7, 0)) is False
  assert not wall_clock_gate.state_path.exists()
  assert wall_clock_gate(_utc(2026, 12, 8, 8, 0)) is True


def test_edited_schedule_does_not_rerun_an_occurrence_it_already_passed(
  wall_clock_gate,
):
  wall_clock_gate.seed("2026-12-08")  # today's 09:00 run is done

  # Moved to 08:00 at 09:30: that 08:00 predates the edit.
  assert wall_clock_gate(_utc(2026, 12, 8, 8, 30), "0 8 * * *") is False
  assert wall_clock_gate(_utc(2026, 12, 9, 7, 20), "0 8 * * *") is True


def test_unreadable_wall_clock_state_is_settled_not_burst_run(wall_clock_gate):
  wall_clock_gate.state_path.parent.mkdir(parents=True)
  wall_clock_gate.state_path.write_text("{not json")

  assert wall_clock_gate(_utc(2026, 12, 8, 10, 0)) is False
  assert wall_clock_gate.state()["local_date"] == "2026-12-08"


def test_wall_clock_tick_that_is_not_due_stops_before_job_launch(
  monkeypatch, tmp_path,
):
  runner = _load_runner()
  data_dir = tmp_path / "data"
  job = data_dir / "apps" / "memory" / "fetch.sh"
  job.parent.mkdir(parents=True)
  job.write_text("#!/bin/sh\n")
  monkeypatch.setattr(runner, "DATA_DIR", data_dir)
  monkeypatch.setattr(runner, "_claim_wall_clock_run", lambda *_args: False)
  monkeypatch.setattr(
    runner, "_emit_cron_outcome",
    lambda *_args: pytest.fail("a non-due tick must not emit cron telemetry"),
  )
  mint = pytest.fail
  monkeypatch.setattr(
    runner, "_mint_app_token",
    lambda *_args: mint("a non-due tick must not mint an app token"),
  )
  monkeypatch.setattr(
    runner.sys, "argv",
    [
      "app-job-runner.py", "--wall-clock", "Europe/Belgrade", "30 2 * * *",
      "57", str(job),
    ],
  )

  assert runner.run() == 0


def test_not_due_wall_clock_gate_loads_no_app_runtime_modules(tmp_path):
  """Four gates run every minute; saying "not due" must not import FastAPI."""
  data_dir = tmp_path / "data"
  job = data_dir / "apps" / "memory" / "fetch.sh"
  job.parent.mkdir(parents=True)
  job.write_text("#!/bin/sh\ntouch ran\n")
  # Twelve hours from now is never inside the 6-hour catch-up window.
  hour = (datetime.now(timezone.utc).hour + 12) % 24
  heavy = [
    "fastapi", "app.app_python_env", "app.process_groups",
    "app.resource_pressure", "app.manifest_contract",
  ]
  probe = (
    "import json, runpy, sys\n"
    "script, *sys.argv = sys.argv[1:]\n"
    "sys.argv.insert(0, script)\n"
    "try:\n"
    "  runpy.run_path(script, run_name='__main__')\n"
    "except SystemExit as stop:\n"
    "  code = stop.code\n"
    f"print(json.dumps([code, [m for m in {heavy!r} if m in sys.modules]]))\n"
  )
  script = Path(__file__).resolve().parent.parent / "scripts" / "app-job-runner.py"

  result = subprocess.run(
    [
      sys.executable, "-c", probe, str(script), "--scheduled",
      "--wall-clock", "UTC", f"0 {hour} * * *", "57", str(job),
    ],
    env={**os.environ, "DATA_DIR": str(data_dir)},
    capture_output=True, text=True, timeout=60,
  )

  assert result.returncode == 0, result.stderr
  assert json.loads(result.stdout.splitlines()[-1]) == [0, []]


def test_wrapper_skips_an_overlapping_job_for_the_same_app(
  monkeypatch, tmp_path,
):
  runner = _load_runner()
  data_dir = tmp_path / "data"
  source = data_dir / "apps" / "memory"
  source.mkdir(parents=True)
  job = source / "memory-job.sh"
  job.write_text("#!/bin/sh\nexit 0\n")
  monkeypatch.setattr(runner, "DATA_DIR", data_dir)
  monkeypatch.setattr(
    runner, "_emit_cron_outcome",
    lambda *_args: pytest.fail("an overlapping run must not emit cron telemetry"),
  )
  events = []
  monkeypatch.setattr(runner, "_log", lambda app_id, message: events.append(
    (app_id, message),
  ))
  monkeypatch.setattr(
    runner, "_mint_app_token",
    lambda _app_id: pytest.fail("an overlapping job must stop before auth"),
  )
  monkeypatch.setattr(runner.sys, "argv", [
    "app-job-runner.py", "57", str(job),
  ])

  held = runner._acquire_app_run_lock(57)
  assert held is not None
  try:
    assert runner.run() == 0
  finally:
    held.close()

  assert events == [(57, "skipped: another job for this app is still running")]
  released = runner._acquire_app_run_lock(57)
  assert released is not None
  released.close()


def test_live_check_calls_real_app_endpoint(monkeypatch):
  runner = _load_runner()
  seen = {}

  class Response:
    status = 200

    def __enter__(self):
      return self

    def __exit__(self, *_args):
      return False

  def urlopen(request, timeout):
    seen["url"] = request.full_url
    seen["auth"] = request.headers["Authorization"]
    seen["timeout"] = timeout
    return Response()

  monkeypatch.setattr(runner.urllib.request, "urlopen", urlopen)

  assert runner._app_is_live(57, "app-token") is True
  assert seen == {
    "url": f"{runner.API_BASE_URL}/api/apps/57",
    "auth": "Bearer app-token",
    "timeout": 10,
  }


def test_initialization_uses_the_token_returned_by_readiness(
  tmp_path, monkeypatch,
):
  runner = _load_runner()
  data_dir = tmp_path / "data"
  source = data_dir / "apps" / "memory"
  source.mkdir(parents=True)
  job = source / "memory-job.sh"
  job.write_text("#!/bin/sh\nexit 0\n")
  job.chmod(0o755)
  monkeypatch.setattr(runner, "DATA_DIR", data_dir)
  monkeypatch.setattr(runner.os, "getsid", lambda _pid: os.getpid())
  events = []
  monkeypatch.setattr(
    runner, "_wait_for_ready", lambda app_id: events.append(("ready", app_id)) or "token",
  )
  monkeypatch.setattr(
    runner, "_mint_app_token",
    lambda _app_id: pytest.fail("readiness already owns token minting"),
  )
  monkeypatch.setattr(runner, "_app_is_live", lambda *_args: True)
  monkeypatch.setattr(
    runner, "_job_context", lambda *_args: _accepted_context(source),
  )
  monkeypatch.setattr(
    runner.subprocess, "Popen", lambda *_args, **_kwargs: types.SimpleNamespace(wait=lambda: 0),
  )
  monkeypatch.setattr(runner.sys, "argv", [
    "app-job-runner.py", "--wait-for-ready", "57", str(job),
  ])

  assert runner.run() == 0
  assert events == [("ready", 57)]


def test_initialization_readiness_timeout_does_not_retry_outside_its_owner(
  tmp_path, monkeypatch,
):
  runner = _load_runner()
  data_dir = tmp_path / "data"
  source = data_dir / "apps" / "memory"
  source.mkdir(parents=True)
  job = source / "memory-job.sh"
  job.write_text("#!/bin/sh\nexit 0\n")
  monkeypatch.setattr(runner, "DATA_DIR", data_dir)
  monkeypatch.setattr(runner.os, "getsid", lambda _pid: os.getpid())
  monkeypatch.setattr(runner, "_wait_for_ready", lambda _app_id: None)
  monkeypatch.setattr(
    runner, "_emit_cron_outcome",
    lambda *_args: pytest.fail("a preflight failure must not emit cron telemetry"),
  )
  minted = []
  monkeypatch.setattr(runner, "_mint_app_token", lambda _app_id: minted.append(True))
  monkeypatch.setattr(runner.sys, "argv", [
    "app-job-runner.py", "--wait-for-ready", "57", str(job),
  ])

  assert runner.run() == 4
  assert minted == []


def test_readiness_waits_until_the_service_credential_can_mint(monkeypatch):
  runner = _load_runner()
  attempts = []

  class Response:
    status = 200
    def __enter__(self): return self
    def __exit__(self, *_args): return False

  monkeypatch.setattr(runner.urllib.request, "urlopen", lambda *_args, **_kwargs: Response())
  monkeypatch.setattr(
    runner,
    "_mint_app_token",
    lambda app_id: attempts.append(app_id) or ("scoped" if len(attempts) == 2 else None),
  )
  ticks = iter((0.0, 0.0, 0.1, 0.1))
  monkeypatch.setattr(runner.time, "monotonic", lambda: next(ticks, 0.1))
  monkeypatch.setattr(runner.time, "sleep", lambda _seconds: None)

  assert runner._wait_for_ready(57, timeout_seconds=1) == "scoped"
  assert attempts == [57, 57]


def test_wrapper_publishes_lease_before_live_check_and_cleans_it(
  tmp_path, monkeypatch,
):
  runner = _load_runner()
  data_dir = tmp_path / "data"
  source = data_dir / "apps" / "memory"
  source.mkdir(parents=True)
  job = source / "memory-job.sh"
  job.write_text("#!/bin/sh\nexit 0\n")
  monkeypatch.setattr(runner, "DATA_DIR", data_dir)
  monkeypatch.setattr(runner, "_mint_app_token", lambda app_id: "app-token")
  monkeypatch.setattr(runner, "_app_is_live", lambda app_id, token=None: False)
  monkeypatch.setattr(runner, "_job_context", lambda app_id, token: {})
  monkeypatch.setattr(runner.os, "getsid", lambda _pid: os.getpid())
  seen_lease = []
  original = runner._app_is_live

  def check_after_publication(app_id, token=None):
    seen_lease.extend(
      (data_dir / "run" / "app-jobs" / str(app_id)).glob("*.json")
    )
    return original(app_id, token)

  monkeypatch.setattr(runner, "_app_is_live", check_after_publication)
  monkeypatch.setattr(runner.sys, "argv", [
    "app-job-runner.py", "57", str(job),
  ])

  assert runner.run() == 4
  assert len(seen_lease) == 1
  assert not seen_lease[0].exists()


def test_wrapper_runs_job_only_after_live_check(tmp_path, monkeypatch):
  runner = _load_runner()
  data_dir = tmp_path / "data"
  source = data_dir / "apps" / "memory"
  source.mkdir(parents=True)
  job = source / "memory-job.sh"
  job.write_text("#!/bin/sh\nexit 0\n")
  job.chmod(0o755)
  monkeypatch.setattr(runner, "DATA_DIR", data_dir)
  monkeypatch.setattr(runner, "_mint_app_token", lambda app_id: "app-token")
  monkeypatch.setattr(
    runner, "_app_is_live", lambda app_id, token=None: True,
  )
  monkeypatch.setattr(runner.os, "getsid", lambda _pid: os.getpid())
  monkeypatch.setattr(
    runner,
    "_job_context",
    lambda app_id, token: _accepted_context(source),
  )
  popen = types.SimpleNamespace(wait=lambda: 0)
  calls = []
  prior_sigterm = signal.getsignal(signal.SIGTERM)

  def capture_popen(*args, **kwargs):
    assert signal.getsignal(signal.SIGTERM) is not prior_sigterm
    calls.append((args, kwargs))
    return popen

  monkeypatch.setattr(
    runner.subprocess,
    "Popen",
    capture_popen,
  )
  monkeypatch.setattr(
    runner,
    "_emit_cron_outcome",
    lambda *_args: pytest.fail("a manual run must not emit cron telemetry"),
  )
  monkeypatch.setattr(runner.sys, "argv", [
    "app-job-runner.py", "57", str(job),
  ])

  assert runner.run() == 0
  runtime_job = Path(_accepted_context(source)["runtime_dir"]) / job.name
  assert calls[0][0][0] == [
    "/bin/sh", str(runtime_job), "57",
  ]
  child_env = calls[0][1]["env"]
  assert child_env["APP_TOKEN"] == "app-token"
  assert child_env["APP_JOB_STATE_DIR"].endswith("/apps/57/job-state")
  assert "SERVICE_TOKEN" not in child_env
  assert "AGENT_TOKEN" not in child_env
  assert len(calls[0][1]["pass_fds"]) == 1
  assert signal.getsignal(signal.SIGTERM) is prior_sigterm


def test_wrapper_honors_python_job_shebang(tmp_path, monkeypatch):
  runner = _load_runner()
  data_dir = tmp_path / "data"
  source = data_dir / "apps" / "store"
  source.mkdir(parents=True)
  job = source / "notify-updates.py"
  job.write_text("#!/usr/bin/env python3\nraise SystemExit(0)\n")
  job.chmod(0o755)
  context = _accepted_context(source)
  monkeypatch.setattr(runner, "DATA_DIR", data_dir)
  monkeypatch.setattr(runner, "_mint_app_token", lambda _app_id: "app-token")
  monkeypatch.setattr(runner, "_app_is_live", lambda *_args: True)
  monkeypatch.setattr(runner, "_job_context", lambda *_args: context)
  monkeypatch.setattr(runner.os, "getsid", lambda _pid: os.getpid())
  calls = []
  monkeypatch.setattr(
    runner.subprocess,
    "Popen",
    lambda *args, **kwargs: (
      calls.append((args, kwargs))
      or types.SimpleNamespace(wait=lambda: 0)
    ),
  )
  monkeypatch.setattr(runner.sys, "argv", [
    "app-job-runner.py", "57", str(job),
  ])

  assert runner.run() == 0
  runtime_job = Path(context["runtime_dir"]) / job.name
  assert calls[0][0][0] == [
    "/usr/bin/env", "python3", str(runtime_job), "57",
  ]


def test_wrapper_launches_job_without_execute_permission(tmp_path, monkeypatch):
  """The declared interpreter runs the job, so a lost execute bit is harmless."""
  runner = _load_runner()
  data_dir = tmp_path / "data"
  source = data_dir / "apps" / "portable"
  source.mkdir(parents=True)
  job = source / "job.sh"
  job.write_text("#!/usr/bin/env bash\nexit 0\n")
  context = _accepted_context(source)
  runtime_job = Path(context["runtime_dir"]) / job.name
  runtime_job.chmod(0o644)
  monkeypatch.setattr(runner, "DATA_DIR", data_dir)
  monkeypatch.setattr(runner, "_mint_app_token", lambda _app_id: "app-token")
  monkeypatch.setattr(runner, "_app_is_live", lambda *_args: True)
  monkeypatch.setattr(runner, "_job_context", lambda *_args: context)
  monkeypatch.setattr(runner.os, "getsid", lambda _pid: os.getpid())
  calls = []
  monkeypatch.setattr(
    runner.subprocess,
    "Popen",
    lambda *args, **kwargs: (
      calls.append((args, kwargs))
      or types.SimpleNamespace(wait=lambda: 0)
    ),
  )
  monkeypatch.setattr(runner.sys, "argv", [
    "app-job-runner.py", "57", str(job),
  ])

  assert runner.run() == 0
  assert calls[0][0][0] == ["/usr/bin/env", "bash", str(runtime_job), "57"]


def test_wrapper_rejects_job_without_shebang(tmp_path, monkeypatch):
  runner = _load_runner()
  data_dir = tmp_path / "data"
  source = data_dir / "apps" / "ambiguous"
  source.mkdir(parents=True)
  job = source / "job.sh"
  job.write_text("exit 0\n")
  context = _accepted_context(source)
  monkeypatch.setattr(runner, "DATA_DIR", data_dir)
  monkeypatch.setattr(runner, "_mint_app_token", lambda _app_id: "app-token")
  monkeypatch.setattr(runner, "_app_is_live", lambda *_args: True)
  monkeypatch.setattr(runner, "_job_context", lambda *_args: context)
  monkeypatch.setattr(runner.os, "getsid", lambda _pid: os.getpid())
  monkeypatch.setattr(
    runner.subprocess,
    "Popen",
    lambda *_args, **_kwargs: pytest.fail("invalid job must not start"),
  )
  monkeypatch.setattr(runner.sys, "argv", [
    "app-job-runner.py", "57", str(job),
  ])

  assert runner.run() == 4


def test_scheduled_job_emits_owner_authenticated_outcome_after_child_exit(
  tmp_path, monkeypatch,
):
  runner = _load_runner()
  data_dir = tmp_path / "data"
  source = data_dir / "apps" / "memory"
  source.mkdir(parents=True)
  job = source / "fetch.sh"
  job.write_text("#!/bin/sh\nexit 7\n")
  job.chmod(0o755)
  token_file = data_dir / "service-token.txt"
  token_file.write_text("owner-token\n")
  monkeypatch.setattr(runner, "DATA_DIR", data_dir)
  monkeypatch.setattr(runner, "TOKEN_FILE", token_file)
  monkeypatch.setattr(runner, "API_BASE_URL", "http://mobius.test:8000")
  monkeypatch.setattr(runner, "_mint_app_token", lambda _app_id: "app-token")
  monkeypatch.setattr(runner, "_app_is_live", lambda *_args: True)
  monkeypatch.setattr(
    runner, "_job_context", lambda *_args: _accepted_context(source),
  )
  monkeypatch.setattr(runner.os, "getsid", lambda _pid: os.getpid())
  lifecycle = []

  def wait():
    lifecycle.append("child-exit")
    return 7

  monkeypatch.setattr(
    runner.subprocess, "Popen",
    lambda *_args, **_kwargs: types.SimpleNamespace(wait=wait),
  )
  emitted = {}

  class Response:
    def __enter__(self):
      return self

    def __exit__(self, *_args):
      return False

  def urlopen(request, timeout):
    lifecycle.append("emit")
    emitted["url"] = request.full_url
    emitted["auth"] = request.headers["Authorization"]
    emitted["body"] = json.loads(request.data)
    emitted["timeout"] = timeout
    return Response()

  monkeypatch.setattr(runner.urllib.request, "urlopen", urlopen)
  monkeypatch.setattr(runner.sys, "argv", [
    "app-job-runner.py", "--scheduled", "57", str(job),
  ])

  assert runner.run() == 7
  assert lifecycle == ["child-exit", "emit"]
  duration_ms = emitted["body"].pop("duration_ms")
  assert isinstance(duration_ms, int)
  assert duration_ms >= 0
  assert emitted == {
    "url": "http://mobius.test:8000/api/admin/activity/emit",
    "auth": "Bearer owner-token",
    "body": {
      "ev": "cron_outcome",
      "app_id": 57,
      "job": "fetch.sh",
      "exit_code": 7,
    },
    "timeout": 5,
  }


def test_wrapper_rejects_a_job_from_another_live_app(tmp_path, monkeypatch):
  runner = _load_runner()
  data_dir = tmp_path / "data"
  memory_source = data_dir / "apps" / "memory"
  reflection_source = data_dir / "apps" / "reflection"
  memory_source.mkdir(parents=True)
  reflection_source.mkdir()
  job = memory_source / "fetch.sh"
  job.write_text("#!/bin/sh\nexit 0\n")
  monkeypatch.setattr(runner, "DATA_DIR", data_dir)
  monkeypatch.setattr(runner, "_mint_app_token", lambda app_id: "app-token")
  monkeypatch.setattr(
    runner, "_app_is_live", lambda app_id, token=None: True,
  )
  monkeypatch.setattr(
    runner,
    "_job_context",
    lambda app_id, token: {"source_dir": str(reflection_source)},
  )
  monkeypatch.setattr(runner.os, "getsid", lambda _pid: os.getpid())
  calls = []
  monkeypatch.setattr(
    runner.subprocess,
    "Popen",
    lambda *args, **kwargs: calls.append((args, kwargs)),
  )
  monkeypatch.setattr(runner.sys, "argv", [
    "app-job-runner.py", "56", str(job),
  ])

  assert runner.run() == 4
  assert calls == []


def test_wrapper_rejects_job_context_without_exact_app_identity(
  tmp_path, monkeypatch,
):
  runner = _load_runner()
  source = tmp_path / "data" / "apps" / "memory"
  source.mkdir(parents=True)
  job = source / "fetch.sh"
  job.write_text("#!/bin/sh\nexit 0\n")
  monkeypatch.setattr(runner, "DATA_DIR", tmp_path / "data")
  monkeypatch.setattr(runner, "_mint_app_token", lambda app_id: "app-token")
  monkeypatch.setattr(
    runner, "_app_is_live", lambda app_id, token=None: True,
  )
  monkeypatch.setattr(runner, "_job_context", lambda app_id, token: {})
  monkeypatch.setattr(runner.os, "getsid", lambda _pid: os.getpid())
  calls = []
  monkeypatch.setattr(
    runner.subprocess,
    "Popen",
    lambda *args, **kwargs: calls.append((args, kwargs)),
  )
  monkeypatch.setattr(runner.sys, "argv", [
    "app-job-runner.py", "56", str(job),
  ])

  assert runner.run() == 4
  assert calls == []


def _db_app(db, name):
  app = models.App(
    slug=name,
    source_dir=f"/tmp/mobius-tests/{name}",
    name=name, description="", jsx_source="export default () => null",
  )
  db.add(app)
  db.commit()
  db.refresh(app)
  return app


def _token(client, owner_token, app_id):
  response = client.post(
    "/api/auth/app-token",
    json={"app_id": app_id},
    headers={"Authorization": f"Bearer {owner_token}"},
  )
  assert response.status_code == 200, response.text
  return response.json()["token"]


def test_job_context_is_nonsecret_and_self_scoped(client, owner_token, db):
  own = _db_app(db, "memory")
  other = _db_app(db, "other")
  token = _token(client, owner_token, own.id)
  headers = {"Authorization": f"Bearer {token}"}

  response = client.get(f"/api/apps/{own.id}/job-context", headers=headers)

  assert response.status_code == 200, response.text
  body = response.json()
  assert body["app_id"] == own.id
  assert body["source_dir"] == own.source_dir
  serialized = json.dumps(body).lower()
  assert "token" not in serialized
  assert "credential" not in serialized
  assert client.get(
    f"/api/apps/{other.id}/job-context", headers=headers,
  ).status_code == 403


def test_job_token_is_app_scoped_and_expires_within_two_hours(
  client, owner_token, db,
):
  app = _db_app(db, "memory")

  response = client.post(
    "/api/auth/app-job-token",
    json={"app_id": app.id},
    headers={"Authorization": f"Bearer {owner_token}"},
  )

  assert response.status_code == 200, response.text
  claims = jwt.decode(
    response.json()["token"],
    options={"verify_signature": False},
    algorithms=["HS256"],
  )
  assert claims["scope"] == "app"
  assert claims["app_id"] == app.id
  assert 0 < claims["exp"] - time.time() <= 2 * 60 * 60 + 5


def test_job_executes_accepted_script_and_siblings_even_when_draft_job_is_deleted(tmp_path, monkeypatch):
  runner = _load_runner()
  data = tmp_path / "data"
  source = data / "apps" / "memory"
  source.mkdir(parents=True)
  job = source / "fetch.sh"
  job.write_text('#!/bin/sh\ncat sibling.txt > "$APP_JOB_STATE_DIR/result"\n')
  job.chmod(0o755)
  (source / "sibling.txt").write_text("accepted sibling")
  context = _accepted_context(source)
  job.unlink()
  (source / "sibling.txt").write_text("unapplied sibling")
  monkeypatch.setattr(runner, "DATA_DIR", data)
  monkeypatch.setattr(runner, "_mint_app_token", lambda *_: "app-token")
  monkeypatch.setattr(runner, "_app_is_live", lambda *_: True)
  monkeypatch.setattr(runner, "_job_context", lambda *_: context)
  monkeypatch.setattr(runner.os, "getsid", lambda _: os.getpid())
  monkeypatch.setattr(runner.sys, "argv", ["app-job-runner.py", "57", str(job)])
  assert runner.run() == 0
  assert (data / "apps" / "57" / "job-state" / "result").read_text() == "accepted sibling"


def test_missing_runtime_context_never_executes_editable_source(tmp_path, monkeypatch):
  runner = _load_runner()
  source = tmp_path / "apps" / "draft"
  source.mkdir(parents=True)
  job = source / "job.sh"
  job.write_text("unapplied script")
  monkeypatch.setattr(runner, "DATA_DIR", tmp_path)
  context = {"source_dir": str(source)}
  assert runner._runtime_job(7, job, context) is None
  assert runner._runtime_job(7, job, {**context, "runtime_dir": None}) is None


def _finished_job_runner(tmp_path, monkeypatch, *, exit_code):
  runner = _load_runner()
  data_dir = tmp_path / "data"
  source = data_dir / "apps" / "memory"
  source.mkdir(parents=True)
  job = source / "fetch.sh"
  job.write_text("#!/bin/sh\nexit 0\n")
  job.chmod(0o755)
  monkeypatch.setattr(runner, "DATA_DIR", data_dir)
  monkeypatch.setattr(runner, "SUPERVISOR_LOG", data_dir / "cron-logs" / "app-jobs.log")
  monkeypatch.setattr(runner, "_mint_app_token", lambda _app_id: "app-token")
  monkeypatch.setattr(runner, "_app_is_live", lambda *_args: True)
  monkeypatch.setattr(
    runner, "_job_context", lambda *_args: _accepted_context(source),
  )
  monkeypatch.setattr(runner.os, "getsid", lambda _pid: os.getpid())
  monkeypatch.setattr(
    runner.subprocess, "Popen",
    lambda *_args, **_kwargs: types.SimpleNamespace(wait=lambda: exit_code),
  )
  monkeypatch.setattr(runner.sys, "argv", ["app-job-runner.py", "57", str(job)])
  return runner, data_dir


def test_finished_job_releases_background_file_cache(
  tmp_path, monkeypatch, background_cache_advice,
):
  """A job's git/tool reads must not stay billable memory after it exits."""
  runner, data_dir = _finished_job_runner(tmp_path, monkeypatch, exit_code=3)

  assert runner.run() == 3
  assert background_cache_advice == [data_dir]


def test_cache_advice_failure_never_changes_the_job_outcome(tmp_path, monkeypatch):
  import app.file_cache as file_cache
  runner, data_dir = _finished_job_runner(tmp_path, monkeypatch, exit_code=0)

  def unavailable(_data_dir):
    raise OSError("advice unavailable")

  monkeypatch.setattr(file_cache, "reclaim_background_work_cache", unavailable)

  assert runner.run() == 0
  log = (data_dir / "cron-logs" / "app-jobs.log").read_text()
  assert "file cache advice failed" in log


@pytest.mark.parametrize("configured", [
  "https://companion.example", "https://companion.example/",
  "http://localhost:5173/",
])
def test_job_context_uses_configured_public_origin_not_request_host(
  client, owner_token, db, monkeypatch, configured,
):
  own = _db_app(db, "configured-origin")
  token = _token(client, owner_token, own.id)
  monkeypatch.setattr(get_settings(), "frontend_origin", configured)
  response = client.get(f"/api/apps/{own.id}/job-context", headers={
    "Authorization": f"Bearer {token}",
    "Host": "untrusted.example",
    "X-Forwarded-Host": "untrusted.example",
    "X-Forwarded-Proto": "https",
  })
  assert response.status_code == 200, response.text
  assert response.json()["public_origin"] == configured.rstrip("/")
  assert "untrusted.example" not in json.dumps(response.json())


def test_jobs_wait_while_storage_is_critical(tmp_path, monkeypatch):
  """A job started on a critical volume would only be stopped again by the
  storage guard within a second, so it is skipped until its next schedule."""
  runner = _load_runner()
  data_dir = tmp_path / "data"
  source = data_dir / "apps" / "memory"
  source.mkdir(parents=True)
  job = source / "memory-job.sh"
  job.write_text("#!/bin/sh\nexit 0\n")
  job.chmod(0o755)
  monkeypatch.setattr(runner, "DATA_DIR", data_dir)
  monkeypatch.setattr(runner, "_mint_app_token", lambda app_id: "app-token")
  monkeypatch.setattr(runner, "_app_is_live", lambda app_id, token=None: True)
  monkeypatch.setattr(runner.os, "getsid", lambda _pid: os.getpid())
  checked = []
  # The runner imports it only once a job is really starting.
  monkeypatch.setattr(
    resource_pressure, "disk_is_critical",
    lambda path: checked.append(path) or True,
  )
  monkeypatch.setattr(
    runner, "_job_context",
    lambda *_args: pytest.fail("a skipped job must not fetch its context"),
  )
  monkeypatch.setattr(
    runner.subprocess, "Popen",
    lambda *_args, **_kwargs: pytest.fail("a skipped job must not launch"),
  )
  monkeypatch.setattr(runner.sys, "argv", ["app-job-runner.py", "57", str(job)])

  assert runner.run() == 4
  assert checked == [data_dir]


def test_storage_counts_as_critical_only_below_the_critical_line():
  from types import SimpleNamespace

  from app.resource_pressure import disk_is_critical

  def volume(free):
    total = 8 * 1024 ** 3
    return lambda _path: SimpleNamespace(total=total, used=total - free, free=free)

  assert disk_is_critical("/data", disk_usage=volume(300 * 1024 ** 2)) is True
  assert disk_is_critical("/data", disk_usage=volume(600 * 1024 ** 2)) is False
  assert disk_is_critical("/data", disk_usage=volume(4 * 1024 ** 3)) is False


def test_schedule_restored_after_its_occurrence_does_not_claim_yesterdays_claim(
  wall_clock_gate,
):
  """Removed at 09:00, restored at 09:20: the old claim is not an activation."""
  wall_clock_gate.seed("2026-12-07")  # yesterday's run, kept by the removal
  restored = _utc(2026, 12, 8, 8, 20)  # 09:20 Berlin
  runner_activation = _load_activation()
  runner_activation.clear_activation(wall_clock_gate.schedule_dir)  # the removal
  runner_activation.ensure_activation(
    wall_clock_gate.schedule_dir, "fetch.sh", "Europe/Berlin", "0 9 * * *",
    restored,
  )

  assert wall_clock_gate(restored) is False
  assert wall_clock_gate.state()["local_date"] == "2026-12-08"
  # Tomorrow's own occurrence is after the activation.
  assert wall_clock_gate(_utc(2026, 12, 9, 8, 20)) is True


def test_schedule_ticking_before_a_covered_occurrence_catches_up_without_a_claim(
  wall_clock_gate,
):
  """Active at 08:59 with no claim yet; a restart covers 09:00."""
  _load_activation().ensure_activation(
    wall_clock_gate.schedule_dir, "fetch.sh", "Europe/Berlin", "0 9 * * *",
    _utc(2026, 12, 8, 7, 0),
  )

  assert wall_clock_gate(_utc(2026, 12, 8, 8, 20)) is True
  assert wall_clock_gate(_utc(2026, 12, 8, 8, 21)) is False


def test_a_claim_without_an_activation_is_not_proof_the_schedule_was_active(
  wall_clock_gate,
):
  """The claim outlives a deletion; only an activation says it was running."""
  wall_clock_gate.seed("2026-12-07")
  _load_activation().clear_activation(wall_clock_gate.schedule_dir)

  assert wall_clock_gate(_utc(2026, 12, 8, 8, 20)) is False


def test_gate_records_the_activation_of_a_schedule_it_meets_without_one(
  wall_clock_gate,
):
  assert wall_clock_gate(_utc(2026, 12, 8, 8, 0)) is True

  recorded = _load_activation().activation(
    wall_clock_gate.schedule_dir, "fetch.sh", "Europe/Berlin", "0 9 * * *",
  )
  assert recorded == _utc(2026, 12, 8, 8, 0)


def test_a_new_job_for_the_same_zone_and_time_does_not_inherit_the_activation(
  wall_clock_gate,
):
  """Scripts switched at 09:20 keeping the zone and expression."""
  _load_activation().ensure_activation(
    wall_clock_gate.schedule_dir, "old.sh", "Europe/Berlin", "0 9 * * *",
    _utc(2026, 12, 8, 7, 0),
  )

  # The gate's job is fetch.sh: no activation for it, so 09:00 is settled.
  assert wall_clock_gate(_utc(2026, 12, 8, 8, 20)) is False


def _load_activation():
  from app import cron_activation
  return cron_activation
