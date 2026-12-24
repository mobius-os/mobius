"""An open Goal always has a next-step owner, a follow-up, or a visible Resume.

When a run ends cleanly, settlement, the cross-chat source checks and the Goal
status read one answer to "who owns this Goal's next step". These tests pin
that no state leaves the Goal quiet, and that the automatic follow-up allowance
follows checklist progress rather than one pass per run lineage.
"""
from datetime import UTC, datetime, timedelta
import itertools

import pytest

from app import models, transcript_rows
from app.chat_writer import PromotePending, StartTurn, get_writer


STEPS = {"version": 1, "tasks": [
  {"id": "first", "title": "First", "status": "running", "depends_on": []},
  {"id": "second", "title": "Second", "status": "pending", "depends_on": []},
  {"id": "third", "title": "Third", "status": "pending", "depends_on": []},
]}


def _owner_goal_run(db, chat, *, plan=STEPS):
  get_writer().submit(StartTurn(
    chat_id=chat.id, run_token="owner-run",
    user_msg={"role": "user", "content": "Work through the list", "cid": "owner", "ts": 1},
    title_source="Work through the list", default_provider="codex",
  )).result(timeout=5)
  db.refresh(chat)
  run = db.get(models.ChatRun, "owner-run")
  run.goal_id = "goal"
  run.goal_objective = "Work through the list"
  run.provider_execution_admitted = True
  db.add(models.ChatGoal(id="goal", chat_id=chat.id, objective="Work through the list",
                         status="open", plan_json=plan, revision=1))
  db.commit()
  return run


def _reply(db, chat, run_id):
  transcript_rows.append(db, db.get(models.Chat, chat.id), {
    "role": "assistant", "id": run_id, "ts": 2,
    "blocks": [{"type": "text", "content": "Done with this step."}],
  })
  db.commit()


def _end_cleanly(db, chat, ending_run_token, successor="successor"):
  _reply(db, chat, ending_run_token)
  response = get_writer().submit(PromotePending(
    chat_id=chat.id, run_token=successor, ending_run_token=ending_run_token,
  )).result(timeout=5)
  db.expire_all()
  return response


def _admitted_follow_up(db, response):
  token = response["promoted"]["_run_token"]
  run = db.get(models.ChatRun, token)
  assert run.continuation_json["reason"] == "goal_settlement"
  run.provider_execution_admitted = True
  db.commit()
  return run


def _complete_task(db, run, task_id):
  from app.goals import update_goal_record
  goal = db.get(models.ChatGoal, "goal")
  update_goal_record(db, run, goal, goal.revision,
                     tasks=[{"id": task_id, "status": "completed"}])
  db.expire_all()


def _unfinished_notes(db, chat):
  return [block for message in transcript_rows.history(db.get(models.Chat, chat.id))
          for block in message.get("blocks") or []
          if block.get("code") == "goal_settlement_unfinished"]


def test_a_result_held_for_manual_resume_never_leaves_a_clean_ending_silent(db, chat):
  """A fired Wait whose carrier cannot run owns nothing: the owner sees Resume.

  Before, settlement (`prevents_settlement`) counted any Wait as an owner
  while the source checks (`progress_owned`) counted none, so this Goal got
  no follow-up, no note and no owner.
  """
  from app.chat_handoffs import goal_handoffs
  from app.goal_plans import _goal_handoff
  owner_run = _owner_goal_run(db, chat)
  earlier = datetime.now(UTC) - timedelta(hours=1)
  db.add(models.ChatWait(id="owed", chat_id=chat.id, created_by_run_id=owner_run.id,
    goal_id="goal", root_run_id=owner_run.id, kind="timer", status="met",
    description="Result", deadline_at=earlier, next_check_at=earlier))
  db.add(models.ChatRun(id="wait-resume-owed", chat_id=chat.id, status="completed",
    goal_id="goal", started_at=earlier, ended_at=earlier, provider_execution_admitted=True))
  db.commit()

  response = _end_cleanly(db, chat, "owner-run")

  assert response["promoted"] is None
  assert response["settlement_error"]
  assert len(_unfinished_notes(db, chat)) == 1
  assert db.get(models.ChatRun, "successor") is None
  goal = db.get(models.ChatGoal, "goal")
  run = db.get(models.ChatRun, "owner-run")
  run.status = "completed"
  db.commit()
  assert goal_handoffs(db, goal).next_step_owner.kind == "manual_park"
  assert _goal_handoff(db, run, goal) == {"kind": "recovery", "reason": "manual_resume"}


