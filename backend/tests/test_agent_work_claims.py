"""Workspace work ownership stays singular while explicit transfer remains possible."""
from app.chat_writer import create_chat

import pytest

from app.timeutil import now_naive_utc

from app import models
from app.agent_work_claims import (
  claim_text_digest,
  claim_work,
  finish_work,
  stage_release_claims_for_chat,
)


def _fixture(db):
  owner = models.Owner(username="owner", hashed_password="not-used")
  first = create_chat(id="claim-first", title="Original integrator", messages=[])
  second = create_chat(id="claim-second", title="Broader author", messages=[])
  db.add_all([owner, first, second])
  db.flush()
  runs = [
    models.ChatRun(
      id="claim-run-first", root_run_id="claim-run-first",
      goal_id="claim-goal-first", goal_objective="Ship the change",
      chat_id=first.id, status="running", provider="codex",
    ),
    models.ChatRun(
      id="claim-run-second", root_run_id="claim-run-second",
      goal_id="claim-goal-second", goal_objective="Align the platform",
      chat_id=second.id, status="running", provider="claude",
    ),
  ]
  db.add_all(runs)
  db.add_all([
    models.ChatGoal(id="claim-goal-first", chat_id=first.id, objective="Ship the change"),
    models.ChatGoal(id="claim-goal-second", chat_id=second.id, objective="Align the platform"),
  ])
  db.commit()
  return owner, first, second


def test_first_claim_wins_and_loser_follows_without_duplicate_ownership(db):
  owner, first, second = _fixture(db)
  key = "github:mobius-os/mobius:pr:1079:3134e050:merge"

  won = claim_work(
    db, owner_id=owner.id, chat_id=first.id, run_id="claim-run-first",
    work_key=key, summary="Merge the reviewed PR",
  )
  lost = claim_work(
    db, owner_id=owner.id, chat_id=second.id, run_id="claim-run-second",
    work_key=key, summary="Merge the same reviewed PR",
  )

  assert won["state"] == "claimed"
  assert len(won["acquisition_id"]) == 32
  assert all(char in "0123456789abcdef" for char in won["acquisition_id"])
  assert lost["state"] == "held_by_peer"
  assert lost["owner_chat_id"] == first.id
  assert db.query(models.AgentWorkClaim).count() == 1
  interest = db.query(models.GoalDependency).one()
  assert (interest.waiting_chat_id, interest.waiting_goal_id) == (
    second.id, "claim-goal-second",
  )
  assert "does not transfer ownership of your whole Goal" in lost["next_action"]


def test_transfer_requires_current_owner_identity_and_records_reason(db):
  owner, first, second = _fixture(db)
  key = "github:mobius-os/mobius:pr:1079:3134e050:merge"
  claim_work(
    db, owner_id=owner.id, chat_id=first.id, run_id="claim-run-first",
    work_key=key, summary="Merge the reviewed PR",
  )

  try:
    claim_work(
      db, owner_id=owner.id, chat_id=second.id, run_id="claim-run-second",
      work_key=key, summary="Finish the broader authored integration",
      takeover_reason="I authored the current PR head and the first owner is blocked.",
      expected_owner_chat_id="stale-owner",
    )
  except ValueError as exc:
    assert "expected owner changed" in str(exc)
  else:  # pragma: no cover - protects the deliberate transfer boundary
    raise AssertionError("stale transfer unexpectedly succeeded")

  moved = claim_work(
    db, owner_id=owner.id, chat_id=second.id, run_id="claim-run-second",
    work_key=key, summary="Finish the broader authored integration",
    takeover_reason="I authored the current PR head and the first owner is blocked.",
    expected_owner_chat_id=first.id,
  )
  assert moved["state"] == "transferred"
  assert moved["owner_chat_id"] == second.id
  assert moved["previous_owner_chat_id"] == first.id
  assert moved["takeover_reason"].startswith("I authored")
  assert moved["notification_pending"] is True

  # If delivery failed after the atomic transfer, the new owner can repeat the
  # same claim and recover the exact pending handoff instead of losing it.
  retried = claim_work(
    db, owner_id=owner.id, chat_id=second.id, run_id="claim-run-second",
    work_key=key, summary="Finish the broader authored integration",
    takeover_reason="I authored the current PR head and the first owner is blocked.",
    expected_owner_chat_id=first.id,
  )
  assert retried["state"] == "transferred"
  assert retried["previous_owner_chat_id"] == first.id
  assert retried["notification_pending"] is True


@pytest.mark.parametrize("release", [False, True])
def test_transfer_notice_survives_settlement_between_commit_and_refresh(db, monkeypatch, release):
  owner, first, second = _fixture(db)
  key = "review:transfer-settlement"
  claim_work(db, owner_id=owner.id, chat_id=first.id,
             run_id="claim-run-first", work_key=key, summary="Repair")
  original_commit = db.commit
  settled = False

  def settle_after_transfer_commit():
    nonlocal settled
    original_commit()
    if not settled:
      settled = True
      finish_work(db, owner_id=owner.id, chat_id=second.id,
                  work_key=key, outcome="Done", release=release)

  monkeypatch.setattr(db, "commit", settle_after_transfer_commit)
  moved = claim_work(db, owner_id=owner.id, chat_id=second.id,
    run_id="claim-run-second", work_key=key, summary="Repair",
    takeover_reason="The first executor is blocked", expected_owner_chat_id=first.id)
  assert moved["state"] == "transferred"
  assert moved["previous_owner_chat_id"] == first.id
  assert moved["notification_pending"] is True
  assert moved["transfer_notice_revision"] == 2
  assert moved["revision"] == 3
  from app.agent_work_claims import acknowledge_transfer_notice
  acknowledge_transfer_notice(db, claim_id=moved["id"],
                              revision=moved["transfer_notice_revision"])
  db.expire_all()
  row = db.get(models.AgentWorkClaim, moved["id"])
  assert row.notification_revision == 2
  assert row.transfer_notice_revision == 2


def test_completion_resolves_followers_and_same_key_cannot_be_reclaimed(db):
  owner, first, second = _fixture(db)
  key = "github:mobius-os/mobius:pr:1079:3134e050:merge"
  claim_work(
    db, owner_id=owner.id, chat_id=first.id, run_id="claim-run-first",
    work_key=key, summary="Merge the reviewed PR",
  )
  claim_work(
    db, owner_id=owner.id, chat_id=second.id, run_id="claim-run-second",
    work_key=key, summary="Merge the same reviewed PR",
  )
  finished = finish_work(
    db, owner_id=owner.id, chat_id=first.id, work_key=key,
    outcome="Merged as 0b44dc9d", release=False,
  )

  assert db.query(models.GoalDependency).one().outcome_json["kind"] == "completed"
  assert finished["state"] == "completed"
  later = claim_work(
    db, owner_id=owner.id, chat_id=second.id, run_id="claim-run-second",
    work_key=key, summary="Try the completed operation again",
  )
  assert later["state"] == "completed"
  assert later["owner_chat_id"] == first.id


def test_deleted_follower_cannot_suppress_live_follower_notification(db):
  owner, first, deleted = _fixture(db)
  live = create_chat(id="claim-live", title="Live follower", messages=[])
  live_run = models.ChatRun(
    id="claim-run-live", root_run_id="claim-run-live",
    goal_id="claim-goal-live", goal_objective="Follow exact work",
    chat_id=live.id, status="running", provider="codex",
  )
  db.add_all([live, live_run, models.ChatGoal(
    id="claim-goal-live", chat_id=live.id, objective="Follow exact work",
  )])
  db.commit()
  key = "platform:claim-fanout:test"
  claim_work(db, owner_id=owner.id, chat_id=first.id,
             run_id="claim-run-first", work_key=key, summary="Do exact work")
  for follower, run_id in ((deleted, "claim-run-second"), (live, live_run.id)):
    claim_work(db, owner_id=owner.id, chat_id=follower.id, run_id=run_id,
               work_key=key, summary="Follow exact work")
  deleted.deleted_at = now_naive_utc()
  db.commit()

  finished = finish_work(db, owner_id=owner.id, chat_id=first.id,
                         work_key=key, outcome="Done", release=False)

  assert db.query(models.GoalDependency).filter_by(waiting_chat_id=live.id).one().resolved_at is not None


def test_deleting_owner_releases_only_unfinished_exact_action(db):
  owner, first, second = _fixture(db)
  key = "github:mobius-os/mobius:pr:1079:3134e050:merge"
  claim_work(
    db, owner_id=owner.id, chat_id=first.id, run_id="claim-run-first",
    work_key=key, summary="Merge the reviewed PR",
  )
  claim_work(
    db, owner_id=owner.id, chat_id=second.id, run_id="claim-run-second",
    work_key=key, summary="Merge the same reviewed PR",
  )

  released = stage_release_claims_for_chat(db, first.id)
  db.commit()

  assert len(released) == 1
  assert db.query(models.GoalDependency).one().outcome_json["kind"] == "owner_deleted"
  row = db.query(models.AgentWorkClaim).one()
  assert row.released_at is not None
  assert "deleted" in row.outcome
  reclaimed = claim_work(
    db, owner_id=owner.id, chat_id=second.id, run_id="claim-run-second",
    work_key=key, summary="Take over the released action",
  )
  assert reclaimed["state"] == "claimed"
  assert reclaimed["owner_chat_id"] == second.id


def test_stopping_a_helper_releases_its_unfinished_exact_action(db, monkeypatch):
  """A stopped helper can never finish or release its claim itself, and no
  other chat may; cancellation releases it so a follower can take it over."""
  import asyncio
  import hashlib
  from app import agent_coordination, delegations

  owner, first, second = _fixture(db)
  key = "github:mobius-os/mobius:pr:4242:merge"
  helper_chat = create_chat(id="claim-helper", title="Helper", messages=[])
  db.add(helper_chat)
  db.flush()
  db.add_all([
    models.Delegation(
      id="claim-helper-row", parent_chat_id=first.id,
      parent_root_run_id="claim-run-first", task_key="merge",
      child_chat_id=helper_chat.id, provider="claude", model="claude-sonnet-4-6",
      scope="write", cwd="/data",
      prompt_sha256=hashlib.sha256(b"Merge").hexdigest(),
    ),
    models.ChatRun(id="claim-run-helper", root_run_id="claim-run-helper",
                   chat_id=helper_chat.id, status="running", provider="claude"),
  ])
  db.commit()
  helper_claim = claim_work(db, owner_id=owner.id, chat_id=helper_chat.id,
    run_id="claim-run-helper", work_key=key, summary="Merge the reviewed PR")
  assert helper_claim["state"] == "claimed" and helper_claim["owner_goal_id"] is None
  follower = claim_work(db, owner_id=owner.id, chat_id=second.id,
    run_id="claim-run-second", work_key=key, summary="Merge the reviewed PR")
  assert follower["follow_status"] == "followed"
  nudged = []
  monkeypatch.setattr(agent_coordination, "schedule_claim_settlement", nudged.append)

  assert asyncio.run(delegations.cancel_delegation_execution("claim-helper-row")) is True

  db.expire_all()
  row = db.query(models.AgentWorkClaim).one()
  assert row.released_at is not None and "helper was stopped" in row.outcome
  assert db.query(models.GoalDependency).one().outcome_json["kind"] == "released"
  assert helper_chat.id in nudged
  reclaimed = claim_work(db, owner_id=owner.id, chat_id=second.id,
    run_id="claim-run-second", work_key=key, summary="Take over the released action")
  assert reclaimed["state"] == "claimed" and reclaimed["owner_chat_id"] == second.id


def test_completing_an_already_released_claim_is_refused(db):
  """A completion that arrives after release must not report success while
  dropping its outcome; repeating the release stays an idempotent replay."""
  from app.agent_work_claims import stage_settle_goal_claims

  owner, first, second = _fixture(db)
  key = "github:mobius-os/mobius:pr:77:merge"
  claim_work(db, owner_id=owner.id, chat_id=first.id, run_id="claim-run-first",
             work_key=key, summary="Merge PR 77")
  stage_settle_goal_claims(db, chat_id=first.id, goal_id="claim-goal-first",
                           status="completed", result="Shipped")
  db.commit()

  with pytest.raises(ValueError, match="already released"):
    finish_work(db, owner_id=owner.id, chat_id=first.id, work_key=key,
                outcome="Merged as 0b44dc9d", release=False)
  replay = finish_work(db, owner_id=owner.id, chat_id=first.id, work_key=key,
                       outcome="Not done", release=True)
  assert replay["state"] == "released"
  assert "Merged" not in db.query(models.AgentWorkClaim).one().outcome


# --- Claims settle with their owner's Goal -------------------------------

KEY = "github:mobius-os/mobius:pr:1079:3134e050:merge"


def _owned_goal_claim(db, *, task_status="completed"):
  """First chat's open Goal owns KEY; the second chat's Goal follows it."""
  owner, first, second = _fixture(db)
  goal = db.get(models.ChatGoal, "claim-goal-first")
  goal.plan_json = {"tasks": [{
    "id": "ship", "title": "Ship", "status": task_status, "depends_on": [],
  }]}
  goal.revision = 1
  db.commit()
  claim_work(db, owner_id=owner.id, chat_id=first.id, run_id="claim-run-first",
             work_key=KEY, summary="Merge the reviewed PR")
  follower = claim_work(
    db, owner_id=owner.id, chat_id=second.id, run_id="claim-run-second",
    work_key=KEY, summary="Merge the same reviewed PR",
  )
  assert follower["state"] == "held_by_peer"
  return owner, first, second


def _claim_row(db):
  db.expire_all()
  return db.query(models.AgentWorkClaim).filter_by(work_key=KEY).one()


@pytest.mark.parametrize("complete, expected", [
  (True, "Owning Goal completed."),
  ("Merged as 0b44dc9d; CI green", "Owning Goal completed: Merged as 0b44dc9d; CI green"),
])
def test_goal_completion_completes_the_claims_it_names(db, complete, expected):
  from app.goals import update_goal_record

  owner, first, second = _owned_goal_claim(db)
  run = db.get(models.ChatRun, "claim-run-first")
  goal = db.get(models.ChatGoal, "claim-goal-first")

  update_goal_record(db, run, goal, 1, complete=complete,
                     finished_claims=[KEY])

  row = _claim_row(db)
  assert row.completed_at is not None and row.released_at is None
  assert row.outcome == expected
  assert db.query(models.GoalDependency).one().outcome_json["kind"] == "completed"
  again = claim_work(
    db, owner_id=owner.id, chat_id=second.id, run_id="claim-run-second",
    work_key=KEY, summary="Try the finished merge again",
  )
  assert again["state"] == "completed"


