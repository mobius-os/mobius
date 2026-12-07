"""A pre-Goal helper is owned only after task-scoped adoption."""
from app import models
from app.chat_handoffs import native_goal_handoffs
from app.chat_writer import GoalPromotionRejected, PromoteRunToGoal, get_writer, create_chat
from app.delegations import adopt_goal_helpers, uncounted_goal_helpers
from app.goal_plans import GoalPlanError, serialize_plan
from app.goals import update_goal_record
import pytest


def _rows(db, chat):
  first = models.ChatRun(id="pre-goal", chat_id=chat.id, root_run_id="pre-goal",
                         status="completed")
  second = models.ChatRun(id="promoting", chat_id=chat.id, root_run_id="promoting",
                          status="running")
  child = create_chat(id="adoption-child", title="Build and test", messages=[])
  helper = models.Delegation(
    id="helper-1", parent_chat_id=chat.id, parent_root_run_id=first.id,
    task_key="build", child_chat_id=child.id,
    provider="codex", scope="write", cwd="/tmp", prompt_sha256="a" * 64,
    notify_parent_on_complete=True,
  )
  child_run = models.ChatRun(id="child-running", chat_id=child.id,
                             root_run_id="child-running", status="running")
  db.add_all([first, second, child, helper, child_run]); db.commit()
  return second, helper, child_run


def test_promote_adopts_prior_turn_helper_and_counts_handoff(db, chat):
  run, helper, _ = _rows(db, chat)
  result = get_writer()._promote_run_to_goal(db, PromoteRunToGoal(
    chat_id=chat.id, run_token=run.id, objective="Ship it",
    tasks=[{"id": "build-task", "title": "Build", "status": "running", "helper": "build"}],
  ))
  assert not isinstance(result, GoalPromotionRejected)
  db.refresh(helper)
  assert (helper.goal_id, helper.goal_task_id) == (result["goal_id"], "build-task")
  goal = db.get(models.ChatGoal, result["goal_id"])
  assert "helper" not in goal.plan_json["tasks"][0]
  assert native_goal_handoffs(db, goal).prevents_settlement
  plan = serialize_plan(db, run, goal)
  assert "build" in plan["summary"]["completion_blockers"]
  assert any(node["id"] == helper.id for node in plan["delegations"])
  assert result["uncounted_helpers"] == []


def test_update_adopts_prior_turn_helper(db, chat):
  run, helper, _ = _rows(db, chat)
  helper.notify_parent_on_complete = False
  db.commit()
  result = get_writer()._promote_run_to_goal(db, PromoteRunToGoal(
    chat_id=chat.id, run_token=run.id, objective="Ship it",
    tasks=[{"id": "build", "title": "Build", "status": "running"}],
  ))
  goal = db.get(models.ChatGoal, result["goal_id"])
  assert uncounted_goal_helpers(db, chat.id)[0]["helper_id"] == helper.id
  from app.goals import scoped_goal_context
  brief = scoped_goal_context(db, goal, brief=True)
  assert brief["uncounted_helpers"][0]["helper_id"] == helper.id
  assert "helper" in brief["uncounted_helper_instruction"]
  from app.routes.goal_plans import _goal_summary
  assert _goal_summary(db, goal)["uncounted_helpers"][0] == brief["uncounted_helpers"][0]
  revision = goal.revision
  update_goal_record(db, run, goal, goal.revision,
                     tasks=[{"id": "build", "helper": helper.id}])
  assert goal.revision == revision + 1
  db.refresh(helper)
  assert helper.goal_id == goal.id and helper.goal_task_id == "build"
  assert helper.notify_parent_on_complete
  assert native_goal_handoffs(db, goal).prevents_settlement
  assert "uncounted_helpers" not in scoped_goal_context(db, goal)


def test_promotion_retains_same_turn_helper_sweep(db, chat):
  run, helper, _ = _rows(db, chat)
  helper.parent_root_run_id = run.id
  db.commit()
  result = get_writer()._promote_run_to_goal(db, PromoteRunToGoal(
    chat_id=chat.id, run_token=run.id, objective="Ship it"))
  assert not isinstance(result, GoalPromotionRejected)
  db.refresh(helper)
  assert helper.goal_id == result["goal_id"]
  assert result["uncounted_helpers"] == []


