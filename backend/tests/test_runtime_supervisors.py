import asyncio
import logging
import threading
from types import SimpleNamespace

import pytest

from app.broadcast import SystemBroadcast
from app.runtime_supervisors import (
  PROVIDER_SESSION_RETENTION_BACKLOG_INTERVAL_SECS,
  PROVIDER_SESSION_RETENTION_INTERVAL_SECS,
  REQUIRED_DATABASE_SUPERVISORS,
  RuntimeSupervisors,
  provider_retention_delay_after,
)


def _supervisors():
  return RuntimeSupervisors(
    settings=SimpleNamespace(data_dir="/tmp"),
    logger=logging.getLogger("test.runtime-supervisors"),
    restart_authorization=None,
    restart_fallback_chats=[],
  )


class _EmptySession:
  def __enter__(self):
    return object()

  def __exit__(self, *_args):
    return False


def test_retention_retries_soon_while_codex_is_busy_or_a_backlog_remains():
  """The sweep waits only for Codex, so a skipped or partial pass must not
  leave a busy installation's backlog for another six hours."""
  assert provider_retention_delay_after(
    {"status": "skipped_active"},
  ) == PROVIDER_SESSION_RETENTION_BACKLOG_INTERVAL_SECS
  assert provider_retention_delay_after(
    {"status": "completed", "stores": {"complete": False}},
  ) == PROVIDER_SESSION_RETENTION_BACKLOG_INTERVAL_SECS
  assert provider_retention_delay_after(
    {"status": "completed", "stores": {"complete": True}},
  ) == PROVIDER_SESSION_RETENTION_INTERVAL_SECS
  assert provider_retention_delay_after(
    {"status": "completed", "stores": {"status": "failed"}},
  ) == PROVIDER_SESSION_RETENTION_INTERVAL_SECS


@pytest.mark.asyncio
async def test_stop_cancels_and_observes_every_named_task():
  supervisors = _supervisors()
  stopped = []

  async def resident(name):
    try:
      await asyncio.Event().wait()
    finally:
      stopped.append(name)

  supervisors._spawn("first", resident("first"))
  supervisors._spawn("second", resident("second"))
  await asyncio.sleep(0)

  task_names = {task.get_name() for task in supervisors._tasks.values()}
  assert task_names == {"mobius:first", "mobius:second"}

  await supervisors.stop()

  assert set(stopped) == {"first", "second"}
  assert supervisors._tasks == {}


@pytest.mark.asyncio
async def test_start_fails_open_when_chat_supervisor_wiring_breaks(monkeypatch):
  supervisors = _supervisors()
  frontend_started = False

  async def frontend():
    nonlocal frontend_started
    frontend_started = True

  async def broken_chat_wiring():
    raise RuntimeError("broken wiring")

  monkeypatch.setattr(supervisors, "_start_frontend_watcher", frontend)
  monkeypatch.setattr(supervisors, "_start_chat_supervisors", broken_chat_wiring)

  async def key_vault_stub():
    await asyncio.Event().wait()

  monkeypatch.setattr("app.key_vault.supervise_key_vault", key_vault_stub)

  await supervisors.start_process_services()
  before = set(supervisors._tasks)
  await supervisors.start_database_services()

  assert frontend_started is True
  assert "connect-outbound" in supervisors._tasks
  assert "key-vault" in supervisors._tasks
  assert set(supervisors._tasks) == before
  assert supervisors.database_service_readiness() == (
    False, "runtime_supervisor_start_failed",
  )
  await supervisors.stop()
  assert supervisors._tasks == {}


@pytest.mark.asyncio
async def test_database_readiness_requires_live_supervisor_tasks(monkeypatch):
  supervisors = _supervisors()

  async def resident():
    await asyncio.Event().wait()

  async def start_one():
    supervisors._spawn("writer-supervisor", resident())

  monkeypatch.setattr(supervisors, "_start_chat_supervisors", start_one)
  await supervisors.start_database_services()

  assert supervisors.database_service_readiness() == (
    False, "runtime_supervisor_start_failed",
  )
  await supervisors.stop()