def test_a_follow_up_that_completes_a_task_earns_the_next_one(db, chat):
  """Progress every run keeps going; the first run without progress is the last."""
  _owner_goal_run(db, chat)
  first = _admitted_follow_up(db, _end_cleanly(db, chat, "owner-run", "provisional-1"))
  assert first.continuation_json["goal_follow_up"] == {"goal_id": "goal", "completed_tasks": 0}
  _complete_task(db, first, "first")

  second = _admitted_follow_up(db, _end_cleanly(db, chat, first.id, "provisional-2"))
  assert second.continuation_json["goal_follow_up"] == {"goal_id": "goal", "completed_tasks": 1}
  _complete_task(db, second, "second")

  third = _admitted_follow_up(db, _end_cleanly(db, chat, second.id, "provisional-3"))
  response = _end_cleanly(db, chat, third.id, "provisional-4")

  assert response["promoted"] is None and response["settlement_error"]
  assert len(_unfinished_notes(db, chat)) == 1
  assert db.get(models.ChatGoal, "goal").status == "open"


def test_reopening_and_recompleting_a_task_is_not_progress(db, chat):
  from app.goals import update_goal_record
  _owner_goal_run(db, chat, plan={"version": 1, "tasks": [
    {"id": "done", "title": "Done", "status": "completed", "depends_on": []},
    {"id": "next", "title": "Next", "status": "running", "depends_on": []},
  ]})
  follow_up = _admitted_follow_up(db, _end_cleanly(db, chat, "owner-run", "provisional"))
  goal = db.get(models.ChatGoal, "goal")
  update_goal_record(db, follow_up, goal, goal.revision, tasks=[{"id": "done", "status": "running"}])
  goal = db.get(models.ChatGoal, "goal")
  update_goal_record(db, follow_up, goal, goal.revision, tasks=[{"id": "done", "status": "completed"}])
  db.expire_all()

  response = _end_cleanly(db, chat, follow_up.id, "again")

  assert response["promoted"] is None and response["settlement_error"]


def test_resource_recovery_of_a_follow_up_keeps_its_progress_mark(db, chat):
  """A physical retry continues the same follow-up; it does not earn a new one."""
  from app.chat_writer import StartContinuation
  from app.continuations import goal_follow_up_allowed
  _owner_goal_run(db, chat)
  follow_up = _admitted_follow_up(db, _end_cleanly(db, chat, "owner-run", "provisional"))
  follow_up.status = "resume_pending"
  follow_up.park_reason = "memory"
  follow_up.parked_until = datetime.now(UTC) - timedelta(minutes=1)
  db.commit()

  get_writer().submit(StartContinuation(
    chat_id=chat.id, run_token="memory-retry", root_run_id=follow_up.root_run_id,
    supersedes_run_token=follow_up.id, reason="memory", cid="memory-retry",
    content="continue",
  )).result(timeout=5)
  db.expire_all()

  retry = db.get(models.ChatRun, "memory-retry")
  goal = db.get(models.ChatGoal, "goal")
  assert retry.continuation_json["goal_follow_up"] == {"goal_id": "goal", "completed_tasks": 0}
  assert goal_follow_up_allowed(db, retry, goal) is False
  _complete_task(db, retry, "first")
  assert goal_follow_up_allowed(db, db.get(models.ChatRun, "memory-retry"),
                                db.get(models.ChatGoal, "goal")) is True


# Every combination of the parts of a Goal's handoff. The settlement outcome
# and the status the owner sees must agree for each, and none may be silent.
_WAITS = {
  "no_wait": (),
  "armed": (("armed", False, None),),
  "owed_delivering": (("owed", True, None),),
  "owed_provider_park": (("owed", True, "provider_park"),),
  "owed_live_turn": (("owed", True, "live_turn"),),
  "owed_behind_card": (("owed", True, "owner_input"),),
  "owed_manual_resume": (("owed", True, "manual_resume"),),
  "owed_resume_failed": (("owed", True, "resume_failed"),),
  "owed_restart": (("owed", True, "restart"),),
  "owed_helper_stopped": (("owed", True, "helper_stopped"),),
}
_DEPENDENCIES = {
  "no_dependency": (),
  "live": ((True, None, False),),
  "owed": ((True, {"status": "completed"}, True),),
  "delivered": ((True, {"status": "completed"}, False),),
  "lost": ((False, None, False),),
  "lost_and_live": ((False, None, False), (True, None, False)),
}
_PARKS = {
  "no_park": None, "automatic": ("automatic", "usage_limit"),
  "owner_input": ("owner_input", "question"), "recovery": ("recovery", "manual_resume"),
}


