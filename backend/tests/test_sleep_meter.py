"""The meter's state machine, its one look per tick, and the owner-only routes."""

import asyncio
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app import instance_idle, platform_auto_update, sleep_history, sleep_meter, sleep_signals
from app.broadcast import get_system_broadcast
from app.sleep_meter import MIN_GAP_BETWEEN_LOOKS, SleepMeter
from app.sleep_signals import CrontabCache
from app.sleep_status import IDLE_BEFORE_SLEEP, DueItem, SleepSignals

STARTED = datetime(2026, 12, 8, 6, 0, tzinfo=UTC)
QUIET_FOR_LONG = STARTED + IDLE_BEFORE_SLEEP + timedelta(minutes=1)


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
  monkeypatch.setattr(
    sleep_meter, "get_settings", lambda: SimpleNamespace(data_dir=str(tmp_path)),
  )
  return tmp_path


def lines(data_dir) -> list[dict]:
  return sleep_history.read_transitions(data_dir)


def states(data_dir) -> list[tuple[bool, bool]]:
  return [(r["could_sleep"], r["could_sleep_ignoring_schedules"]) for r in lines(data_dir)]


def busy(*reasons: str) -> SleepSignals:
  return SleepSignals(work_busy=reasons)


# --- transitions only ---

def test_a_line_is_written_only_when_a_verdict_changes(data_dir):
  meter = SleepMeter(STARTED)

  meter.observe(SleepSignals(), STARTED + timedelta(minutes=1))  # just started: not idle yet
  meter.observe(SleepSignals(), STARTED + timedelta(minutes=2))  # same state: nothing written
  meter.observe(SleepSignals(), QUIET_FOR_LONG)  # idle long enough: could sleep
  meter.observe(SleepSignals(), QUIET_FOR_LONG + timedelta(minutes=1))
  meter.observe(SleepSignals(), QUIET_FOR_LONG + timedelta(minutes=2))
  meter.observe(busy("agent turn"), QUIET_FOR_LONG + timedelta(minutes=3))
  meter.observe(busy("agent turn"), QUIET_FOR_LONG + timedelta(minutes=4))

  assert states(data_dir) == [(False, False), (True, True), (False, False)]
  assert lines(data_dir)[1]["reasons"] == []
  assert lines(data_dir)[2]["reasons"] == ["agent turn"]


def test_the_first_line_of_a_recording_is_written_even_when_nothing_could_sleep(data_dir):
  SleepMeter(STARTED).observe(busy("build"), STARTED + timedelta(minutes=1))

  assert states(data_dir) == [(False, False)]


def test_a_scheduled_job_alone_flips_the_strict_verdict_and_is_recorded(data_dir):
  meter = SleepMeter(STARTED)
  meter.observe(SleepSignals(), QUIET_FOR_LONG)
  job = SleepSignals(schedule_busy=("app job",))

  meter.observe(job, QUIET_FOR_LONG + timedelta(minutes=1))

  assert states(data_dir) == [(True, True), (False, True)]
  assert lines(data_dir)[-1]["reasons"] == ["app job"]
  assert lines(data_dir)[-1]["reasons_ignoring_schedules"] == []


def test_a_restarted_process_closes_a_stretch_the_last_one_left_open(data_dir):
  first = SleepMeter(STARTED)
  first.observe(SleepSignals(), QUIET_FOR_LONG)
  assert states(data_dir) == [(True, True)]

  second = SleepMeter(QUIET_FOR_LONG + timedelta(hours=1))  # a new process
  second.observe(SleepSignals(), QUIET_FOR_LONG + timedelta(hours=1, minutes=1))

  assert states(data_dir)[-1] == (False, False)


def test_a_restarted_process_in_the_same_state_writes_nothing(data_dir):
  SleepMeter(STARTED).observe(busy("agent turn"), STARTED + timedelta(minutes=1))
  before = lines(data_dir)

  SleepMeter(STARTED + timedelta(hours=2)).observe(
    busy("agent turn"), STARTED + timedelta(hours=2, minutes=1),
  )

  assert lines(data_dir) == before