@pytest.mark.asyncio
async def test_optional_supervisor_exit_does_not_fail_core_readiness(monkeypatch):
  supervisors = _supervisors()

  async def resident():
    await asyncio.Event().wait()

  async def short_lived():
    return None

  async def start_required_and_optional():
    for name in REQUIRED_DATABASE_SUPERVISORS:
      supervisors._spawn(name, resident())
    supervisors._spawn("optional-retention", short_lived())

  monkeypatch.setattr(
    supervisors, "_start_chat_supervisors", start_required_and_optional,
  )
  await supervisors.start_database_services()

  assert supervisors.database_service_readiness() == (True, "")
  await supervisors.stop()


@pytest.mark.asyncio
async def test_required_supervisor_exit_fails_core_readiness(monkeypatch):
  supervisors = _supervisors()

  async def resident():
    await asyncio.Event().wait()

  async def start_required():
    for name in REQUIRED_DATABASE_SUPERVISORS:
      supervisors._spawn(name, resident())

  monkeypatch.setattr(supervisors, "_start_chat_supervisors", start_required)
  await supervisors.start_database_services()
  supervisors._tasks["writer-supervisor"].cancel()
  await asyncio.gather(
    supervisors._tasks["writer-supervisor"], return_exceptions=True,
  )

  assert supervisors.database_service_readiness() == (
    False, "runtime_supervisor_stopped",
  )
  await supervisors.stop()


@pytest.mark.asyncio
async def test_reset_park_subscription_exists_only_while_its_task_runs(
  monkeypatch,
):
  import app.broadcast as broadcast_module
  import app.chat as chat_module
  import app.runtime_supervisors as supervisors_module

  broadcast = SystemBroadcast()

  async def no_chats(*_args, **_kwargs):
    return chat_module.ContinuationSweepResult()

  monkeypatch.setattr(broadcast_module, "get_system_broadcast", lambda: broadcast)
  monkeypatch.setattr(supervisors_module, "SessionLocal", _EmptySession)
  monkeypatch.setattr(chat_module, "sweep_reset_parks", no_chats)

  supervisors = _supervisors()
  await supervisors._start_chat_supervisors()

  # Task creation alone must not allocate a process-lifetime subscriber. An
  # immediate shutdown can cancel a coroutine before its first instruction.
  assert broadcast.subscribers == []

  await asyncio.sleep(0)
  # Reset-park recovery and typed wait wakeups each own one bounded
  # subscription for their supervisor task's lifetime.
  assert len(broadcast.subscribers) == 2
  # Both are the server's own waiters: the sleep meter must not count them as
  # connected client pages.
  assert all(sub.internal for sub in broadcast.subscribers)
  assert broadcast.client_subscriptions() == ()

  await supervisors.stop()
  assert broadcast.subscribers == []


@pytest.mark.asyncio
async def test_restart_backlog_gets_prompt_followup_without_turn_completion(
  monkeypatch,
):
  import app.broadcast as broadcast_module
  import app.chat as chat_module
  import app.runtime_supervisors as supervisors_module

  broadcast = SystemBroadcast()

  sweep_authorizations = []

  async def paced_sweep(*_args, **_kwargs):
    sweep_authorizations.append(_kwargs.get("restart_authorization"))
    if len(sweep_authorizations) == 1:
      return chat_module.ContinuationSweepResult(
        ("first", "second"), restart_deferred=True,
      )
    return chat_module.ContinuationSweepResult(("third",))

  monkeypatch.setattr(broadcast_module, "get_system_broadcast", lambda: broadcast)
  monkeypatch.setattr(supervisors_module, "SessionLocal", _EmptySession)
  monkeypatch.setattr(supervisors_module, "RESTART_BACKLOG_DRAIN_INTERVAL_SECS", 0)
  monkeypatch.setattr(chat_module, "sweep_reset_parks", paced_sweep)

  supervisors = _supervisors()
  supervisors.restart_authorization = "accepted-restart"
  await supervisors._start_chat_supervisors()
  for _ in range(10):
    if len(sweep_authorizations) >= 2:
      break
    await asyncio.sleep(0)

  assert sweep_authorizations == ["accepted-restart", "accepted-restart"]
  await supervisors.stop()


