"""A review run its own chat can no longer continue can be released by that chat, and holds the PR no more.

After a provider or model switch, the run's frozen model no longer matches
its chat: outcomes are refused and Stop from the chat itself would end the
caller's own turn. Release saves the run-level revocation without stopping
the chat, records nothing and authorizes nothing.
"""
import asyncio
import uuid

import pytest
from fastapi import HTTPException

from app import contribution_pr_machine as machine, contribution_review_runs as domain, models
from app.deps import Principal
from app.routes import contribution_reviews as routes
from tests import owner_input_fixtures as inputs
from tests.test_contribution_review_admission import REASON, comments, owner, refusal, start  # noqa: F401  (fixture)
from tests.test_contribution_review_runs import ITEM, TARGET, report, setup, snapshot_owning_chat  # noqa: F401  (fixture)
from tests.test_contribution_respond_chat_job import respond_chat, working  # noqa: F401  (fixture)
from tests.test_contribution_review_only_revision import report_clear, start_private_reviewer, take_up
from tests.test_contribution_review_runs import settle_fixture_review
from tests.test_chat_approved_review_actions import answer, apply, ask, owner as owner_hands, proposed, push_intent  # noqa: F401


FROZEN = {"provider": "gemini", "model": "gemini-3-pro", "reasoning_effort": "high"}
# The fixture's run belongs to app 1, so it is released under the app's prefix.
APP_RELEASE = "/api/github/contributions/1/review-runs/batch/release"


def release(db, principal, run_id="batch"):
  return asyncio.run(routes.release_review(1, run_id, db, principal))


def switched(db, row):
  """The run was frozen with a model its chat no longer uses."""
  row.options_json = {**(row.options_json or {}), **FROZEN}
  db.commit()


def test_an_agents_start_is_told_which_run_and_chat_hold_the_pr_and_how_to_release_it(owner):  # noqa: F811
  db, _fixture_run, owner_principal, _ = owner
  agent = Principal(owner=owner_principal.owner, app_id=None, chat_id="review-chat", run_id="physical-run")
  snapshot_owning_chat(db, agent)
  approved = {"chat_approval": {"context": "The owner asked for a review of this PR in this chat."}}
  assert refusal(db, agent, request_id="agent-start", **approved) == (409, f"{machine.JOB_BUSY} Review run batch in chat review-chat holds it. "
                                     f"If that run can no longer continue, ask its chat to release it (POST {APP_RELEASE}).")


def test_the_owners_own_start_keeps_the_machines_plain_words(owner):  # noqa: F811
  db, _fixture_run, owner_principal, _ = owner
  assert refusal(db, owner_principal) == (409, machine.JOB_BUSY)


def test_the_refusal_repeats_only_what_a_lookup_made_for_an_agent_says():
  # Ids alone are never shown: only a lookup made for an agent says who holds the PR.
  assert machine.job_busy({"state": "running", "run_id": "r", "chat_id": "c"}) == machine.JOB_BUSY
  assert machine.job_busy({"state": "running", "held_by": "Chat c holds it."}) == f"{machine.JOB_BUSY} Chat c holds it."
  assert machine.job_busy(None) == machine.JOB_BUSY


def test_each_message_names_the_runs_own_release_path(setup):  # noqa: F811
  db, row, agent = setup
  assert f"(POST {APP_RELEASE})" in routes._run_held_by(row)
  switched(db, row)
  with pytest.raises(HTTPException) as app_run:
    routes._parent(db, row, agent)
  assert app_run.value.status_code == 409 and f"Release it (POST {APP_RELEASE})" in app_run.value.detail
  row.app_id = None
  db.commit()
  core_release = "/api/github/review-runs/batch/release"
  assert f"(POST {core_release})" in routes._run_held_by(row)
  with pytest.raises(HTTPException) as core_run:
    routes._parent(db, row, agent)
  assert core_run.value.status_code == 409 and f"Release it (POST {core_release})" in core_run.value.detail