def test_a_failed_write_is_retried_at_the_next_look_not_forgotten(data_dir, monkeypatch):
  meter = SleepMeter(STARTED)
  real = sleep_history.record_transition
  monkeypatch.setattr(sleep_history, "record_transition", lambda *_args: False)
  meter.observe(busy("build"), STARTED + timedelta(minutes=1))
  assert lines(data_dir) == []

  monkeypatch.setattr(sleep_history, "record_transition", real)
  meter.observe(busy("build"), STARTED + timedelta(minutes=2))

  assert states(data_dir) == [(False, False)]


def test_a_preview_judges_without_recording_or_moving_the_clock(data_dir):
  meter = SleepMeter(STARTED)

  verdict = meter.preview(busy("agent turn"), STARTED + timedelta(minutes=5))
  quiet = meter.preview(SleepSignals(), QUIET_FOR_LONG)

  assert not verdict.could_sleep
  assert quiet.could_sleep  # the preview's busy look did not restart the clock
  assert lines(data_dir) == [] and meter.looked_at is None


def test_the_idle_clock_counts_from_the_last_busy_look(data_dir):
  meter = SleepMeter(STARTED)
  meter.observe(busy("agent turn"), QUIET_FOR_LONG)

  verdict = meter.observe(SleepSignals(), QUIET_FOR_LONG + timedelta(minutes=29))
  enough = meter.observe(SleepSignals(), QUIET_FOR_LONG + IDLE_BEFORE_SLEEP)

  assert not verdict.could_sleep
  assert verdict.idle_since == QUIET_FOR_LONG
  assert enough.could_sleep


# --- one look per tick ---

def test_a_look_is_due_only_once_the_minimum_gap_has_passed(data_dir):
  meter = SleepMeter(STARTED)
  assert meter.due_for_look(STARTED)

  meter.observe(SleepSignals(), STARTED)

  assert not meter.due_for_look(STARTED + MIN_GAP_BETWEEN_LOOKS - timedelta(seconds=1))
  assert meter.due_for_look(STARTED + MIN_GAP_BETWEEN_LOOKS)


@pytest.mark.asyncio
async def test_the_tick_hook_never_raises_into_the_loop_that_calls_it(monkeypatch, caplog):
  def broken(*_args):
    raise RuntimeError("the meter broke")

  monkeypatch.setattr(sleep_meter, "_meter", SleepMeter(STARTED))
  monkeypatch.setattr(sleep_meter, "collect_signals", broken)

  await sleep_meter.observe_sleep_state()

  assert "sleep meter look failed" in caplog.text


async def wait_until_idle(lane) -> None:
  for _ in range(200):
    if not lane.busy():
      return
    await asyncio.sleep(0.01)
  raise AssertionError("the worker never finished")


@pytest.mark.asyncio
async def test_a_timed_out_collector_cannot_overwrite_a_newer_sample(data_dir, monkeypatch, caplog):
  meter = SleepMeter(STARTED)
  release = threading.Event()

  def hangs(*_args):
    release.wait(timeout=3)
    return busy("old agent turn")

  monkeypatch.setattr(sleep_meter, "_meter", meter)
  monkeypatch.setattr(sleep_meter, "collect_signals", hangs)
  monkeypatch.setattr(sleep_meter, "LOOK_TIMEOUT_SECS", 0.05)
  try:
    await asyncio.wait_for(sleep_meter.observe_sleep_state(), timeout=0.5)
    assert "sleep meter look failed" in caplog.text
    newer = datetime.now(UTC) + timedelta(seconds=1)
    meter.observe(SleepSignals(), newer)
    expected_history = sleep_history.read_transitions(data_dir)
  finally:
    release.set()
  await wait_until_idle(sleep_meter._collection)
  assert meter.looked_at == newer
  assert sleep_history.read_transitions(data_dir) == expected_history