@pytest.mark.parametrize("run_token", ["claim-run-first", ""])
def test_stop_releases_the_goal_claims_in_the_same_writer_commit(db, run_token):
  from app.chat_writer import FinishRun, PrepareChatStop, get_writer

  owner, first, second = _owned_goal_claim(db, task_status="running")
  get_writer().submit(PrepareChatStop(chat_id=first.id, actor="owner")).result(timeout=5)
  get_writer().submit(FinishRun(
    chat_id=first.id, run_token=run_token, terminal_status="stopped",
  )).result(timeout=5)

  db.expire_all()
  assert db.get(models.ChatGoal, "claim-goal-first").status == "stopped"
  row = _claim_row(db)
  assert row.released_at is not None and row.completed_at is None
  assert "stopped" in row.outcome
  taken = claim_work(
    db, owner_id=owner.id, chat_id=second.id, run_id="claim-run-second",
    work_key=KEY, summary="Take over the released merge",
  )
  assert (taken["state"], taken["owner_chat_id"]) == ("claimed", second.id)


def test_dismissing_an_unfinished_goal_releases_its_claims(db):
  from app.chat_writer import ClearPresentedGoal, get_writer

  _owner, first, _second = _owned_goal_claim(db, task_status="running")
  receipt = get_writer().submit(ClearPresentedGoal(
    chat_id=first.id, expected_goal_id="claim-goal-first",
    preserve_execution=False,
  )).result(timeout=5)

  assert receipt["status"] == "cleared"
  row = _claim_row(db)
  assert row.released_at is not None
  assert "dismissed" in row.outcome


def test_restart_interruption_keeps_the_claim_with_its_open_goal(db):
  from app.agent_work_claims import stage_settle_claims_with_owner
  from app.chat_writer import FinishRun, get_writer

  _owner, first, _second = _owned_goal_claim(db, task_status="running")
  get_writer().submit(FinishRun(
    chat_id=first.id, run_token="claim-run-first",
    terminal_status="interrupted",
  )).result(timeout=5)

  assert stage_settle_claims_with_owner(db, first.id) == []
  row = _claim_row(db)
  assert row.completed_at is None and row.released_at is None
  assert row.owner_chat_id == first.id


def test_goal_settlement_never_overwrites_an_explicit_finish(db):
  from app.chat_writer import FinishRun, get_writer

  owner, first, _second = _owned_goal_claim(db, task_status="running")
  finish_work(db, owner_id=owner.id, chat_id=first.id, work_key=KEY,
              outcome="Merged as 0b44dc9d", release=False)
  get_writer().submit(FinishRun(
    chat_id=first.id, run_token="claim-run-first", terminal_status="stopped",
  )).result(timeout=5)

  row = _claim_row(db)
  assert row.completed_at is not None and row.released_at is None
  assert row.outcome == "Merged as 0b44dc9d"


def test_post_commit_seam_repairs_claims_of_a_goal_ended_elsewhere(db):
  from app.agent_work_claims import stage_settle_claims_with_owner

  _owner, first, second = _owned_goal_claim(db, task_status="running")
  # A Goal ended by a path that did not settle in-commit (e.g. an upgrade).
  db.get(models.ChatGoal, "claim-goal-first").status = "stopped"
  db.commit()

  [settled] = stage_settle_claims_with_owner(db, first.id)
  db.commit()
  assert settled.state == "released"
  assert stage_settle_claims_with_owner(db, first.id) == []


def test_claim_taken_outside_a_goal_waits_for_explicit_finish(db):
  from app.agent_work_claims import stage_settle_claims_with_owner

  owner, first, _second = _fixture(db)
  db.add(models.ChatRun(
    id="claim-run-plain", root_run_id="claim-run-plain", chat_id=first.id,
    status="running", provider="codex",
  ))
  db.commit()
  claim_work(db, owner_id=owner.id, chat_id=first.id,
             run_id="claim-run-plain", work_key=KEY, summary="Merge it")

  assert stage_settle_claims_with_owner(db, first.id) == []
  assert _claim_row(db).completed_at is None


@pytest.mark.parametrize("status", ["completed", "stopped", "dismissed"])
def test_new_claim_after_goal_ends_is_not_released_as_old_work(db, status):
  from app.agent_work_claims import stage_settle_claims_with_owner

  owner, first, second = _fixture(db)
  db.get(models.ChatGoal, "claim-goal-first").status = status
  db.commit()
  won = claim_work(db, owner_id=owner.id, chat_id=first.id,
                   run_id="claim-run-first", work_key=KEY, summary="New approved action")
  assert won["owner_goal_id"] is None
  assert stage_settle_claims_with_owner(db, first.id) == []
  db.commit()
  lost = claim_work(db, owner_id=owner.id, chat_id=second.id,
                    run_id="claim-run-second", work_key=KEY, summary="Same new action")
  assert lost["state"] == "held_by_peer"
  assert _claim_row(db).released_at is None
  finished = finish_work(db, owner_id=owner.id, chat_id=first.id,
                         work_key=KEY, outcome="New action verified", release=False)
  assert finished["state"] == "completed"


def test_racing_first_claims_leave_one_owner_and_one_follower(db, monkeypatch):
  """Two chats insert the same key at once: the unique key picks one owner."""
  from app import agent_work_claims
  from app.database import SessionLocal

  owner, first, second = _fixture(db)
  raced = []
  original_fence = agent_work_claims.fence_owner

  def first_chat_wins_before_the_fence(session, owner_id):
    # Another writer can win after the collision read, not while acquisition
    # already holds the graph fence through its flush and commit.
    if session is db and not raced:
      raced.append(True)
      with SessionLocal() as other:
        won = claim_work(other, owner_id=owner.id, chat_id=first.id,
                         run_id="claim-run-first", work_key=KEY,
                         summary="Merge the reviewed PR")
        assert won["state"] == "claimed"
    original_fence(session, owner_id)

  monkeypatch.setattr(agent_work_claims, "fence_owner", first_chat_wins_before_the_fence)
  lost = claim_work(db, owner_id=owner.id, chat_id=second.id,
                    run_id="claim-run-second", work_key=KEY,
                    summary="Merge the same reviewed PR")

  assert raced == [True]
  assert (lost["state"], lost["owner_chat_id"]) == ("held_by_peer", first.id)
  assert db.query(models.AgentWorkClaim).count() == 1
  assert db.query(models.GoalDependency).one().waiting_chat_id == second.id


def test_goal_completion_releases_a_declined_action_it_did_not_name(db):
  """A declined approval's claim must not read as done: completed is terminal."""
  from app.goals import update_goal_record

  owner, first, second = _owned_goal_claim(db)
  update_goal_record(
    db, db.get(models.ChatRun, "claim-run-first"),
    db.get(models.ChatGoal, "claim-goal-first"), 1,
    complete="Owner declined the merge; the PR stays open for review.",
  )

  row = _claim_row(db)
  assert row.completed_at is None and row.released_at is not None
  assert row.outcome.startswith(
    "Owning Goal completed without recording this action as done: Owner declined"
  )
  taken = claim_work(
    db, owner_id=owner.id, chat_id=second.id, run_id="claim-run-second",
    work_key=KEY, summary="Merge once the owner approves",
  )
  assert (taken["state"], taken["owner_chat_id"]) == ("claimed", second.id)


def _claim_before_the_goal(db, owner, chat, work_key):
  """Claim from a Goal-less run, as an approval answered before promotion is."""
  db.add(models.ChatRun(
    id=f"plain-run-{work_key}", root_run_id=f"plain-run-{work_key}",
    chat_id=chat.id, status="running", provider="claude",
  ))
  db.commit()
  claim_work(db, owner_id=owner.id, chat_id=chat.id,
             run_id=f"plain-run-{work_key}", work_key=work_key,
             summary="Approved before the Goal existed")


def test_goal_completion_finishes_a_named_claim_taken_before_the_goal(db):
  from app.goals import update_goal_record

  owner, first, _second = _owned_goal_claim(db)
  _claim_before_the_goal(db, owner, first, "local:approved-before-goal")
  _claim_before_the_goal(db, owner, first, "local:unnamed-before-goal")
  run = db.get(models.ChatRun, "claim-run-first")
  goal = db.get(models.ChatGoal, "claim-goal-first")

  update_goal_record(db, run, goal, 1, complete="Done",
                     finished_claims=[KEY, "local:approved-before-goal"])

  db.expire_all()
  named = db.query(models.AgentWorkClaim).filter_by(
    work_key="local:approved-before-goal").one()
  unnamed = db.query(models.AgentWorkClaim).filter_by(
    work_key="local:unnamed-before-goal").one()
  assert named.completed_at is not None and named.outcome == "Owning Goal completed: Done"
  # A Goal-less claim the Goal does not name stays the chat's open claim.
  assert unnamed.completed_at is None and unnamed.released_at is None
  # A lost receipt may replay the same completion verbatim.
  update_goal_record(db, run, db.get(models.ChatGoal, "claim-goal-first"), 1,
                     complete="Done",
                     finished_claims=[KEY, "local:approved-before-goal"])


def test_goal_completion_refuses_to_name_a_claim_it_does_not_own(db):
  from app.goal_plans import GoalPlanError
  from app.goals import update_goal_record

  _owned_goal_claim(db)
  with pytest.raises(GoalPlanError, match="Not an open work claim") as refused:
    update_goal_record(
      db, db.get(models.ChatRun, "claim-run-first"),
      db.get(models.ChatGoal, "claim-goal-first"), 1,
      complete="Merged", finished_claims=[KEY + ":typo"],
    )
  # The refusal shows the key the Goal really holds, so the retry is verbatim.
  assert f"Open claims held here: {KEY}." in str(refused.value)
  db.expire_all()
  assert db.get(models.ChatGoal, "claim-goal-first").status == "open"
  row = _claim_row(db)
  assert row.completed_at is None and row.released_at is None


def test_finishing_a_retyped_key_names_the_exact_keys_this_chat_holds(db):
  """A shortened or suffix-less key is refused, never matched by guesswork.

  The refusal lists only the caller chat's open claims, so the next call can
  settle the real claim verbatim and another chat's claims stay unlisted.
  """
  owner, first, second = _fixture(db)
  held = "github:mobius-os/mobius:pr:1388:14aa63986fb205fb6c32ed91af0512a4:merge"
  claim_work(db, owner_id=owner.id, chat_id=first.id, run_id="claim-run-first",
             work_key=held, summary="Merge the reviewed PR")
  claim_work(db, owner_id=owner.id, chat_id=second.id, run_id="claim-run-second",
             work_key="github:mobius-os/mobius:pr:9:abc:update",
             summary="Another chat's action")

  with pytest.raises(ValueError, match="No work claim exists") as refused:
    finish_work(db, owner_id=owner.id, chat_id=first.id,
                work_key="github:mobius-os/mobius:pr:1388:14aa6398",
                outcome="Merged", release=False)
  message = str(refused.value)
  assert f"Open claims held here: {held}." in message
  assert "pr:9:abc" not in message

  db.rollback()
  finished = finish_work(db, owner_id=owner.id, chat_id=first.id,
                         work_key=held, outcome="Merged", release=False)
  assert finished["state"] == "completed"

  with pytest.raises(ValueError, match="No open work claims are held here"):
    finish_work(db, owner_id=owner.id, chat_id=first.id,
                work_key="github:mobius-os/mobius:pr:1:x:merge",
                outcome="Merged", release=False)


def test_work_keys_accept_pr_references_with_hash_and_plus():
  import pytest

  from app.agent_work_claims import clean_work_key

  key = "pr-update:mobius-os/mobius#1365:5d0e+steer"
  assert clean_work_key(key) == key
  with pytest.raises(ValueError, match="# \\+"):
    clean_work_key("Has Spaces")


@pytest.mark.parametrize('legacy_acquisition', [None, '175124e1-4ee7-4181-9407-9a41ebd065e7'])
def test_follow_is_one_dependency_per_goal_and_acquisition(db, legacy_acquisition):
  owner, first, second = _fixture(db)
  won = claim_work(db, owner_id=owner.id, chat_id=first.id,
                   run_id='claim-run-first', work_key=KEY, summary='Do work')
  if legacy_acquisition:
    db.get(models.AgentWorkClaim, won['id']).acquisition_id = legacy_acquisition
    db.commit()
    won = claim_work(db, owner_id=owner.id, chat_id=first.id,
      run_id='claim-run-first', work_key=KEY, summary='Keep the existing acquisition')
    assert won['acquisition_id'] == legacy_acquisition
  first_follow = claim_work(db, owner_id=owner.id, chat_id=second.id,
                            run_id='claim-run-second', work_key=KEY, summary='Follow')
  second_follow = claim_work(db, owner_id=owner.id, chat_id=second.id,
                             run_id='claim-run-second', work_key=KEY, summary='Follow')
  assert first_follow['follow_status'] == second_follow['follow_status'] == 'followed'
  [dependency] = db.query(models.GoalDependency).all()
  assert dependency.target_key == f"claim:{won['acquisition_id']}"
  assert dependency.target_acquisition_id == won['acquisition_id']


def test_release_stamps_old_acquisition_before_reclaim(db):
  owner, first, second = _fixture(db)
  won = claim_work(db, owner_id=owner.id, chat_id=first.id,
                   run_id='claim-run-first', work_key=KEY, summary='Do work')
  claim_work(db, owner_id=owner.id, chat_id=second.id,
             run_id='claim-run-second', work_key=KEY, summary='Follow')
  finish_work(db, owner_id=owner.id, chat_id=first.id,
              work_key=KEY, outcome='Not done', release=True)
  [old] = db.query(models.GoalDependency).all()
  assert old.resolved_at is not None
  assert old.outcome_json['kind'] == 'released'
  reclaimed = claim_work(db, owner_id=owner.id, chat_id=second.id,
                         run_id='claim-run-second', work_key=KEY, summary='Retry')
  assert reclaimed['acquisition_id'] != won['acquisition_id']
  assert len(reclaimed['acquisition_id']) == 32
  assert old.target_acquisition_id == won['acquisition_id']
  assert old.outcome_json['outcome'] == 'Not done'