def test_the_owning_chat_releases_its_frozen_run_and_the_pr_is_free_again(owner, setup):  # noqa: F811
  db, row, owner_principal, _ = owner
  _db, _row, agent = setup
  switched(db, row)
  with pytest.raises(HTTPException) as refused:
    report(setup)
  assert refused.value.status_code == 409 and f"Release it (POST {APP_RELEASE})" in refused.value.detail
  card = models.OwnerInputRequest(id=str(uuid.uuid4()), chat_id=row.chat_id, key="keep-me", revision=1,
                                  spec_json={"prompt": "Still open?"}, blocks_json={}, status="open")
  db.add(card)
  db.commit()
  before = dict(row.outcomes_json or {})

  result = release(db, agent)

  assert result["released"] is True
  db.refresh(row)
  db.refresh(card)
  # Nothing about the PR was recorded: no verdict, no all-clear, no merge.
  assert {k: v for k, v in row.outcomes_json.items() if k != routes.REVIEW_STOP_KEY} == before
  assert row.outcomes_json[routes.REVIEW_STOP_KEY]["released_by_owning_chat"] is True
  # The chat, its turn and its cards are left as they were.
  assert db.get(models.ChatRun, "physical-run").status == "running"
  assert card.status == "open"
  assert start(db, owner_principal)["run"]["id"] != row.id


def test_a_released_run_admits_no_new_outcome_and_says_its_chat_released_it(owner, setup):  # noqa: F811
  db, row, _owner_principal, _ = owner
  _db, _row, agent = setup
  release(db, agent)
  with pytest.raises(HTTPException) as refused:
    report(setup)
  assert (refused.value.status_code, refused.value.detail) == (
    409, "This review was released by its own chat. No new action was started.")
  db.refresh(row)
  assert domain.key(ITEM) not in row.outcomes_json
  # The owner's view and their own pending decisions say what happened, not just "stopped".
  assert routes._run_view(db, row)["summary"].startswith("This review was released by its own chat.")
  with pytest.raises(HTTPException) as decision:
    routes._owner_decision_authority(db, row)
  assert decision.value.detail == "This review was released by its own chat. Nothing was sent to GitHub."


def test_a_stopped_run_is_still_called_stopped(setup):  # noqa: F811
  db, row, _agent = setup
  domain.save_outcome(db, row, routes.REVIEW_STOP_KEY, {"state": "requested", "actor": "owner"})
  assert routes._stopped_words(row) == "This review was stopped"


@pytest.mark.parametrize(("who", "status"), [("another_chat", 403), ("helper", 403), ("guest_turn", 403),
                                             ("finished_turn", 409)])
def test_only_the_owning_chats_live_turn_may_release(setup, who, status):  # noqa: F811
  db, row, agent = setup
  if who == "another_chat":
    principal = Principal(owner=agent.owner, app_id=None, chat_id="other-chat", run_id="physical-run")
  elif who == "helper":
    principal = Principal(owner=agent.owner, app_id=None, chat_id=row.chat_id, run_id="physical-run",
                          delegation_id="d1")
  elif who == "guest_turn":  # a turn a shared-browser guest started in the owning chat
    principal = Principal(owner=agent.owner, app_id=None, chat_id=row.chat_id, run_id="physical-run",
                          browser="guest-browser")
  else:
    db.get(models.ChatRun, "physical-run").status = "completed"
    db.commit()
    principal = agent
  with pytest.raises(HTTPException) as refused:
    release(db, principal)
  assert refused.value.status_code == status
  assert "stop it" not in refused.value.detail  # never nudges toward ending a peer's live work
  db.refresh(row)
  assert routes.REVIEW_STOP_KEY not in (row.outcomes_json or {})


def test_an_app_is_never_told_which_conversation_outside_it_holds_the_pr(owner):  # noqa: F811
  db, row, _owner_principal, _ = owner
  repo, number = ITEM["repo"], ITEM["number"]
  inside = routes._pr_job(db, row.owner_id, repo, number, app_id=row.app_id, name_holder=True)
  assert inside["held_by"] == routes._run_held_by(row)
  outside = routes._pr_job(db, row.owner_id, repo, number, app_id=(row.app_id or 0) + 1, name_holder=True)
  assert outside["state"] == inside["state"] and "held_by" not in outside
  assert machine.job_busy(outside) == machine.JOB_BUSY
  # The owner's own taps read the job without asking who holds it.
  assert "held_by" not in routes._pr_job(db, row.owner_id, repo, number, app_id=row.app_id)