def test_same_turn_finished_helper_is_adopted_but_earlier_result_is_not(db, chat):
  run, helper, child_run = _rows(db, chat)
  child_run.status = "completed"
  helper.parent_root_run_id = run.id
  db.commit()
  result = get_writer()._promote_run_to_goal(db, PromoteRunToGoal(
    chat_id=chat.id, run_token=run.id, objective="Ship it"))
  db.refresh(helper)
  assert helper.goal_id == result["goal_id"]
  assert result["uncounted_helpers"] == []


def test_earlier_settled_unconsumed_result_is_named_but_not_adoptable(db, chat):
  run, helper, child_run = _rows(db, chat)
  child_run.status = "completed"
  db.commit()
  result = get_writer()._promote_run_to_goal(db, PromoteRunToGoal(
    chat_id=chat.id, run_token=run.id, objective="Ship it"))
  assert result["uncounted_helpers"][0]["status"] == "completed"
  assert result["uncounted_helpers"][0]["adoptable"] is False
  from app.goals import scoped_goal_context
  brief = scoped_goal_context(db, db.get(models.ChatGoal, result["goal_id"]))
  assert "list_agents(helper=helper_id)" in brief["uncounted_helper_instruction"]
  with pytest.raises(GoalPlanError, match="settled"):
    adopt_goal_helpers(db, chat.id, result["goal_id"],
                       [{"id": "build", "helper": helper.id}])
  assert helper.goal_id is None
  helper.delivered_run_id = child_run.id
  db.commit()
  assert uncounted_goal_helpers(db, chat.id) == []


def test_unowned_helper_notices_are_bounded_and_brief_titles_are_trimmed(db, chat):
  from app.context_budget import TITLE_CHARS
  from app.goals import scoped_goal_context
  run, _helper, _child_run = _rows(db, chat)
  for index in range(6):
    child = create_chat(id=f"notice-child-{index}", title="T" * 256, messages=[])
    db.add_all([child, models.Delegation(
      id=f"notice-{index}", parent_chat_id=chat.id,
      parent_root_run_id="pre-goal", task_key=f"notice-{index}",
      child_chat_id=child.id, provider="codex",
      scope="write", cwd="/tmp", prompt_sha256="a" * 64,
      startup_prompt="Work",
    )])
  db.commit()
  promoted = get_writer()._promote_run_to_goal(db, PromoteRunToGoal(
    chat_id=chat.id, run_token=run.id, objective="Ship it"))
  assert len(promoted["uncounted_helpers"]) == 5
  assert promoted["uncounted_helpers_omitted"] == 2
  brief = scoped_goal_context(db, db.get(models.ChatGoal, promoted["goal_id"]), brief=True)
  assert len(brief["uncounted_helpers"]) == 5
  assert brief["uncounted_helpers_omitted"] == 2
  assert all(len(item["title"]) <= TITLE_CHARS for item in brief["uncounted_helpers"])


def test_explicit_adoption_reconciles_nested_result_scope(db, chat):
  from app.delegations import (own_helper_statuses, delegation_source_work_id,
    available_delegation_results, activity_continuation_delivery_source_work_id)
  from app.goal_plans import goal_assignment, goal_helper_tree
  run, helper, child_run = _rows(db, chat)
  grandchat = create_chat(id="nested-chat", title="Nested", messages=[])
  nested = models.Delegation(
    id="nested-helper", parent_chat_id=helper.child_chat_id,
    parent_root_run_id=child_run.id, task_key="nested",
    child_chat_id=grandchat.id, provider="codex", scope="write", cwd="/tmp",
    prompt_sha256="b" * 64, notify_parent_on_complete=True,
  )
  db.add_all([grandchat, nested, models.ChatRun(
    id="nested-run", chat_id=grandchat.id, root_run_id="nested-run", status="running")])
  db.commit()
  promoted = get_writer()._promote_run_to_goal(db, PromoteRunToGoal(
    chat_id=chat.id, run_token=run.id, objective="Ship it",
    tasks=[{"id": "build", "title": "Build", "helper": helper.id}],
  ))
  goal = db.get(models.ChatGoal, promoted["goal_id"])
  assert nested.goal_id == goal.id
  assert delegation_source_work_id(nested) == goal.id
  assert goal_assignment(db, grandchat.id).goal.id == goal.id
  assert goal_helper_tree(db, run, goal)[0]["children"][0]["id"] == nested.id
  assert "nested" in serialize_plan(db, run, goal)["summary"]["completion_blockers"]
  assert [item["id"] for item in own_helper_statuses(db, helper.child_chat_id,
                                                       child_run.id)] == [nested.id]
  assert activity_continuation_delivery_source_work_id(
    db, helper.child_chat_id, child_run.id) == goal.id
  db.get(models.ChatRun, "nested-run").status = "completed"
  db.commit()
  assert [row.id for row in available_delegation_results(
    db, helper.child_chat_id, source_work_id=goal.id)] == [nested.id]
  assert available_delegation_results(
    db, helper.child_chat_id, source_work_id=child_run.id) == []
  from app.delegations import _plan_parent_wake
  child_run.status = "completed"
  run.status = "completed"
  db.commit()
  nested_wake = _plan_parent_wake(helper.child_chat_id, goal.id)
  assert nested_wake is not None and nested_wake.source_work_id == goal.id
  coordinator_wake = _plan_parent_wake(chat.id, goal.id)
  assert coordinator_wake is not None and coordinator_wake.source_work_id == goal.id
  from app.chat_writer import StartActivityContinuation, StartContinuationBlocked
  received = get_writer().submit(StartActivityContinuation(
    chat_id=helper.child_chat_id, root_run_id=nested_wake.root_run_id,
    run_token=nested_wake.run_token, source_work_id=nested_wake.source_work_id,
    activity_id=nested_wake.activity_id,
  )).result(timeout=5)
  assert not isinstance(received, StartContinuationBlocked)
  db.expire_all()
  delivery = db.get(models.ChatRun, nested_wake.run_token).activity_delivery_json
  assert delivery == {"delegation_ids": [nested.id], "source_work_id": goal.id}