@pytest.mark.asyncio
async def test_a_stalled_collector_keeps_its_slot_until_its_worker_exits(data_dir, monkeypatch):
  """One collection at a time, shared by the periodic look and the owner's status read;
  neither the sweep's timeout nor a new tick frees the slot, and the shared thread pool is
  never touched, so unrelated work (the chat-wait sweep) still gets a worker."""
  loop = asyncio.get_running_loop()
  shared_pool = ThreadPoolExecutor(max_workers=2)
  loop.set_default_executor(shared_pool)
  release = threading.Event()
  entered = []

  def stalls(*_args):
    entered.append(1)
    release.wait(timeout=5)
    return SleepSignals()

  monkeypatch.setattr(sleep_meter, "_meter", SleepMeter(STARTED))
  monkeypatch.setattr(sleep_meter, "capture_live_state", lambda: None)
  monkeypatch.setattr(sleep_meter, "collect_signals", stalls)
  monkeypatch.setattr(sleep_meter, "LOOK_TIMEOUT_SECS", 0.05)
  monkeypatch.setattr(sleep_meter, "MIN_GAP_BETWEEN_LOOKS", timedelta(0))
  try:
    for _ in range(3):
      await asyncio.wait_for(sleep_meter.observe_sleep_state(), timeout=1)
      await asyncio.sleep(0.01)
    with pytest.raises(sleep_meter.LookUnavailable):
      await asyncio.wait_for(sleep_meter.current_status(), timeout=1)
    # The shared pool still has both workers for the work the sweep actually owns.
    assert await asyncio.wait_for(asyncio.to_thread(lambda: "ran"), timeout=1) == "ran"
    assert len(entered) == 1 and sleep_meter._collection.busy()
  finally:
    release.set()
    await wait_until_idle(sleep_meter._collection)
    shared_pool.shutdown(wait=True)
  await sleep_meter.observe_sleep_state()  # the slot is free again, so the next look runs
  assert len(entered) == 2


@pytest.mark.asyncio
async def test_stalled_history_reads_keep_their_worker_and_never_take_the_shared_pool(data_dir, monkeypatch):
  loop = asyncio.get_running_loop()
  shared_pool = ThreadPoolExecutor(max_workers=2)
  loop.set_default_executor(shared_pool)
  release = threading.Event()
  entered = []

  def stalls(*_args):
    entered.append(1)
    release.wait(timeout=5)
    return []

  monkeypatch.setattr(sleep_history, "read_transitions", stalls)
  monkeypatch.setattr(sleep_meter, "LOOK_TIMEOUT_SECS", 0.05)
  try:
    for _ in range(3):  # the first times out; the others are refused, not queued
      with pytest.raises(sleep_meter.LookUnavailable):
        await asyncio.wait_for(sleep_meter.history(7, "UTC"), timeout=1)
    assert await asyncio.wait_for(asyncio.to_thread(lambda: "ran"), timeout=1) == "ran"
    assert entered == [1]
  finally:
    release.set()
    await wait_until_idle(sleep_meter._history_reads)
    shared_pool.shutdown(wait=True)
  monkeypatch.undo()
  assert (await sleep_meter.history(7, "UTC"))["days"] is not None


@pytest.mark.asyncio
async def test_reading_the_history_never_costs_the_recorder_a_transition(data_dir, monkeypatch):
  """A history GET in flight must not make the recorder skip a write: a change that
  reverts before the next writable tick would otherwise vanish from the report."""
  meter = SleepMeter(datetime.now(UTC) - timedelta(hours=2))
  release = threading.Event()
  entered = threading.Event()
  due_soon = iter([False, True, False])  # quiet, work due within the horizon, quiet again

  def signals(_live, now, _since):
    if next(due_soon):
      return SleepSignals(work_due=(DueItem("chat wait", now + timedelta(minutes=5), "x"),))
    return SleepSignals()

  def stalled_read(*_args):
    entered.set()
    release.wait(timeout=5)
    return []

  monkeypatch.setattr(sleep_meter, "_meter", meter)
  monkeypatch.setattr(sleep_meter, "capture_live_state", lambda: None)
  monkeypatch.setattr(sleep_meter, "collect_signals", signals)
  monkeypatch.setattr(sleep_meter, "MIN_GAP_BETWEEN_LOOKS", timedelta(0))
  real_read = sleep_history.read_transitions
  await sleep_meter.observe_sleep_state()  # quiet: could sleep
  monkeypatch.setattr(sleep_history, "read_transitions", stalled_read)
  reader = asyncio.create_task(sleep_meter.history(7, "UTC"))
  try:
    await asyncio.wait_for(asyncio.to_thread(entered.wait, 2), timeout=3)
    await asyncio.sleep(0.01)
    await sleep_meter.observe_sleep_state()  # work due: cannot sleep
    await asyncio.sleep(0.01)
    await sleep_meter.observe_sleep_state()  # quiet again: could sleep
  finally:
    release.set()
    await reader
  monkeypatch.setattr(sleep_history, "read_transitions", real_read)

  assert states(data_dir) == [(True, True), (False, False), (True, True)]


