"""Automatic platform updates take the same reviewed path as Settings.

Each test drives one scheduled run (``platform_auto_runner``) against the
owning update functions replaced by fakes, and checks the run's recorded
outcome and the step it still waits on. The invariants: nothing is applied
outside the reviewed plan, overlaps go to an update agent or stop, a restart
waits for quiet chats when asked, and "no update" never notifies.
"""

import asyncio
from datetime import timedelta
import subprocess
import threading

import pytest

from app import platform_auto_runner as runner
from app import platform_auto_update as record
from app.broadcast import get_system_broadcast
from app.platform_auto_schedule import AutoUpdateSchedule
from app.routes import platform as platform_routes

_REAL_START_RESTART = runner._start_restart

PLAN = {"plan_id": "a" * 64, "current_sha": "1" * 40, "target_sha": "2" * 40, "image_digest": None}


def _status(**fields) -> dict:
  return {"state": "up_to_date", "needs_restart": False, "unfinished_update": None,
          "checked_target_sha": "2" * 40, "installed_release_sha": "2" * 40,
          "rollback_error": None,
          "activation": {"required_actions": [], "level": "live"}, **fields}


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
           "running": set(), "contained": set()}

  async def apply(db, **plan):
    calls.append(("apply", plan))
    return state["apply"]

  async def resolver(db, *, agent=None, automatic=None):
    calls.append(("resolver", agent, automatic))
    return {"chat_id": "resolver-chat", "created": True, "started": True}

  def park(**plan):
    calls.append(("park", plan))

  async def notify(_factory, run):
    calls.append(("notify", run["outcome"]))

  monkeypatch.setattr(runner.platform_activation, "deployment_kind", lambda: "self_hosted")
  # The check and the review agree on whether a release is offered unless a
  # test says otherwise.
  monkeypatch.setattr(
    runner.platform_update, "check_for_updates",
    lambda **_: {"available": state["preview"]["available"], **state["status"]},
  )
  monkeypatch.setattr(runner.platform_update, "platform_status", lambda **_: state["status"])
  monkeypatch.setattr(runner.platform_update, "platform_update_preview", lambda **_: state["preview"])
  # Release ancestry: a release carries itself, and the (ancestor, descendant)
  # pairs a test lists in ``state["contained"]``.
  monkeypatch.setattr(
    runner.platform_update, "release_contains",
    lambda ancestor, descendant, **_: bool(ancestor) and (
      ancestor == descendant or (ancestor, descendant) in state["contained"]),
  )
  monkeypatch.setattr(runner.platform_update, "apply_platform_update", apply)
  monkeypatch.setattr(runner.platform_update, "park_update_for_agent", park)
  monkeypatch.setattr(runner.platform_update, "create_platform_conflict_resolver_chat", resolver)
  monkeypatch.setattr(runner.restart_util, "validate_restart_source", lambda: None)
  monkeypatch.setattr(runner, "running_chat_ids", lambda db: state["running"])
  monkeypatch.setattr(runner, "_notify", notify)
  monkeypatch.setattr(runner, "_start_restart", lambda *_: calls.append(("restart",)))
  return state, calls


def _schedule(**fields) -> AutoUpdateSchedule:
  return AutoUpdateSchedule(**{"enabled": True, **fields})


def _run(schedule=None):
  return asyncio.run(runner.run_update(_Session, schedule or _schedule()))


def _advance(pending, schedule=None):
  state = {"schedule": schedule or _schedule(), "pending": pending}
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

  # Marked automatic: the agent only prepares, and this run finishes the
  # update by the owner's restart and container choices.
  assert calls == [("park", PLAN), ("resolver", None, True)]
  assert result.outcome == "agent_fixing" and result.chat_id == "resolver-chat"
  assert result.pending["stage"] == "agent"


@pytest.mark.parametrize("created", [True, False])
def test_overlap_distinguishes_a_failed_start_from_an_existing_resolver(world, monkeypatch, created):
  state, calls = world
  state["preview"] = _preview(conflict_paths=["backend/app/main.py"])

  async def resolver(db, **kwargs):
    return {"chat_id": "resolver-chat", "created": created, "started": False}

  monkeypatch.setattr(runner.platform_update, "create_platform_conflict_resolver_chat", resolver)
  result = _run()

  assert calls == [("park", PLAN)]
  assert result.target_sha == PLAN["target_sha"] and result.chat_id == "resolver-chat"
  if created:
    assert result.outcome == "needs_help" and result.pending is None
  else:
    assert result.outcome == "agent_fixing" and result.pending["stage"] == "agent"


def test_failed_checks_are_reported_and_nothing_waits(world):
  state, _ = world
  state["apply"] = {"state": "rolled_back", "error": "import probe failed"}

  result = _run()

  assert result.outcome == "checks_failed" and result.pending is None


def test_another_unfinished_update_is_never_touched(world):
  state, calls = world
  state["status"] = _status(unfinished_update={"stage": "resolve", "action": "none"})

  result = _run()

  assert calls == [] and result.outcome == "skipped_unfinished"


def _tick_with_a_damaged_clock(stage: str, since: str | None) -> dict:
  pending = record.pending_step(stage, PLAN["target_sha"], "update-chat")
  if since is None:
    del pending["since"]
  else:
    pending["since"] = since
  record.write_state({"schedule": _schedule(), "pending": pending})
  asyncio.run(runner.tick(_Session))
  return record.read_state()


@pytest.mark.parametrize("stage", ["restart", "restarting", "agent", "container"])
@pytest.mark.parametrize("since", [None, "invalid", "2026-03-10T12:00:00"])
@pytest.mark.parametrize("readable", [True, False])
def test_a_pending_step_without_a_usable_clock_hands_back_once(
  world, monkeypatch, stage, since, readable,
):
  state, calls = world
  state["status"] = _status(needs_restart=True, state="conflict")
  state["running"] = {"busy-chat"}
  if not readable:
    def unreadable(**_):
      raise RuntimeError("release ref unavailable")
    monkeypatch.setattr(runner.platform_update, "platform_status", unreadable)

  saved = _tick_with_a_damaged_clock(stage, since)

  assert saved["pending"] is None
  assert saved["last_run"]["outcome"] == "needs_help"
  assert saved["last_run"]["target_sha"] == PLAN["target_sha"]
  assert saved["last_run"]["chat_id"] == "update-chat"
  assert calls == [("notify", "needs_help")]


@pytest.mark.parametrize("stage", ["restart", "restarting", "agent", "container"])
@pytest.mark.parametrize("since", [None, "invalid", "2026-03-10T12:00:00"])
def test_a_pending_step_without_a_usable_clock_reports_a_confirmed_install(world, stage, since):
  # The target is installed with nothing left to activate: the update is done,
  # so the owner hears Updated rather than an alert with nothing to do.
  _, calls = world

  saved = _tick_with_a_damaged_clock(stage, since)

  assert saved["pending"] is None
  assert saved["last_run"]["outcome"] == "updated"
  assert saved["last_run"]["target_sha"] == PLAN["target_sha"]
  assert saved["last_run"]["chat_id"] == "update-chat"
  assert calls == [("notify", "updated")]


NEWER = "3" * 40