def _handoffs(card, running, wait, helper, dependency, park, queued, failed):
  from app.chat_handoffs import (
    GoalCardHandoff, GoalDependencyHandoff, GoalHandoffs, GoalHelperHandoff,
    GoalParkHandoff, GoalWaitHandoff,
  )
  return GoalHandoffs(
    card=GoalCardHandoff(question_id="q", kind=card) if card else None,
    running=running,
    waits=tuple(GoalWaitHandoff(wait_id=f"w{i}", kind="timer", delivery_pending=pending,
                                resume_blocker=blocker)
                for i, (_status, pending, blocker) in enumerate(_WAITS[wait])),
    helpers=(GoalHelperHandoff(delegation_id="h", kind="self_resuming"),) if helper else (),
    dependencies=tuple(GoalDependencyHandoff(
      id=f"d{i}", target_kind="claim_acquisition", condition="claim", source_chat_id="s",
      source_chat_title="Source", automatic=automatic, delivery_pending=pending,
      resume_blocker=None, outcome=outcome,
    ) for i, (automatic, outcome, pending) in enumerate(_DEPENDENCIES[dependency])),
    park=GoalParkHandoff(run_id="r", kind=_PARKS[park][0], reason=_PARKS[park][1])
      if _PARKS[park] else None,
    failed_attempt=failed,
    queued=("queued",) if queued else (),
  )


def test_every_handoff_state_has_exactly_one_visible_outcome_after_a_clean_end():
  from app.chat_handoffs import NEXT_STEP_KINDS, after_clean_end, present_next_step
  seen = set()
  for parts in itertools.product(
    (None, "saved", "owner_requests"), (False, True), _WAITS, (False, True),
    _DEPENDENCIES, _PARKS, (False, True), (False, True),
  ):
    owner = _handoffs(*parts).next_step_owner
    assert owner.kind in NEXT_STEP_KINDS
    seen.add(owner.kind)
    shown = present_next_step(owner)["kind"]
    for allowed in (False, True):
      outcome = after_clean_end(owner, follow_up_allowed=allowed)
      assert outcome in {"owned", "follow_up", "unfinished_note"}
      if outcome == "owned":
        # Something will move it, and the owner is told so.
        assert shown in {"working", "owner_input", "blocked", "automatic"}, parts
      else:
        # Nothing owns it: a follow-up starts or the owner sees Resume.
        assert shown not in {"working", "owner_input", "blocked", "automatic"}, parts
      if outcome == "follow_up":
        assert allowed and owner.kind == "none"
  assert seen == NEXT_STEP_KINDS


@pytest.mark.parametrize("blocker", ["manual_resume", "resume_failed", "restart"])
def test_a_manual_park_never_grants_an_automatic_follow_up(blocker):
  from app.chat_handoffs import after_clean_end
  owner = _handoffs(None, False, f"owed_{blocker}", False, "no_dependency",
                    "no_park", False, False).next_step_owner
  assert owner.kind == "manual_park" and owner.reason == blocker
  assert after_clean_end(owner, follow_up_allowed=True) == "unfinished_note"


@pytest.mark.parametrize(("helper", "dependency", "park", "kind"), [
  (True, "no_dependency", "no_park", "helper"),
  (False, "live", "no_park", "dependency"),
  (False, "no_dependency", "automatic", "automatic_park"),
  (True, "no_dependency", "recovery", "manual_park"),
])
def test_one_held_wait_result_does_not_hide_what_will_wake_the_goal(
  helper, dependency, park, kind,
):
  """Only a park that holds the whole chat outranks a live executor."""
  owner = _handoffs(None, False, "owed_resume_failed", helper, dependency,
                    park, False, False).next_step_owner
  assert owner.kind == kind


def test_a_new_result_allows_one_follow_up_without_task_progress(db, chat):
  """A Wait, helper or dependency result is new input, not a spent follow-up."""
  from app.continuations import goal_follow_up_allowed
  _owner_goal_run(db, chat)
  follow_up = _admitted_follow_up(db, _end_cleanly(db, chat, "owner-run", "provisional"))
  goal = db.get(models.ChatGoal, "goal")
  assert goal_follow_up_allowed(db, follow_up, goal) is False
  result_run = models.ChatRun(id="result-run", chat_id=chat.id, goal_id="goal")
  assert goal_follow_up_allowed(db, result_run, goal) is True
