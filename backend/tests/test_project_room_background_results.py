"""Results of work an agent with the owner's whole reach started (helpers,
waits, Goal dependencies) never reach a shared project's room. They stay owed
and reach the chat once the owner trusts the project again."""

import asyncio
from datetime import timedelta

import pytest

from app import (
  chat as chat_mod, chat_start, chat_waits, delegations, goal_dependencies, models,
)
from app.chat_writer import PromotePending, get_writer
from app.goal_plans import GoalPlanError
from app.goals import update_goal_record
from app.timeutil import now_naive_utc
from tests.test_delegations import _seed_delegation, _seed_idle_parent_wake_root
from tests.test_goal_dependency_delivery import _dependency, _run, _source_claim
from tests.test_helper_owner_messages import _seed as _seed_helper
from tests.test_project_agent_access import (
  _bare_chat, _project, _run_turn, _share, _trust, _unshare,
)

SECRET = "SECRET from the owner's other files"


def _wait(db, chat_id, status="met", kind="command", id="w-1"):
  now = now_naive_utc()
  db.add(models.ChatWait(
    id=id, chat_id=chat_id, description=SECRET, condition_owner="CI", kind=kind,
    command="true" if kind == "command" else None, status=status, interval_secs=300,
    next_check_at=now - timedelta(seconds=1), due_at=now, deadline_at=now + timedelta(hours=1),
    met_at=now if status == "met" else None,
  ))
  db.commit()


def _helper(db, chat_id, *, status="completed", suffix="held"):
  _parent, _child, helper = _seed_delegation(
    db, suffix=suffix, parent_id=chat_id, child_status=status,
    result_blocks=[{"type": "text", "content": SECRET}],
  )
  _seed_idle_parent_wake_root(db, helper)
  return helper


def _starts(monkeypatch):
  starts = []

  async def start(**kwargs):
    starts.append(kwargs)
    return True

  for name in ("start_programmatic_activity_continuation", "start_programmatic_chat_continuation"):
    monkeypatch.setattr(chat_start, name, start)
  return starts


def _wake(chat_id):
  """Everything that would deliver a result by itself."""
  asyncio.run(chat_waits.sweep_due_waits())
  asyncio.run(delegations.deliver_results_after_parent_settled(chat_id))


@pytest.mark.asyncio
async def test_a_room_never_hears_of_the_owners_helpers_and_waits(client, auth, db, monkeypatch):
  project = _project(client, auth)
  chat = _bare_chat(db, project["id"])
  helper = _helper(db, chat.id)
  _wait(db, chat.id)
  member = _share(client, auth, project["id"])

  shared = await _run_turn(chat.id, monkeypatch)
  assert SECRET not in shared["user_message"] + shared["skill_text"]
  assert helper not in shared["user_message"]
  assert "_waits>" not in shared["user_message"]

  _unshare(client, auth, project["id"], member)
  still = await _run_turn(chat.id, monkeypatch)
  assert SECRET not in still["user_message"]

  _trust(client, auth, project["id"])
  trusted = await _run_turn(chat.id, monkeypatch)
  assert "<delegation_results>" in trusted["user_message"] and helper in trusted["user_message"]
  assert '"outcome":"met"' in trusted["user_message"]


def test_no_held_result_wakes_a_shared_projects_chat(client, auth, db, monkeypatch):
  starts = _starts(monkeypatch)
  project = _project(client, auth)
  chat = _bare_chat(db, project["id"])
  member = _share(client, auth, project["id"])
  # One helper was still working when the project was shared.
  helper = _helper(db, chat.id, status="running")
  run = db.query(models.ChatRun).filter_by(id="child-run-held").one()
  run.status = "completed"
  db.commit()
  _wait(db, chat.id)
  _wake(chat.id)
  assert starts == []
  db.expire_all()
  assert not (db.get(models.Chat, chat.id).pending_messages or [])
  wait = db.get(models.ChatWait, "w-1")
  assert chat_waits.wait_resume_blocker(db, wait) == "project_shared"
  # Nothing promises the shared chat a follow-up of the helper.
  assert delegations.background_helper_chat_ids(db, [chat.id]) == set()

  _unshare(client, auth, project["id"], member)
  _trust(client, auth, project["id"])
  _wake(chat.id)
  assert [start.get("activity_id") for start in starts if "activity_id" in start] == [helper]
  db.expire_all()
  [notice] = db.get(models.Chat, chat.id).pending_messages
  assert notice["cid"] == "wait-result-w-1"