@pytest.mark.parametrize("stage", ["restart", "restarting", "agent", "container"])
def test_a_damaged_clock_confirms_a_newer_install_off_the_event_loop(world, monkeypatch, stage):
  # A newer installed release needs a Git ancestry check: it must not block
  # the server's event loop, and a carried target still counts as Updated.
  state, calls = world
  state["status"] = _status(installed_release_sha=NEWER)
  loop_thread = threading.get_ident()
  checked_on: list[int] = []

  def contains(ancestor, descendant, **_):
    checked_on.append(threading.get_ident())
    return (ancestor, descendant) == (PLAN["target_sha"], NEWER)

  monkeypatch.setattr(runner.platform_update, "release_contains", contains)

  saved = _tick_with_a_damaged_clock(stage, "invalid")

  assert checked_on and loop_thread not in checked_on
  assert saved["pending"] is None
  assert saved["last_run"]["outcome"] == "updated"
  assert calls == [("notify", "updated")]


@pytest.mark.parametrize("stage", ["restart", "restarting", "agent", "container"])
@pytest.mark.parametrize("failure", [
  subprocess.TimeoutExpired(["git", "merge-base"], 120),
  FileNotFoundError("git"),
])
def test_a_damaged_clock_hands_back_when_the_install_cannot_be_confirmed(
  world, monkeypatch, stage, failure,
):
  # Git failing to answer is an unconfirmed install: the step is still cleared
  # and handed back once, with nothing dispatched.
  state, calls = world
  state["status"] = _status(installed_release_sha=NEWER)

  def contains(*_, **__):
    raise failure

  monkeypatch.setattr(runner.platform_update, "release_contains", contains)

  saved = _tick_with_a_damaged_clock(stage, None)

  assert saved["pending"] is None
  assert saved["last_run"]["outcome"] == "needs_help"
  assert saved["last_run"]["chat_id"] == "update-chat"
  assert calls == [("notify", "needs_help")]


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


@pytest.mark.parametrize("unfinished", [
  None,
  {"stage": "resolve", "action": "replace", "target_sha": PLAN["target_sha"]},
  {"stage": "settling", "action": "none", "target_sha": PLAN["target_sha"]},
  {"stage": "finish", "action": "replace", "target_sha": PLAN["target_sha"]},
  {"stage": "finish", "action": "restart", "target_sha": "3" * 40},
])
def test_waiting_restart_does_not_start_a_different_step(world, unfinished):
  state, calls = world
  state["status"] = _status(needs_restart=True, installed_release_sha="3" * 40,
                            unfinished_update=unfinished)
  pending = record.pending_step("restart", PLAN["target_sha"], "original")
  record.write_state({"schedule": _schedule(), "pending": pending})

  asyncio.run(runner.tick(_Session))

  saved = record.read_state()
  assert saved["pending"] is None
  assert saved["last_run"]["outcome"] == "needs_help"
  assert saved["last_run"]["target_sha"] == PLAN["target_sha"]
  assert ("restart",) not in calls


def test_waiting_restart_accepts_the_matching_prepared_release(world):
  state, _ = world
  state["status"] = _status(installed_release_sha=PLAN["current_sha"], unfinished_update={
    "stage": "finish", "action": "restart", "target_sha": PLAN["target_sha"],
  })
  assert _advance(record.pending_step("restart", PLAN["target_sha"])).pending["stage"] == "restarting"


def test_quiet_chats_start_the_restart(world):
  state, calls = world
  state["status"] = _status(needs_restart=True)

  result = _advance(record.pending_step("restart", "2" * 40))

  assert result.pending["stage"] == "restarting"


def test_restart_is_judged_only_after_the_new_boot(world, monkeypatch):
  state, _ = world
  state["status"] = _status(needs_restart=True)
  pending = record.pending_step("restarting", "2" * 40)

  assert _advance(pending).pending == pending

  monkeypatch.setattr(runner, "_PROCESS_STARTED", record.now() + timedelta(seconds=1))
  state["status"] = _status()
  assert _advance(pending).outcome == "updated"


def _unreadable(**_):
  raise OSError("status unavailable")


def _overdue(stage: str) -> dict:
  pending = record.pending_step(stage, PLAN["target_sha"], "update-chat")
  pending["since"] = record.iso(record.now() - runner.PENDING_LIMIT - timedelta(minutes=1))
  return pending


def _notified(calls) -> list[str]:
  return [call[1] for call in calls if call[0] == "notify"]


@pytest.mark.parametrize("stage", ["restart", "agent", "container", "restarting"])
def test_failed_status_reads_cannot_keep_a_step_pending_forever(world, monkeypatch, stage):
  monkeypatch.setattr(runner.platform_update, "platform_status", _unreadable)
  pending = record.pending_step(stage, PLAN["target_sha"], "update-chat")
  assert _advance(pending).pending == pending

  result = _advance(_overdue(stage))
  # Unseen is not a confirmed need for help: the step may have finished.
  assert result.outcome == "unconfirmed"
  assert result.pending is None
  assert result.target_sha == PLAN["target_sha"] and result.chat_id == "update-chat"


def test_an_unconfirmed_restart_stays_owed_until_a_run_can_read_status(world, monkeypatch):
  # A clean in-place Apply leaves only a restart owed: no unfinished update,
  # nothing new to apply. Losing sight of it must not forget it.
  state, calls = world
  monkeypatch.setattr(runner.platform_update, "platform_status", _unreadable)
  record.write_state({"schedule": _schedule(), "last_handled": record.iso(record.now()),
                      "pending": _overdue("restart")})

  asyncio.run(runner.tick(_Session))
  saved = record.read_state()
  assert saved["pending"] is None and saved["last_run"]["outcome"] == "unconfirmed"
  assert saved["owed_restart"] == PLAN["target_sha"]
  assert _notified(calls) == ["unconfirmed"]

  # The next scheduled check cannot read status either: the restart stays owed.
  monkeypatch.setattr(runner, "due_slot", lambda *_: record.now())
  readable_check = runner.platform_update.check_for_updates
  monkeypatch.setattr(runner.platform_update, "check_for_updates", _unreadable)
  asyncio.run(runner.tick(_Session))
  saved = record.read_state()
  assert saved["last_run"]["outcome"] == "failed"
  assert saved["owed_restart"] == PLAN["target_sha"]

  # Status reads again and still wants that restart: the run resumes it.
  state["status"] = _status(state="restart_needed", needs_restart=True)
  state["preview"] = _preview(available=False)
  monkeypatch.setattr(runner.platform_update, "check_for_updates", readable_check)
  monkeypatch.setattr(runner.platform_update, "platform_status", lambda **_: state["status"])
  asyncio.run(runner.tick(_Session))
  saved = record.read_state()
  assert saved["pending"]["stage"] == "restart"
  assert saved["pending"]["target_sha"] == PLAN["target_sha"]


@pytest.mark.parametrize("stage", ["container", "restarting"])
def test_a_started_step_left_unconfirmed_is_not_owed(world, monkeypatch, stage):
  monkeypatch.setattr(runner.platform_update, "platform_status", _unreadable)
  record.write_state({"schedule": _schedule(), "last_handled": record.iso(record.now()),
                      "pending": _overdue(stage)})

  asyncio.run(runner.tick(_Session))

  assert record.read_state()["owed_restart"] is None