@pytest.mark.asyncio
@pytest.mark.parametrize("stalled", ["read", "append"])
async def test_stalled_history_storage_cannot_hold_the_sweep_or_queue_more_writes(
  data_dir, monkeypatch, stalled,
):
  meter = SleepMeter(STARTED)
  release = threading.Event()
  entered = []
  real = {"read": sleep_history.last_recorded_state, "append": sleep_history.record_transition}

  def stall(name):
    def call(*args, **kwargs):
      if name == stalled:
        entered.append(name)
        release.wait(timeout=5)
      return real[name](*args, **kwargs)
    return call

  monkeypatch.setattr(sleep_meter, "_meter", meter)
  monkeypatch.setattr(sleep_meter, "capture_live_state", lambda: None)
  monkeypatch.setattr(sleep_meter, "collect_signals", lambda *_args: busy("agent turn"))
  monkeypatch.setattr(sleep_meter, "LOOK_TIMEOUT_SECS", 0.1)
  monkeypatch.setattr(sleep_meter, "MIN_GAP_BETWEEN_LOOKS", timedelta(0))
  monkeypatch.setattr(sleep_history, "last_recorded_state", stall("read"))
  monkeypatch.setattr(sleep_history, "record_transition", stall("append"))
  loop = asyncio.get_running_loop()
  shared_pool = ThreadPoolExecutor(max_workers=2)
  loop.set_default_executor(shared_pool)
  try:
    for _ in range(3):
      await asyncio.wait_for(sleep_meter.observe_sleep_state(), timeout=1)
      await asyncio.sleep(0.01)
    # The stalled write sits on the meter's own worker: the shared pool is untouched.
    assert await asyncio.wait_for(asyncio.to_thread(lambda: "ran"), timeout=1) == "ran"
    # The owner's live status never waits on the recorder either.
    await asyncio.wait_for(asyncio.to_thread(meter.preview, SleepSignals(), datetime.now(UTC)), timeout=1)
    assert entered == [stalled]  # one write in flight; later sweeps skipped, none queued
  finally:
    release.set()
  for _ in range(100):
    if lines(data_dir):
      break
    await asyncio.sleep(0.02)
  shared_pool.shutdown(wait=True)
  assert states(data_dir) == [(False, False)]


@pytest.mark.asyncio
async def test_a_second_tick_inside_the_minimum_gap_does_not_look_again(data_dir, monkeypatch):
  meter = SleepMeter(datetime.now(UTC) - timedelta(hours=1))
  monkeypatch.setattr(sleep_meter, "_meter", meter)
  looks = []
  monkeypatch.setattr(
    sleep_meter, "collect_signals", lambda live, now, since: looks.append(now) or SleepSignals(),
  )
  monkeypatch.setattr(sleep_meter, "capture_live_state", lambda: None)

  await sleep_meter.observe_sleep_state()
  await sleep_meter.observe_sleep_state()

  assert len(looks) == 1


# --- the routes ---