def test_transfer_keeps_acquisition_and_suppresses_new_owner_self_follow(db):
  owner, first, second = _fixture(db)
  won = claim_work(db, owner_id=owner.id, chat_id=first.id,
                   run_id='claim-run-first', work_key=KEY, summary='Do work')
  claim_work(db, owner_id=owner.id, chat_id=second.id,
             run_id='claim-run-second', work_key=KEY, summary='Follow')
  moved = claim_work(db, owner_id=owner.id, chat_id=second.id,
                     run_id='claim-run-second', work_key=KEY, summary='Take over',
                     takeover_reason='Former owner asked me to take over.',
                     expected_owner_chat_id=first.id)
  assert moved['acquisition_id'] == won['acquisition_id']
  deps = db.query(models.GoalDependency).all()
  assert len(deps) == 2
  assert next(d for d in deps if d.waiting_chat_id == second.id).owner_suppressed_at
  assert next(d for d in deps if d.waiting_chat_id == second.id).withdrawn_at is None
  assert next(d for d in deps if d.waiting_chat_id == first.id).withdrawn_at is None


@pytest.mark.parametrize("ended_status", ["failed", "completed", "parked_notified"])
def test_ended_source_without_handoff_resolves_owner_not_progressing(db, ended_status):
  from app.goal_dependency_sources import stage_reconcile_claim_sources
  owner, first, second = _fixture(db)
  claim_work(db, owner_id=owner.id, chat_id=first.id,
             run_id='claim-run-first', work_key=KEY, summary='Do work')
  claim_work(db, owner_id=owner.id, chat_id=second.id,
             run_id='claim-run-second', work_key=KEY, summary='Follow')
  db.get(models.ChatRun, 'claim-run-first').status = ended_status
  db.commit()
  assert stage_reconcile_claim_sources(db) == 1
  db.commit()
  assert db.query(models.GoalDependency).one().outcome_json['kind'] == 'owner_not_progressing'


def test_failed_source_with_saved_card_remains_pending(db):
  from app.goal_dependency_sources import stage_reconcile_claim_sources
  owner, first, second = _fixture(db)
  claim_work(db, owner_id=owner.id, chat_id=first.id,
             run_id='claim-run-first', work_key=KEY, summary='Do work')
  claim_work(db, owner_id=owner.id, chat_id=second.id,
             run_id='claim-run-second', work_key=KEY, summary='Follow')
  db.get(models.ChatRun, 'claim-run-first').status = 'failed'
  first.pending_question_id = 'source-card'
  db.commit()
  assert stage_reconcile_claim_sources(db) == 0
  assert db.query(models.GoalDependency).one().resolved_at is None


def test_direct_cycle_is_not_registered(db):
  owner, first, second = _fixture(db)
  other_key = 'platform:other-exact-action'
  claim_work(db, owner_id=owner.id, chat_id=first.id,
             run_id='claim-run-first', work_key=KEY, summary='First action')
  claim_work(db, owner_id=owner.id, chat_id=second.id,
             run_id='claim-run-second', work_key=other_key, summary='Second action')
  followed = claim_work(db, owner_id=owner.id, chat_id=second.id,
                        run_id='claim-run-second', work_key=KEY, summary='Follow first')
  blocked = claim_work(db, owner_id=owner.id, chat_id=first.id,
                       run_id='claim-run-first', work_key=other_key, summary='Follow second')
  assert followed['follow_status'] == 'followed'
  assert blocked['follow_status'] == 'direct_cycle'
  assert db.query(models.GoalDependency).count() == 1


@pytest.mark.parametrize("withdraw", [True, False])
def test_return_transfer_checks_only_the_former_owners_live_follow(db, withdraw):
  from app.chat_writer import WithdrawGoalDependency, get_writer

  owner, a, b = _fixture(db)

  def claim(chat, key, **kwargs):
    run = "claim-run-first" if chat.id == a.id else "claim-run-second"
    return claim_work(db, owner_id=owner.id, chat_id=chat.id, run_id=run,
      work_key=key, summary=key, **kwargs)

  claim(b, "work-x")
  assert claim(a, "work-x")["follow_status"] == "followed"
  edge_id = db.query(models.GoalDependency).one().id
  if withdraw:
    assert get_writer().submit(WithdrawGoalDependency(
      chat_id=a.id, dependency_id=edge_id)).result(5) == "withdrawn"
    db.expire_all()
  assert claim(a, "work-x", takeover_reason="Authorized transfer",
    expected_owner_chat_id=b.id)["state"] == "transferred"
  claim(a, "work-z")
  assert claim(b, "work-z")["follow_status"] == "followed"

  # B -> A's Z remains live. Returning X creates A -> B only if A did not
  # withdraw that exact follow; automatic executor suppression may restore it.
  if withdraw:
    result = claim(b, "work-x", takeover_reason="Authorized return",
      expected_owner_chat_id=a.id)
    assert result["state"] == "transferred"
    assert result["previous_follow_status"] == "withdrawn"
  else:
    with pytest.raises(ValueError, match="direct Goal dependency cycle"):
      claim(b, "work-x", takeover_reason="Authorized return",
        expected_owner_chat_id=a.id)
  db.expire_all()
  x = db.query(models.AgentWorkClaim).filter_by(work_key="work-x").one()
  assert x.owner_chat_id == (b.id if withdraw else a.id)
  edge = db.get(models.GoalDependency, edge_id)
  assert edge.result_disposition == ("withdrawn" if withdraw else None)
  assert (edge.withdrawn_at is not None) == withdraw
  if not withdraw:
    assert edge.owner_suppressed_at is not None
  z = db.query(models.AgentWorkClaim).filter_by(work_key="work-z").one()
  z_follow = db.query(models.GoalDependency).filter_by(target_claim_id=z.id).one()
  assert z.owner_chat_id == a.id
  assert z_follow.waiting_chat_id == b.id and z_follow.target_chat_id == a.id
  assert z_follow.withdrawn_at is None and z_follow.owner_suppressed_at is None
  assert z_follow.result_disposition is None and z_follow.resolved_at is None


def test_goal_less_completed_source_does_not_promise_future_progress(db):
  from app.goal_dependency_sources import stage_reconcile_claim_sources
  owner, first, second = _fixture(db)
  source_run = db.get(models.ChatRun, 'claim-run-first')
  source_run.goal_id = None
  db.commit()
  claim_work(db, owner_id=owner.id, chat_id=first.id,
             run_id='claim-run-first', work_key=KEY, summary='Do work')
  claim_work(db, owner_id=owner.id, chat_id=second.id,
             run_id='claim-run-second', work_key=KEY, summary='Follow')
  source_run.status = 'completed'
  db.commit()
  assert stage_reconcile_claim_sources(db) == 1
  assert db.query(models.GoalDependency).one().outcome_json['kind'] == 'owner_not_progressing'


def _third_executor(db):
  third = create_chat(id="claim-third", title="Third executor", messages=[])
  db.add(third)
  db.add(models.ChatGoal(id="claim-goal-third", chat_id=third.id, objective="Third work"))
  db.add(models.ChatRun(id="claim-run-third", root_run_id="claim-run-third",
    chat_id=third.id, goal_id="claim-goal-third", status="running", provider="codex"))
  db.commit()
  return third


def test_two_transfers_preserve_acquisition_and_all_exact_followers(db):
  owner, first, second = _fixture(db)
  third = _third_executor(db)
  original = claim_work(db, owner_id=owner.id, chat_id=first.id, run_id="claim-run-first",
    work_key=KEY, summary="Action")
  for old, new, run in ((first, second, "claim-run-second"), (second, third, "claim-run-third")):
    moved = claim_work(db, owner_id=owner.id, chat_id=new.id, run_id=run,
      work_key=KEY, summary="Action", expected_owner_chat_id=old.id,
      takeover_reason="Accepted ownership of this exact action")
    assert moved["acquisition_id"] == original["acquisition_id"]
    assert moved["previous_follow_status"] == "followed"
  finish_work(db, owner_id=owner.id, chat_id=third.id, work_key=KEY, outcome="Done", release=False)
  rows = db.query(models.GoalDependency).all()
  assert {row.waiting_goal_id for row in rows} == {"claim-goal-first", "claim-goal-second"}
  assert all(row.outcome_json["kind"] == "completed" and row.outcome_json["source_chat_id"] == third.id for row in rows)


def test_transfer_rejects_cycle_created_for_an_existing_follower(db):
  owner, first, second = _fixture(db)
  third = _third_executor(db)
  claim_work(db, owner_id=owner.id, chat_id=first.id, run_id="claim-run-first", work_key=KEY, summary="First action")
  other = "platform:second-action"
  claim_work(db, owner_id=owner.id, chat_id=second.id, run_id="claim-run-second", work_key=other, summary="Second action")
  # second -> first; third -> second. Moving first's action to third would
  # create second <-> third although the former owner is first.
  claim_work(db, owner_id=owner.id, chat_id=second.id, run_id="claim-run-second", work_key=KEY, summary="Follow")
  claim_work(db, owner_id=owner.id, chat_id=third.id, run_id="claim-run-third", work_key=other, summary="Follow")
  with pytest.raises(ValueError, match="direct Goal dependency cycle"):
    claim_work(db, owner_id=owner.id, chat_id=third.id, run_id="claim-run-third", work_key=KEY,
      summary="Transfer", expected_owner_chat_id=first.id, takeover_reason="Accepted exact action from original executor")
  assert _claim_row(db).owner_chat_id == first.id


def test_transfer_quota_failure_rolls_back_instead_of_losing_former_goal_follow(db, monkeypatch):
  from app import goal_dependency_sources
  owner, first, second = _fixture(db)
  claim_work(db, owner_id=owner.id, chat_id=first.id, run_id="claim-run-first", work_key=KEY, summary="Action")
  monkeypatch.setattr(goal_dependency_sources, "MAX_OUTSTANDING_DEPENDENCIES_PER_GOAL", 0)
  with pytest.raises(ValueError, match="former Goal's follow: dependency_limit"):
    claim_work(db, owner_id=owner.id, chat_id=second.id, run_id="claim-run-second", work_key=KEY,
      summary="Transfer", expected_owner_chat_id=first.id, takeover_reason="Accepted exact action from original executor")
  assert _claim_row(db).owner_chat_id == first.id
  assert db.query(models.GoalDependency).count() == 0


def test_transfer_follow_uses_claims_exact_former_goal_even_if_run_rebound(db):
  owner, first, second = _fixture(db)
  claim_work(db, owner_id=owner.id, chat_id=first.id, run_id="claim-run-first", work_key=KEY, summary="Action")
  db.add(models.ChatGoal(id="successor-goal", chat_id=first.id, objective="Unrelated work"))
  db.get(models.ChatRun, "claim-run-first").goal_id = "successor-goal"
  db.commit()
  claim_work(db, owner_id=owner.id, chat_id=second.id, run_id="claim-run-second", work_key=KEY,
    summary="Transfer", expected_owner_chat_id=first.id, takeover_reason="Accepted exact action from original executor")
  row = db.query(models.GoalDependency).one()
  assert row.waiting_goal_id == "claim-goal-first" and row.created_by_run_id is None


def test_nine_dependencies_do_not_consume_the_eight_monitor_quota(db):
  from app.chat_waits import declare_wait
  owner, first, second = _fixture(db)
  for index in range(8):
    declare_wait(db, chat_id=second.id, description=f"Timer {index}", kind="timer",
      delay_secs=60, created_by_run_id="claim-run-second")
  for index in range(9):
    key = f"platform:action:{index}"
    claim_work(db, owner_id=owner.id, chat_id=first.id, run_id="claim-run-first", work_key=key, summary="Action")
    followed = claim_work(db, owner_id=owner.id, chat_id=second.id, run_id="claim-run-second", work_key=key, summary="Follow")
    assert followed["follow_status"] == "followed"
  assert db.query(models.GoalDependency).count() == 9
  assert db.query(models.ChatWait).count() == 8


@pytest.mark.parametrize("goal_less", [False, True])
def test_source_failure_is_not_hidden_by_another_goal_in_its_chat(db, goal_less):
  from app.goal_dependency_sources import stage_reconcile_claim_sources
  owner, first, second = _fixture(db)
  if goal_less:
    db.get(models.ChatRun, "claim-run-first").goal_id = None
    db.commit()
  claim_work(db, owner_id=owner.id, chat_id=first.id, run_id="claim-run-first", work_key=KEY, summary="Action")
  claim_work(db, owner_id=owner.id, chat_id=second.id, run_id="claim-run-second", work_key=KEY, summary="Follow")
  db.get(models.ChatRun, "claim-run-first").status = "failed"
  db.add(models.ChatGoal(id="other-source-goal", chat_id=first.id, objective="Other"))
  db.add(models.ChatRun(id="other-source-run", chat_id=first.id, goal_id="other-source-goal", status="running"))
  first.pending_question_id = "other-goals-card"
  db.commit()
  assert stage_reconcile_claim_sources(db) == 1
  db.commit()
  assert db.query(models.GoalDependency).one().outcome_json["kind"] == "owner_not_progressing"


def test_longer_stalled_cycle_is_recovery_not_an_automatic_handoff(db):
  from app.goal_dependency_sources import dependency_source_blocker, stage_reconcile_claim_sources
  owner, first, second = _fixture(db)
  third = _third_executor(db)
  executors = [(first, "claim-run-first"), (second, "claim-run-second"), (third, "claim-run-third")]
  for index, (chat, run_id) in enumerate(executors):
    claim_work(db, owner_id=owner.id, chat_id=chat.id, run_id=run_id,
      work_key=f"platform:cycle:{index}", summary="Exact action")
  for index, (chat, run_id) in enumerate(executors):
    result = claim_work(db, owner_id=owner.id, chat_id=chat.id, run_id=run_id,
      work_key=f"platform:cycle:{(index+1)%3}", summary="Follow next action")
    assert result["follow_status"] == "followed"
    db.get(models.ChatRun, run_id).status = "failed"
  db.commit()
  rows = db.query(models.GoalDependency).all()
  assert all(dependency_source_blocker(db, row) == "owner_not_progressing" for row in rows)
  # Breaking the cycle with one factual result gives its waiting Goal a real
  # automatic next step; reconciliation does not invent takeover authority.
  assert stage_reconcile_claim_sources(db) >= 1
  db.commit()
  assert any(row.outcome_json and row.outcome_json["kind"] == "owner_not_progressing"
             for row in db.query(models.GoalDependency).all())