@pytest.mark.parametrize("stage", ["restart", "agent"])
def test_turning_off_during_an_unreadable_overdue_step_hands_it_back(world, monkeypatch, stage):
  _, calls = world
  record.write_state({"schedule": _schedule(), "last_handled": record.iso(record.now()),
                      "pending": _overdue(stage)})

  def owner_turns_off_while_reading(**_):
    record.save_schedule(AutoUpdateSchedule(enabled=False))
    raise OSError("status unavailable")

  monkeypatch.setattr(runner.platform_update, "platform_status", owner_turns_off_while_reading)

  asyncio.run(runner.tick(_Session))
  saved = record.read_state()

  assert saved["pending"] is None and saved["last_run"]["outcome"] == "turned_off"
  assert saved.get("owed_restart") is None
  assert _notified(calls) == []


@pytest.mark.parametrize("stage", ["container", "restarting"])
@pytest.mark.parametrize("slot_due", [False, True])
def test_an_unconfirmed_update_that_finished_is_reported_as_updated(world, monkeypatch, stage, slot_due):
  state, calls = world
  monkeypatch.setattr(runner, "_PROCESS_STARTED", record.now() - timedelta(days=2))
  record.write_state({"schedule": _schedule(), "last_handled": record.iso(record.now()),
                      "pending": _overdue(stage)})
  monkeypatch.setattr(runner.platform_update, "platform_status", _unreadable)
  asyncio.run(runner.tick(_Session))
  unconfirmed = record.read_state()["last_run"]
  assert unconfirmed["outcome"] == "unconfirmed"

  # Status reads again and the target is installed: the owner hears it
  # updated, even when the next scheduled run is already due.
  monkeypatch.setattr(runner.platform_update, "platform_status", lambda **_: state["status"])
  state["preview"] = _preview(available=False)
  if slot_due:
    monkeypatch.setattr(runner, "due_slot", lambda *_: record.now())
  asyncio.run(runner.tick(_Session))

  assert _notified(calls) == ["unconfirmed", "updated"]
  assert record.read_state()["last_run"]["outcome"] == ("no_update" if slot_due else "updated")


@pytest.mark.parametrize("stage", ["container", "restarting"])
@pytest.mark.parametrize("next_run", ["failed", "no_update"])
def test_an_unconfirmed_update_stays_watched_through_a_run_that_cannot_confirm_it(
  world, monkeypatch, stage, next_run,
):
  state, calls = world
  monkeypatch.setattr(runner, "_PROCESS_STARTED", record.now() - timedelta(days=2))
  record.write_state({"schedule": _schedule(), "last_handled": record.iso(record.now()),
                      "pending": _overdue(stage)})
  monkeypatch.setattr(runner.platform_update, "platform_status", _unreadable)
  asyncio.run(runner.tick(_Session))

  # A scheduled run is due while status still cannot be read: it runs, and its
  # own result replaces Last run.
  state["preview"] = _preview(available=False)
  readable_check = runner.platform_update.check_for_updates
  if next_run == "failed":
    monkeypatch.setattr(runner.platform_update, "check_for_updates", _unreadable)
  monkeypatch.setattr(runner, "due_slot", lambda *_: record.now())
  asyncio.run(runner.tick(_Session))
  assert record.read_state()["last_run"]["outcome"] == next_run

  # Status reads again and shows the earlier target installed.
  monkeypatch.setattr(runner, "due_slot", lambda *_: None)
  monkeypatch.setattr(runner.platform_update, "check_for_updates", readable_check)
  monkeypatch.setattr(runner.platform_update, "platform_status", lambda **_: state["status"])
  asyncio.run(runner.tick(_Session))
  saved = record.read_state()

  assert _notified(calls)[0] == "unconfirmed" and _notified(calls)[-1] == "updated"
  assert saved["last_run"]["outcome"] == "updated"
  assert saved["last_run"]["target_sha"] == PLAN["target_sha"]
  assert saved["unconfirmed"] is None

  # Reported once: a later tick has nothing left to confirm.
  asyncio.run(runner.tick(_Session))
  assert _notified(calls).count("updated") == 1


def test_a_later_run_on_a_release_supersedes_an_unconfirmed_update(world, monkeypatch):
  state, calls = world
  record.write_state({"schedule": _schedule(), "last_handled": record.iso(record.now()),
                      "pending": _overdue("container")})
  monkeypatch.setattr(runner.platform_update, "platform_status", _unreadable)
  asyncio.run(runner.tick(_Session))

  # The catch-up cannot read status, but the due run applies a release: that
  # run reports its own outcome, so the earlier one is not reported later.
  monkeypatch.setattr(runner, "due_slot", lambda *_: record.now())
  asyncio.run(runner.tick(_Session))
  saved = record.read_state()

  assert saved["pending"]["stage"] == "restart" and saved["unconfirmed"] is None


def _in_place_restart_done_by_the_owner(world, monkeypatch) -> None:
  """An in-place restart left unconfirmed, then done by the owner by hand."""
  state, _ = world
  monkeypatch.setattr(runner.platform_update, "platform_status", _unreadable)
  record.write_state({"schedule": _schedule(), "last_handled": record.iso(record.now()),
                      "pending": _overdue("restart")})
  asyncio.run(runner.tick(_Session))
  assert record.read_state()["owed_restart"] == PLAN["target_sha"]
  monkeypatch.setattr(runner.platform_update, "platform_status", lambda **_: state["status"])


def test_a_confirmed_restart_is_no_longer_owed(world, monkeypatch):
  state, calls = world
  _in_place_restart_done_by_the_owner(world, monkeypatch)

  asyncio.run(runner.tick(_Session))
  saved = record.read_state()
  assert saved["last_run"]["outcome"] == "updated" and saved["owed_restart"] is None
  assert _notified(calls) == ["unconfirmed", "updated"]

  # A later local commit needs a restart on the same release: that restart
  # keeps its own card, and the schedule does not take it up as its debt.
  state["status"] = _status(state="restart_needed", needs_restart=True)
  state["preview"] = _preview(available=False)
  monkeypatch.setattr(runner, "due_slot", lambda *_: record.now())
  asyncio.run(runner.tick(_Session))
  saved = record.read_state()

  assert saved["pending"] is None and saved["last_run"]["outcome"] == "no_update"
  assert ("restart",) not in calls


@pytest.mark.parametrize("owed", [PLAN["target_sha"], "3" * 40])
def test_a_postponed_restart_finished_elsewhere_settles_only_its_own_debt(world, owed):
  saved = {"schedule": _schedule(), "last_handled": record.iso(record.now()), "pending": None,
           "owed_restart": owed}
  record.record_run(saved, "restart_postponed", target_sha=PLAN["target_sha"])
  record.write_state(saved)

  asyncio.run(runner.tick(_Session))
  saved = record.read_state()

  assert saved["last_run"]["outcome"] == "updated"
  assert saved["owed_restart"] == (None if owed == PLAN["target_sha"] else owed)