def test_a_turn_that_ends_while_release_waits_for_the_lock_releases_nothing(setup):  # noqa: F811
  db, row, agent = setup

  async def scenario():
    async with routes.chat_queue.get_transition_lock("review-admission:batch"):
      waiting = asyncio.create_task(routes.release_review(1, "batch", db, agent))
      await asyncio.sleep(0)
      db.get(models.ChatRun, "physical-run").status = "completed"
      db.commit()
    return await waiting

  with pytest.raises(HTTPException) as refused:
    asyncio.run(scenario())
  assert refused.value.status_code == 409
  db.refresh(row)
  assert routes.REVIEW_STOP_KEY not in (row.outcomes_json or {})


def test_the_core_release_route_answers_its_owning_chat_over_http(client, chat, db):
  auth = inputs.start_run(db, chat.id, f"release-{chat.id}")
  owner_id = db.query(models.Owner).one().id
  db.add(models.ContributionReviewRun(id="core-run", app_id=None, owner_id=owner_id, request_id="request-core",
                                      mode="review", targets_json=[TARGET], outcomes_json={}, chat_id=chat.id,
                                      github_actor_id="42"))
  db.commit()
  # An app's prefix never reaches a core run.
  assert client.post("/api/github/contributions/1/review-runs/core-run/release", headers=auth).status_code == 404
  response = client.post("/api/github/review-runs/core-run/release", headers=auth)
  assert response.status_code == 200 and response.json()["released"] is True
  db.expire_all()
  saved = db.get(models.ContributionReviewRun, "core-run").outcomes_json[routes.REVIEW_STOP_KEY]
  assert saved["released_by_owning_chat"] is True


def test_a_released_run_whose_items_read_complete_still_lets_go_of_the_pr(setup, monkeypatch):  # noqa: F811
  # A review-fix-merge run whose only item is all clear reads complete, yet a pending private
  # reviewer of a review-only revision keeps it holding the PR while its chat still moves.
  db, row, parent, body = take_up(setup, monkeypatch)
  asyncio.run(routes.take_up_review_only_revision(1, row.id, body, db, parent))
  start_private_reviewer(db, row, parent, body, monkeypatch)
  item = dict(row.outcomes_json[domain.key(ITEM)])
  domain.save_outcome(db, row, domain.key(ITEM), {**item, "state": "all_clear"})
  monkeypatch.setattr(routes, "_has_next_move", lambda *_: True)  # the caller's own live turn
  assert routes._run_view(db, row)["state"] == "complete"
  assert routes._pr_job(db, row.owner_id, ITEM["repo"], ITEM["number"])["state"] == "running"

  assert asyncio.run(routes.release_review(1, row.id, db, parent))["released"] is True

  assert routes._pr_job(db, row.owner_id, ITEM["repo"], ITEM["number"])["state"] == "stalled"


def test_reviewer_admission_names_the_holder_it_asked_for(setup, monkeypatch):  # noqa: F811
  db, row, parent, body = take_up(setup, monkeypatch)
  asyncio.run(routes.take_up_review_only_revision(1, row.id, body, db, parent))
  asked = []

  def holder(*_args, name_holder=False, **_kwargs):
    asked.append(name_holder)
    return {"state": "running", "run_id": "other-run", **({"held_by": "Chat other-chat holds it."} if name_holder else {})}

  monkeypatch.setattr(routes, "_pr_job", holder)
  with pytest.raises(HTTPException) as refused:
    start_private_reviewer(db, row, parent, body, monkeypatch)
  assert asked == [True]
  assert (refused.value.status_code, refused.value.detail) == (409, f"{machine.JOB_BUSY} Chat other-chat holds it.")


def test_stopping_a_run_from_its_own_chat_points_at_release(setup):  # noqa: F811
  db, row, agent = setup
  with pytest.raises(HTTPException) as refused:
    asyncio.run(routes.stop_review(1, row.id, db, agent))
  assert refused.value.status_code == 409 and f"release it (POST {APP_RELEASE})" in refused.value.detail