@pytest.mark.parametrize("ineligible", ["helper", "goalless", "held", "deleted"])
def test_ineligible_follower_and_approval_never_claim_a_follow(db, ineligible):
  from app.routes.owner_input_requests import _approval_follower_result
  owner, first, second = _fixture(db)
  claim_work(db, owner_id=owner.id, chat_id=first.id, run_id="claim-run-first", work_key=KEY, summary="Action")
  if ineligible == "helper":
    db.add(models.Delegation(id="helper-follow", parent_chat_id=first.id,
      parent_root_run_id="claim-run-first", child_chat_id=second.id, task_key="follow",
      provider="codex", scope="write", cwd="/data", prompt_sha256="digest"))
  elif ineligible == "deleted":
    second.deleted_at = now_naive_utc()
  elif ineligible == "goalless":
    db.get(models.ChatRun, "claim-run-second").goal_id = None
  else:
    db.get(models.ChatGoal, "claim-goal-second").status = "stopped"
  db.commit()
  result = claim_work(db, owner_id=owner.id, chat_id=second.id, run_id="claim-run-second", work_key=KEY, summary="Follow")
  assert result["follow_status"] == "no_open_top_level_goal"
  assert db.query(models.GoalDependency).count() == 0
  approval = _approval_follower_result(result)
  assert "No Goal follow was created" in approval["next_action"]
  assert "will receive its result" not in approval["next_action"]


def test_stop_commits_but_rolls_back_failed_atomic_dependency_outcome(db, monkeypatch):
  from app import agent_work_claims
  from app.chat_writer import PrepareChatStop, get_writer
  owner, first, second = _owned_goal_claim(db, task_status="running")
  def fail_stamp(*args, **kwargs):
    raise RuntimeError("Injected outcome storage failure")
  monkeypatch.setattr(agent_work_claims, "stage_stamp_claim_outcome", fail_stamp)
  get_writer().submit(PrepareChatStop(chat_id=first.id, actor="owner")).result(timeout=5)
  db.expire_all()
  assert db.get(models.ChatGoal, "claim-goal-first").status == "stopped"
  assert _claim_row(db).released_at is None
  assert db.query(models.GoalDependency).one().outcome_json is None


@pytest.mark.parametrize("release", [False, True])
def test_settlement_winning_registration_gap_cannot_leave_a_pending_old_follow(db, monkeypatch, release):
  from app import agent_work_claims
  from app.database import SessionLocal
  owner, first, second = _fixture(db)
  claim_work(db, owner_id=owner.id, chat_id=first.id, run_id="claim-run-first", work_key=KEY, summary="Action")
  original_follow = agent_work_claims._follow
  def settle_before_follow(session, claim, **kwargs):
    # A competing source transaction commits after the collision read but
    # before registration's write fence. Its immutable revision must win.
    with SessionLocal() as other:
      finish_work(other, owner_id=owner.id, chat_id=first.id, work_key=KEY,
        outcome="Concurrent source settlement", release=release)
    return original_follow(session, claim, **kwargs)
  monkeypatch.setattr(agent_work_claims, "_follow", settle_before_follow)
  with pytest.raises(ValueError, match="claim changed while following"):
    claim_work(db, owner_id=owner.id, chat_id=second.id, run_id="claim-run-second", work_key=KEY, summary="Follow")
  db.rollback()
  assert db.query(models.GoalDependency).count() == 0
  row = _claim_row(db)
  assert (row.released_at if release else row.completed_at) is not None


@pytest.mark.parametrize("completed_before_delete", [False, True])
def test_source_hard_purge_preserves_the_exact_acquisitions_immutable_outcome(db, monkeypatch, completed_before_delete):
  from datetime import timedelta
  from app import chat_retention
  owner, first, second = _owned_goal_claim(db)
  if completed_before_delete:
    finish_work(db, owner_id=owner.id, chat_id=first.id, work_key=KEY,
      outcome="Completed before deletion", release=False)
  first.deleted_at = now_naive_utc() - timedelta(days=8)
  db.get(models.ChatRun, "claim-run-first").status = "stopped"
  db.commit()
  # The fixture must never touch a real chat's storage.
  monkeypatch.setattr(chat_retention, "_purge_chat_storage", lambda chat_id: None)
  source_id = first.id
  assert chat_retention.purge_expired_chat_tombstones(db) == [source_id]
  db.expire_all()
  row = db.query(models.GoalDependency).one()
  assert row.outcome_json["kind"] == ("completed" if completed_before_delete else "owner_deleted")
  assert row.outcome_json["source_chat_title"] == "Original integrator"
  assert row.result_disposition is None and row.received_run_id is None


def test_same_chat_goal_ownership_refresh_cannot_create_a_direct_cycle(db):
  owner, first, second = _fixture(db)
  db.add(models.ChatGoal(id="same-chat-new-goal", chat_id=first.id, objective="New work"))
  db.add(models.ChatRun(id="same-chat-new-run", chat_id=first.id, goal_id="same-chat-new-goal", status="running"))
  db.commit()
  other_key = "platform:other-refresh-action"
  claim_work(db, owner_id=owner.id, chat_id=first.id, run_id="claim-run-first", work_key=KEY, summary="Original action")
  claim_work(db, owner_id=owner.id, chat_id=second.id, run_id="claim-run-second", work_key=other_key, summary="Second action")
  claim_work(db, owner_id=owner.id, chat_id=second.id, run_id="claim-run-second", work_key=KEY, summary="Follow original")
  claim_work(db, owner_id=owner.id, chat_id=first.id, run_id="same-chat-new-run", work_key=other_key, summary="Follow second")
  with pytest.raises(ValueError, match="direct Goal dependency cycle"):
    claim_work(db, owner_id=owner.id, chat_id=first.id, run_id="same-chat-new-run", work_key=KEY, summary="Refresh under new Goal")
  assert _claim_row(db).owner_goal_id == "claim-goal-first"


def test_self_follow_registration_is_rejected_without_a_dependency(db):
  from app.goal_dependency_sources import stage_follow_claim
  owner, first, _ = _fixture(db)
  claim_work(db, owner_id=owner.id, chat_id=first.id, run_id="claim-run-first", work_key=KEY, summary="Action")
  assert stage_follow_claim(db, _claim_row(db), chat_id=first.id,
    run_id="claim-run-first") == "self_dependency"
  assert db.query(models.GoalDependency).count() == 0


def test_two_goals_in_one_chat_register_independent_follows_of_one_acquisition(db):
  owner, first, second = _fixture(db)
  db.add(models.ChatGoal(id="second-follower-goal", chat_id=second.id, objective="Other dependent work"))
  db.add(models.ChatRun(id="second-follower-run", chat_id=second.id,
    goal_id="second-follower-goal", status="running"))
  db.commit()
  claim_work(db, owner_id=owner.id, chat_id=first.id, run_id="claim-run-first", work_key=KEY, summary="Action")
  for run_id in ["claim-run-second", "second-follower-run"]:
    followed = claim_work(db, owner_id=owner.id, chat_id=second.id, run_id=run_id, work_key=KEY, summary="Follow")
    assert followed["follow_status"] == "followed"
  rows = db.query(models.GoalDependency).all()
  assert {row.waiting_goal_id for row in rows} == {"claim-goal-second", "second-follower-goal"}
  assert len({row.target_acquisition_id for row in rows}) == 1


def test_follow_rechecks_rebound_ownership_after_graph_fence(db, monkeypatch):
  """Collision snapshot A1 must not hide A2 -> B when X rebinds to A2."""
  from app import agent_work_claims
  from app.database import SessionLocal
  owner, first, second = _fixture(db)
  db.add(models.ChatGoal(id="a2", chat_id=first.id, objective="Other work"))
  db.add(models.ChatRun(id="a2-run", chat_id=first.id, goal_id="a2", status="running"))
  db.commit()
  other_key = "platform:graph-y"
  claim_work(db, owner_id=owner.id, chat_id=first.id, run_id="claim-run-first", work_key=KEY, summary="X")
  claim_work(db, owner_id=owner.id, chat_id=second.id, run_id="claim-run-second", work_key=other_key, summary="Y")
  claim_work(db, owner_id=owner.id, chat_id=first.id, run_id="a2-run", work_key=other_key, summary="A2 follows Y")
  original = agent_work_claims._follow
  def rebind_between_read_and_fence(session, claim, **kwargs):
    assert claim.owner_goal_id == "claim-goal-first"
    with SessionLocal() as competing:
      claim_work(competing, owner_id=owner.id, chat_id=first.id, run_id="a2-run", work_key=KEY, summary="A2 now owns X")
    return original(session, claim, **kwargs)
  monkeypatch.setattr(agent_work_claims, "_follow", rebind_between_read_and_fence)
  result = claim_work(db, owner_id=owner.id, chat_id=second.id, run_id="claim-run-second", work_key=KEY, summary="B follows X")
  assert result["follow_status"] == "direct_cycle"
  assert {dep.waiting_goal_id for dep in db.query(models.GoalDependency)} == {
    "a2", "claim-goal-first",  # The former exact owner now follows A2.
  }
  assert _claim_row(db).owner_goal_id == "a2"


def test_existing_follow_cannot_bypass_acquisition_recheck(db):
  from app.database import SessionLocal
  from app.goal_dependency_sources import stage_follow_claim
  owner, first, second = _owned_goal_claim(db)
  stale_claim = _claim_row(db)
  acquisition = stale_claim.acquisition_id
  with SessionLocal() as competing:
    finish_work(competing, owner_id=owner.id, chat_id=first.id, work_key=KEY, outcome="Released", release=True)
    claim_work(competing, owner_id=owner.id, chat_id=first.id, run_id="claim-run-first", work_key=KEY, summary="Reacquired")
  with pytest.raises(ValueError, match="claim changed while following"):
    stage_follow_claim(db, stale_claim, chat_id=second.id, run_id="claim-run-second")
  db.rollback()
  row = db.query(models.GoalDependency).one()
  assert row.target_acquisition_id == acquisition and row.outcome_json["kind"] == "released"


@pytest.mark.parametrize("round_trips", [1, 3])
@pytest.mark.parametrize("initial_follow", [False, True])
def test_round_trip_transfer_restores_only_automatically_suppressed_follow(db, round_trips, initial_follow):
  from app.goal_dependencies import outstanding_dependencies
  owner, first, second = _fixture(db)
  acquired = claim_work(db, owner_id=owner.id, chat_id=first.id, run_id="claim-run-first", work_key=KEY, summary="Action")
  if initial_follow:
    claim_work(db, owner_id=owner.id, chat_id=second.id, run_id="claim-run-second", work_key=KEY, summary="Follow")
  for _ in range(round_trips):
    for source, target, target_run in [(first, second, "claim-run-second"), (second, first, "claim-run-first")]:
      moved = claim_work(db, owner_id=owner.id, chat_id=target.id, run_id=target_run,
        work_key=KEY, summary="Transfer", expected_owner_chat_id=source.id,
        takeover_reason="Accepted transfer of this exact action")
      assert moved["acquisition_id"] == acquired["acquisition_id"]
      assert moved["previous_follow_status"] == "followed"
      db.expire_all()
      assert [row.waiting_chat_id for row in outstanding_dependencies(db).all()] == [source.id]
      assert all(row.withdrawn_at is None for row in db.query(models.GoalDependency).all())
  assert db.query(models.GoalDependency).count() == 2
  finish_work(db, owner_id=owner.id, chat_id=first.id, work_key=KEY, outcome="Done", release=False)
  db.expire_all()
  follower = outstanding_dependencies(db).one()
  assert follower.waiting_chat_id == second.id and follower.outcome_json["kind"] == "completed"


@pytest.mark.parametrize("explicit_end", ["withdrawn", "delivered"])
def test_round_trip_does_not_revive_a_deliberately_ended_follow(db, explicit_end):
  owner, first, second = _owned_goal_claim(db)
  dependency = db.query(models.GoalDependency).one()
  if explicit_end == "withdrawn":
    from app.chat_writer import WithdrawGoalDependency, get_writer
    assert get_writer().submit(WithdrawGoalDependency(
      chat_id=dependency.waiting_chat_id, dependency_id=dependency.id)).result(5) == "withdrawn"
    db.expire_all()
  else:
    dependency.result_disposition = "delivered"
    dependency.resolved_at = now_naive_utc()
    dependency.outcome_json = {"kind": "owner_not_progressing"}
  db.commit()
  claim_work(db, owner_id=owner.id, chat_id=second.id, run_id="claim-run-second", work_key=KEY,
    summary="Transfer", expected_owner_chat_id=first.id, takeover_reason="Accepted exact action ownership")
  if explicit_end == "withdrawn":
    returned = claim_work(db, owner_id=owner.id, chat_id=first.id, run_id="claim-run-first", work_key=KEY,
      summary="Return", expected_owner_chat_id=second.id, takeover_reason="Accepted exact action back")
    assert returned["previous_follow_status"] == "withdrawn"
    db.refresh(dependency)
    assert dependency.result_disposition == "withdrawn"
    assert _claim_row(db).owner_chat_id == first.id
  else:
    from app.goal_dependencies import outstanding_dependencies
    # A received owner_not_progressing outcome ended that follow, not the
    # acquisition: handing the action on starts a fresh follow for the
    # former owner and never revives the delivered row.
    returned = claim_work(db, owner_id=owner.id, chat_id=first.id, run_id="claim-run-first", work_key=KEY,
      summary="Return", expected_owner_chat_id=second.id, takeover_reason="Accepted exact action back")
    assert returned["previous_follow_status"] == "followed"
    assert _claim_row(db).owner_chat_id == first.id
    db.refresh(dependency)
    assert dependency.result_disposition == "delivered"
    assert dependency.outcome_json == {"kind": "owner_not_progressing"}
    fresh = [row for row in outstanding_dependencies(db).all() if row.id != dependency.id]
    assert [row.waiting_chat_id for row in fresh] == [second.id]


def test_third_chat_can_take_over_from_stalled_successor(db):
  # A stalls; B received owner_not_progressing and took over; B then stalls
  # and a third Goal takes the same exact action over. B's earlier, received
  # follow must not block the documented recovery.
  owner, first, second = _owned_goal_claim(db)
  dependency = db.query(models.GoalDependency).one()
  dependency.resolved_at = now_naive_utc()
  dependency.outcome_json = {"kind": "owner_not_progressing", "reason": "source_failed"}
  dependency.result_disposition = "delivered"
  db.commit()
  claim_work(db, owner_id=owner.id, chat_id=second.id, run_id="claim-run-second",
    work_key=KEY, summary="Take over", expected_owner_chat_id=first.id,
    takeover_reason="Former owner is not progressing")
  assert _claim_row(db).owner_chat_id == second.id
  third = _third_executor(db)
  claim_work(db, owner_id=owner.id, chat_id=third.id, run_id="claim-run-third",
    work_key=KEY, summary="Take over again", expected_owner_chat_id=second.id,
    takeover_reason="Successor is not progressing")
  assert _claim_row(db).owner_chat_id == third.id