@pytest.fixture
def quiet_instance(tmp_path, monkeypatch):
  """The routes read a real process; pin everything outside the test's control."""
  monkeypatch.setattr(sleep_meter, "get_settings", lambda: SimpleNamespace(data_dir=str(tmp_path)))
  monkeypatch.setattr(sleep_meter, "_meter", SleepMeter(datetime.now(UTC) - timedelta(hours=2)))
  # An every-minute line is always due within the horizon, whatever the clock says.
  monkeypatch.setattr(sleep_signals, "_crontab", CrontabCache(lambda: "* * * * * python3 /app/scripts/app-job-runner.py --scheduled 4 /data/apps/tidy/job.sh\n"))
  monkeypatch.setattr(sleep_signals, "running_raw_cron_jobs", lambda: ())
  monkeypatch.setattr(platform_auto_update, "STATE_PATH", tmp_path / "auto-update.json")
  monkeypatch.setattr(instance_idle, "busy_reasons", lambda data_dir, *, live_chat_ids: ())
  return tmp_path


@pytest.mark.parametrize("path", ["/api/debug/sleep-status", "/api/debug/sleep-history"])
def test_the_sleep_routes_refuse_a_caller_who_is_not_the_owner(client, path):
  assert client.get(path).status_code == 401
  assert client.get(path, headers={"Authorization": "Bearer not-a-token"}).status_code == 401


def test_the_status_route_reports_the_verdict_what_blocks_it_and_what_is_due(
  client, auth, quiet_instance,
):
  response = client.get("/api/debug/sleep-status", headers=auth)

  assert response.status_code == 200
  body = response.json()
  assert body["could_sleep"] is False
  assert body["could_sleep_ignoring_schedules"] is True
  assert len(body["reasons"]) == 1
  assert body["reasons"][0].startswith("cron job due") and body["reasons"][0].endswith("tidy/job.sh")
  assert body["rules"] == {"idle_before_sleep_minutes": 30.0, "due_horizon_minutes": 10.0}
  assert body["next_due"]["kind"] == "cron job" and body["next_due"]["detail"] == "tidy/job.sh"
  assert set(body) >= {
    "now", "could_sleep_ignoring_schedules", "reasons", "idle_since", "idle_minutes",
    "due", "busy", "shell", "connect", "federation", "cron_jobs_running", "recording",
  }
  assert body["shell"]["visibility"] == "unknown"


def test_the_status_route_answers_503_while_an_earlier_reading_is_still_running(
  client, auth, quiet_instance,
):
  assert sleep_meter._collection._slot.acquire(blocking=False)
  try:
    response = client.get("/api/debug/sleep-status", headers=auth)
  finally:
    sleep_meter._collection._slot.release()

  assert response.status_code == 503
  assert client.get("/api/debug/sleep-status", headers=auth).status_code == 200


def test_the_status_route_counts_an_open_stream_as_a_blocking_connection(
  client, auth, quiet_instance,
):
  baseline = client.get("/api/debug/sleep-status", headers=auth).json()["shell"]["streams"]
  bus = get_system_broadcast()
  stream = bus.subscribe()
  try:
    body = client.get("/api/debug/sleep-status", headers=auth).json()
  finally:
    bus.unsubscribe(stream)

  assert f"open shell connections: {baseline + 1}" in body["reasons"]
  assert body["could_sleep"] is False and body["could_sleep_ignoring_schedules"] is False
  assert body["shell"]["streams"] == baseline + 1


def test_reading_the_status_never_writes_a_record_or_moves_the_clock(client, auth, quiet_instance):
  before = sleep_meter._meter.looked_at

  client.get("/api/debug/sleep-status", headers=auth)
  client.get("/api/debug/sleep-history", headers=auth)

  assert not sleep_history.transitions_path(quiet_instance).exists()
  assert sleep_meter._meter.looked_at == before is None


def test_the_history_route_sums_the_recorded_transitions_in_the_requested_zone(
  client, auth, quiet_instance,
):
  now = datetime.now(UTC)
  for at, strict in ((now - timedelta(hours=5), False), (now - timedelta(hours=4), True)):
    sleep_history.record_transition(quiet_instance, {
      "ts": at.timestamp(), "could_sleep": strict, "could_sleep_ignoring_schedules": strict,
    })

  response = client.get("/api/debug/sleep-history?days=3&tz=Europe/Berlin", headers=auth)

  assert response.status_code == 200
  body = response.json()
  assert body["timezone"] == "Europe/Berlin"
  assert body["totals"]["could_sleep"]["minutes"] == pytest.approx(240.0, abs=1.0)
  assert body["longest_stretches"]["could_sleep"][0]["ongoing"] is True
  json.dumps(body)