def test_the_owning_chat_starts_a_fresh_run_after_releasing_its_frozen_one(owner, setup):  # noqa: F811
  db, row, _owner_principal, _ = owner
  _db, _row, agent = setup
  switched(db, row)
  release(db, agent)
  snapshot_owning_chat(db, agent)  # the chat's new model choice
  fresh = start(db, agent, request_id="after-release",
                chat_approval={"context": "The owner asked for a review of this PR in this chat."})
  assert fresh["run"]["id"] != row.id and fresh["run"]["chat_id"] == row.chat_id


def test_starting_the_same_selection_again_after_a_release_makes_a_fresh_run(owner, setup):  # noqa: F811
  """The review script derives the request id from the selection and model, so away and back reuses it."""
  db, row, _owner_principal, _ = owner
  _db, _row, agent = setup
  approved = {"chat_approval": {"context": "The owner asked for a review of this PR in this chat."}}
  switched(db, row)
  release(db, agent)
  snapshot_owning_chat(db, agent)
  first = start(db, agent, request_id="same-selection", **approved)
  release(db, agent, run_id=first["run"]["id"])  # on the same model, or after switching away and back
  again = start(db, agent, request_id="same-selection", **approved)
  assert again["run"]["id"] not in (first["run"]["id"], row.id)
  fresh = db.get(models.ContributionReviewRun, again["run"]["id"])
  assert not routes._review_stop_requested(fresh) and fresh.request_id == "same-selection"
  released = db.get(models.ContributionReviewRun, first["run"]["id"])
  assert routes._review_stop_requested(released) and released.request_id == f"released-{released.id}"


def test_the_refusal_after_a_model_switch_says_what_releasing_ends(setup):  # noqa: F811
  db, row, agent = setup
  switched(db, row)
  with pytest.raises(HTTPException) as refused:
    routes._parent(db, row, agent)
  assert refused.value.status_code == 409 and f"Release it (POST {APP_RELEASE})" in refused.value.detail
  assert "Releasing also ends every decision still waiting for the owner on this run" in refused.value.detail


def test_a_chat_approved_repair_push_names_who_holds_the_pr_and_the_owners_tap_does_not(proposed, monkeypatch):
  db, row, principal, attempt, pushes = proposed
  intent = push_intent(row, attempt)
  approval_id = ask(db, principal, intent)["approval_id"]
  answer(db, approval_id)
  holder = "Review run other in chat other-chat holds it."

  def held(*_args, name_holder=False, **_kwargs):
    return {"kind": "review", "state": "running", "run_id": "other", **({"held_by": holder} if name_holder else {})}

  monkeypatch.setattr(routes, "_pr_job", held)
  with pytest.raises(HTTPException) as refused:
    apply(db, principal, approval_id, intent)
  assert refused.value.status_code == 409 and f"{machine.JOB_BUSY} {holder}" in refused.value.detail
  decision = routes.RepairDecision(repo=ITEM["repo"], number=ITEM["number"], head_sha=attempt["from_sha"],
                                   attempt_id=attempt["id"], decision="push")
  with pytest.raises(HTTPException) as tapped:
    asyncio.run(routes.decide_repair(None, row.id, decision, db, owner_hands(principal)))
  assert tapped.value.status_code == 409 and tapped.value.detail == machine.JOB_BUSY
  assert pushes == []


def test_a_chat_status_approval_names_the_review_run_that_holds_the_pr(setup):  # noqa: F811
  db, row, _agent = setup

  async def look():
    async with routes._chat_status_job(db, row.owner_id, ITEM["repo"], ITEM["number"]) as job:
      return job()

  held = asyncio.run(look())
  assert held["held_by"] == routes._run_held_by(row)
  assert machine.job_busy(held) == f"{machine.JOB_BUSY} {routes._run_held_by(row)}"


def test_the_app_release_route_answers_its_owning_chat_over_http(client, chat, db):
  auth = inputs.start_run(db, chat.id, f"app-release-{chat.id}")
  owner_id = db.query(models.Owner).one().id
  db.add(models.App(id=1, name="Contribute", slug="contribute", source_dir="test-contribute",
                    github_access=True, token_nonce="nonce"))
  db.add(models.ContributionReviewRun(id="app-run", app_id=1, owner_id=owner_id, request_id="request-app",
                                      mode="review", targets_json=[TARGET], outcomes_json={}, chat_id=chat.id,
                                      github_actor_id="42", app_nonce="nonce"))
  db.commit()
  # The core path never reaches an app's run.
  assert client.post("/api/github/review-runs/app-run/release", headers=auth).status_code == 404
  response = client.post("/api/github/contributions/1/review-runs/app-run/release", headers=auth)
  assert response.status_code == 200 and response.json()["released"] is True
  db.expire_all()
  saved = db.get(models.ContributionReviewRun, "app-run").outcomes_json[routes.REVIEW_STOP_KEY]
  assert saved["released_by_owning_chat"] is True