@pytest.mark.parametrize("change", ["disable", "reschedule"])
def test_a_schedule_saved_during_the_catch_up_read_is_honored(world, monkeypatch, change):
  # The run waiting for review was finished elsewhere, so the catch-up writes
  # the record; the owner saves a new schedule while it reads status.
  state, calls = world
  current = record.now()
  old = _schedule(frequency="daily", time=(current - timedelta(minutes=1)).strftime("%H:%M"))
  saved = {"schedule": old, "last_handled": record.iso(current - timedelta(days=1)), "pending": None}
  record.record_run(saved, "needs_review", target_sha=PLAN["target_sha"])
  record.write_state(saved)
  assert runner.due_slot(old, current, current - timedelta(days=1)) is not None
  state["preview"] = _preview(available=True)

  def owner_saves_while_reading(**_):
    if change == "disable":
      record.save_schedule(old.model_copy(update={"enabled": False}))
    else:
      later = (current + timedelta(hours=2)).strftime("%H:%M")
      record.save_schedule(old.model_copy(update={"time": later}))
    monkeypatch.setattr(runner.platform_update, "platform_status", lambda **_: state["status"])
    return state["status"]

  monkeypatch.setattr(runner.platform_update, "platform_status", owner_saves_while_reading)

  asyncio.run(runner.tick(_Session))
  saved = record.read_state()

  assert saved["last_run"]["outcome"] == "updated"
  assert not any(call[0] == "apply" for call in calls)
  assert saved.get("pending") is None


def test_agent_prepared_update_then_restarts_when_quiet(world):
  state, _ = world
  state["status"] = _status(unfinished_update={"stage": "finish", "action": "restart", "target_sha": "2" * 40})

  result = _advance(record.pending_step("agent", "2" * 40, "resolver-chat"))

  assert result.pending["stage"] == "restart" and result.pending["chat_id"] == "resolver-chat"


def test_tick_runs_a_due_time_once_and_notifies_its_outcome(world, monkeypatch):
  state, calls = world
  state["apply"] = {"state": "rolled_back", "error": "import probe failed"}
  schedule = AutoUpdateSchedule(enabled=True, frequency="daily")
  record.write_state({"schedule": schedule, "last_handled": None})
  monkeypatch.setattr(runner, "due_slot", lambda *_: record.now())

  asyncio.run(runner.tick(_Session))
  saved = record.read_state()

  assert saved["last_run"]["outcome"] == "checks_failed"
  assert saved["last_handled"] is not None
  assert ("notify", "checks_failed") in calls


@pytest.mark.parametrize("change", ["disable", "reschedule", "handled"])
def test_tick_drops_a_slot_superseded_before_claim(world, monkeypatch, change):
  _, calls = world
  record.write_state({"schedule": _schedule(), "last_handled": None})
  slot = record.now() - timedelta(minutes=1)
  saved = {}

  def due(*_):
    # The tick has read the old schedule but has not yet claimed the slot.
    if change == "handled":
      record.update_state(lambda state: state.update(last_handled=record.iso(slot)))
    else:
      record.save_schedule(_schedule(enabled=change != "disable", time="09:30"))
    saved.update(record.read_state())
    return slot

  monkeypatch.setattr(runner, "due_slot", due)
  asyncio.run(runner.tick(_Session))

  assert record.read_state() == saved
  assert calls == []


def test_saving_a_time_already_past_today_does_not_start_a_run(world):
  schedule = AutoUpdateSchedule(enabled=True, frequency="daily", time="00:00", timezone="UTC")

  saved = record.save_schedule(schedule)

  assert record.parse_time(saved["last_handled"]) <= record.now()
  assert runner.due_slot(schedule, record.now(), record.parse_time(saved["last_handled"])) is None


def test_a_started_restart_is_never_started_again_while_waiting(world):
  state, calls = world
  state["status"] = _status(needs_restart=True)
  saved = {"schedule": AutoUpdateSchedule(enabled=True), "pending": record.pending_step("restart", "2" * 40)}
  record.write_state(saved)

  asyncio.run(runner._settle(_Session, saved, runner.RunResult(None, pending=record.pending_step("restarting", "2" * 40))))
  asyncio.run(runner._settle(_Session, saved, runner.RunResult(None, pending=saved["pending"])))

  assert calls.count(("restart",)) == 1


def test_local_edits_waiting_for_their_restart_card_are_never_restarted(world):
  state, calls = world
  state["preview"] = _preview(available=False)
  state["status"] = _status(state="restart_needed", needs_restart=True)

  result = _run()

  assert result.outcome == "no_update" and result.pending is None


def test_a_rolled_back_agent_merge_is_not_reported_as_updated(world):
  state, _ = world
  state["status"] = _status(state="rolled_back", installed_release_sha="1" * 40,
                            rollback_error="import probe failed")

  result = _advance(record.pending_step("agent", "2" * 40, "resolver-chat"))

  assert result.outcome == "checks_failed"


def test_updated_only_when_the_target_release_is_installed(world, monkeypatch):
  state, _ = world
  monkeypatch.setattr(runner, "_PROCESS_STARTED", record.now() + timedelta(seconds=1))
  state["status"] = _status(installed_release_sha="1" * 40)

  assert _advance(record.pending_step("restarting", "2" * 40)).outcome == "needs_help"


def test_turning_the_schedule_off_hands_a_waiting_restart_back(world):
  state, calls = world
  state["status"] = _status(needs_restart=True)
  record.write_state({"schedule": AutoUpdateSchedule(enabled=False),
                      "pending": record.pending_step("restart", "2" * 40)})

  asyncio.run(runner.tick(_Session))
  saved = record.read_state()

  assert saved["pending"] is None and saved["last_run"]["outcome"] == "turned_off"
  assert ("restart",) not in calls and not any(call[0] == "notify" for call in calls)


def test_turning_off_during_the_quiet_check_prevents_restart(world, monkeypatch):
  state, calls = world
  state["status"] = _status(needs_restart=True)
  record.write_state({"schedule": _schedule(), "pending": record.pending_step("restart", PLAN["target_sha"])})

  def disable():
    record.save_schedule(_schedule(enabled=False))

  monkeypatch.setattr(runner.restart_util, "validate_restart_source", disable)
  asyncio.run(runner.tick(_Session))

  saved = record.read_state()
  assert not saved["schedule"].enabled
  assert saved["pending"] is None and saved["last_run"]["outcome"] == "turned_off"
  assert calls == []


def test_turning_off_does_not_cancel_observation_of_a_started_restart(world):
  _, calls = world
  pending = record.pending_step("restarting", PLAN["target_sha"])
  record.write_state({"schedule": _schedule(enabled=False), "pending": pending})

  asyncio.run(runner.tick(_Session))

  assert record.read_state()["pending"] == pending
  assert calls == []


def _refused_restart(monkeypatch, before=lambda: None):
  """The last check refuses the restart after the run was saved as restarting."""
  async def refuse():
    before()
    return runner.restart_util.RestartSourceInvalid("Restart stopped: Git has it locked.")

  monkeypatch.setattr(runner, "_start_restart", _REAL_START_RESTART)
  monkeypatch.setattr(runner.restart_util, "restart_this_worker", refuse)


def test_a_restart_refused_at_the_last_check_ends_its_run_and_can_be_retried(world, monkeypatch):
  """No boot will come: the owner hears why now, not a day later, and the
  prepared update is finished by the next run."""
  state, calls = world
  prepared = {"stage": "finish", "action": "restart", "target_sha": PLAN["target_sha"]}
  state["status"] = _status(unfinished_update=prepared)
  _refused_restart(monkeypatch)
  record.write_state({"schedule": _schedule(), "pending": record.pending_step("restart", PLAN["target_sha"])})

  async def tick_and_restart():
    await runner.tick(_Session)
    assert record.read_state()["pending"]["stage"] == "restarting"
    await runner._restart_task

  asyncio.run(tick_and_restart())

  saved = record.read_state()
  assert saved["pending"] is None
  assert saved["last_run"]["outcome"] == "needs_help"
  assert saved["last_run"]["detail"] == "Restart stopped: Git has it locked."
  assert calls == [("notify", "needs_help")]
  assert _run().pending["stage"] == "restart"