def test_simultaneous_adoptions_choose_one_owner(db, chat):
  from concurrent.futures import ThreadPoolExecutor
  from threading import Barrier
  run, helper, _ = _rows(db, chat)
  chat_id, run_id, helper_id = chat.id, run.id, helper.id
  barrier = Barrier(3)
  def submit(task_id):
    barrier.wait()
    return get_writer().submit(PromoteRunToGoal(
      chat_id=chat_id, run_token=run_id, objective="Ship it",
      tasks=[{"id": task_id, "title": task_id, "helper": helper_id}],
    )).result(timeout=5)
  with ThreadPoolExecutor(max_workers=2) as pool:
    first = pool.submit(submit, "first")
    second = pool.submit(submit, "second")
    barrier.wait()
    results = [first.result(timeout=10), second.result(timeout=10)]
  assert sum(not isinstance(result, GoalPromotionRejected) for result in results) == 1
  db.expire_all()
  owner = next(result for result in results if not isinstance(result, GoalPromotionRejected))
  adopted = db.get(models.Delegation, helper.id)
  assert adopted.goal_id == owner["goal_id"]
  assert adopted.goal_task_id in {"first", "second"}
  assert db.query(models.ChatGoal).filter_by(chat_id=chat.id).count() == 1


def test_adoption_racing_completion_and_result_receipt_has_one_disposition(db, chat):
  from concurrent.futures import ThreadPoolExecutor
  from threading import Barrier
  from app.database import SessionLocal
  from app.delegations import available_delegation_results, record_result_read_by_parent
  run, helper, child_run = _rows(db, chat)
  chat_id, run_id, helper_id, child_run_id = chat.id, run.id, helper.id, child_run.id
  barrier = Barrier(3)
  def adopt():
    barrier.wait()
    return get_writer().submit(PromoteRunToGoal(
      chat_id=chat_id, run_token=run_id, objective="Ship it",
      tasks=[{"id": "build", "title": "Build", "helper": helper_id}],
    )).result(timeout=5)
  def finish_and_read():
    barrier.wait()
    with SessionLocal() as other:
      other.get(models.ChatRun, child_run_id).status = "completed"
      other.commit()
      row = other.get(models.Delegation, helper_id)
      assert record_result_read_by_parent(other, row)
      other.commit()
  with ThreadPoolExecutor(max_workers=2) as pool:
    adopted = pool.submit(adopt)
    completed = pool.submit(finish_and_read)
    barrier.wait()
    outcome = adopted.result(timeout=10)
    completed.result(timeout=10)
  db.expire_all()
  row = db.get(models.Delegation, helper_id)
  assert row.delivered_run_id == child_run_id
  assert row.incorporated_run_id == child_run_id
  if isinstance(outcome, GoalPromotionRejected):
    assert row.goal_id is None and "settled" in outcome.detail
  else:
    assert row.goal_id == outcome["goal_id"]
    assert available_delegation_results(db, chat_id, source_work_id=row.goal_id) == []