@pytest.mark.asyncio
async def test_ready_boot_event_immediately_rechecks_restart_waits(monkeypatch):
  import app.broadcast as broadcast_module
  import app.chat as chat_module
  import app.runtime_supervisors as supervisors_module

  broadcast = SystemBroadcast()
  swept = asyncio.Event()
  calls = 0

  async def counted_sweep(*_args, **_kwargs):
    nonlocal calls
    calls += 1
    if calls >= 2:
      swept.set()
    return chat_module.ContinuationSweepResult()

  monkeypatch.setattr(broadcast_module, "get_system_broadcast", lambda: broadcast)
  monkeypatch.setattr(supervisors_module, "SessionLocal", _EmptySession)
  monkeypatch.setattr(chat_module, "sweep_reset_parks", counted_sweep)

  supervisors = _supervisors()
  await supervisors._start_chat_supervisors()
  await asyncio.sleep(0)
  assert calls == 1

  broadcast.publish({"type": "platform_boot_ready"})
  await asyncio.wait_for(swept.wait(), timeout=1)

  assert calls == 2
  await supervisors.stop()


@pytest.mark.asyncio
async def test_ready_boot_event_immediately_rechecks_typed_activation_waits(
  monkeypatch,
):
  import app.broadcast as broadcast_module
  import app.chat as chat_module
  import app.chat_waits as waits_module
  import app.runtime_supervisors as supervisors_module

  broadcast = SystemBroadcast()
  forced = asyncio.Event()

  async def no_reset_parks(*_args, **_kwargs):
    return chat_module.ContinuationSweepResult()

  async def sweep_waits(*, force_kind=None):
    if force_kind == "platform_activation":
      forced.set()
    return 0

  monkeypatch.setattr(broadcast_module, "get_system_broadcast", lambda: broadcast)
  monkeypatch.setattr(supervisors_module, "SessionLocal", _EmptySession)
  monkeypatch.setattr(chat_module, "sweep_reset_parks", no_reset_parks)
  monkeypatch.setattr(waits_module, "sweep_due_waits", sweep_waits)

  supervisors = _supervisors()
  await supervisors._start_chat_supervisors()
  await asyncio.sleep(0)
  broadcast.publish({"type": "platform_boot_ready"})

  await asyncio.wait_for(forced.wait(), timeout=1)
  await supervisors.stop()


@pytest.mark.asyncio
async def test_stalled_delegation_wake_cannot_block_other_recovery(
  monkeypatch,
):
  import app.broadcast as broadcast_module
  import app.chat as chat_module
  import app.contribution_autopilot as autopilot_module
  import app.contribution_autopilot_recovery as autopilot_recovery_module
  import app.delegations as delegations_module
  import app.runtime_supervisors as supervisors_module

  broadcast = SystemBroadcast()
  startup_recovered = asyncio.Event()
  lease_recovered = asyncio.Event()
  blocker_recovered = asyncio.Event()
  wake_started = asyncio.Event()
  block_wake = asyncio.Event()
  main_thread = threading.get_ident()
  loop = asyncio.get_running_loop()

  class TrackingSession(_EmptySession):
    def __init__(self):
      self.created_on = threading.get_ident()

    def __enter__(self):
      return self

  def session_factory():
    return TrackingSession()

  async def no_chats(*_args, **_kwargs):
    return chat_module.ContinuationSweepResult()

  async def recover_unstarted():
    startup_recovered.set()

  async def wake_parents(**_kwargs):
    wake_started.set()
    await block_wake.wait()

  def sweep(db):
    assert db.created_on == threading.get_ident()
    assert db.created_on != main_thread
    loop.call_soon_threadsafe(lease_recovered.set)
    return 0

  async def recover_blockers():
    blocker_recovered.set()
    return 0

  monkeypatch.setattr(broadcast_module, "get_system_broadcast", lambda: broadcast)
  monkeypatch.setattr(supervisors_module, "SessionLocal", session_factory)
  monkeypatch.setattr(
    supervisors_module, "DELEGATION_STARTUP_RECOVERY_INTERVAL_SECS", 0,
  )
  monkeypatch.setattr(
    supervisors_module, "DELEGATION_WAKE_RECOVERY_INTERVAL_SECS", 0,
  )
  monkeypatch.setattr(
    supervisors_module, "AUTOPILOT_LEASE_RECOVERY_INTERVAL_SECS", 0,
  )
  monkeypatch.setattr(chat_module, "sweep_reset_parks", no_chats)
  monkeypatch.setattr(
    delegations_module, "reconcile_unstarted_delegations", recover_unstarted,
  )
  monkeypatch.setattr(
    delegations_module, "wake_parents_for_completed_delegations", wake_parents,
  )
  monkeypatch.setattr(autopilot_module, "sweep_expired_leases", sweep)
  monkeypatch.setattr(autopilot_recovery_module, "recover_resolved_blocks", recover_blockers)

  supervisors = _supervisors()
  await supervisors._start_chat_supervisors()
  await asyncio.wait_for(wake_started.wait(), timeout=1)
  await asyncio.wait_for(startup_recovered.wait(), timeout=1)
  await asyncio.wait_for(lease_recovered.wait(), timeout=1)
  await asyncio.wait_for(blocker_recovered.wait(), timeout=1)

  assert not block_wake.is_set()
  assert "delegation-startup-recovery" in supervisors._tasks
  assert "delegation-wake-recovery" in supervisors._tasks
  assert "autopilot-lease-recovery" in supervisors._tasks
  await supervisors.stop()
  assert supervisors._tasks == {}