def test_a_refused_restart_settles_only_its_own_attempt(world, monkeypatch):
  _, calls = world
  mine = record.pending_step("restarting", PLAN["target_sha"])
  newer = {**mine, "since": record.iso(record.now() + timedelta(seconds=5))}
  record.write_state({"schedule": _schedule(), "pending": newer})
  refusal = runner.restart_util.RestartSourceInvalid("Restart stopped: Git has it locked.")

  asyncio.run(runner._settle_refused_restart(_Session, mine, refusal))

  saved = record.read_state()
  assert saved["pending"] == newer and "last_run" not in saved
  assert calls == []


def test_a_tick_watching_a_restart_does_not_bring_back_its_refused_attempt(world, monkeypatch):
  """The tick read the attempt before the refusal settled it."""
  _, calls = world
  mine = record.pending_step("restarting", PLAN["target_sha"])
  record.write_state({"schedule": _schedule(), "pending": mine})
  refusal = runner.restart_util.RestartSourceInvalid("Restart stopped: Git has it locked.")

  async def settled_meanwhile(_factory, _state):
    await runner._settle_refused_restart(_Session, mine, refusal)
    return runner.RunResult(None, pending=mine)

  monkeypatch.setattr(runner, "advance_pending", settled_meanwhile)
  asyncio.run(runner.tick(_Session))

  saved = record.read_state()
  assert saved["pending"] is None and saved["last_run"]["outcome"] == "needs_help"
  assert calls == [("notify", "needs_help")]


def test_a_schedule_saved_during_a_run_is_not_lost(world, monkeypatch):
  state, calls = world
  record.write_state({"schedule": AutoUpdateSchedule(enabled=True), "last_handled": None})
  monkeypatch.setattr(runner, "due_slot", lambda *_: record.now())

  async def apply_while_owner_turns_off(db, **plan):
    # The owner switches automatic updates off while the apply is running.
    record.save_schedule(AutoUpdateSchedule(enabled=False))
    return {"state": "restart_needed"}

  monkeypatch.setattr(runner.platform_update, "apply_platform_update", apply_while_owner_turns_off)

  asyncio.run(runner.tick(_Session))
  saved = record.read_state()

  # The off switch survives the run's final write, and the restart the run
  # would have waited for is handed back to the owner instead of going ahead.
  assert saved["schedule"].enabled is False
  assert saved["pending"] is None and saved["last_run"]["outcome"] == "turned_off"
  assert ("restart",) not in calls


def test_a_prepared_update_is_finished_at_the_next_run_not_skipped(world):
  state, _ = world
  state["status"] = _status(unfinished_update={"stage": "finish", "action": "restart", "target_sha": "2" * 40})

  result = _run()

  assert result.outcome is None and result.pending["stage"] == "restart"


def test_a_postponed_in_place_restart_is_retried_at_the_next_run(world):
  state, _ = world
  state["preview"] = _preview(available=False)
  state["status"] = _status(state="restart_needed", needs_restart=True)

  result = asyncio.run(runner.run_update(_Session, AutoUpdateSchedule(enabled=True), "2" * 40))

  assert result.pending["stage"] == "restart"


def test_an_owed_restart_is_retried_while_a_work_branch_is_checked_out(world, monkeypatch):
  """The review refuses a work branch, but a restart swaps no source: the
  retry of a restart owed for an installed release must not depend on it."""
  state, _ = world
  state["status"] = _status(state="restart_needed", needs_restart=True)
  state["preview"] = _preview(available=False)

  def refuses(**_):
    raise runner.platform_update.PlatformUpdateError("platform_source_off_main")

  monkeypatch.setattr(runner.platform_update, "platform_update_preview", refuses)

  result = asyncio.run(runner.run_update(_Session, AutoUpdateSchedule(enabled=True), "2" * 40))

  assert result.outcome is None and result.pending["stage"] == "restart"


def test_restart_only_activation_on_a_work_branch_is_still_no_update(world, monkeypatch):
  """Nothing offered and no restart owed to this schedule: the run reports no
  update, as it did before the review refused a work branch."""
  state, calls = world
  state["status"] = _status(state="restart_needed", needs_restart=True)
  state["preview"] = _preview(available=False)

  def refuses(**_):
    raise runner.platform_update.PlatformUpdateError("platform_source_off_main")

  monkeypatch.setattr(runner.platform_update, "platform_update_preview", refuses)

  result = _run()

  assert result.outcome == "no_update" and result.pending is None
  assert not any(call[0] == "notify" for call in calls)


def test_an_offered_release_is_still_reviewed_before_an_owed_restart(world, monkeypatch):
  state, _ = world
  state["status"] = _status(state="update_available", available=True, needs_restart=True)

  def refuses(**_):
    raise runner.platform_update.PlatformUpdateError("platform_source_off_main")

  monkeypatch.setattr(runner.platform_update, "platform_update_preview", refuses)

  result = asyncio.run(runner.run_update(_Session, AutoUpdateSchedule(enabled=True), "2" * 40))

  assert result.outcome == "failed" and result.detail == "platform_source_off_main"


def test_settings_reads_each_outcome_in_words(world):
  record.write_state({"schedule": AutoUpdateSchedule(enabled=True),
                      "last_run": {"at": record.iso(record.now()), "outcome": "updated",
                                   "target_sha": None, "chat_id": None, "detail": None}})

  last = record._with_text(record.read_state()["last_run"])

  assert last["tone"] == "ok" and last["text"] == "Updated. Your local changes are kept."


class _OwnerSession(_Session):
  def first(self):
    return type("Owner", (), {"username": "owner", "token_epoch": 1})()


def test_automatic_container_update_falls_back_to_review_when_the_server_cannot_replace(world, monkeypatch):
  state, _ = world
  state["preview"] = _preview(activation={"required_actions": ["image_rebuild"], "level": "image_rebuild"})

  async def unsupported(**_):
    raise runner.deployment_control.DeploymentControlError("rebuild_unsupported", "This server cannot replace its container.")

  monkeypatch.setattr(runner.auth, "write_service_token", lambda *_: None)
  monkeypatch.setattr(runner.deployment_control, "request_reviewed_rebuild", unsupported)

  result = asyncio.run(runner.run_update(_OwnerSession, _schedule()))

  assert result.outcome == "needs_review" and result.pending is None


_PREPARED_REPLACE = {"stage": "finish", "action": "replace", "target_sha": "2" * 40}
_IMAGE_PREVIEW = {"required_actions": ["image_rebuild"], "level": "image_rebuild"}


