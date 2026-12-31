import json
import logging
import sys
import time
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app import boot_timing, platform_boot
from app.boot_timing import BootStopwatch, boot_timings_path, summary_line
from app.startup import DatabaseBootResult, StartupContext, StartupTask, run_startup_tasks


def _stopwatch_with_clock(monkeypatch, ticks, **kwargs):
  clock = iter(ticks)
  # Replace the module's reference only: patching time.monotonic itself would
  # also feed this iterator to pytest and asyncio.
  monkeypatch.setattr(
    boot_timing, "time", SimpleNamespace(monotonic=lambda: next(clock), time=time.time),
  )
  return BootStopwatch(**kwargs)


def test_laps_partition_the_boot_so_no_second_is_counted_twice(monkeypatch):
  watch = _stopwatch_with_clock(monkeypatch, [100.0, 101.5, 104.0, 104.25])

  assert watch.lap("prepare") == 1.5  # the caller can act on the step's length
  watch.lap("migrate")
  watch.lap("serve")

  assert watch.laps == [("prepare", 1.5), ("migrate", 2.5), ("serve", 0.25)]
  assert watch.total_seconds == sum(seconds for _name, seconds in watch.laps)


def test_finish_writes_one_bounded_line_and_logs_the_slowest_steps(
  tmp_path, monkeypatch, caplog,
):
  watch = _stopwatch_with_clock(
    monkeypatch, [0.0, 1.0, 9.0, 10.0], process_age_seconds=2.0,
  )
  for name in ("fast", "slow", "medium"):
    watch.lap(name)

  with caplog.at_level(logging.INFO, logger="app.boot_timing"):
    record = watch.finish(tmp_path, boot_id="boot-1", outcome="ready")

  lines = boot_timings_path(tmp_path).read_text().splitlines()
  assert [json.loads(line) for line in lines] == [record]
  assert record["total_seconds"] == 10.0
  assert record["steps"] == [["fast", 1.0], ["slow", 8.0], ["medium", 1.0]]
  assert "outcome=ready total=10.0s" in caplog.text
  assert caplog.text.index("slow 8.0s") < caplog.text.index("fast 1.0s")


def test_ring_of_boot_timings_stays_bounded(tmp_path, monkeypatch):
  monkeypatch.setattr(boot_timing, "_TIMINGS_HIGH_WATER", 4)
  monkeypatch.setattr(boot_timing, "_TIMINGS_TRIM_TARGET", 2)

  for number in range(9):
    BootStopwatch().finish(tmp_path, boot_id=f"boot-{number}", outcome="ready")

  kept = boot_timing.read_jsonl_records(boot_timings_path(tmp_path))
  assert [record["boot_id"] for record in kept] == ["boot-6", "boot-7", "boot-8"]


def test_a_failing_stopwatch_never_fails_the_boot(tmp_path, monkeypatch, caplog):
  blocker = tmp_path / "not-a-directory"
  blocker.write_text("x")
  watch = BootStopwatch()

  assert watch.finish(blocker, boot_id="boot-1", outcome="ready")["boot_id"] == "boot-1"

  monkeypatch.setattr(
    BootStopwatch, "record", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("x")),
  )
  with caplog.at_level(logging.WARNING, logger="app.boot_timing"):
    assert watch.finish(tmp_path, boot_id="boot-1", outcome="ready") is None
  assert "boot timing could not be recorded" in caplog.text


def test_degraded_boot_records_its_outcome_and_swallowed_task_failures(tmp_path):
  record = BootStopwatch().finish(
    tmp_path, boot_id="boot-1", outcome="degraded", failed_tasks=["initialize push"],
  )

  assert record["outcome"] == "degraded"
  assert record["failed_tasks"] == ["initialize push"]


def test_boot_checks_are_dated_from_this_boots_platform_boot_records(
  tmp_path, monkeypatch,
):
  now = time.time()

  def at(seconds_ago):
    return datetime.fromtimestamp(now - seconds_ago, UTC).isoformat(timespec="seconds")

  log = tmp_path / "platform-boot.jsonl"
  log.write_text("\n".join(json.dumps(record) for record in (
    {"at": at(500), "boot_id": "earlier-boot", "command": "guard"},
    {"at": at(30), "boot_id": "this-boot", "command": "activate"},
    {"at": at(25), "boot_id": "this-boot", "command": "admit"},
  )) + "\n")
  monkeypatch.setattr(platform_boot, "BOOT_LOG", log)

  process_started_at = time.time() - 20.0
  seconds = boot_timing.boot_checks_seconds_before_process("this-boot", process_started_at)

  # Checks began 30 s ago; the process began 20 s ago: they ran for about 10 s.
  assert seconds == pytest.approx(10.0, abs=1.5)
  assert boot_timing.boot_checks_seconds_before_process(
    "unknown-boot", process_started_at,
  ) is None
  assert boot_timing.boot_checks_seconds_before_process("this-boot", None) is None

  # The record is written at the end of the boot: a long lifespan must not be
  # counted as checks that ran before the process.
  stopwatch = boot_timing.BootStopwatch(process_age_seconds=20.0)
  later = time.time() + 100.0
  monkeypatch.setattr(boot_timing.time, "time", lambda: later)
  record = stopwatch.record(boot_id="this-boot", outcome="ready")
  assert record["boot_checks_seconds"] == pytest.approx(10.0, abs=1.5)