@pytest.mark.asyncio
async def test_boot_file_cache_reclaim_runs_off_the_event_loop_and_failure_stays_optional(
  monkeypatch,
):
  import app.file_cache as file_cache
  supervisors = _supervisors()
  loop_thread = threading.get_ident()
  calls = []

  def reclaim(data_dir):
    calls.append((data_dir, threading.get_ident()))
    raise OSError("advice unavailable")

  monkeypatch.setattr(file_cache, "reclaim_background_work_cache", reclaim)
  supervisors.reclaim_boot_file_cache()
  await supervisors._tasks["boot-file-cache-reclaim"]

  assert [data_dir for data_dir, _thread in calls] == ["/tmp"]
  assert calls[0][1] != loop_thread
  await supervisors.stop()


def _patch_capacity_loop(monkeypatch, events, tick_calls=None):
  """Run the capacity loop with every collaborator but the cache pass inert."""
  import app.broadcast as broadcast_module
  import app.capacity_monitor as capacity_module
  import app.chat as chat_module
  import app.resource_pressure as pressure_module
  import app.runtime_supervisors as supervisors_module

  broadcast = SystemBroadcast()

  async def no_chats(*_args, **_kwargs):
    return chat_module.ContinuationSweepResult()

  def capacity_tick(*args, **kwargs):
    events.append("tick")
    if tick_calls is not None:
      tick_calls.append((args, kwargs))
    return {"alerted": False, "notification_id": None, "tier": None, "snapshot": {}}

  monkeypatch.setattr(broadcast_module, "get_system_broadcast", lambda: broadcast)
  monkeypatch.setattr(supervisors_module, "SessionLocal", _EmptySession)
  monkeypatch.setattr(supervisors_module, "CAPACITY_MONITOR_INTERVAL_SECS", 0)
  monkeypatch.setattr(chat_module, "sweep_reset_parks", no_chats)
  monkeypatch.setattr(capacity_module, "run_capacity_tick", capacity_tick)
  monkeypatch.setattr(
    pressure_module, "resource_status",
    lambda *_a, **_k: {"pressure": {"disk": {"state": "normal"}}},
  )


async def _run_capacity_loop_until(events, count):
  supervisors = _supervisors()
  await supervisors._start_chat_supervisors()
  for _ in range(200):
    if len(events) >= count:
      break
    await asyncio.sleep(0.01)
  await supervisors.stop()


@pytest.mark.asyncio
async def test_capacity_tick_releases_accumulated_cache_after_the_boot_pass(
  monkeypatch,
):
  """The whole point of the periodic release is that it rides the existing
  capacity tick, off the event loop, and skips the first tick because boot
  just advised the same paths. Without this the wiring could be deleted and
  every file_cache unit test would still pass."""
  import app.file_cache as file_cache_module
  from app.config import get_settings

  events = []
  release_threads = []
  loop_thread = threading.get_ident()

  def release(data_dir):
    events.append(data_dir)
    release_threads.append(threading.get_ident())
    return None

  _patch_capacity_loop(monkeypatch, events)
  monkeypatch.setattr(file_cache_module, "reclaim_accumulated_cache", release)

  await _run_capacity_loop_until(events, 3)

  data_dir = get_settings().data_dir
  assert events[:3] == ["tick", "tick", data_dir]
  assert release_threads[0] != loop_thread


@pytest.mark.asyncio
async def test_the_capacity_loop_never_asks_for_a_folder_walk_on_a_timer(monkeypatch):
  """Whether the folders are sized is the tick's own decision from the disk's
  free space. A loop that passed a walk request again every Nth tick would walk
  a healthy disk, which is the memory this policy exists to save."""
  from app.config import get_settings

  events = []
  tick_calls = []
  _patch_capacity_loop(monkeypatch, events, tick_calls)

  await _run_capacity_loop_until(events, 3)

  assert tick_calls[:2] == [
    ((get_settings().data_dir,), {"notify": None}),
    ((get_settings().data_dir,), {"notify": None}),
  ]