@pytest.mark.parametrize("channel, named", [("main", True), ("stable", False)])
def test_a_hosted_schedule_asks_the_account_service_only_on_main(monkeypatch, channel, named):
  async def newest_main_image():
    return {"build_sha": "a" * 40, "image_digest": "sha256:" + "b" * 64}

  monkeypatch.setattr(runner.platform_activation, "deployment_kind", lambda: "railway")
  monkeypatch.setattr(runner.platform_update, "followed_channel", lambda: channel)
  monkeypatch.setattr(runner.deployment_control, "latest_official_release", newest_main_image)

  target = asyncio.run(runner._release_target())

  assert target == (("a" * 40, "sha256:" + "b" * 64) if named else (None, None))


@pytest.mark.parametrize("failure", ["release", "preview"])
@pytest.mark.parametrize("expired", [False, True])
def test_prepared_agent_read_failures_respect_the_original_wait(world, monkeypatch, failure, expired):
  rebuilds = []
  _replace_world(world, monkeypatch, rebuilds=rebuilds)
  pending = record.pending_step("agent", PLAN["target_sha"], "resolver-chat")
  if expired:
    pending["since"] = record.iso(record.now() - runner.PENDING_LIMIT - timedelta(minutes=1))

  async def offline():
    raise runner.deployment_control.DeploymentControlError("offline", "Unavailable")

  def refused(**kwargs):
    raise runner.platform_update.PlatformUpdateError("No preview")

  if failure == "release":
    monkeypatch.setattr(runner, "_release_target", offline)
  else:
    monkeypatch.setattr(runner.platform_update, "platform_update_preview", refused)

  result = _advance(pending)

  assert rebuilds == []
  if expired:
    assert result.outcome == "needs_help" and result.pending is None
    assert result.chat_id == "resolver-chat" and result.target_sha == PLAN["target_sha"]
  else:
    assert result.outcome is None and result.pending == pending


def _replace_world(world, monkeypatch, *, rebuilds):
  state, _ = world
  state["status"] = _status(unfinished_update=_PREPARED_REPLACE)
  state["preview"] = _preview(available=False, activation=_IMAGE_PREVIEW)

  async def rebuild(**plan):
    rebuilds.append(plan)
    return {"state": "queued"}

  monkeypatch.setattr(runner.auth, "write_service_token", lambda *_: None)
  monkeypatch.setattr(runner.deployment_control, "request_reviewed_rebuild", rebuild)


def test_a_prepared_container_update_is_replaced_(world, monkeypatch):
  rebuilds: list[dict] = []
  _replace_world(world, monkeypatch, rebuilds=rebuilds)

  result = asyncio.run(runner.run_update(_OwnerSession, _schedule()))

  assert [{k: v for k, v in plan.items() if k != "db"} for plan in rebuilds] == [PLAN]
  assert result.outcome is None and result.pending["stage"] == "container"


def test_an_agent_prepared_container_update_is_replaced(world, monkeypatch):
  rebuilds: list[dict] = []
  _replace_world(world, monkeypatch, rebuilds=rebuilds)
  state = {"schedule": _schedule(),
           "pending": record.pending_step("agent", "2" * 40, "resolver-chat")}

  result = asyncio.run(runner.advance_pending(_OwnerSession, state))

  assert len(rebuilds) == 1
  assert result.pending["stage"] == "container" and result.pending["chat_id"] == "resolver-chat"


@pytest.mark.parametrize("action", ["restart", "replace"])
def test_agent_wait_does_not_finish_another_release(world, monkeypatch, action):
  rebuilds = []
  _replace_world(world, monkeypatch, rebuilds=rebuilds)
  state, _ = world
  state["status"] = _status(unfinished_update={**_PREPARED_REPLACE, "action": action})
  pending = record.pending_step("agent", "3" * 40, "original")
  result = asyncio.run(runner.advance_pending(_OwnerSession, {"schedule": _schedule(), "pending": pending}))

  assert rebuilds == []
  assert result == runner.RunResult("needs_help", "3" * 40, "original")


def _stopped_for_owner(outcome: str) -> dict:
  saved = {"schedule": _schedule(), "last_handled": record.iso(record.now()), "pending": None}
  record.record_run(saved, outcome, target_sha="2" * 40, chat_id="resolver-chat")
  record.write_state(saved)
  return saved["last_run"]


def _left_unconfirmed(schedule) -> None:
  target = PLAN["target_sha"]
  saved = {"schedule": schedule, "last_handled": record.iso(record.now()), "pending": None,
           "unconfirmed": {"target_sha": target, "chat_id": None}}
  record.record_run(saved, "unconfirmed", target_sha=target)
  record.write_state(saved)


def test_cancelling_an_unconfirmed_update_stops_watching_it(world):
  _left_unconfirmed(_schedule())

  record.drop_cancelled_update(PLAN["target_sha"])

  saved = record.read_state()
  assert (saved["owner_step"], saved["unconfirmed"]) == (None, None)


def test_a_turned_off_schedule_stops_watching_an_unconfirmed_update_that_did_not_land(world):
  state, _ = world
  _left_unconfirmed(AutoUpdateSchedule())
  state["status"] = _status(state="available", installed_release_sha="1" * 40)

  asyncio.run(runner.tick(_Session))

  saved = record.read_state()
  assert (saved["owner_step"], saved["unconfirmed"]) == (None, None)


def test_a_run_waiting_for_finish_reads_updated_once_finished_elsewhere(world):
  # The run stopped at "choose Finish update"; an update agent or the owner
  # then finished it, so Last run must not keep asking for Finish update.
  state, calls = world
  stopped = _stopped_for_owner("container_ready")

  asyncio.run(runner.tick(_Session))
  last = record.read_state()["last_run"]

  assert (last["outcome"], last["target_sha"], last["at"]) == ("updated", "2" * 40, stopped["at"])
  assert not any(call[0] == "notify" for call in calls)


def test_a_run_waiting_for_the_owner_keeps_its_line_until_installed(world):
  state, _ = world
  state["status"] = _status(installed_release_sha="1" * 40)
  _stopped_for_owner("needs_review")

  asyncio.run(runner.tick(_Session))

  assert record.read_state()["last_run"]["outcome"] == "needs_review"


def test_a_newer_installed_release_finishes_a_run_that_waited_for_review(world):
  # Review update offers the latest release, often newer than the run's target.
  state, _ = world
  state["status"] = _status(installed_release_sha="3" * 40)
  state["contained"].add(("2" * 40, "3" * 40))
  stopped = _stopped_for_owner("needs_review")

  asyncio.run(runner.tick(_Session))
  last = record.read_state()["last_run"]

  assert (last["outcome"], last["at"]) == ("updated", stopped["at"])


@pytest.mark.parametrize("installed", [PLAN["target_sha"], "3" * 40])
def test_finished_postponed_restart_does_not_restart_later_local_edits(world, monkeypatch, installed):
  state, calls = world
  target = PLAN["target_sha"]
  _stopped_for_owner("restart_postponed")
  record.update_state(lambda saved: saved.update(owed_restart=target))
  state["contained"].add((target, installed))
  state["status"] = _status(installed_release_sha=installed)

  asyncio.run(runner.tick(_Session))

  saved = record.read_state()
  assert saved["last_run"]["outcome"] == "updated"
  state["status"] = _status(needs_restart=True, installed_release_sha=installed)
  state["preview"] = _preview(available=False)
  monkeypatch.setattr(runner, "due_slot", lambda *_: record.now())
  asyncio.run(runner.tick(_Session))
  assert record.read_state()["pending"] is None
  assert calls == []
  assert saved["owed_restart"] is None