def test_a_helpers_result_is_not_steered_into_a_shared_projects_turn(client, auth, db):
  project = _project(client, auth)
  chat = _bare_chat(db, project["id"])
  helper = _helper(db, chat.id)
  root = db.get(models.Delegation, helper).parent_root_run_id
  assert delegations._plan_result_steer(chat.id, root) is not None
  _share(client, auth, project["id"])
  assert delegations._plan_result_steer(chat.id, root) is None


def test_a_goal_dependencys_result_is_held_with_the_others(client, auth, db):
  project = _project(client, auth)
  chat = _bare_chat(db, project["id"])
  row = _dependency(db, chat, _run(db, chat, "goal-run", "goal"))
  goal = db.get(models.ChatGoal, "goal")
  assert goal_dependencies.dependency_delivery_blocker(db, row) is None
  _share(client, auth, project["id"])
  db.expire_all()
  assert goal_dependencies.dependency_delivery_blocker(db, row) == "project_shared"
  [handoff] = goal_dependencies.goal_dependency_handoffs(db, goal)
  assert handoff["automatic"] is False
  assert row.result_disposition is None and row.received_run_id is None


@pytest.mark.parametrize("edit", [{"complete": True}, {"defer": "The owner asked to stop here"}])
@pytest.mark.parametrize("kind", ["wait", "dependency", "unfinished dependency"])
def test_a_held_result_does_not_keep_the_shared_chats_goal_open(client, auth, db, kind, edit):
  project = _project(client, auth)
  chat = _bare_chat(db, project["id"])
  run = _run(db, chat, "goal-run", "goal")
  goal = db.get(models.ChatGoal, "goal")
  if kind == "wait":
    _wait(db, chat.id)
    row = db.get(models.ChatWait, "w-1")
    row.goal_id = goal.id
  else:
    row = _dependency(db, chat, run, settled=kind == "dependency")
    # The owner's agent never got it, and no agent in the room will.
    run.admitted_dependency_results_json = []
  db.commit()
  if kind != "unfinished dependency" or "defer" in edit:
    with pytest.raises(GoalPlanError, match=row.id):
      update_goal_record(db, run, goal, goal.revision, **edit)
    db.rollback()
  _share(client, auth, project["id"])
  db.expire_all()
  update_goal_record(db, run, goal, goal.revision, **edit)
  db.expire_all()
  if "defer" in edit:
    assert (goal.status, row.result_disposition) == ("stopped", None)
  else:
    assert (goal.status, row.result_disposition) == ("completed", "retired_by_goal_outcome")


def test_a_shared_projects_goal_cannot_be_deferred_past_a_restart_card(client, auth, db):
  project = _project(client, auth)
  chat = _bare_chat(db, project["id"])
  run = _run(db, chat, "goal-run", "goal")
  goal = db.get(models.ChatGoal, "goal")
  _wait(db, chat.id, "armed", "platform_activation")
  db.get(models.ChatWait, "w-1").goal_id = goal.id
  db.commit()
  _share(client, auth, project["id"])
  db.expire_all()
  with pytest.raises(GoalPlanError, match="wait:w-1"):
    update_goal_record(db, run, goal, goal.revision, defer="Later")


def test_no_follow_up_is_promised_for_work_still_under_way_elsewhere(client, auth, db):
  project = _project(client, auth)
  chat = _bare_chat(db, project["id"])
  source = _bare_chat(db, None)
  source_run = _run(db, source, "source-run", "source-goal")
  claim = _source_claim(db, source)
  row = _dependency(db, chat, _run(db, chat, "goal-run", "goal"), settled=False)
  row.target_claim_id, row.target_chat_id = claim.id, source.id
  row.target_acquisition_id = claim.acquisition_id
  source_run.status = "running"
  db.commit()
  goal = db.get(models.ChatGoal, "goal")
  [handoff] = goal_dependencies.goal_dependency_handoffs(db, goal)
  assert handoff["automatic"] is True
  _share(client, auth, project["id"])
  db.expire_all()
  # Continuing a Goal on hold brings its result no sooner.
  for status in ("open", "stopped"):
    goal.status = status
    [handoff] = goal_dependencies.goal_dependency_handoffs(db, goal)
    assert (handoff["automatic"], handoff["resume_blocker"]) == (False, "project_shared")