@pytest.mark.asyncio
async def test_capacity_tick_tells_the_sweeper_which_chats_are_alive(monkeypatch):
  """Idleness is decided from the runner registry, which belongs to the event
  loop: the loop snapshots it and hands the copy to the worker thread."""
  import app.idle_cache_sweep as sweep_module
  from app.runner_registry import registry

  events = []
  seen = []

  def run(_sweeper, live_chat_ids):
    events.append("pass")
    seen.append(set(live_chat_ids))

  _patch_capacity_loop(monkeypatch, events)
  monkeypatch.setattr(sweep_module.IdleCacheSweeper, "run", run)
  assert registry.mark_starting("alive-chat")
  try:
    await _run_capacity_loop_until(events, 3)
  finally:
    registry.discard_starting("alive-chat")

  assert seen[0] == {"alive-chat"}


@pytest.mark.asyncio
async def test_existing_runtime_sweep_recovers_revocations_after_ready_boot(monkeypatch):
  import app.agent_coordination as coordination_module
  import app.broadcast as broadcast_module
  import app.chat as chat_module
  import app.chat_waits as waits_module
  import app.goal_dependencies as dependencies_module
  import app.runtime_supervisors as supervisors_module

  broadcast = SystemBroadcast()
  recovered = asyncio.Event()

  async def no_reset_parks(*_args, **_kwargs):
    return chat_module.ContinuationSweepResult()

  async def no_waits(**_kwargs):
    return 0

  async def broken_dependency_delivery():
    raise RuntimeError("an unrelated dependency cannot block revocation recovery")

  async def recover_revocations():
    recovered.set()

  monkeypatch.setattr(broadcast_module, "get_system_broadcast", lambda: broadcast)
  monkeypatch.setattr(supervisors_module, "SessionLocal", _EmptySession)
  monkeypatch.setattr(chat_module, "sweep_reset_parks", no_reset_parks)
  monkeypatch.setattr(waits_module, "sweep_due_waits", no_waits)
  monkeypatch.setattr(dependencies_module, "deliver_pending_dependencies", broken_dependency_delivery)
  monkeypatch.setattr(coordination_module, "recover_work_claim_revocations", recover_revocations)

  supervisors = _supervisors()
  await supervisors._start_chat_supervisors()
  try:
    await asyncio.sleep(0)
    broadcast.publish({"type": "platform_boot_ready"})
    await asyncio.wait_for(recovered.wait(), timeout=1)
  finally:
    await supervisors.stop()


@pytest.mark.asyncio
async def test_the_sleep_meter_looks_on_each_wedged_run_sweep_tick_even_when_the_sweep_fails(
  monkeypatch,
):
  import app.chat as chat_module
  import app.runtime_supervisors as supervisors_module
  import app.saved_secure_inputs as secure_inputs_module
  import app.sleep_meter as meter_module

  real_sleep = asyncio.sleep
  looks = 0
  second_look = asyncio.Event()

  async def look():
    nonlocal looks
    looks += 1
    if looks == 2:
      second_look.set()

  async def failing_sweep(*_args, **_kwargs):
    raise RuntimeError("sweep broke")

  async def no_recovery():
    return None

  async def only_the_sweep_tick_is_quick(delay, *args):
    task = asyncio.current_task()
    is_sweep = task is not None and task.get_name() == "mobius:wedged-marker-sweep"
    if is_sweep and delay == 60 and looks < 2:
      await real_sleep(0)
      return
    await real_sleep(delay, *args)

  monkeypatch.setattr(meter_module, "observe_sleep_state", look)
  monkeypatch.setattr(chat_module, "sweep_wedged_runs", failing_sweep)
  monkeypatch.setattr(secure_inputs_module, "recover_interrupted", no_recovery)
  monkeypatch.setattr(supervisors_module, "SessionLocal", _EmptySession)
  monkeypatch.setattr(asyncio, "sleep", only_the_sweep_tick_is_quick)

  supervisors = _supervisors()
  await supervisors._start_chat_supervisors()
  try:
    await asyncio.wait_for(second_look.wait(), timeout=2)
  finally:
    await supervisors.stop()

  assert looks == 2