def test_a_proxy_edit_does_not_hide_a_postponed_restart_from_catch_up(world, monkeypatch):
  # A local proxy edit outranks the server restart, so ``needs_restart`` is
  # False while ``server_restart`` is still required: the restart is not done.
  state, calls = world
  target = PLAN["target_sha"]
  _stopped_for_owner("restart_postponed")
  record.update_state(lambda saved: saved.update(owed_restart=target))
  state["status"] = _status(activation={
    "required_actions": ["server_restart", "proxy_reload"], "level": "proxy_reload"})

  asyncio.run(runner.tick(_Session))

  saved = record.read_state()
  assert saved["last_run"]["outcome"] == "restart_postponed"
  assert saved["owed_restart"] == target
  # With the proxy edit reverted, the next scheduled run retries the restart.
  state["status"] = _status(needs_restart=True, activation={
    "required_actions": ["server_restart"], "level": "server_restart"})
  state["preview"] = _preview(available=False)
  monkeypatch.setattr(runner, "due_slot", lambda *_: record.now())
  asyncio.run(runner.tick(_Session))
  assert record.read_state()["pending"]["stage"] == "restart"
  assert calls == []


def test_a_proxy_edit_does_not_hide_an_unconfirmed_restart_from_catch_up(world):
  # The same hidden restart, for an update left unconfirmed while waiting to
  # restart: it stays watched and owed until the server restart is done.
  state, calls = world
  target = PLAN["target_sha"]
  _left_unconfirmed(_schedule())
  record.update_state(lambda saved: saved.update(owed_restart=target))
  state["status"] = _status(activation={
    "required_actions": ["server_restart", "proxy_reload"], "level": "proxy_reload"})

  asyncio.run(runner.tick(_Session))

  saved = record.read_state()
  assert saved["last_run"]["outcome"] == "unconfirmed"
  assert saved["unconfirmed"]["target_sha"] == saved["owed_restart"] == target
  assert calls == []

  state["status"] = _status(activation={"required_actions": ["proxy_reload"], "level": "proxy_reload"})
  asyncio.run(runner.tick(_Session))

  saved = record.read_state()
  assert saved["last_run"]["outcome"] == "updated"
  assert (saved["unconfirmed"], saved["owed_restart"]) == (None, None)


def test_later_local_restart_and_proxy_edits_do_not_hold_back_a_finished_update(world):
  # A container update finished elsewhere owes no restart; later local backend
  # and proxy edits require one, but that restart is theirs, not the run's.
  state, _ = world
  stopped = _stopped_for_owner("container_ready")
  state["status"] = _status(activation={
    "required_actions": ["server_restart", "proxy_reload"], "level": "proxy_reload"})

  asyncio.run(runner.tick(_Session))

  last = record.read_state()["last_run"]
  assert (last["outcome"], last["at"]) == ("updated", stopped["at"])


def test_a_proxy_edit_alone_does_not_hold_back_a_finished_restart(world):
  state, _ = world
  target = PLAN["target_sha"]
  _stopped_for_owner("restart_postponed")
  record.update_state(lambda saved: saved.update(owed_restart=target))
  state["status"] = _status(activation={"required_actions": ["proxy_reload"], "level": "proxy_reload"})

  asyncio.run(runner.tick(_Session))

  saved = record.read_state()
  assert saved["last_run"]["outcome"] == "updated"
  assert saved["owed_restart"] is None


def test_a_newer_release_that_does_not_carry_the_target_keeps_the_line(world):
  state, _ = world
  state["status"] = _status(installed_release_sha="3" * 40)
  _stopped_for_owner("needs_review")

  asyncio.run(runner.tick(_Session))

  assert record.read_state()["last_run"]["outcome"] == "needs_review"


def test_a_skipped_run_names_no_release_so_nothing_watches_for_one(world, monkeypatch):
  state, calls = world
  state["status"] = _status(installed_release_sha="3" * 40)
  saved = {"schedule": _schedule(), "last_handled": record.iso(record.now()), "pending": None}
  record.record_run(saved, "skipped_unfinished")
  record.write_state(saved)
  statuses: list[int] = []
  monkeypatch.setattr(
    runner.platform_update, "platform_status", lambda **_: statuses.append(1) or state["status"],
  )

  asyncio.run(runner.tick(_Session))

  assert record.read_state()["last_run"]["outcome"] == "skipped_unfinished"
  assert statuses == []


def test_only_a_run_waiting_on_that_exact_release_owns_the_agents_finish(world):
  record.write_state({"schedule": _schedule(), "pending": record.pending_step("agent", "2" * 40, "c")})

  assert record.automatic_run_awaits_agent("2" * 40)
  assert not record.automatic_run_awaits_agent("3" * 40)
  record.write_state({"schedule": _schedule(), "pending": record.pending_step("restart", "2" * 40)})
  assert not record.automatic_run_awaits_agent("2" * 40)


# ── the Settings dot: is a step still the owner's to take? ────────────────

@pytest.mark.parametrize("outcome,expected", [
  ("needs_review", True), ("container_ready", True), ("checks_failed", True),
  ("needs_help", True), ("restart_postponed", True), ("turned_off", True),
  # Cancelling the agent's merge is the owner's own choice; the rest ask nothing.
  ("stopped_overlap", False), ("agent_fixing", False), ("updated", False),
  ("no_update", False), ("failed", False), ("skipped_unfinished", False),
])
def test_only_outcomes_that_leave_the_owner_a_step_light_the_dot(world, outcome, expected):
  _stopped_for_owner(outcome)

  assert record.view()["needs_owner"] is expected


def test_a_step_still_under_way_does_not_light_the_dot(world):
  saved = {"schedule": _schedule(), "pending": record.pending_step("restart", "2" * 40)}
  record.record_run(saved, "restart_postponed", target_sha="2" * 40)
  record.write_state(saved)

  assert record.view()["needs_owner"] is False


def test_a_skipped_run_keeps_the_line_that_waits_for_the_owner(world, monkeypatch):
  # An agent's merge ran past its limit: the run asks for help. The next
  # scheduled run finds that update unfinished and must not bury the line.
  state, calls = world
  state["status"] = _status(state="conflict", unfinished_update={"stage": "merge", "target_sha": "2" * 40})
  stuck = record.pending_step("agent", "2" * 40, "resolver-chat")
  stuck["since"] = record.iso(record.now() - runner.PENDING_LIMIT - timedelta(minutes=1))
  record.write_state({"schedule": _schedule(), "last_handled": None, "pending": stuck})
  monkeypatch.setattr(runner, "due_slot", lambda *_: record.now())

  asyncio.run(runner.tick(_Session))
  asked = record.read_state()["last_run"]
  asyncio.run(runner.tick(_Session))

  assert asked["outcome"] == "needs_help"
  assert record.read_state()["last_run"] == asked and record.view()["needs_owner"] is True
  assert [call for call in calls if call[0] == "notify"] == [("notify", "needs_help")]


def _schedule_turned_off(outcome: str) -> None:
  _stopped_for_owner(outcome)
  record.update_state(lambda saved: saved.update(schedule=AutoUpdateSchedule(enabled=False)))