def test_promotion_refusal_rolls_back_goal_plan_and_adoption(db, chat):
  run, helper, _ = _rows(db, chat)
  result = get_writer()._promote_run_to_goal(db, PromoteRunToGoal(
    chat_id=chat.id, run_token=run.id, objective="Ship it",
    tasks=[{"id": "build", "title": "Build", "helper": "missing-helper"}],
  ))
  assert isinstance(result, GoalPromotionRejected)
  assert (result.reason, result.detail) == ("plan_invalid", "Helper missing-helper was not found")
  db.expire_all()
  assert db.query(models.ChatGoal).filter_by(chat_id=chat.id).count() == 0
  assert db.get(models.Delegation, helper.id).goal_id is None
  assert db.get(models.ChatRun, run.id).goal_id is None


def test_promotion_plan_cannot_finish_a_task_waiting_on_a_pre_goal_owner_request(db, chat):
  from app.owner_input_requests import record_request
  run, helper, _ = _rows(db, chat)
  record_request(db, chat_id=chat.id, run_id=None, goal_id=None, key="release-target",
                 spec={"prompt": "Which target?"}, blocks={"tasks": ["deploy"]})
  db.commit()
  result = get_writer()._promote_run_to_goal(db, PromoteRunToGoal(
    chat_id=chat.id, run_token=run.id, objective="Ship it",
    tasks=[{"id": "deploy", "title": "Deploy", "status": "completed", "helper": helper.id}],
  ))
  assert isinstance(result, GoalPromotionRejected)
  assert result.reason == "plan_invalid" and "release-target" in result.detail
  db.expire_all()
  assert db.query(models.ChatGoal).filter_by(chat_id=chat.id).count() == 0
  assert db.get(models.Delegation, helper.id).goal_id is None


def test_new_goal_promotion_refuses_unknown_task_fields(db, chat):
  run, _helper, _ = _rows(db, chat)
  result = get_writer()._promote_run_to_goal(db, PromoteRunToGoal(
    chat_id=chat.id, run_token=run.id, objective="Ship it",
    tasks=[{"id": "a", "title": "A", "parentid": "typo"}],
  ))
  assert isinstance(result, GoalPromotionRejected)
  assert result.reason == "plan_invalid" and "unknown fields for a: parentid" in result.detail
  db.expire_all()
  assert db.query(models.ChatGoal).filter_by(chat_id=chat.id).count() == 0


def test_promote_route_reports_plan_refusals_and_keeps_generic_fallback(client, db, chat, monkeypatch):
  from datetime import timedelta
  from app import auth as auth_mod
  from app.chat_writer import StartTurn
  get_writer().submit(StartTurn(
    chat_id=chat.id, run_token="route-turn",
    user_msg={"role": "user", "content": "Start", "cid": "owner-1", "ts": 1},
    title_source="Start", default_provider="codex",
  )).result(timeout=5)
  owner = db.query(models.Owner).first()
  token = auth_mod.create_agent_token(
    chat_id=chat.id, owner_username=owner.username, token_epoch=owner.token_epoch,
    run_id="route-turn", expires_delta=timedelta(minutes=5),
  )
  headers = {"Authorization": f"Bearer {token}"}
  response = client.post(f"/api/chats/{chat.id}/goal", headers=headers, json={
    "objective": "Ship it", "tasks": [{"id": "a", "title": "A", "helper": "missing"}]})
  assert response.status_code == 409
  assert response.json()["detail"] == "Helper missing was not found"
  monkeypatch.setattr(type(get_writer()), "_promote_run_to_goal",
                      lambda *_args: GoalPromotionRejected("goal_not_open"))
  response = client.post(f"/api/chats/{chat.id}/goal", headers=headers,
                         json={"objective": "Ship it"})
  assert response.status_code == 409
  assert response.json()["detail"] == "This turn cannot become a Goal."


