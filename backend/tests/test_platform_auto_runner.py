"""Automatic platform updates take the same reviewed path as Settings.

Each test drives one scheduled run (``platform_auto_runner``) against the
owning update functions replaced by fakes, and checks the run's recorded
outcome and the step it still waits on. The invariants: nothing is applied
outside the reviewed plan, overlaps go to an update agent or stop, a restart
waits for quiet chats when asked, and "no update" never notifies.
"""

import asyncio
from datetime import timedelta

import pytest

from app import platform_auto_runner as runner
from app import platform_auto_update as record
from app.platform_auto_schedule import AutoUpdateSchedule

PLAN = {"plan_id": "a" * 64, "current_sha": "1" * 40, "target_sha": "2" * 40, "image_digest": None}


def _status(**fields) -> dict:
  return {"state": "up_to_date", "needs_restart": False, "unfinished_update": None,
          "checked_target_sha": "2" * 40, **fields}


def _preview(**fields) -> dict:
  return {**PLAN, "available": True, "conflict_paths": [],
          "activation": {"required_actions": ["server_restart"], "level": "server_restart"},
          **fields}


class _Session:
  def __enter__(self):
    return self

  def __exit__(self, *exc):
    return False

  def query(self, *_):
    return self

  def first(self):
    return None


@pytest.fixture
def world(tmp_path, monkeypatch):
  """Fake update functions; ``calls`` records every mutation requested."""
  monkeypatch.setattr(record, "STATE_PATH", tmp_path / "auto-update.json")
  calls: list[tuple] = []
  state = {"status": _status(), "preview": _preview(), "apply": {"state": "restart_needed"},
           "running": set()}

  async def apply(db, **plan):
    calls.append(("apply", plan))
    return state["apply"]

  async def resolver(db, *, agent=None):
    calls.append(("resolver", agent))
    return {"chat_id": "resolver-chat", "created": True, "started": True}

  def park(**plan):
    calls.append(("park", plan))

  async def notify(_factory, run):
    calls.append(("notify", run["outcome"]))

  monkeypatch.setattr(runner.platform_activation, "deployment_kind", lambda: "self_hosted")
  monkeypatch.setattr(runner.platform_update, "check_for_updates", lambda **_: state["status"])
  monkeypatch.setattr(runner.platform_update, "platform_status", lambda **_: state["status"])
  monkeypatch.setattr(runner.platform_update, "platform_update_preview", lambda **_: state["preview"])
  monkeypatch.setattr(runner.platform_update, "apply_platform_update", apply)
  monkeypatch.setattr(runner.platform_update, "park_update_for_agent", park)
  monkeypatch.setattr(runner.platform_update, "create_platform_conflict_resolver_chat", resolver)
  monkeypatch.setattr(runner.restart_util, "validate_restart_source", lambda: None)
  monkeypatch.setattr(runner, "running_chat_ids", lambda db: state["running"])
  monkeypatch.setattr(runner, "_notify", notify)
  monkeypatch.setattr(runner, "_start_restart", lambda: calls.append(("restart",)))
  return state, calls


def _run(schedule=None):
  return asyncio.run(runner.run_update(_Session, schedule or AutoUpdateSchedule(enabled=True)))


def _advance(pending, schedule=None):
  state = {"schedule": schedule or AutoUpdateSchedule(enabled=True), "pending": pending}
  return asyncio.run(runner.advance_pending(_Session, state))


def test_no_update_records_quietly_and_changes_nothing(world):
  state, calls = world
  state["preview"] = _preview(available=False)

  result = _run()

  assert result.outcome == "no_update" and result.pending is None
  assert calls == []


def test_clean_update_applies_the_exact_reviewed_plan_then_waits_to_restart(world):
  _, calls = world

  result = _run()

  assert calls == [("apply", PLAN)]
  assert result.outcome is None
  assert result.pending["stage"] == "restart"


def test_overlap_goes_to_an_update_agent_on_a_frozen_copy(world):
  state, calls = world
  state["preview"] = _preview(conflict_paths=["backend/app/main.py"])

  result = _run()

  assert calls == [("park", PLAN), ("resolver", None)]
  assert result.outcome == "agent_fixing" and result.chat_id == "resolver-chat"
  assert result.pending["stage"] == "agent"


def test_overlap_with_stop_choice_changes_nothing(world):
  state, calls = world
  state["preview"] = _preview(conflict_paths=["backend/app/main.py"])

  result = _run(AutoUpdateSchedule(enabled=True, on_conflict="stop"))

  assert calls == []
  assert result.outcome == "stopped_overlap" and result.pending is None