def test_received_owner_not_progressing_does_not_refollow_stalled_acquisition(db):
  from app.goal_dependency_sources import stage_follow_claim
  owner, first, second = _owned_goal_claim(db)
  old = db.query(models.GoalDependency).one()
  old.resolved_at = now_naive_utc()
  old.outcome_json = {"kind": "owner_not_progressing", "reason": "source_failed"}
  db.commit()
  claim = _claim_row(db)
  # Until the factual outcome is received, retries remain idempotent.
  assert stage_follow_claim(db, claim, chat_id=second.id,
    run_id="claim-run-second") == "result_owed"
  old.result_disposition = "delivered"
  db.get(models.ChatRun, "claim-run-first").status = "failed"
  db.commit()
  before = db.query(models.GoalDependency).count()
  blocked = claim_work(db, owner_id=owner.id, chat_id=second.id,
    run_id="claim-run-second", work_key=KEY, summary="Inspect stalled owner")
  assert blocked["follow_status"] == "owner_not_progressing"
  assert "No new Goal follow was created" in blocked["next_action"]
  assert db.query(models.GoalDependency).count() == before
  # A new, progressing attempt may subscribe without rewriting the receipt.
  db.get(models.ChatRun, "claim-run-first").status = "running"
  db.commit()
  assert stage_follow_claim(db, claim, chat_id=second.id,
    run_id="claim-run-second") == "followed"
  db.commit()
  rows = db.query(models.GoalDependency).order_by(models.GoalDependency.created_at).all()
  assert len(rows) == 2
  fresh = next(row for row in rows if row.id != old.id)
  assert fresh.target_acquisition_id == old.target_acquisition_id
  assert fresh.target_key != old.target_key
  assert old.outcome_json["kind"] == "owner_not_progressing"
  assert old.result_disposition == "delivered"
  assert stage_follow_claim(db, claim, chat_id=second.id,
    run_id="claim-run-second") == "followed"
  assert db.query(models.GoalDependency).count() == 2


@pytest.mark.parametrize("goal_less", [False, True])
def test_accepted_answer_owns_source_progress_before_queue_promotion(db, goal_less):
  from app import transcript_rows
  from app.chat_handoffs import goal_handoffs
  from app.chat_writer import AppendPending, PromotePending, ReconcileClaimSources, get_writer
  from app.run_state import goal_identity_for_run_start
  owner, first, second = _owned_goal_claim(db)
  source = db.get(models.ChatRun, "claim-run-first")
  if goal_less:
    claim = _claim_row(db)
    source.goal_id = None
    claim.owner_goal_id = None
  source.status = "completed"
  first.pending_question_id = "source-question"
  transcript_rows.replace_all(db, first, [{"role": "assistant", "id": source.id,
    "content": "", "ts": 1, "blocks": [{"type": "question", "question_id": "source-question",
      "response_mode": "continuation", "questions": [{"id": "q", "question": "Proceed?", "options": ["Yes", "No"]}]}]}])
  db.commit()
  writer = get_writer()
  answer = writer.submit(AppendPending(chat_id=first.id, run_token="", owner_input=True,
    user_msg={"role": "user", "kind": "continuation", "continuation_reason": "question_answer",
      "content": "Yes", "cid": "answer:source-question", "ts": 2},
    answers={"q": "Yes"}, question_id="source-question", require_answer_match=True)).result(timeout=5)
  db.expire_all()
  assert first.pending_question_id is None
  assert answer["stored"]["source_work_id"] == source.id
  from app.chat_handoffs import queued_goal_continuations
  assert queued_goal_continuations(db, first.id, source.goal_id, root_run_id=source.root_run_id or source.id) == ("answer:source-question",)
  assert goal_identity_for_run_start(db, first.id, answer["stored"])[1] == source.goal_id
  if not goal_less:
    native = goal_handoffs(db, db.get(models.ChatGoal, source.goal_id))
    assert native.queued == ("answer:source-question",) and native.progress_owned
  # The real production reconciliation command shares the writer's order with
  # both ends of the card -> accepted queue -> physical run handoff.
  assert writer.submit(ReconcileClaimSources()).result(timeout=5) == 0
  promoted = writer.submit(PromotePending(chat_id=first.id, run_token="source-answer-run")).result(timeout=5)
  assert promoted["promoted"] is not None
  assert writer.submit(ReconcileClaimSources()).result(timeout=5) == 0
  finish_work(db, owner_id=owner.id, chat_id=first.id, work_key=KEY, outcome="Action completed after answer", release=False)
  db.expire_all()
  row = db.query(models.GoalDependency).one()
  assert row.outcome_json["kind"] == "completed"
  assert row.outcome_json["outcome"] == "Action completed after answer"


@pytest.mark.parametrize("queue_kind", ["absent", "ordinary", "other_goal", "closed_goal", "rejected", "uncorrelated"])
@pytest.mark.parametrize("goal_less", [False, True])
def test_unowned_source_is_not_kept_alive_by_unrelated_or_invalid_queue(db, queue_kind, goal_less):
  from app.chat_writer import AppendPending, ReconcileClaimSources, get_writer
  owner, first, second = _owned_goal_claim(db)
  claim = _claim_row(db)
  if goal_less:
    claim.owner_goal_id = None
    db.get(models.ChatRun, "claim-run-first").goal_id = None
  db.get(models.ChatRun, "claim-run-first").status = "completed"
  db.add(models.ChatGoal(id="unrelated-queued-goal", chat_id=first.id, objective="Different work",
    status="completed" if queue_kind == "closed_goal" else "open"))
  db.commit()
  message = {"role": "user", "content": "Unrelated", "cid": "queued-control", "ts": 1,
    "kind": "continuation", "continuation_reason": "question_answer",
    "goal_id": None if goal_less else "claim-goal-first", "source_work_id": "claim-run-first"}
  if queue_kind == "ordinary":
    message.pop("kind")
  elif queue_kind in {"other_goal", "closed_goal"}:
    message["goal_id"] = "unrelated-queued-goal"
  elif queue_kind == "rejected":
    message["delivery_status"] = "rejected"
  elif queue_kind == "uncorrelated":
    message.pop("goal_id")
  if queue_kind != "absent":
    get_writer().submit(AppendPending(chat_id=first.id, run_token="", user_msg=message)).result(timeout=5)
  assert get_writer().submit(ReconcileClaimSources()).result(timeout=5) == 1
  db.expire_all()
  assert db.query(models.GoalDependency).one().outcome_json["kind"] == "owner_not_progressing"


@pytest.mark.parametrize("exact_root", [False, True])
def test_source_progress_shares_legacy_helper_exact_root_rules(db, monkeypatch, exact_root):
  from types import SimpleNamespace
  from app import delegations
  from app.chat_writer import ReconcileClaimSources, get_writer
  owner, first, _ = _owned_goal_claim(db)
  source = db.get(models.ChatRun, "claim-run-first")
  source.status = "completed"
  db.commit()
  helpers = [(SimpleNamespace(id="legacy-helper", goal_id=None,
    parent_root_run_id=source.goal_id if exact_root else "another-goal"), "running")]
  monkeypatch.setattr(delegations, "_self_resuming_helper_rows", lambda *_: helpers)
  assert get_writer().submit(ReconcileClaimSources()).result(timeout=5) == (0 if exact_root else 1)
  db.expire_all()
  assert (db.query(models.GoalDependency).one().resolved_at is None) == exact_root


def _next_shared_chat_attempt(db, chat, goal_id, run_id):
  """One physical executor at a time, with distinct durable Goals in this chat."""
  db.query(models.ChatRun).filter(models.ChatRun.chat_id == chat.id).update(
    {models.ChatRun.status: "completed"}, synchronize_session=False)
  if db.get(models.ChatGoal, goal_id) is None:
    db.add(models.ChatGoal(id=goal_id, chat_id=chat.id, objective=goal_id))
  run = models.ChatRun(id=run_id, chat_id=chat.id, goal_id=goal_id,
    root_run_id=run_id, status="running", provider="codex")
  db.add(run)
  db.commit()
  return run


@pytest.mark.parametrize("transfer_out", [False, True])
@pytest.mark.parametrize("release", [False, True])
def test_transfer_only_suppresses_executing_goal_not_its_chats_other_followers(
    db, monkeypatch, transfer_out, release):
  import asyncio
  from app import chat as chat_mod, goal_dependencies as deps
  from app.chat_handoffs import goal_handoffs
  from app.chat_writer import AdmitProviderExecution, AcknowledgeProviderSuccess, get_writer
  owner, first, second = _owned_goal_claim(db)
  acquisition = _claim_row(db).acquisition_id
  b2 = _next_shared_chat_attempt(db, second, "second-independent-goal", "b2-follow")
  claim_work(db, owner_id=owner.id, chat_id=second.id, run_id=b2.id,
    work_key=KEY, summary="B2 follows separately")
  b1 = _next_shared_chat_attempt(db, second, "claim-goal-second", "b1-takeover")
  claim_work(db, owner_id=owner.id, chat_id=second.id, run_id=b1.id, work_key=KEY,
    summary="B1 executes", expected_owner_chat_id=first.id,
    takeover_reason="B1 accepts ownership of this exact action")
  db.expire_all()
  b2_dep = db.query(models.GoalDependency).filter_by(waiting_goal_id=b2.goal_id).one()
  assert b2_dep.owner_suppressed_at is None and b2_dep.withdrawn_at is None
  assert goal_handoffs(db, db.get(models.ChatGoal, b2.goal_id)).prevents_settlement
  assert db.query(models.GoalDependency).filter_by(
    waiting_goal_id=b1.goal_id).one().owner_suppressed_at is not None
  source = second
  if transfer_out:
    source = _third_executor(db)
    claim_work(db, owner_id=owner.id, chat_id=source.id, run_id="claim-run-third",
      work_key=KEY, summary="C executes", expected_owner_chat_id=second.id,
      takeover_reason="C accepts ownership of this exact action")
  finish_work(db, owner_id=owner.id, chat_id=source.id, work_key=KEY,
    outcome="Exact acquisition settled", release=release)
  db.expire_all()
  assert b2_dep.target_acquisition_id == acquisition
  assert b2_dep.outcome_json["kind"] == ("released" if release else "completed")
  assert b2_dep.outcome_json["source_chat_id"] == source.id
  assert b2_dep.received_run_id is None
  # Close only physical attempts; both independent Goals remain open. Verify
  # that the preserved subscription really reaches B2, not the latest B1 Goal.
  db.query(models.ChatRun).filter(models.ChatRun.chat_id == second.id).update(
    {models.ChatRun.status: "completed"}, synchronize_session=False)
  db.commit()
  scheduled = []
  monkeypatch.setattr(chat_mod, "_schedule_continuation", lambda **kw: scheduled.append(kw))
  assert asyncio.run(deps.deliver_dependency(b2_dep.id))
  db.expire_all()
  receiving = db.get(models.ChatRun, "dependency-resume-" + b2_dep.id)
  assert receiving.goal_id == b2.goal_id and len(scheduled) == 1
  writer = get_writer()
  writer.submit(AdmitProviderExecution(chat_id=second.id, run_token=receiving.id,
    dependency_results=(b2_dep.id,))).result(timeout=5)
  writer.submit(AcknowledgeProviderSuccess(chat_id=second.id, run_token=receiving.id,
    dependency_results=(b2_dep.id,))).result(timeout=5)
  db.expire_all()
  assert b2_dep.received_run_id == receiving.id
  assert not asyncio.run(deps.deliver_dependency(b2_dep.id))


def test_transfer_checks_reverse_edges_from_other_goals_in_acquiring_chat(db):
  owner, first, second = _fixture(db)
  third = _third_executor(db)
  other_key = "platform:other-shared-chat-action"
  claim_work(db, owner_id=owner.id, chat_id=first.id, run_id="claim-run-first",
    work_key=KEY, summary="X")
  claim_work(db, owner_id=owner.id, chat_id=third.id, run_id="claim-run-third",
    work_key=other_key, summary="Y")
  claim_work(db, owner_id=owner.id, chat_id=second.id, run_id="claim-run-second",
    work_key=other_key, summary="B1 follows Y")
  b2 = _next_shared_chat_attempt(db, second, "b2-cycle-goal", "b2-cycle-run")
  claim_work(db, owner_id=owner.id, chat_id=second.id, run_id=b2.id,
    work_key=KEY, summary="B2 follows X")
  claim_work(db, owner_id=owner.id, chat_id=second.id, run_id=b2.id, work_key=other_key,
    summary="B2 takes Y", expected_owner_chat_id=third.id,
    takeover_reason="B2 accepts this exact action")
  b1 = _next_shared_chat_attempt(db, second, "claim-goal-second", "b1-cycle-run")
  with pytest.raises(ValueError, match="direct Goal dependency cycle"):
    claim_work(db, owner_id=owner.id, chat_id=second.id, run_id=b1.id, work_key=KEY,
      summary="B1 takes X", expected_owner_chat_id=first.id,
      takeover_reason="B1 accepts this exact action")
  assert _claim_row(db).owner_chat_id == first.id
  assert db.query(models.GoalDependency).filter_by(waiting_goal_id=b2.goal_id,
    target_claim_id=_claim_row(db).id).one().owner_suppressed_at is None


def test_same_chat_goal_rebind_moves_only_exact_executor_suppression(db):
  owner, first, second = _owned_goal_claim(db)
  b2 = _next_shared_chat_attempt(db, second, "b2-rebind-goal", "b2-rebind-follow")
  claim_work(db, owner_id=owner.id, chat_id=second.id, run_id=b2.id,
    work_key=KEY, summary="B2 follows X")
  b1 = _next_shared_chat_attempt(db, second, "claim-goal-second", "b1-rebind-take")
  claim_work(db, owner_id=owner.id, chat_id=second.id, run_id=b1.id, work_key=KEY,
    summary="B1 takes X", expected_owner_chat_id=first.id,
    takeover_reason="B1 accepts exact action ownership")
  for goal, run_id, former in [(b2.goal_id, "b2-rebind-take", b1.goal_id),
                                (b1.goal_id, "b1-rebind-return", b2.goal_id)]:
    run = _next_shared_chat_attempt(db, second, goal, run_id)
    claim_work(db, owner_id=owner.id, chat_id=second.id, run_id=run.id,
      work_key=KEY, summary="The new exact Goal owns X")
    db.expire_all()
    assert db.query(models.GoalDependency).filter_by(
      waiting_goal_id=goal).one().owner_suppressed_at is not None
    assert db.query(models.GoalDependency).filter_by(
      waiting_goal_id=former).one().owner_suppressed_at is None
  finish_work(db, owner_id=owner.id, chat_id=second.id, work_key=KEY,
    outcome="Completed in B1", release=False)
  db.expire_all()
  assert db.query(models.GoalDependency).filter_by(
    waiting_goal_id=b2.goal_id).one().outcome_json["kind"] == "completed"