def test_a_released_runs_late_reviewer_report_says_its_chat_released_it(setup, monkeypatch):  # noqa: F811
  db, row, parent, body = take_up(setup, monkeypatch)
  asyncio.run(routes.take_up_review_only_revision(1, row.id, body, db, parent))
  child = start_private_reviewer(db, row, parent, body, monkeypatch)
  assert asyncio.run(routes.release_review(1, row.id, db, parent))["released"] is True

  with pytest.raises(HTTPException) as refused:
    report_clear(db, row, parent, child, body.head_sha, body.base_sha, monkeypatch)

  assert (refused.value.status_code, refused.value.detail) == (
    409, "This review was released by its own chat. No new evidence admitted.")


def test_releasing_a_run_already_stopped_keeps_the_stop_as_it_was(setup):  # noqa: F811
  db, row, agent = setup
  domain.save_outcome(db, row, routes.REVIEW_STOP_KEY, {"state": "requested", "actor": "owner"})
  assert release(db, agent)["released"] is True
  db.refresh(row)
  assert not row.outcomes_json[routes.REVIEW_STOP_KEY].get("released_by_owning_chat")
  assert routes._stopped_words(row) == "This review was stopped"


def test_an_apps_agent_lookup_names_the_respond_chat_holding_the_pr(owner, working):  # noqa: F811
  db, fixture_run, principal, _ = owner
  settle_fixture_review(db, fixture_run)
  working.add(respond_chat(db).id)
  named = routes._pr_job(db, principal.owner.id, "example/project", 7, app_id=1, name_holder=True)
  assert named["chat_id"] == "respond-7" and named["held_by"] == "Chat respond-7 holds it."
  assert machine.job_busy(named) == f"{machine.JOB_BUSY} Chat respond-7 holds it."
  # The owner's own lookup keeps the plain words.
  assert "held_by" not in routes._pr_job(db, principal.owner.id, "example/project", 7, app_id=1)


def test_releasing_a_takeover_whose_comment_github_never_confirmed_never_sends_it_again(owner, setup, monkeypatch):  # noqa: F811
  """The request id is what keeps a lost takeover comment from going out twice, so release keeps it then."""
  db, row, _owner_principal, started = owner
  _db, _row, agent = setup
  settle_fixture_review(db, row)
  snapshot_owning_chat(db, agent)
  posted = comments(monkeypatch, "unknown")
  takeover = {"mode": "review_fix_merge", "takeover_reason": REASON, "request_id": "same-takeover",
              "chat_approval": {"context": "The owner asked to take over this PR in this chat."}}
  assert refusal(db, agent, **takeover)[0] == 502
  stopped = db.query(models.ContributionReviewRun).filter_by(request_id="same-takeover").one()
  assert release(db, agent, run_id=stopped.id)["released"] is True
  db.refresh(stopped)
  assert routes._review_stop_requested(stopped) and stopped.request_id == "same-takeover"
  # The same start hands back the released run; GitHub gets no second comment.
  assert start(db, agent, **takeover)["run"]["id"] == stopped.id
  assert len(posted) == 1 and started == []


@pytest.mark.parametrize("state, keeps", [("posting", True), ("unknown", True),
                                          ("posted", False), ("not_dispatched", False)])
def test_release_keeps_the_request_id_only_while_a_takeover_comment_is_unconfirmed(setup, state, keeps):  # noqa: F811
  db, row, agent = setup
  row.outcomes_json = {routes.TAKEOVER_NOTICE_KEY: {"example/project#7": {"state": state}}}
  db.commit()
  assert release(db, agent)["released"] is True
  db.refresh(row)
  assert (row.request_id == "request-1") is keeps
  assert routes._review_stop_requested(row)