def test_promote_into_existing_goal_applies_task_patch_without_erasing_plan(db, chat):
  run, helper, _ = _rows(db, chat)
  db.add(models.ChatGoal(id="retained", chat_id=chat.id, objective="Ship it",
    status="open", plan_json={"version": 1, "tasks": [
      {"id": "build", "title": "Build", "status": "running", "depends_on": []},
      {"id": "verify", "title": "Verify", "status": "pending", "depends_on": ["build"]},
    ]}, revision=1))
  db.commit()
  result = get_writer()._promote_run_to_goal(db, PromoteRunToGoal(
    chat_id=chat.id, run_token=run.id, objective="Ship it", resume_goal_id="retained",
    tasks=[{"id": "build", "helper": helper.id}],
  ))
  assert not isinstance(result, GoalPromotionRejected)
  goal = db.get(models.ChatGoal, "retained")
  assert [task["id"] for task in goal.plan_json["tasks"]] == ["build", "verify"]
  assert goal.plan_json["tasks"][0]["title"] == "Build"
  db.refresh(helper)
  assert (helper.goal_id, helper.goal_task_id) == (goal.id, "build")


@pytest.mark.parametrize("mutation, message", [
  ("other_chat", "another chat"),
  ("owned", "already belongs"),
  ("legacy_owned", "already belongs"),
  ("settled", "settled"),
  ("failed", "settled"),
  ("stopped", "settled"),
  ("cancelled", "settled"),
  ("app", "app or for source work"),
  ("source", "app or for source work"),
])
def test_adoption_refuses_unrelated_or_ineligible_helper(db, chat, mutation, message):
  _run, helper, child_run = _rows(db, chat)
  if mutation == "other_chat":
    owner = create_chat(id="other-owner", title="Other", messages=[])
    db.add(owner); helper.parent_chat_id = owner.id
  elif mutation == "owned":
    helper.goal_id = "some-goal"
  elif mutation == "legacy_owned":
    db.add(models.ChatGoal(id=helper.parent_root_run_id, chat_id=chat.id,
                           objective="Earlier Goal", status="open"))
  elif mutation == "settled":
    child_run.status = "completed"
  elif mutation in {"failed", "stopped"}:
    child_run.status = mutation
  elif mutation == "cancelled":
    from datetime import UTC, datetime
    helper.cancelled_at = datetime.now(UTC)
  elif mutation == "app":
    app = models.App(name="Test app", slug="adoption-app", source_dir="/tmp/a", jsx_source="")
    db.add(app); db.flush(); helper.app_id = app.id
  else:
    helper.source_work_id = "source-1"
  db.commit()
  if mutation == "legacy_owned":
    assert uncounted_goal_helpers(db, chat.id) == []
  with pytest.raises(GoalPlanError, match=message):
    adopt_goal_helpers(db, chat.id, "goal-1", [{"id": "build", "helper": helper.id}])
  db.refresh(helper)
  assert helper.goal_id != "goal-1"