def test_summary_line_names_the_total_and_the_slowest_steps_first():
  record = {
    "outcome": "ready", "total_seconds": 12.0, "process_age_seconds": 1.2,
    "boot_checks_seconds": 7.0,
    "steps": [["a", 1.0], ["b", 6.0], ["c", 3.0]],
  }

  line = summary_line(record)

  assert "total=12.0s" in line and "boot_checks_before_process=7.0s" in line
  assert line.endswith("slowest: b 6.0s; c 3.0s; a 1.0s")


@pytest.mark.asyncio
async def test_every_startup_task_is_timed_by_name_even_when_it_fails():
  def fails(_context):
    raise RuntimeError("optional unavailable")

  async def settles(_context):
    return None

  context = StartupContext(
    app=SimpleNamespace(state=SimpleNamespace()),
    settings=SimpleNamespace(data_dir="/tmp"),
    boot_id="test-boot",
    init_db=DatabaseBootResult,
    install_pm_commit_launcher=lambda _source, _target: False,
    assert_provider_defaults=lambda _names: None,
    logger=logging.getLogger("test.startup"),
  )

  await run_startup_tasks(context, (
    StartupTask("optional repair", fails),
    StartupTask("settling repair", settles),
  ))

  assert [name for name, _seconds in context.stopwatch.laps] == [
    "optional repair", "settling repair",
  ]


def _inert_lifespan(monkeypatch, *, boot: DatabaseBootResult):
  """The real lifespan with startup work and supervisors replaced by stubs."""
  from unittest.mock import AsyncMock

  from app import main, startup

  supervisors = SimpleNamespace(
    start_process_services=AsyncMock(), start_database_services=AsyncMock(),
    reclaim_boot_file_cache=lambda: None, stop=AsyncMock(),
  )
  monkeypatch.setattr("app.helper_hosts.end_orphaned_hosts", lambda: None)
  monkeypatch.setattr(startup, "run_startup_plan", AsyncMock(return_value=boot))
  monkeypatch.setattr(startup, "_capture_platform_activation_snapshot", lambda _context: None)
  monkeypatch.setattr(main, "_set_database_boot_state", lambda _: None)
  monkeypatch.setattr("app.database.open_wal_anchor", lambda: True)
  monkeypatch.setattr("app.runtime_supervisors.RuntimeSupervisors", lambda **_: supervisors)
  monkeypatch.setattr("app.saved_secure_inputs.recover_interrupted", AsyncMock())
  monkeypatch.setattr("app.public_app_transport.close_public_fetch_clients", AsyncMock())
  monkeypatch.setattr("app.saved_secure_inputs.shutdown", AsyncMock())
  monkeypatch.setattr("app.helper_hosts.MANAGER.close_all", AsyncMock())
  monkeypatch.setattr(main.activity, "flush_request_errors", lambda: None)
  return main


@pytest.mark.asyncio
async def test_a_ready_boot_leaves_one_timing_line_covering_each_lifespan_phase(
  tmp_path, monkeypatch,
):
  main = _inert_lifespan(monkeypatch, boot=DatabaseBootResult())
  monkeypatch.setattr(main.settings, "data_dir", str(tmp_path))
  app = SimpleNamespace(state=SimpleNamespace())

  async with main.lifespan(app):
    assert app.state.runtime_supervisors is not None

  # Readiness must not consult supervisors that have stopped.
  assert app.state.runtime_supervisors is None
  (record,) = boot_timing.read_jsonl_records(boot_timings_path(tmp_path))
  assert record["outcome"] == "ready"
  assert [name for name, _seconds in record["steps"]] == [
    "prepare process", "open database anchor", "start process services",
    "start database services", "recover interrupted secure inputs",
    "record ready boot snapshot",
  ]


@pytest.mark.asyncio
async def test_a_degraded_boot_still_records_how_far_it_got(tmp_path, monkeypatch):
  main = _inert_lifespan(
    monkeypatch, boot=DatabaseBootResult(failure_reason="synthetic degraded boot"),
  )
  monkeypatch.setattr(main.settings, "data_dir", str(tmp_path))

  async with main.lifespan(SimpleNamespace(state=SimpleNamespace())):
    pass

  (record,) = boot_timing.read_jsonl_records(boot_timings_path(tmp_path))
  assert record["outcome"] == "degraded"
  assert record["steps"][-1][0] == "start process services"


@pytest.mark.asyncio
async def test_the_server_takes_shorter_thread_turns_than_python_does(tmp_path, monkeypatch):
  main = _inert_lifespan(monkeypatch, boot=DatabaseBootResult())
  monkeypatch.setattr(main.settings, "data_dir", str(tmp_path))

  async with main.lifespan(SimpleNamespace(state=SimpleNamespace())):
    assert sys.getswitchinterval() == pytest.approx(0.001)