def test_the_history_route_refuses_an_unknown_zone_and_an_unreasonable_window(
  client, auth, quiet_instance,
):
  assert client.get("/api/debug/sleep-history?tz=Not/AZone", headers=auth).status_code == 422
  assert client.get("/api/debug/sleep-history?days=0", headers=auth).status_code == 422
  assert client.get("/api/debug/sleep-history?days=400", headers=auth).status_code == 422
  assert client.get("/api/debug/sleep-history", headers=auth).status_code == 200


def test_the_status_payload_is_plain_json_even_with_nothing_due(quiet_instance):
  signals = SleepSignals(work_due=(DueItem("chat wait", STARTED, "timer wait"),))

  verdict = SleepMeter(STARTED).preview(signals, STARTED)
  payload = sleep_meter.status_payload(signals, verdict, STARTED, None)

  assert json.loads(json.dumps(payload))["due"][0]["in_seconds"] == 0
  assert payload["recording"]["last_look_at"] is None


def test_restart_ignores_future_and_damaged_records_after_clock_rollback(data_dir):
  meter = SleepMeter(STARTED)
  meter.observe(SleepSignals(), QUIET_FOR_LONG)
  restart = QUIET_FOR_LONG + timedelta(hours=1)
  meter.observe(busy("build"), restart + timedelta(hours=1))
  sleep_history.record_transition(data_dir, {
    "ts": "broken", "could_sleep": True, "could_sleep_ignoring_schedules": True,
  })
  before = lines(data_dir)

  SleepMeter(restart).observe(busy("build"), restart)

  records = lines(data_dir)
  assert records[:-1] == before
  assert records[-1]["ts"] == restart.timestamp()
  summary = sleep_history.summarize(records, restart + timedelta(minutes=30), UTC, days=1)
  assert summary["totals"]["could_sleep"]["minutes"] == 60


def test_restart_uses_latest_time_not_last_append(data_dir):
  restart = QUIET_FOR_LONG + timedelta(hours=1)
  for when, idle in [(QUIET_FOR_LONG, True), (STARTED, False)]:
    sleep_history.record_transition(data_dir, {
      "ts": when.timestamp(), "could_sleep": idle, "could_sleep_ignoring_schedules": idle,
    })
  SleepMeter(restart).observe(busy("build"), restart)
  assert lines(data_dir)[-1]["ts"] == restart.timestamp()


def test_restart_closes_a_sleepable_stretch_after_a_broken_tail(data_dir):
  SleepMeter(STARTED).observe(SleepSignals(), QUIET_FOR_LONG)
  sleep_history.record_transition(data_dir, {"ts": "not a time"})
  restart = QUIET_FOR_LONG + timedelta(hours=1)
  SleepMeter(restart).observe(busy("build"), restart)
  summary = sleep_history.summarize(
    lines(data_dir), restart + timedelta(hours=1), UTC, days=1,
  )
  assert summary["totals"]["could_sleep"]["minutes"] == 60
  assert summary["longest_stretches"]["could_sleep"][0]["ongoing"] is False


@pytest.mark.parametrize("broken", [
  {},
  {"could_sleep": "false", "could_sleep_ignoring_schedules": False},
  {"could_sleep": True},
])
def test_bad_verdict_pairs_do_not_invent_transitions(data_dir, broken):
  SleepMeter(STARTED).observe(SleepSignals(), QUIET_FOR_LONG)
  sleep_history.record_transition(data_dir, {
    "ts": (QUIET_FOR_LONG + timedelta(minutes=5)).timestamp(), **broken,
  })
  now = QUIET_FOR_LONG + timedelta(hours=1)
  summary = sleep_history.summarize(lines(data_dir), now, UTC, days=1)
  assert summary["transitions"] == 1
  assert sleep_history.last_recorded_state(data_dir, now) == (True, True)
  for key in sleep_history.VERDICTS:
    assert summary["totals"][key]["minutes"] == 60