def test_retired_interest_rows_are_audit_only_during_new_follow_and_settlement(db):
  """New follows neither adopt nor update the old chat-wide interest ledger."""
  owner, first, second = _fixture(db)
  result = claim_work(db, owner_id=owner.id, chat_id=first.id, run_id="claim-run-first",
    work_key=KEY, summary="Merge the reviewed change")
  interest = models.AgentWorkInterest(id="audit-only", claim_id=result["id"],
    chat_id=second.id, goal_id="claim-goal-second")
  db.add(interest); db.commit()
  before = {column.name: getattr(interest, column.name) for column in models.AgentWorkInterest.__table__.columns}
  claim_work(db, owner_id=owner.id, chat_id=second.id, run_id="claim-run-second",
    work_key=KEY, summary="Merge once")
  finish_work(db, owner_id=owner.id, chat_id=first.id, work_key=KEY, outcome="Done", release=False)
  db.expire_all()
  assert {column: getattr(interest, column) for column in before} == before
  assert db.query(models.GoalDependency).one().outcome_json["kind"] == "completed"


def test_legacy_interest_model_has_no_runtime_consumers():
  """The retained table is a schema/audit artifact, not another follow path."""
  import ast
  from pathlib import Path
  app = Path(__file__).parents[1] / "app"
  for path in app.rglob("*.py"):
    if path.name in {"models.py", "schema_migrations.py"}:
      continue
    tree = ast.parse(path.read_text())
    assert not any((isinstance(node, ast.Attribute) and node.attr == "AgentWorkInterest")
      or (isinstance(node, ast.Name) and node.id == "AgentWorkInterest")
      or (isinstance(node, ast.ImportFrom) and any(name.name == "AgentWorkInterest" for name in node.names))
      for node in ast.walk(tree)), path


@pytest.mark.parametrize("blocker", ["direct_cycle", "dependency_limit"])
def test_refollow_after_stalled_source_still_enforces_cycle_and_64_cap(db, blocker, monkeypatch):
  from app.goal_dependency_sources import stage_follow_claim
  from app import goal_dependency_sources
  owner, first, second = _owned_goal_claim(db)
  old = db.query(models.GoalDependency).one()
  old.resolved_at = now_naive_utc()
  old.outcome_json = {"kind": "owner_not_progressing", "reason": "source_failed"}
  old.result_disposition = "delivered"
  db.commit()
  claim = _claim_row(db)
  if blocker == "direct_cycle":
    claim_work(db, owner_id=owner.id, chat_id=second.id, run_id="claim-run-second",
      work_key="cycle-backedge", summary="Other action")
    followed = claim_work(db, owner_id=owner.id, chat_id=first.id, run_id="claim-run-first",
      work_key="cycle-backedge", summary="Follow other action")
    assert followed["follow_status"] == "followed"
  else:
    for index in range(64):
      db.add(models.GoalDependency(id=f"pending-{index}", waiting_goal_id=old.waiting_goal_id,
        waiting_chat_id=second.id, target_kind="claim_acquisition", target_key=f"claim:other-{index}",
        target_claim_id=f"other-{index}", target_acquisition_id=f"other-{index}"))
    db.commit()
  before = db.query(models.GoalDependency).count()
  # Isolate registration guards from source viability, which is checked first.
  monkeypatch.setattr(goal_dependency_sources, "dependency_source_blocker",
    lambda *_args, **_kwargs: None)
  assert stage_follow_claim(db, claim, chat_id=second.id, run_id="claim-run-second") == blocker
  assert db.query(models.GoalDependency).count() == before
  assert old.result_disposition == "delivered"


@pytest.mark.parametrize("status", ["armed", "met"])
@pytest.mark.parametrize("affinity", ["exact", "other-root", "other-goal", "disposed"])
def test_goalless_claim_source_keeps_exact_armed_or_owed_wait(db, status, affinity):
  from app.chat_writer import ReconcileClaimSources, get_writer
  from app.chat_waits import declare_wait
  owner, first, _ = _owned_goal_claim(db)
  source = db.get(models.ChatRun, "claim-run-first")
  _claim_row(db).owner_goal_id = None
  source.goal_id = None
  source.status = "completed"
  db.commit()
  wait = declare_wait(db, chat_id=first.id, description="External work",
    kind="timer", delay_secs=60, created_by_run_id=source.id)
  wait.status = status
  if affinity == "other-root":
    wait.root_run_id = "unrelated-root"
  elif affinity == "other-goal":
    wait.goal_id = "claim-goal-first"
  elif affinity == "disposed":
    wait.status, wait.result_disposition = "met", "delivered"
  db.commit()
  expected_pending = affinity == "exact"
  assert get_writer().submit(ReconcileClaimSources()).result(timeout=5) == (0 if expected_pending else 1)
  db.expire_all()
  row = db.query(models.GoalDependency).one()
  assert (row.resolved_at is None) == expected_pending
  if not expected_pending:
    assert row.outcome_json["kind"] == "owner_not_progressing"


@pytest.mark.parametrize("affinity", ["exact", "other-root", "other-goal", "not-waking"])
def test_goalless_claim_source_keeps_exact_self_resuming_helper(db, affinity):
  from app.chat_writer import ReconcileClaimSources, get_writer
  owner, first, _ = _owned_goal_claim(db)
  source = db.get(models.ChatRun, "claim-run-first")
  _claim_row(db).owner_goal_id = None
  source.goal_id = None
  source.status = "completed"
  child = create_chat(id="source-helper", title="Helper", messages=[])
  db.add(child)
  db.flush()
  db.add(models.ChatRun(id="helper-run", root_run_id="helper-run", chat_id=child.id,
    status="running", provider="codex"))
  db.add(models.Delegation(id="source-delegation", parent_chat_id=first.id,
    parent_root_run_id=source.root_run_id if affinity != "other-root" else "unrelated-root",
    goal_id="claim-goal-first" if affinity == "other-goal" else None,
    child_chat_id=child.id, task_key="source-help", provider="codex", scope="write",
    cwd="/tmp", prompt_sha256="test", notify_parent_on_complete=affinity != "not-waking"))
  db.commit()
  expected_pending = affinity == "exact"
  assert get_writer().submit(ReconcileClaimSources()).result(timeout=5) == (0 if expected_pending else 1)
  db.expire_all()
  assert (db.query(models.GoalDependency).one().resolved_at is None) == expected_pending


def _unnotified_transfer_chain(db):
  owner, first, second = _fixture(db)
  third = create_chat(id="claim-third", title="Final executor", messages=[])
  db.add(third)
  db.add(models.ChatRun(id="claim-run-third", root_run_id="claim-run-third",
                        chat_id=third.id, status="running", provider="codex"))
  db.commit()
  key = "platform:test:durable-revocations"
  initial = claim_work(db, owner_id=owner.id, chat_id=first.id,
                       run_id="claim-run-first", work_key=key, summary="Act once")
  for previous, current, run in ((first, second, "claim-run-second"),
                                 (second, third, "claim-run-third")):
    claim_work(db, owner_id=owner.id, chat_id=current.id, run_id=run,
               work_key=key, summary="Continue the action",
               takeover_reason="The previous executor handed over the action.",
               expected_owner_chat_id=previous.id)
  db.expire_all()
  return owner, first, second, third, initial


def test_each_transfer_commits_its_own_former_executor_obligation(db):
  owner, first, second, third, initial = _unnotified_transfer_chain(db)
  notices = db.query(models.AgentWorkClaimRevocation).order_by(
    models.AgentWorkClaimRevocation.revision,
  ).all()
  assert [(row.revision, row.recipient_chat_id, row.sender_chat_id)
          for row in notices] == [(2, first.id, second.id), (3, second.id, third.id)]
  assert all(row.acquisition_id == initial["acquisition_id"] for row in notices)
  assert all(row.closed_at is None for row in notices)
  assert db.query(models.AgentCoordinationMessage).count() == 0


def test_delayed_acknowledgement_cannot_clear_a_later_transfer(db):
  from app.agent_work_claims import acknowledge_transfer_notice, pending_transfer_notices

  owner, first, second, third, initial = _unnotified_transfer_chain(db)
  acknowledge_transfer_notice(db, claim_id=initial["id"], revision=2)
  acknowledge_transfer_notice(db, claim_id=initial["id"], revision=2)
  assert [row.revision for row in pending_transfer_notices(db).all()] == [3]
  current = claim_work(db, owner_id=owner.id, chat_id=third.id,
                       run_id="claim-run-third", work_key=initial["work_key"],
                       summary="Continue after the delayed receipt")
  assert current["notification_pending"] is True
  assert db.get(models.AgentWorkClaim, initial["id"]).notification_revision < 3


@pytest.mark.parametrize("release", [False, True])
def test_finish_release_and_reacquisition_preserve_older_revocations(db, release):
  from app.agent_work_claims import pending_transfer_notices

  owner, first, second, third, initial = _unnotified_transfer_chain(db)
  finish_work(db, owner_id=owner.id, chat_id=third.id,
              work_key=initial["work_key"], outcome="Executor ended", release=release)
  if release:
    acquired = claim_work(db, owner_id=owner.id, chat_id=first.id,
                          run_id="claim-run-first", work_key=initial["work_key"],
                          summary="A new acquisition")
    assert acquired["acquisition_id"] != initial["acquisition_id"]
    assert acquired["notification_pending"] is True
    refreshed = claim_work(db, owner_id=owner.id, chat_id=first.id,
                           run_id="claim-run-first", work_key=initial["work_key"],
                           summary="Still the new acquisition")
    assert refreshed["state"] == "owned"
    assert refreshed["notification_pending"] is True
  notices = pending_transfer_notices(db).all()
  expected_revisions = [3] if release else [2, 3]
  assert [(row.revision, row.acquisition_id) for row in notices] == [
    (revision, initial["acquisition_id"]) for revision in expected_revisions
  ]
  if release:
    from app.agent_work_claims import acknowledge_transfer_notice
    acknowledge_transfer_notice(db, claim_id=initial["id"], revision=2)
    superseded = db.get(models.AgentWorkClaimRevocation, (initial["id"], 2))
    db.refresh(superseded)
    assert superseded.outcome == "superseded"
    assert superseded.closed_at is not None
  assert db.query(models.AgentWorkClaimRevocation).count() == 2


def test_outbox_insert_failure_rolls_back_ownership_and_goal_edges(db):
  from sqlalchemy import event

  owner, first, second = _fixture(db)
  key = "platform:test:fail-closed-transfer"
  initial = claim_work(db, owner_id=owner.id, chat_id=first.id,
                       run_id="claim-run-first", work_key=key, summary="Act once")

  def fail_obligation(_conn, _cursor, statement, _params, _context, _many):
    if statement.startswith("INSERT INTO agent_work_claim_revocations"):
      raise RuntimeError("obligation storage failed")

  event.listen(db.bind, "before_cursor_execute", fail_obligation)
  try:
    with pytest.raises(RuntimeError, match="obligation storage failed"):
      claim_work(db, owner_id=owner.id, chat_id=second.id,
                 run_id="claim-run-second", work_key=key, summary="Take over",
                 takeover_reason="The prior owner handed over this action.",
                 expected_owner_chat_id=first.id)
  finally:
    event.remove(db.bind, "before_cursor_execute", fail_obligation)
  db.expire_all()
  row = db.get(models.AgentWorkClaim, initial["id"])
  assert (row.owner_chat_id, row.revision) == (first.id, 1)
  assert db.query(models.GoalDependency).count() == 0
  assert db.query(models.AgentWorkClaimRevocation).count() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("unreachable", ["deleted", "failed"])
async def test_recovery_retains_unreachable_owner_without_blocking_other_notices(
  db, monkeypatch, unreachable,
):
  from app.agent_coordination import PeerDeliveryResult, recover_work_claim_revocations
  from app.agent_work_claims import pending_transfer_notices

  owner, first, second, third, initial = _unnotified_transfer_chain(db)
  if unreachable == "deleted":
    first.deleted_at = now_naive_utc()
    db.commit()
  calls = []

  async def deliver(**kwargs):
    recipient = kwargs["recipients"][0]
    calls.append(recipient)
    if recipient == first.id:
      return PeerDeliveryResult(steered=[], woken=[], queued=[], unreachable=[first.id])
    return PeerDeliveryResult(steered=[recipient], woken=[], queued=[])

  monkeypatch.setattr("app.agent_coordination.deliver_peer_recipients", deliver)
  await recover_work_claim_revocations()
  db.expire_all()
  expected_pending = [] if unreachable == "deleted" else [first.id]
  assert [row.recipient_chat_id for row in pending_transfer_notices(db).all()] == expected_pending
  assert second.id in calls
  assert db.query(models.AgentWorkClaimRevocation).count() == 2
  # Repeating recovery does not replay the acknowledged second revocation.
  await recover_work_claim_revocations()
  assert calls.count(second.id) == 1


@pytest.mark.parametrize("closed", [False, True])
def test_only_pending_revocations_are_protected_from_inbox_pruning(db, monkeypatch, closed):
  from app import agent_coordination as coordination
  from app.agent_work_claims import acknowledge_transfer_notice

  owner, first, second, third, initial = _unnotified_transfer_chain(db)
  notice = db.get(models.AgentWorkClaimRevocation, (initial["id"], 2))
  coordination.send_work_claim_transfer_notice(
    db, owner_id=owner.id, claim_id=notice.claim_id, revision=notice.revision,
    sender_chat_id=notice.sender_chat_id, recipients=[notice.recipient_chat_id], body=notice.body,
  )
  if closed:
    acknowledge_transfer_notice(db, claim_id=notice.claim_id, revision=notice.revision)
  monkeypatch.setattr(coordination, "MAX_DIRECT_MESSAGES_PER_RECIPIENT", 1)
  for index in range(2):
    coordination.send_agent_message(
      owner_id=owner.id, sender_chat_id=third.id, sender_run_id="claim-run-third",
      recipients=[first.id], broadcast=False, kind="note", delivery="next_turn",
      body=f"Ordinary later note {index}", send_id=f"ordinary-{index}",
    )
  db.expire_all()
  inbox = db.query(models.AgentCoordinationMessage).filter_by(to_chat_id=first.id).all()
  def text(row):
    return db.get(models.AgentCoordinationNoteBody, row.body_id).body if row.body_id else row.body
  assert {text(row) for row in inbox} == (
    {"Ordinary later note 1"} if closed else {notice.body, "Ordinary later note 1"}
  )
  # Mailbox retention never erases the immutable obligation/closure history.
  assert db.query(models.AgentWorkClaimRevocation).count() == 2