def test_failed_checks_are_reported_and_nothing_waits(world):
  state, _ = world
  state["apply"] = {"state": "rolled_back", "error": "import probe failed"}

  result = _run()

  assert result.outcome == "checks_failed" and result.pending is None


def test_container_update_waits_for_the_owner_by_default(world):
  state, calls = world
  state["preview"] = _preview(activation={"required_actions": ["image_rebuild"], "level": "image_rebuild"})

  result = _run()

  assert calls == []
  assert result.outcome == "container_ready"


def test_another_unfinished_update_is_never_touched(world):
  state, calls = world
  state["status"] = _status(unfinished_update={"stage": "resolve", "action": "none"})

  result = _run()

  assert calls == [] and result.outcome == "skipped_unfinished"


def test_restart_waits_while_a_chat_is_working(world):
  state, calls = world
  state["status"] = _status(needs_restart=True)
  state["running"] = {"busy-chat"}

  result = _advance(record.pending_step("restart", "2" * 40))

  assert result.outcome is None and result.pending["stage"] == "restart"


def test_restart_is_postponed_after_two_quiet_hours_never_come(world):
  state, _ = world
  state["status"] = _status(needs_restart=True)
  state["running"] = {"busy-chat"}
  pending = record.pending_step("restart", "2" * 40)
  pending["since"] = record.iso(record.now() - timedelta(hours=3))

  result = _advance(pending)

  assert result.outcome == "restart_postponed" and result.pending is None


def test_quiet_chats_start_the_restart(world):
  state, calls = world
  state["status"] = _status(needs_restart=True)

  result = _advance(record.pending_step("restart", "2" * 40))

  assert result.pending["stage"] == "restarting"


def test_at_set_time_restarts_even_while_chats_work(world):
  state, _ = world
  state["status"] = _status(needs_restart=True)
  state["running"] = {"busy-chat"}

  result = _advance(record.pending_step("restart", "2" * 40),
                    AutoUpdateSchedule(enabled=True, restart="at_time"))

  assert result.pending["stage"] == "restarting"


def test_restart_is_judged_only_after_the_new_boot(world, monkeypatch):
  state, _ = world
  state["status"] = _status(needs_restart=True)
  pending = record.pending_step("restarting", "2" * 40)

  assert _advance(pending).pending == pending

  monkeypatch.setattr(runner, "_PROCESS_STARTED", record.now() + timedelta(seconds=1))
  state["status"] = _status()
  assert _advance(pending).outcome == "updated"


def test_agent_prepared_update_then_restarts_when_quiet(world):
  state, _ = world
  state["status"] = _status(unfinished_update={"stage": "finish", "action": "restart"})

  result = _advance(record.pending_step("agent", "2" * 40, "resolver-chat"))

  assert result.pending["stage"] == "restart" and result.pending["chat_id"] == "resolver-chat"


def test_tick_runs_a_due_time_once_and_notifies_its_outcome(world, monkeypatch):
  state, calls = world
  state["preview"] = _preview(available=False, conflict_paths=["x"])
  state["preview"]["available"] = True
  schedule = AutoUpdateSchedule(enabled=True, frequency="daily", on_conflict="stop")
  record.write_state({"schedule": schedule, "last_handled": None})
  monkeypatch.setattr(runner, "due_slot", lambda *_: record.now())

  asyncio.run(runner.tick(_Session))
  saved = record.read_state()

  assert saved["last_run"]["outcome"] == "stopped_overlap"
  assert saved["last_handled"] is not None
  assert ("notify", "stopped_overlap") in calls


def test_saving_a_time_already_past_today_does_not_start_a_run(world):
  schedule = AutoUpdateSchedule(enabled=True, frequency="daily", time="00:00", timezone="UTC")

  saved = record.save_schedule(schedule)

  assert record.parse_time(saved["last_handled"]) <= record.now()
  assert runner.due_slot(schedule, record.now(), record.parse_time(saved["last_handled"])) is None


def test_a_started_restart_is_never_started_again_while_waiting(world):
  state, calls = world
  state["status"] = _status(needs_restart=True)
  saved = {"schedule": AutoUpdateSchedule(enabled=True), "pending": record.pending_step("restart", "2" * 40)}

  asyncio.run(runner._settle(_Session, saved, runner.RunResult(None, pending=record.pending_step("restarting", "2" * 40))))
  asyncio.run(runner._settle(_Session, saved, runner.RunResult(None, pending=saved["pending"])))

  assert calls.count(("restart",)) == 1