@pytest.mark.asyncio
@pytest.mark.parametrize("adopted", [True, False, "race", "race_end_first"])
async def test_two_turn_writer_settlement_uses_explicit_adoption(db, chat, monkeypatch, adopted):
  """A turn-1 helper is not Goal work until turn 2 names it on a task."""
  from app import chat as chat_mod, chat_queue
  from app.broadcast import create_broadcast, remove_broadcast
  from app.chat_event_sink import ChatEventSink
  from app.chat_writer import StartTurn

  writer = get_writer()
  writer.submit(StartTurn(
    chat_id=chat.id, run_token="first-turn",
    user_msg={"role": "user", "content": "Start work", "cid": "owner-1", "ts": 1},
    title_source="Start work", default_provider="codex",
  )).result(timeout=5)
  child = create_chat(id="two-turn-child", title="Build and test", messages=[])
  db.add_all([child, models.Delegation(
    id="two-turn-helper", parent_chat_id=chat.id, parent_root_run_id="first-turn",
    task_key="build", child_chat_id=child.id,
    provider="codex", scope="write", cwd="/tmp", prompt_sha256="a" * 64,
    notify_parent_on_complete=True,
  ), models.ChatRun(id="two-turn-child-run", chat_id=child.id,
                    root_run_id="two-turn-child-run", status="running")])
  db.commit()
  monkeypatch.setattr(chat_mod, "_publish_chat_run_finished", lambda *_: None)
  scheduled = []
  monkeypatch.setattr(chat_mod, "_schedule_continuation", lambda **kw: scheduled.append(kw))
  bc = create_broadcast(chat.id)
  sink = ChatEventSink(bc, chat.id, run_token="first-turn")
  sink.publish({"type": "text", "content": "Helper is still working."})
  try:
    await chat_mod._complete_turn(bc=bc, sink=sink, db=db, chat_id=chat.id,
      run_gen=None, provider_id="codex", cost_usd=0, close_browser=False)
  finally:
    remove_broadcast(chat.id)
  writer.submit(StartTurn(
    chat_id=chat.id, run_token="second-turn",
    user_msg={"role": "user", "content": "Track this as a Goal", "cid": "owner-2", "ts": 3},
    title_source="Track this as a Goal", default_provider="codex",
  )).result(timeout=5)
  db.expire_all()
  db.get(models.ChatRun, "second-turn").provider_execution_admitted = True
  db.commit()
  tasks = [{"id": "build", "title": "Build", "status": "running"}]
  if adopted is True:
    tasks[0]["helper"] = "two-turn-helper"
  result = writer.submit(PromoteRunToGoal(
    chat_id=chat.id, run_token="second-turn", objective="Ship work", tasks=tasks,
  )).result(timeout=5)
  assert not isinstance(result, GoalPromotionRejected)
  goal = db.get(models.ChatGoal, result["goal_id"])
  assert native_goal_handoffs(db, goal).prevents_settlement is (adopted is True)
  assert bool(result["uncounted_helpers"]) is (adopted is not True)
  bc = create_broadcast(chat.id)
  sink = ChatEventSink(bc, chat.id, run_token="second-turn")
  sink.publish({"type": "text", "content": "Still working."})
  try:
    async def finish():
      return await chat_mod._complete_turn(bc=bc, sink=sink, db=db,
        chat_id=chat.id, run_gen=None, provider_id="codex", cost_usd=0,
        close_browser=False)
    if adopted in {"race", "race_end_first"}:
      from app.database import SessionLocal
      async def adopt_while_ending():
        async with chat_queue.get_transition_lock(chat.id):
          with SessionLocal() as other:
            owner = other.get(models.ChatRun, "second-turn")
            if owner.status != "running":
              return False
            target = other.get(models.ChatGoal, goal.id)
            update_goal_record(other, owner, target, target.revision,
              tasks=[{"id": "build", "helper": "two-turn-helper"}])
            return True
      import asyncio
      if adopted == "race_end_first":
        disposition, late = await asyncio.gather(finish(), adopt_while_ending())
      else:
        late, disposition = await asyncio.gather(adopt_while_ending(), finish())
    else:
      disposition = await finish()
  finally:
    remove_broadcast(chat.id)
  if adopted in {"race", "race_end_first"}:
    db.expire_all()
    owns = db.get(models.Delegation, "two-turn-helper").goal_id == goal.id
    assert owns is late
    assert disposition is (chat_queue.TerminalDisposition.EMPTY_TERMINAL_CLEARED
                           if owns else chat_queue.TerminalDisposition.CONTINUATION_PROMOTED)
    assert len(scheduled) == (0 if owns else 1)
  elif adopted:
    assert disposition is chat_queue.TerminalDisposition.EMPTY_TERMINAL_CLEARED
    assert scheduled == []
    from app.delegations import _plan_parent_wake
    db.expire_all()
    child_run = db.get(models.ChatRun, "two-turn-child-run")
    child_run.status = "completed"
    db.commit()
    wake = _plan_parent_wake(chat.id, goal.id)
    assert wake is not None and wake.source_work_id == goal.id
    from app.delegations import _deliver_parent_wake_once
    resumed = []
    async def record_resume(**kwargs):
      resumed.append(kwargs)
      return True
    monkeypatch.setattr("app.chat_start.start_programmatic_activity_continuation", record_resume)
    assert await _deliver_parent_wake_once(chat.id, goal.id)
    assert resumed[0]["source_work_id"] == goal.id
    from app.chat_writer import StartActivityContinuation, StartContinuationBlocked
    started = writer.submit(StartActivityContinuation(
      chat_id=chat.id, root_run_id=wake.root_run_id,
      run_token=wake.run_token, source_work_id=wake.source_work_id,
      activity_id=wake.activity_id,
    )).result(timeout=5)
    assert not isinstance(started, StartContinuationBlocked)
    db.expire_all()
    assert db.get(models.ChatRun, wake.run_token).goal_id == goal.id
  else:
    assert disposition is chat_queue.TerminalDisposition.CONTINUATION_PROMOTED
    assert len(scheduled) == 1
    assert "Helpers of this chat not owned by any Goal" in scheduled[0]["next_user"]["content"]
    assert "build (Build and test, helper_id two-turn-helper, running)" in scheduled[0]["next_user"]["content"]