@pytest.mark.asyncio
async def test_deleted_recipient_closes_without_a_delivery_receipt(db, monkeypatch):
  from app.agent_coordination import PeerDeliveryResult, recover_work_claim_revocations
  from app.agent_work_claims import pending_transfer_notices

  owner, first, second, third, initial = _unnotified_transfer_chain(db)
  first.deleted_at = now_naive_utc()
  db.commit()

  async def delivered(**kwargs):
    return PeerDeliveryResult(steered=kwargs["recipients"], woken=[], queued=[])

  monkeypatch.setattr("app.agent_coordination.deliver_peer_recipients", delivered)
  await recover_work_claim_revocations()
  assert pending_transfer_notices(db).count() == 0
  notice = db.get(models.AgentWorkClaimRevocation, (initial["id"], 2))
  db.refresh(notice)
  assert notice.outcome == "recipient_deleted"
  assert notice.closed_at is not None
  current = claim_work(db, owner_id=owner.id, chat_id=third.id,
                       run_id="claim-run-third", work_key=initial["work_key"],
                       summary="Inspect after deletion")
  assert current["notification_pending"] is False


def test_chat_deletion_closes_its_revocations_in_the_deletion_transaction(db):
  from app.agent_work_claims import pending_transfer_notices

  owner, first, second, third, initial = _unnotified_transfer_chain(db)
  stage_release_claims_for_chat(db, first.id)
  db.rollback()  # An aborted deletion must not close its notice.
  assert [row.revision for row in pending_transfer_notices(db).all()] == [2, 3]
  first.deleted_at = now_naive_utc()
  stage_release_claims_for_chat(db, first.id)
  db.commit()
  notice = db.get(models.AgentWorkClaimRevocation, (initial["id"], 2))
  db.refresh(notice)
  assert notice.outcome == "recipient_deleted"
  assert notice.closed_at is not None
  assert [row.recipient_chat_id for row in pending_transfer_notices(db).all()] == [second.id]


@pytest.mark.asyncio
async def test_recovery_retires_a_legacy_notice_for_the_current_new_acquisition(db, monkeypatch):
  from app.agent_coordination import PeerDeliveryResult, recover_work_claim_revocations

  owner, first, second, third, initial = _unnotified_transfer_chain(db)
  finish_work(db, owner_id=owner.id, chat_id=third.id,
              work_key=initial["work_key"], outcome="Released", release=True)
  claim_work(db, owner_id=owner.id, chat_id=first.id, run_id="claim-run-first",
             work_key=initial["work_key"], summary="A new acquisition")
  notice = db.get(models.AgentWorkClaimRevocation, (initial["id"], 2))
  notice.outcome = None  # Simulate an older re-acquisition path missing retirement.
  db.commit()
  recipients = []

  async def delivered(**kwargs):
    recipients.extend(kwargs["recipients"])
    return PeerDeliveryResult(steered=kwargs["recipients"], woken=[], queued=[])

  monkeypatch.setattr("app.agent_coordination.deliver_peer_recipients", delivered)
  await recover_work_claim_revocations()
  db.refresh(notice)
  assert recipients == [second.id]
  assert notice.outcome == "superseded"
  assert notice.closed_at is not None


@pytest.mark.asyncio
async def test_handback_supersedes_earlier_notice_in_the_ownership_transaction(db, monkeypatch):
  from app.agent_coordination import PeerDeliveryResult, recover_work_claim_revocations
  from app.agent_work_claims import pending_transfer_notices

  owner, first, second = _fixture(db)
  key = "platform:test:direct-handback"
  initial = claim_work(db, owner_id=owner.id, chat_id=first.id,
                       run_id="claim-run-first", work_key=key, summary="Act once")
  moved = claim_work(db, owner_id=owner.id, chat_id=second.id,
                     run_id="claim-run-second", work_key=key, summary="Continue",
                     takeover_reason="The first owner handed over this action.",
                     expected_owner_chat_id=first.id)
  returned = claim_work(db, owner_id=owner.id, chat_id=first.id,
                        run_id="claim-run-first", work_key=key, summary="Take it back",
                        takeover_reason="The second owner handed the same action back.",
                        expected_owner_chat_id=second.id)
  assert initial["acquisition_id"] == moved["acquisition_id"] == returned["acquisition_id"]
  # Inspect the committed source before any recovery or recipient delivery.
  obsolete = db.get(models.AgentWorkClaimRevocation, (initial["id"], 2))
  assert obsolete.outcome == "superseded"
  assert [row.recipient_chat_id for row in pending_transfer_notices(db).all()] == [second.id]
  deliveries = []

  async def unreachable(**kwargs):
    deliveries.extend(kwargs["recipients"])
    return PeerDeliveryResult(steered=[], woken=[], queued=[], unreachable=kwargs["recipients"])

  monkeypatch.setattr("app.agent_coordination.deliver_peer_recipients", unreachable)
  await recover_work_claim_revocations()
  db.refresh(obsolete)
  assert deliveries == [second.id]
  assert obsolete.outcome == "superseded"
  assert [row.revision for row in pending_transfer_notices(db).all()] == [3]


def test_failed_handback_preserves_the_prior_notice_and_owner(db):
  from sqlalchemy import event
  from app.agent_work_claims import pending_transfer_notices

  owner, first, second = _fixture(db)
  key = "platform:test:failed-handback"
  initial = claim_work(db, owner_id=owner.id, chat_id=first.id,
                       run_id="claim-run-first", work_key=key, summary="Act once")
  claim_work(db, owner_id=owner.id, chat_id=second.id,
             run_id="claim-run-second", work_key=key, summary="Continue",
             takeover_reason="The first owner handed over this action.",
             expected_owner_chat_id=first.id)

  def fail_new_obligation(_conn, _cursor, statement, _params, _context, _many):
    if statement.startswith("INSERT INTO agent_work_claim_revocations"):
      raise RuntimeError("new handback obligation could not persist")

  event.listen(db.bind, "before_cursor_execute", fail_new_obligation)
  try:
    with pytest.raises(RuntimeError, match="could not persist"):
      claim_work(db, owner_id=owner.id, chat_id=first.id,
                 run_id="claim-run-first", work_key=key, summary="Take it back",
                 takeover_reason="The second owner handed the same action back.",
                 expected_owner_chat_id=second.id)
  finally:
    event.remove(db.bind, "before_cursor_execute", fail_new_obligation)
  db.expire_all()
  claim = db.get(models.AgentWorkClaim, initial["id"])
  assert (claim.owner_chat_id, claim.revision) == (second.id, 2)
  prior = db.get(models.AgentWorkClaimRevocation, (initial["id"], 2))
  assert prior.outcome is None and prior.closed_at is None
  assert [row.revision for row in pending_transfer_notices(db).all()] == [2]
  assert db.get(models.AgentWorkClaimRevocation, (initial["id"], 3)) is None
  assert db.query(models.GoalDependency).one().target_chat_id == second.id


def test_claim_texts_stored_beyond_the_input_caps_read_as_bounded_excerpts(db):
  """A claim written by a release without the caps stays readable and bounded."""
  from app.context_budget import CLAIM_SUMMARY_CHARS, CLAIM_TEXT_CHARS
  from app.goal_dependencies import dependency_notice

  owner, first, second = _fixture(db)
  key = "github:mobius-os/mobius:pr:2000:uncapped"
  claim_work(
    db, owner_id=owner.id, chat_id=first.id, run_id="claim-run-first",
    work_key=key, summary="Short summary",
  )
  row = db.query(models.AgentWorkClaim).one()
  row.summary = "S" * 20_000
  row.takeover_reason = "R" * 20_000
  db.commit()

  held = claim_work(
    db, owner_id=owner.id, chat_id=second.id, run_id="claim-run-second",
    work_key=key, summary="Same work",
  )
  assert held["state"] == "held_by_peer"
  assert len(held["summary"]) <= CLAIM_SUMMARY_CHARS
  assert held["summary"].endswith(
    f"of 20000 characters; read_work_claim(work_key={key}, field=summary, "
    f"digest={claim_text_digest('S' * 20_000)}) pages the full text]")
  assert len(held["takeover_reason"]) <= CLAIM_TEXT_CHARS

  db.query(models.AgentWorkClaim).update({models.AgentWorkClaim.outcome: None})
  db.commit()
  finished = finish_work(
    db, owner_id=owner.id, chat_id=first.id, work_key=key,
    outcome="Merged", release=False,
  )
  assert finished["state"] == "completed"
  row = db.query(models.AgentWorkClaim).one()
  row.outcome = "O" * 20_000
  db.commit()
  assert len(claim_work(
    db, owner_id=owner.id, chat_id=second.id, run_id="claim-run-second",
    work_key=key, summary="Same work",
  )["outcome"]) <= CLAIM_TEXT_CHARS
  assert db.get(models.AgentWorkClaim, row.id).outcome == "O" * 20_000

  dependency = db.query(models.GoalDependency).one()
  dependency.outcome_json = {**dependency.outcome_json,
                             "summary": "S" * 20_000, "outcome": "O" * 20_000}
  db.commit()
  notice = dependency_notice(dependency)
  assert notice == dependency_notice(dependency)  # deterministic for orphan checks
  assert len(notice) < CLAIM_SUMMARY_CHARS + CLAIM_TEXT_CHARS + 1_000
  assert "S" * 20_000 not in notice and "O" * 20_000 not in notice


def test_claim_texts_within_the_input_caps_are_repeated_exactly(db):
  from app.goal_dependencies import dependency_notice

  owner, first, second = _fixture(db)
  key = "github:mobius-os/mobius:pr:2001:capped"
  summary, outcome = "s" * 500, "o" * 1000
  claim_work(
    db, owner_id=owner.id, chat_id=first.id, run_id="claim-run-first",
    work_key=key, summary=summary,
  )
  claim_work(
    db, owner_id=owner.id, chat_id=second.id, run_id="claim-run-second",
    work_key=key, summary="Same work",
  )
  finished = finish_work(
    db, owner_id=owner.id, chat_id=first.id, work_key=key,
    outcome=outcome, release=False,
  )
  assert (finished["summary"], finished["outcome"]) == (summary, outcome)
  dependency = db.query(models.GoalDependency).one()
  assert dependency.outcome_json["summary"] == summary
  notice = dependency_notice(dependency)
  assert f'"summary": "{summary}"' in notice and f'"outcome": "{outcome}"' in notice
  assert "excerpt" not in notice


def test_long_claim_texts_are_accepted_and_read_whole_where_excerpted(db):
  from app.agent_work_claims import read_claim_text
  from app.context_budget import CLAIM_SUMMARY_CHARS, CLAIM_TEXT_CHARS
  from app.goal_dependencies import dependency_notice

  owner, first, second = _fixture(db)
  key = "github:mobius-os/mobius:pr:2002:transfer"
  summary = "Merge" + " the reviewed change" * 400
  claimed = claim_work(
    db, owner_id=owner.id, chat_id=first.id, run_id="claim-run-first",
    work_key=key, summary=summary,
  )
  assert len(claimed["summary"]) <= CLAIM_SUMMARY_CHARS
  assert read_claim_text(db, owner_id=owner.id, chat_id=first.id, work_key=key, field="summary") == summary
  # A takeover must still explain itself.
  with pytest.raises(ValueError, match="at least 10 characters"):
    claim_work(
      db, owner_id=owner.id, chat_id=second.id, run_id="claim-run-second",
      work_key=key, summary="Broader work", takeover_reason="too short",
      expected_owner_chat_id=first.id,
    )
  reason = "Because" + " the broader change supersedes it" * 600
  moved = claim_work(
    db, owner_id=owner.id, chat_id=second.id, run_id="claim-run-second",
    work_key=key, summary="Broader work", takeover_reason=reason,
    expected_owner_chat_id=first.id,
  )
  assert len(moved["takeover_reason"]) <= CLAIM_TEXT_CHARS
  notice = db.query(models.AgentWorkClaimRevocation).one()
  assert reason not in notice.body
  assert (f"read_work_claim(work_key={key}, field=takeover_reason, "
          f"digest={claim_text_digest(reason)}) pages the full text") in notice.body
  assert read_claim_text(db, owner_id=owner.id, chat_id=first.id, work_key=key, field="takeover_reason") == reason

  claim_work(
    db, owner_id=owner.id, chat_id=first.id, run_id="claim-run-first",
    work_key=key, summary="Same work",
  )
  outcome = "Merged:" + " every check passed" * 500
  finished = finish_work(
    db, owner_id=owner.id, chat_id=second.id, work_key=key,
    outcome=outcome, release=False,
  )
  assert len(finished["outcome"]) <= CLAIM_TEXT_CHARS
  assert read_claim_text(db, owner_id=owner.id, chat_id=first.id, work_key=key, field="outcome") == outcome
  dependency = db.query(models.GoalDependency).filter(
    models.GoalDependency.waiting_chat_id == first.id,
  ).one()
  assert dependency.outcome_json["outcome"] == outcome
  text = dependency_notice(dependency)
  assert outcome not in text
  assert (f"read_work_claim(work_key={key}, field=outcome, "
          f"digest={claim_text_digest(outcome)}) pages the full text") in text
  with pytest.raises(ValueError, match="field must be one of"):
    read_claim_text(db, owner_id=owner.id, chat_id=first.id, work_key=key, field="owner_chat_id")
  with pytest.raises(LookupError):
    read_claim_text(db, owner_id=owner.id, chat_id=first.id, work_key="github:none:missing", field="outcome")


def test_goal_settlement_keeps_a_long_goal_result_whole_on_the_claim(db):
  from app.agent_work_claims import stage_settle_goal_claims

  owner, first, _ = _fixture(db)
  key = "github:mobius-os/mobius:pr:2003:goal"
  claim_work(
    db, owner_id=owner.id, chat_id=first.id, run_id="claim-run-first",
    work_key=key, summary="Ship it",
  )
  result = "Shipped " + "with notes " * 500
  stage_settle_goal_claims(
    db, chat_id=first.id, goal_id="claim-goal-first", status="completed",
    result=result, finished_keys=[key],
  )
  db.commit()
  stored = db.query(models.AgentWorkClaim).one().outcome
  assert stored == "Owning Goal completed: " + " ".join(result.split())