def test_with_the_schedule_off_the_dot_goes_once_nothing_is_half_done(world):
  # No later run re-checks a declined update, so the line stops asking.
  state, _ = world
  state["status"] = _status(state="available", installed_release_sha="1" * 40)
  _schedule_turned_off("needs_review")

  asyncio.run(runner.tick(_Session))

  assert record.view()["needs_owner"] is False
  assert record.read_state()["last_run"]["outcome"] == "needs_review"


@pytest.mark.parametrize("half_done", [
  {"needs_restart": True},
  {"unfinished_update": {"stage": "finish", "action": "restart", "target_sha": "2" * 40},
   "installed_release_sha": "1" * 40},
])
def test_with_the_schedule_off_a_half_done_update_keeps_the_dot(world, half_done):
  state, _ = world
  state["status"] = _status(**half_done)
  _schedule_turned_off("turned_off")

  asyncio.run(runner.tick(_Session))

  assert record.view()["needs_owner"] is True


def _tick_due(monkeypatch) -> None:
  monkeypatch.setattr(runner, "due_slot", lambda *_: record.now())
  asyncio.run(runner.tick(_Session))


def _failing_check(**_):
  raise runner.platform_update.PlatformUpdateError("fetch_failed")


def test_a_failed_check_is_recorded_without_dismissing_the_owners_step(world, monkeypatch):
  state, _ = world
  state["status"] = _status(
    state="conflict", installed_release_sha="1" * 40,
    unfinished_update={"stage": "resolve", "target_sha": "2" * 40},
  )
  _stopped_for_owner("needs_help")
  check = runner.platform_update.check_for_updates

  monkeypatch.setattr(runner.platform_update, "check_for_updates", _failing_check)
  _tick_due(monkeypatch)
  assert record.read_state()["last_run"]["outcome"] == "failed"
  assert record.view()["needs_owner"] is True

  monkeypatch.setattr(runner.platform_update, "check_for_updates", check)
  _tick_due(monkeypatch)
  assert record.read_state()["last_run"]["outcome"] == "skipped_unfinished"
  assert record.view()["needs_owner"] is True


def test_a_failed_check_keeps_a_postponed_restart_owed(world, monkeypatch):
  state, _ = world
  state["status"] = _status(needs_restart=True)
  state["preview"] = _preview(available=False)
  _stopped_for_owner("restart_postponed")
  record.update_state(lambda saved: saved.update(owed_restart="2" * 40))
  check = runner.platform_update.check_for_updates

  monkeypatch.setattr(runner.platform_update, "check_for_updates", _failing_check)
  _tick_due(monkeypatch)
  assert record.view()["needs_owner"] is True

  monkeypatch.setattr(runner.platform_update, "check_for_updates", check)
  _tick_due(monkeypatch)
  assert record.read_state()["pending"]["stage"] == "restart"


def test_a_step_kept_through_a_failed_check_goes_once_the_release_is_installed(world, monkeypatch):
  state, _ = world
  state["status"] = _status(installed_release_sha="1" * 40)
  _stopped_for_owner("needs_review")
  monkeypatch.setattr(runner.platform_update, "check_for_updates", _failing_check)
  _tick_due(monkeypatch)
  monkeypatch.setattr(runner, "due_slot", lambda *_: None)
  state["status"] = _status()

  asyncio.run(runner.tick(_Session))

  assert record.view()["needs_owner"] is False
  # The line still tells what the last run did.
  assert record.read_state()["last_run"]["outcome"] == "failed"


@pytest.mark.parametrize("cancelled,lit", [("2" * 40, False), ("3" * 40, True)])
def test_cancelling_an_update_drops_only_the_step_for_that_release(world, monkeypatch, cancelled, lit):
  # The agent's merge ran past its limit, then the owner cancelled it. The
  # schedule is still on, so nothing else would put the dot out.
  _stopped_for_owner("needs_help")

  async def released():
    return None

  monkeypatch.setattr(platform_routes.deployment_control, "release_ended_binding", released)
  monkeypatch.setattr(
    platform_routes.platform_update, "cancel_unfinished_update",
    lambda: {"target_sha": cancelled, "stage": "resolve"},
  )

  asyncio.run(platform_routes.cancel_unfinished_platform_update(None))

  assert record.view()["needs_owner"] is lit


def _cancel(target: str) -> None:
  record.drop_cancelled_update(target)


@pytest.mark.parametrize("stage", ["agent", "restart"])
def test_cancelling_settles_the_step_a_run_still_waits_on(world, stage):
  state, calls = world
  state["status"] = _status(state="available", installed_release_sha="1" * 40)
  record.write_state({
    "schedule": _schedule(), "pending": record.pending_step(stage, "2" * 40, "resolver-chat"),
  })

  _cancel("2" * 40)
  asyncio.run(runner.tick(_Session))

  assert record.read_state()["pending"] is None
  assert record.view()["needs_owner"] is False
  assert not [call for call in calls if call[0] == "notify"]


def test_cancelling_an_agent_merge_does_not_leave_it_reading_as_under_way(world):
  def mutate(saved):
    record.record_run(saved, "agent_fixing", target_sha="2" * 40)
    saved["pending"] = record.pending_step("agent", "2" * 40)
  record.update_state(mutate)

  _cancel("2" * 40)

  assert record.read_state()["last_run"]["outcome"] == "stopped_overlap"


def test_cancelling_another_release_keeps_the_waiting_step(world):
  record.write_state({"schedule": _schedule(), "pending": record.pending_step("agent", "2" * 40)})

  _cancel("3" * 40)

  assert record.read_state()["pending"]["target_sha"] == "2" * 40


def test_a_tick_that_overlaps_a_cancel_records_nothing(world, monkeypatch):
  state, calls = world
  state["status"] = _status(state="conflict", installed_release_sha="1" * 40)
  record.write_state({"schedule": _schedule(), "pending": record.pending_step("agent", "2" * 40)})

  def cancelled_meanwhile(pending):
    _cancel("2" * 40)
    return runner.RunResult("needs_help", "2" * 40)

  monkeypatch.setattr(runner, "_until_limit", cancelled_meanwhile)
  asyncio.run(runner.tick(_Session))

  assert record.read_state().get("last_run") is None
  assert record.view()["needs_owner"] is False
  assert not [call for call in calls if call[0] == "notify"]


@pytest.mark.parametrize("contained,lit", [(False, False), (True, True)])
def test_with_the_schedule_off_only_an_update_that_can_finish_the_release_keeps_the_dot(
  world, contained, lit,
):
  state, _ = world
  if contained:
    state["contained"].add(("2" * 40, "3" * 40))
  state["status"] = _status(
    installed_release_sha="1" * 40,
    unfinished_update={"stage": "finish", "action": "restart", "target_sha": "3" * 40},
  )
  _schedule_turned_off("needs_review")

  asyncio.run(runner.tick(_Session))

  assert record.view()["needs_owner"] is lit


def test_the_shell_hears_every_change_of_the_record_including_silent_ones(world):
  saved = {"schedule": AutoUpdateSchedule(enabled=False), "pending": record.pending_step("restart", "2" * 40)}
  record.write_state(saved)
  events = get_system_broadcast().subscribe()
  try:
    asyncio.run(runner.tick(_Session))  # turned_off: no notification
    assert events.get_nowait() == {"type": "platform_auto_update_changed"}
    record.update_state(lambda _: None)
    assert events.empty()
  finally:
    get_system_broadcast().unsubscribe(events)