@pytest.mark.parametrize("child_status", ["running", "completed"])
def test_the_owner_reads_why_an_earlier_helper_takes_no_message(client, auth, db, child_status):
  project = _project(client, auth)
  helper = _seed_helper(db, "earlier", child_status=child_status)
  db.get(models.Chat, helper.parent_chat_id).project_id = project["id"]
  db.commit()
  _share(client, auth, project["id"])
  refused = client.post(f"/api/chats/{helper.child_chat_id}/messages", headers=auth, json={"content": "Go on."})
  assert refused.status_code == 409, refused.text
  detail = refused.json()["detail"]
  assert detail["reason"] == "project_shared"
  assert "once the project is private and trusted again" in detail["message"]


def test_results_queued_before_sharing_leave_the_queue_unread(client, auth, db):
  project = _project(client, auth)
  chat = _bare_chat(db, project["id"])
  helper = _helper(db, chat.id)
  _wait(db, chat.id)
  _provider, carrier = delegations._plan_result_steer(
    chat.id, db.get(models.Delegation, helper).parent_root_run_id,
  )
  chat.pending_messages = [
    {**carrier, "ts": 1},
    {"role": "user", "content": SECRET, "ts": 2, "cid": "wait-result-w-1", "hidden": True,
     "kind": chat_waits.WAIT_RESULT_MESSAGE_KIND, "source_work_id": None},
    {"role": "user", "content": "Go on.", "ts": 3, "cid": "typed"},
  ]
  db.commit()
  _share(client, auth, project["id"])
  promoted = get_writer().submit(
    PromotePending(chat_id=chat.id, run_token="next"),
  ).result(timeout=5)
  assert SECRET not in str(promoted["history"]) and "Go on." in str(promoted["history"])
  db.expire_all()
  assert not db.get(models.Chat, chat.id).pending_messages
  assert not delegations.current_result_delivered(db, db.get(models.Delegation, helper))
  assert db.get(models.ChatWait, "w-1").result_disposition is None


@pytest.mark.parametrize("filed", [False, True])
def test_sharing_cancels_the_waits_still_running(client, auth, db, monkeypatch, filed):
  """So does adding a chat to a project that is shared already."""
  project = _project(client, auth)
  chat = _bare_chat(db, None if filed else project["id"])
  other = _bare_chat(db, None)
  for id, chat_id, status, kind in (
    ("check", chat.id, "armed", "command"), ("timer", chat.id, "armed", "timer"),
    ("fired", chat.id, "met", "command"), ("restart", chat.id, "armed", "platform_activation"),
    ("elsewhere", other.id, "armed", "command"),
  ):
    _wait(db, chat_id, status, kind, id)
  if filed:
    _share(client, auth, project["id"])
    db.expire_all()
    assert db.get(models.ChatWait, "check").status == "armed"
    linked = client.put(f"/api/projects/{project['id']}/chats/{chat.id}/link", headers=auth)
    assert linked.status_code == 200, linked.text
  else:
    _share(client, auth, project["id"])
  db.expire_all()
  assert {row.id: row.status for row in db.query(models.ChatWait)} == {
    "check": "cancelled", "timer": "cancelled",
    # Its result stays owed; a Restart card keeps its own.
    "fired": "met", "restart": "armed", "elsewhere": "armed",
  }


def test_a_private_projects_chat_keeps_its_waits_and_results(client, auth, db, monkeypatch):
  monkeypatch.setattr(chat_mod, "is_chat_running", lambda _chat: False)
  starts = _starts(monkeypatch)
  project = _project(client, auth)
  chat = _bare_chat(db, None)
  helper = _helper(db, chat.id)
  _wait(db, chat.id, "armed", "timer")
  linked = client.put(f"/api/projects/{project['id']}/chats/{chat.id}/link", headers=auth)
  assert linked.status_code == 200, linked.text
  db.expire_all()
  assert db.get(models.ChatWait, "w-1").status == "armed"
  _wake(chat.id)
  assert [start.get("activity_id") for start in starts if "activity_id" in start] == [helper]
  db.expire_all()
  assert db.get(models.ChatWait, "w-1").status == "met"