def test_an_old_excerpt_reads_its_own_text_or_refuses_after_the_claim_moves_on(db):
  """A marker names one exact text; a later holder's text is never substituted."""
  from app.agent_work_claims import read_claim_text
  from app.goal_dependencies import dependency_notice

  owner, first, second = _fixture(db)
  third = create_chat(id="claim-third", title="Later holder", messages=[])
  db.add(third)
  db.flush()
  db.add(models.ChatRun(id="claim-run-third", root_run_id="claim-run-third",
                        chat_id=third.id, status="running", provider="codex"))
  db.commit()
  key = "github:mobius-os/mobius:pr:2005:moves"
  summary = "First holder" + " plans the work" * 100
  claim_work(db, owner_id=owner.id, chat_id=first.id, run_id="claim-run-first",
             work_key=key, summary=summary)
  claim_work(db, owner_id=owner.id, chat_id=second.id, run_id="claim-run-second",
             work_key=key, summary="Follow")
  outcome = "Released because" + " the plan changed" * 100
  released = finish_work(db, owner_id=owner.id, chat_id=first.id, work_key=key,
                         outcome=outcome, release=True)
  outcome_digest = claim_text_digest(outcome)
  assert f"digest={outcome_digest}" in released["outcome"]
  dependency = db.query(models.GoalDependency).one()
  notice = dependency_notice(dependency)
  assert f"digest={outcome_digest}" in notice

  # Another chat re-acquires the released claim: outcome and summary reset.
  reacquired = claim_work(db, owner_id=owner.id, chat_id=third.id,
                          run_id="claim-run-third", work_key=key, summary="Later work")
  assert reacquired["state"] == "claimed"
  assert db.query(models.AgentWorkClaim).one().outcome is None

  # The follower reads its notice's outcome and summary from its own dependency.
  assert read_claim_text(db, owner_id=owner.id, chat_id=second.id, work_key=key,
                         field="outcome", digest=outcome_digest) == outcome
  assert read_claim_text(db, owner_id=owner.id, chat_id=second.id, work_key=key,
                         field="summary", digest=claim_text_digest(summary)) == summary
  # Anyone else's old marker is refused, never answered with '' or new text.
  with pytest.raises(LookupError, match="no longer stored"):
    read_claim_text(db, owner_id=owner.id, chat_id=first.id, work_key=key,
                    field="outcome", digest=outcome_digest)
  with pytest.raises(LookupError, match="no longer stored"):
    read_claim_text(db, owner_id=owner.id, chat_id=third.id, work_key=key,
                    field="summary", digest=claim_text_digest(summary))
  with pytest.raises(LookupError, match="has no outcome"):
    read_claim_text(db, owner_id=owner.id, chat_id=third.id, work_key=key, field="outcome")
  assert read_claim_text(db, owner_id=owner.id, chat_id=third.id, work_key=key,
                         field="summary") == "Later work"


def test_owner_goal_views_show_long_claim_texts_in_part_and_read_them_whole(client, auth, db):
  from app.context_budget import CLAIM_SUMMARY_CHARS, CLAIM_TEXT_CHARS
  from app.goal_plans import presented_goal

  owner, first, second = _fixture(db)
  key = "github:mobius-os/mobius:pr:2007:owner-view"
  claim_work(db, owner_id=owner.id, chat_id=first.id, run_id="claim-run-first",
             work_key=key, summary="Ship it")
  claim_work(db, owner_id=owner.id, chat_id=second.id, run_id="claim-run-second",
             work_key=key, summary="Follow")
  finish_work(db, owner_id=owner.id, chat_id=first.id, work_key=key,
              outcome="Done", release=False)
  # A text stored by a release without the input caps.
  dependency = db.query(models.GoalDependency).one()
  summary, outcome = "S" * 9_000, "O" * 20_000
  dependency.outcome_json = {**dependency.outcome_json, "summary": summary, "outcome": outcome}
  db.commit()

  goal = presented_goal(db, second.id)
  shown = (goal.get("dependencies") or goal.get("dependency_history"))[0]
  assert shown["condition"] == summary[:CLAIM_SUMMARY_CHARS]
  assert shown["outcome"]["outcome"] == outcome[:CLAIM_TEXT_CHARS]
  assert shown["truncated"] is True
  # The stored outcome is untouched, and the owner reads it whole.
  assert db.get(models.GoalDependency, dependency.id).outcome_json["outcome"] == outcome
  full = client.get(f"/api/chat-waits/dependencies/{dependency.id}/text", headers=auth)
  assert full.status_code == 200, full.text
  assert full.json() == {"id": dependency.id, "condition": summary, "outcome": outcome}
  assert client.get("/api/chat-waits/dependencies/missing/text", headers=auth).status_code == 404


def test_owner_goal_views_keep_claim_texts_within_the_limits_as_before(db):
  from app.goal_plans import presented_goal

  owner, first, second = _fixture(db)
  key = "github:mobius-os/mobius:pr:2008:owner-view"
  claim_work(db, owner_id=owner.id, chat_id=first.id, run_id="claim-run-first",
             work_key=key, summary="s" * 500)
  claim_work(db, owner_id=owner.id, chat_id=second.id, run_id="claim-run-second",
             work_key=key, summary="Follow")
  finish_work(db, owner_id=owner.id, chat_id=first.id, work_key=key,
              outcome="o" * 1000, release=False)
  goal = presented_goal(db, second.id)
  shown = (goal.get("dependencies") or goal.get("dependency_history"))[0]
  assert shown["condition"] == "s" * 500 and shown["outcome"]["outcome"] == "o" * 1000
  assert "truncated" not in shown


def test_settled_dependency_history_shows_long_claim_texts_in_part(db):
  """The transcript receipt and settled history read the same bounded view."""
  from app.context_budget import CLAIM_SUMMARY_CHARS, CLAIM_TEXT_CHARS
  from app.goal_dependencies import goal_dependency_history

  owner, first, second = _fixture(db)
  key = "github:mobius-os/mobius:pr:2009:history"
  claim_work(db, owner_id=owner.id, chat_id=first.id, run_id="claim-run-first",
             work_key=key, summary="Ship it")
  claim_work(db, owner_id=owner.id, chat_id=second.id, run_id="claim-run-second",
             work_key=key, summary="Follow")
  finish_work(db, owner_id=owner.id, chat_id=first.id, work_key=key,
              outcome="Done", release=False)
  dependency = db.query(models.GoalDependency).one()
  dependency.outcome_json = {**dependency.outcome_json, "summary": "S" * 9_000, "outcome": "O" * 20_000}
  dependency.result_disposition = "delivered"
  db.commit()
  goal = db.get(models.ChatGoal, "claim-goal-second")
  for include_foreign_context in (True, False):
    [shown] = goal_dependency_history(db, goal, include_foreign_context=include_foreign_context)
    assert shown["condition"] == "S" * CLAIM_SUMMARY_CHARS
    assert shown["outcome"]["outcome"] == "O" * CLAIM_TEXT_CHARS
    assert shown["truncated"] is True


@pytest.mark.parametrize("release", [False, True])
def test_work_report_survives_exact_settlement_separate_from_technical_evidence(db, release):
  from app.goal_dependencies import dependency_summary, dependency_full_texts, dependency_notice

  owner, first, second = _fixture(db)
  key = "test:reader-report"
  claim_work(db, owner_id=owner.id, chat_id=first.id, run_id="claim-run-first",
             work_key=key, summary="Technical work condition")
  claim_work(db, owner_id=owner.id, chat_id=second.id, run_id="claim-run-second",
             work_key=key, summary="Follow")
  evidence = "Exact technical evidence. " * 400
  report = {"purpose": "Make saved work reliable", "result": "Verified in isolation; not live.",
            "next_step": "Review before deciding whether to activate."}
  result = finish_work(db, owner_id=owner.id, chat_id=first.id, work_key=key,
                       outcome=evidence, release=release, work_report=report)
  assert result["work_report"] == report
  db.expire_all()
  claim = db.query(models.AgentWorkClaim).one()
  dependency = db.query(models.GoalDependency).one()
  assert claim.work_report == report and claim.outcome == evidence.strip()
  assert dependency.outcome_json["kind"] == ("released" if release else "completed")
  for foreign in (True, False):
    projected = dependency_summary(db, dependency, include_foreign_context=foreign)
    assert projected["outcome"]["work_report"] == report
    assert projected["truncated"] is True
    assert dependency_full_texts(db, dependency, include_foreign_context=foreign)["outcome"] == evidence.strip()
  assert '"work_report"' in dependency_notice(dependency)
  # A repeated finish cannot rewrite the first report or its exact receipt.
  finish_work(db, owner_id=owner.id, chat_id=first.id, work_key=key,
              outcome="Different evidence", release=release,
              work_report={"purpose": "Other", "result": "Other"})
  assert db.query(models.AgentWorkClaim).one().work_report == report
  assert db.query(models.GoalDependency).one().outcome_json["work_report"] == report
  if release:
    claim_work(db, owner_id=owner.id, chat_id=first.id, run_id="claim-run-first",
               work_key=key, summary="New attempt")
    assert db.query(models.AgentWorkClaim).one().work_report is None
    assert db.query(models.GoalDependency).one().outcome_json["work_report"] == report


@pytest.mark.parametrize("report", [
  {"purpose": "", "result": "Done"}, {"purpose": "p" * 161, "result": "Done"},
  {"purpose": "Read", "result": "r" * 281},
  {"purpose": "Read", "result": "Done", "next_step": "n" * 201},
  {"purpose": "Read", "result": "Done", "installed": True},
])
def test_work_report_rejects_unbounded_or_invented_contract_fields(db, report):
  owner, first, _ = _fixture(db)
  with pytest.raises(ValueError):
    finish_work(db, owner_id=owner.id, chat_id=first.id, work_key="test:report",
                outcome="Evidence", release=False, work_report=report)
  assert db.query(models.AgentWorkClaim).count() == 0


def test_goal_completion_atomically_projects_exact_claim_report_without_a_second_goal_summary(db):
  from app.goals import update_goal_record
  from app.goal_plans import GoalPlanConflict
  from app.goal_dependencies import dependency_summary

  _, first, _ = _owned_goal_claim(db)
  run = db.get(models.ChatRun, "claim-run-first")
  goal = db.get(models.ChatGoal, "claim-goal-first")
  report = {"purpose": "Improve saved work", "result": "Verified in isolation; not live.",
            "next_step": "Review the candidate."}
  update_goal_record(db, run, goal, 1, complete=True,
                     finished_claims=[KEY], claim_reports={KEY: report})
  row = _claim_row(db)
  assert row.work_report == report
  assert row.outcome == "Owning Goal completed."
  dependency = db.query(models.GoalDependency).one()
  assert dependency_summary(db, dependency)["outcome"]["work_report"] == report
  db.refresh(goal)
  assert goal.result is None
  update_goal_record(db, run, goal, goal.revision, complete=True,
                     finished_claims=[KEY], claim_reports={KEY: report})
  with pytest.raises(GoalPlanConflict, match="report cannot change"):
    update_goal_record(db, run, goal, goal.revision, complete=True,
      finished_claims=[KEY], claim_reports={KEY: {**report, "result": "Different result"}})
  assert _claim_row(db).work_report == report


def test_goal_report_cannot_mark_an_unnamed_or_unfinished_claim_successful(db):
  from app.goals import update_goal_record
  from app.goal_plans import GoalPlanError

  _, _, _ = _owned_goal_claim(db)
  run = db.get(models.ChatRun, "claim-run-first")
  goal = db.get(models.ChatGoal, "claim-goal-first")
  report = {"purpose": "Improve saves", "result": "Verified"}
  for kwargs in (
    {"complete": True, "claim_reports": {KEY: report}},
    {"cancel": "Owner cancelled", "finished_claims": [KEY], "claim_reports": {KEY: report}},
  ):
    with pytest.raises(GoalPlanError):
      update_goal_record(db, run, goal, 1, **kwargs)
    assert _claim_row(db).completed_at is None
    assert _claim_row(db).work_report is None
  assert db.get(models.ChatGoal, goal.id).status == "open"


def _outsider(db):
  chat = create_chat(id="claim-outsider", title="Unrelated", messages=[])
  db.add(chat)
  db.commit()
  return chat


def test_a_followed_claim_durably_links_both_chats_until_it_settles(db):
  # A resumed chat with no live peer still keeps its peer tools while a claim
  # it contends with another chat is open.
  from app.agent_work_claims import contends_open_claim

  owner, first, second = _fixture(db)
  outsider = _outsider(db)
  key = "github:mobius-os/mobius:pr:1079:3134e050:merge"
  claim_work(
    db, owner_id=owner.id, chat_id=first.id, run_id="claim-run-first",
    work_key=key, summary="Merge the reviewed PR",
  )
  assert not contends_open_claim(db, first.id)

  claim_work(
    db, owner_id=owner.id, chat_id=second.id, run_id="claim-run-second",
    work_key=key, summary="Merge the same reviewed PR",
  )
  assert contends_open_claim(db, first.id)
  assert contends_open_claim(db, second.id)
  assert not contends_open_claim(db, outsider.id)

  finish_work(
    db, owner_id=owner.id, chat_id=first.id, work_key=key,
    outcome="Merged.", release=False,
  )
  assert not contends_open_claim(db, first.id)
  assert not contends_open_claim(db, second.id)


def test_a_transferred_claim_durably_links_its_former_and_new_owner(db):
  from app.agent_work_claims import contends_open_claim

  owner, first, second = _fixture(db)
  outsider = _outsider(db)
  key = "github:mobius-os/mobius:pr:1080:3134e050:merge"
  claim_work(
    db, owner_id=owner.id, chat_id=first.id, run_id="claim-run-first",
    work_key=key, summary="Merge the reviewed PR",
  )
  claim_work(
    db, owner_id=owner.id, chat_id=second.id, run_id="claim-run-second",
    work_key=key, summary="Finish the broader authored integration",
    takeover_reason="I authored the current PR head and the first owner is blocked.",
    expected_owner_chat_id=first.id,
  )
  # Withdraw any follow so only the transfer record links the chats.
  db.query(models.GoalDependency).delete()
  db.commit()

  assert contends_open_claim(db, first.id)
  assert contends_open_claim(db, second.id)
  assert not contends_open_claim(db, outsider.id)

  finish_work(
    db, owner_id=owner.id, chat_id=second.id, work_key=key,
    outcome="Not needed.", release=True,
  )
  assert not contends_open_claim(db, first.id)
  assert not contends_open_claim(db, second.id)
