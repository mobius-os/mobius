"""The pull-request snapshot: a read-only route that answers from the guarded routes' own rules, and the script
that prints it with few, documented exit codes."""
import http.server
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest

from app import (auth as auth_mod, contribution_direct_merge as direct_merge, contribution_pr_machine as machine,
                 contribution_review_merge_actions as merge_actions, contribution_review_runs as reviews,
                 contribution_pull_status as pull_status, models, owner_typed_messages, transcript_rows)
from app.chat_writer import create_chat
from app.database import Base
from app.routes import contribution_reviews as routes
from tests.test_contribution_direct_merge import FakeGitHub, NAME, NUMBER, SHA, _rollup
from tests.test_contribution_review_runs import BASE, TARGET

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "pr-snapshot.py"
OLD_HEAD = "f" * 40
ACTOR = {"id": 42, "login": "ana"}
ROUTE = "/api/github/pulls/snapshot"


class GitHub(FakeGitHub):
  """FakeGitHub, plus the connected account, the required-check detail and the comparison with the base."""

  def __init__(self):
    super().__init__()
    self.pull = {**self.pull, "user": ACTOR, "auto_merge": None}
    self.compares = {SHA: {"behind_by": 2, "ahead_by": 1, "files": []}}
    self.contexts = [{"__typename": "CheckRun", "name": "backend", "status": "COMPLETED", "conclusion": "SUCCESS",
                      "isRequired": True}]

  def _read(self, endpoint):
    if endpoint == "user":
      self._must_be_readable("user")
      return self._answer(ACTOR)
    return super()._read(endpoint)

  def _graphql(self, flags):
    if "isRequired" not in flags["query"]:
      return super()._graphql(flags)
    self._must_be_readable("detail")
    rollup = self.checks["commits"]["nodes"][0]["commit"]["statusCheckRollup"]
    contexts = {"totalCount": len(self.contexts), "nodes": self.contexts}
    return self._answer({"data": {"node": {
      "autoMergeRequest": None, "mergeQueueEntry": None, "timelineItems": {"nodes": []},
      "baseRef": {"refUpdateRule": {"requiredStatusCheckContexts": ["backend"]}, "rules": {"totalCount": 0, "nodes": []}},
      "commits": {"nodes": [{"commit": {"oid": SHA, "statusCheckRollup": rollup and {**rollup, "contexts": contexts}}}]},
    }}})

  @property
  def wrote(self):
    return self.writes or any("--method" in call or "mutation" in " ".join(call) for call in self.calls)


@pytest.fixture
def desk(client, owner_token, db, monkeypatch):
  """The real app with GitHub faked, a live top-level agent chat, and a bearer of every kind."""
  owner = db.query(models.Owner).first()
  contribute = models.App(name="Contribute", slug="contribute", source_dir="test-contribute",
                          github_access=True, token_nonce="contribute-nonce")
  db.add_all([contribute, create_chat(id="desk-chat", title="Desk"),
              models.ChatRun(id="desk-run", chat_id="desk-chat", status="running")])
  db.commit()
  tokens = {
    "owner": owner_token,
    "agent": auth_mod.create_agent_token("desk-chat", owner.username, owner.token_epoch, run_id="desk-run"),
    "helper": auth_mod.create_agent_token("desk-chat", owner.username, owner.token_epoch,
                                          delegation_id="child", delegation_chat="desk-chat"),
    "app": auth_mod.create_app_token(contribute.id, owner.username, owner.token_epoch,
                                     app_nonce=contribute.token_nonce),
  }
  github = GitHub()
  monkeypatch.setattr(routes, "_gh", github)

  def get(who="agent", **params):
    headers = {"Authorization": f"Bearer {tokens[who]}"} if who else {}
    return client.get(ROUTE, params={"repo": NAME, "number": NUMBER, **params}, headers=headers)

  def snap(who="agent"):
    response = get(who)
    assert response.status_code == 200, response.text
    return response.json()

  def merge(who="owner"):
    return client.post(f"/api/github/contributions/{contribute.id}/pulls/merge",
                       json={"repo": NAME, "number": NUMBER, "head_sha": SHA},
                       headers={"Authorization": f"Bearer {tokens[who]}"})
  return SimpleNamespace(db=db, owner=owner, github=github, get=get, snap=snap, merge=merge)


def run(desk, run_id="run-1", *, chat="review-chat", mode="review_merge", item=None, status="running", at=None):
  """A core review run of the pull request, owned by `chat`, whose last turn is `status`."""
  if desk.db.get(models.Chat, chat) is None:
    desk.db.add_all([create_chat(id=chat, title="Review"), models.ChatRun(id=f"{chat}-turn", chat_id=chat, status=status)])
  row = models.ContributionReviewRun(id=run_id, app_id=None, owner_id=desk.owner.id, request_id=f"request-{run_id}",
                                     mode=mode, targets_json=[TARGET], outcomes_json={f"{NAME}#{NUMBER}": item or {}},
                                     chat_id=chat, github_actor_id="42", **({"created_at": at} if at else {}))
  desk.db.add(row)
  desk.db.commit()
  return row


def receipt(state, delegation, head=SHA):
  return {"id": f"receipt-{delegation}", "head_sha": head, "base_sha": BASE, "state": state, "tests_passed": True,
          "delegation_id": delegation, "review_run_id": f"turn-{delegation}"}


def card(desk, card_id, *, action="merge", head=SHA, status="answered", by="owner", method="squash",
         chat="desk-chat", actor=42):
  """A chat status approval card as the status-approval route saves it, binding the exact action."""
  body = routes.CHAT_STATUS_MODELS[action](repo=NAME, number=NUMBER, head_sha=head,
                                           **({"method": method} if action == "merge" else {}))
  binding = routes._chat_status_binding(SimpleNamespace(action=action), body)
  identity = {"repo": NAME, "pr_id": "PR_7", **({"method": method} if action == "merge" else {}), "actor_id": actor}
  work_key = f"pr-status:{card_id}"
  desk.db.add(models.AgentWorkClaim(id=f"claim-{card_id}", acquisition_id=f"acq-{card_id}", owner_id=desk.owner.id,
                                    work_key=work_key, summary="status", owner_chat_id=chat,
                                    owner_run_id="desk-run"))
  desk.db.add(models.OwnerInputRequest(
    id=card_id, chat_id=chat, key=f"pr-status-{binding}", revision=1, status=status,
    spec_json={"kind": "approval", "prompt": f"Squash and merge {NAME}#{NUMBER}", "work_key": work_key,
               "acquisition": f"acq-{card_id}", "platform_status": binding, "github_identity": identity},
    blocks_json={}, answer_json={"selected": ["0"]} if status == "answered" else None,
    answered_revision=1 if status == "answered" else None, answered_by=by if status == "answered" else None))
  desk.db.commit()


def typed(desk, card_id="card-1", *, chat="desk-chat"):
  """Make the card one the owner approved by typing a message in `chat`, as the status-approval route records it."""
  message = {"role": "user", "content": "Yes, merge it.", "ts": 5, "cid": f"yes-{card_id}"}
  owner_typed_messages.stamp(chat, message, desk.owner.id)
  transcript_rows.append(desk.db, chat, message)
  desk.db.flush()
  cited = owner_typed_messages.verify(
    desk.db, SimpleNamespace(owner=desk.owner, chat_id=chat, app_id=None, app_agent=None, scope="owner"),
    owner_typed_messages.OwnerMessageCitation(chat_id=chat, cid=message["cid"]))
  desk.db.get(models.OwnerInputRequest, card_id).answer_json = routes._owner_message_answer(cited)
  desk.db.commit()


def everything(db):
  db.expire_all()
  return {table.name: sorted(map(repr, db.execute(table.select()).all())) for table in Base.metadata.sorted_tables}


# The route reads and never writes

def test_a_snapshot_writes_nothing_to_github_or_the_database(desk):
  run(desk, item={"state": "all_clear", "head_sha": SHA, "independent_reviews": [receipt("all_clear", "one")]})
  card(desk, "card-1")
  desk.db.add(models.DirectMergeAttempt(owner_id=desk.owner.id, work_key=f"github:{NAME}:pr:{NUMBER}:{SHA}:merge",
                                        state="unknown", armed_at="2026-12-29T00:00:00Z"))
  desk.db.commit()
  before = everything(desk.db)
  for who in ("agent", "owner", "helper"):
    desk.snap(who)
  assert everything(desk.db) == before
  assert not desk.github.wrote


@pytest.mark.parametrize("path", ["draft", "review_merge run"])
def test_the_draft_path_and_a_runs_own_refusal_write_nothing_either(desk, path):
  if path == "draft":
    desk.github.pull.update(draft=True)
    card(desk, "card-1", action="ready", status="open")
  else:
    run(desk, status="completed", item={"state": "all_clear", "head_sha": SHA})
    desk.snap()
    desk.github.base_tips.append("9" * 40)
  before = everything(desk.db)
  value = desk.snap()
  assert value["ready"] is not None if path == "draft" else value["runs"][0]["merge_refusal"]
  assert everything(desk.db) == before
  assert not desk.github.wrote


def test_the_snapshot_reads_github_facts_and_required_checks(desk):
  desk.github.contexts.append({"__typename": "StatusContext", "context": "lint", "state": "FAILURE", "isRequired": False})
  value = desk.snap()
  github = value["github"]
  assert (github["state"], github["head"]["sha"], github["base"]["sha"]) == ("open", SHA, BASE)
  assert (github["behind_by"], github["ahead_by"], github["own"]) == (2, 1, True)
  assert github["checks"]["required"] == {"passed": ["backend"], "failed": [], "running": [], "skipped": [],
                                          "not_reported": []}
  assert github["checks"]["other"]["failed"] == 1
  assert value["unknown"] == []


# It agrees with the guarded merge route

def test_the_merge_guards_refusal_is_the_one_the_guarded_merge_route_gives(desk):
  desk.github.checks.update(_rollup("FAILURE"))
  refusal = desk.snap()["merge"]["refusal"]
  response = desk.merge()
  assert (response.status_code, response.json()) == (409, {"detail": refusal})
  assert refusal == "The current checks have not all passed."


def test_a_head_the_snapshot_finds_clear_is_one_the_guarded_merge_route_merges(desk):
  value = desk.snap()
  assert value["merge"] == {"refusal": None, "waits_for_checks": False}
  assert value["next_step"].startswith("Review first")
  assert desk.merge().status_code == 200


def _pending(desk, merge_state, *, required="IN_PROGRESS", optional=None):
  """Checks still running, as GitHub reports them: BLOCKED while a required one runs, UNSTABLE for others."""
  desk.github.checks.update(_rollup("PENDING"), mergeStateStatus=merge_state)
  desk.github.contexts[0].update(status=required, conclusion="FAILURE" if required == "COMPLETED" else None)
  if optional:
    desk.github.contexts.append({"__typename": "CheckRun", "name": "lint", "status": optional, "conclusion": None,
                                 "isRequired": False})
  run(desk, mode="review_fix_merge", status="completed",
      item={"state": "all_clear", "head_sha": SHA, "independent_reviews": [receipt("all_clear", "one")]})


@pytest.mark.parametrize("merge_state, required, optional, names", [
  ("BLOCKED", "IN_PROGRESS", None, "backend"),
  ("BLOCKED", "QUEUED", "IN_PROGRESS", "backend"),
])
def test_a_running_required_check_reads_as_a_wait(desk, merge_state, required, optional, names):
  _pending(desk, merge_state, required=required, optional=optional)
  value = desk.snap()
  assert value["merge"]["refusal"] and value["merge"]["waits_for_checks"] is True
  assert value["next_step"].startswith(f"Wait for checks ({names}); then merging head")


def test_a_running_optional_check_reads_as_a_wait(desk):
  desk.github.checks.update(_rollup("PENDING"), mergeStateStatus="UNSTABLE")
  desk.github.contexts.append({"__typename": "CheckRun", "name": "lint", "status": "IN_PROGRESS", "conclusion": None,
                               "isRequired": False})
  run(desk, mode="review_fix_merge", status="completed",
      item={"state": "all_clear", "head_sha": SHA, "independent_reviews": [receipt("all_clear", "one")]})
  value = desk.snap()
  assert value["merge"]["waits_for_checks"] is True
  assert value["next_step"].startswith("Wait for checks (checks that are not required); then merging head")


def test_a_failed_required_check_beside_a_running_one_is_a_block(desk):
  _pending(desk, "BLOCKED", required="COMPLETED", optional="IN_PROGRESS")
  value = desk.snap()
  assert value["merge"]["waits_for_checks"] is False
  assert value["next_step"].startswith("Blocked: the merge guard refuses it")


def test_blocked_with_no_required_check_running_is_a_block(desk):
  # Every required check passed, so something else (a rule GitHub enforces) explains BLOCKED.
  _pending(desk, "BLOCKED", required="COMPLETED", optional="IN_PROGRESS")
  desk.github.contexts[0].update(conclusion="SUCCESS")
  assert desk.snap()["merge"]["waits_for_checks"] is False


def test_a_missing_review_beside_a_running_check_is_a_block(desk):
  _pending(desk, "BLOCKED")
  desk.github.checks.update(reviewDecision="REVIEW_REQUIRED")
  value = desk.snap()
  assert value["merge"]["waits_for_checks"] is False
  assert value["next_step"].startswith("Blocked: the merge guard refuses it")


def test_a_job_beside_a_running_check_is_a_block(desk):
  _pending(desk, "BLOCKED")
  run(desk, "run-2", chat="other-review", mode="review", status="running")
  value = desk.snap()
  assert value["merge"]["waits_for_checks"] is False
  assert value["next_step"].startswith("Blocked: the merge guard refuses it")


def test_auto_merge_on_an_open_pull_request_says_not_to_merge_another_way(desk, monkeypatch):
  real = desk.github._graphql
  monkeypatch.setattr(desk.github, "_graphql", lambda flags: _with_auto_merge(real(flags)))
  assert desk.snap()["next_step"].startswith("Auto-merge is on: GitHub merges head")


def _with_auto_merge(answer):
  value = json.loads(answer.stdout)
  if "autoMergeRequest" in value["data"]["node"]:
    value["data"]["node"]["autoMergeRequest"] = {"enabledAt": "2026-12-29T00:00:00Z"}
  return SimpleNamespace(stdout=json.dumps(value), stderr="", returncode=0)


# Who may read it

@pytest.mark.parametrize("who, status", [(None, 401), ("app", 403)])
def test_only_the_owner_and_the_owners_agents_may_read_it(desk, who, status):
  assert desk.get(who).status_code == status
  assert desk.github.calls == []


@pytest.mark.parametrize("kind", ["guest", "project agent key", "embed"])
def test_guests_project_agent_keys_and_embeds_are_refused(desk, client, kind):
  from app.browser_access import BrowserLineage
  from app.deps import Principal, get_principal
  from app.main import app
  principal = {"guest": Principal(owner=desk.owner, app_id=None, chat_id="desk-chat", run_id="desk-run",
                                  browser=BrowserLineage("grant-1", "session-1")),
               "project agent key": Principal(owner=desk.owner, app_id=None, chat_id="desk-chat", run_id="desk-run",
                                              app_agent=SimpleNamespace(role="builder")),
               "embed": Principal(owner=desk.owner, app_id=None, scope="chat_embed", chat_id="desk-chat",
                                  embed_instance_id="embed-1", embed_session_id="session-1", embed_role="viewer")}[kind]
  app.dependency_overrides[get_principal] = lambda: principal
  try:
    response = client.get(ROUTE, params={"repo": NAME, "number": NUMBER})
  finally:
    app.dependency_overrides.pop(get_principal, None)
  assert response.status_code == 403
  assert desk.github.calls == []


def test_a_malformed_pull_request_is_refused_before_any_read(desk):
  assert desk.get(repo="not/a/repo").status_code == 422
  assert desk.get(number=0).status_code == 422
  assert desk.github.calls == []


# A failed read reads as unknown

def test_an_unreadable_pull_request_is_unknown_and_carries_no_error_text(desk):
  desk.github.unreadable.add("pull")
  value = desk.snap()
  assert value["github"] is None and value["merge"] is None
  assert value["next_step"].startswith("Unknown: GitHub could not be read")
  assert "HTTP 404" not in json.dumps(value) and "gh:" not in json.dumps(value)


def test_a_pull_request_state_the_platform_cannot_read_is_unknown(desk):
  desk.github.pull.update(state="weird")
  value = desk.snap()
  assert value["github"]["state"] == "unknown"
  assert "GitHub reported a pull-request state this snapshot cannot read" in value["unknown"]
  assert value["next_step"].startswith("Unknown: ")


def test_an_unreadable_check_detail_is_named_as_unknown(desk):
  desk.github.unreadable.add("detail")
  value = desk.snap()
  assert value["unknown"] == ["GitHub's check and merge-queue detail could not be read"]
  assert value["next_step"].startswith("Unknown: ")


# Review runs, jobs and how to release one

def test_a_run_holding_the_pull_request_names_its_release_in_its_own_field(desk):
  run(desk)
  value = desk.snap()
  held = value["runs"][0]
  assert held["job"] == {"state": "running"}
  assert held["release"] == "POST /api/github/review-runs/run-1/release"
  assert value["merge"]["refusal"].startswith(machine.JOB_BUSY)
  assert value["next_step"].startswith("Blocked: the merge guard refuses it: " + machine.JOB_BUSY)
  assert ".." not in value["next_step"]


def test_a_review_merge_run_on_the_live_head_is_named_as_the_way_it_merges(desk):
  run(desk, item={"state": "all_clear", "head_sha": SHA})
  value = desk.snap()
  assert value["runs"][0]["merge_refusal"] is None
  assert value["next_step"].startswith(f"Ready: the merge guard accepts head {SHA[:12]} now; review run run-1 merges")
  desk.github.base_tips.append("9" * 40)
  assert "The target branch changed" in desk.snap()["runs"][0]["merge_refusal"]


CLEAR = {"state": "all_clear", "head_sha": SHA, "independent_reviews": [receipt("all_clear", "one")]}


def _not_the_way(desk):
  """The run's reason, on a snapshot that never names run-1 as the way to merge."""
  value = desk.snap()
  assert "run-1 merges" not in value["next_step"]
  return value["runs"][0]["merge_refusal"], value["next_step"]


def test_a_review_merge_run_whose_review_found_problems_asks_for_a_new_review(desk):
  run(desk, status="completed", item={"state": "needs_you", "head_sha": SHA,
                                      "independent_reviews": [receipt("needs_you", "one")]})
  why, step = _not_the_way(desk)
  assert why == "Its last result is needs_you."
  assert step.startswith("Review first") and "says needs_you, so address it and review again" in step


@pytest.mark.parametrize("status", ["stopped", "failed", "interrupted", "completed"])
def test_a_run_nothing_works_on_any_more_leaves_the_approved_card_as_the_way_to_merge(desk, status):
  run(desk, status=status)
  card(desk, "card-1")
  why, step = _not_the_way(desk)
  assert why == "Nothing is working on it any more."
  assert "no independent review is recorded" in step and "approval card-1 approves merging head" in step


def test_a_run_whose_chat_is_deleted_leaves_the_approved_card_as_the_way_to_merge(desk):
  run(desk, status="completed", item=CLEAR)
  card(desk, "card-1")
  desk.db.get(models.Chat, "review-chat").deleted_at = routes.now_naive_utc()
  desk.db.commit()
  why, step = _not_the_way(desk)
  assert why == "Its conversation is gone."
  assert step.startswith("Ready:") and "approval card-1 approves merging head" in step


def test_a_run_whose_base_moved_asks_for_a_new_review_and_names_the_approved_card(desk):
  run(desk, status="completed", item=CLEAR)
  card(desk, "card-1")
  desk.github.base_tips = ["9" * 40]
  why, step = _not_the_way(desk)
  assert "The target branch changed" in why
  assert "needs a fresh independent review against the new base" in step
  assert "approval card-1 approves merging head" in step


@pytest.mark.parametrize("state", ["unknown", "unattributable"])
def test_a_run_whose_readiness_attempt_is_unconfirmed_is_not_the_way_to_merge(desk, state):
  run(desk, status="completed", item={**CLEAR, "ready_attempt": {"state": state, "head_sha": SHA}})
  why, _step = _not_the_way(desk)
  assert why == f"Its last result is ready_{state}."


def test_a_run_whose_chat_now_uses_another_model_is_not_the_way_to_merge(desk):
  row = run(desk, status="completed", item=CLEAR)
  row.options_json = {"provider": "claude", "model": "a-model-the-chat-left"}
  desk.db.commit()
  why, _step = _not_the_way(desk)
  assert why.startswith("Its conversation's model choice changed")


@pytest.mark.parametrize("change", [{"github_access": False}, {"token_nonce": "rotated"}, {"deleted_at": "now"}])
def test_a_run_whose_app_lost_its_permission_is_not_the_way_to_merge(desk, change):
  app = desk.db.query(models.App).filter_by(slug="contribute").one()
  row = run(desk, item=CLEAR)
  row.app_id, row.app_nonce = app.id, app.token_nonce
  desk.db.commit()
  assert desk.snap()["runs"][0]["merge_refusal"] is None
  for name, value in change.items():
    setattr(app, name, routes.now_naive_utc() if value == "now" else value)
  desk.db.commit()
  why, _step = _not_the_way(desk)
  assert why.startswith("Contribute's permission changed.")


def test_a_stopped_run_is_not_the_way_to_merge(desk):
  run(desk, status="completed", item=CLEAR).outcomes_json = {
    f"{NAME}#{NUMBER}": CLEAR, routes.REVIEW_STOP_KEY: {"state": "requested"}}
  desk.db.commit()
  assert _not_the_way(desk)[0]


def test_a_run_that_selected_another_pull_request_identity_is_not_the_way_to_merge(desk):
  run(desk, status="completed", item=CLEAR).targets_json = [{**TARGET, "pr_id": "PR_before"}]
  desk.db.commit()
  assert _not_the_way(desk)[0] == "This pull request no longer matches the approved selection."


def test_a_run_saved_under_another_github_account_is_not_the_way_to_merge(desk):
  run(desk, status="completed", item=CLEAR).github_actor_id = "7"
  desk.db.commit()
  why, _step = _not_the_way(desk)
  assert why == merge_actions.ACCOUNT_CHANGED


@pytest.mark.parametrize("completed", [False, True])
def test_a_run_whose_exact_merge_another_chat_holds_is_not_the_way_to_merge(desk, completed):
  row = run(desk, status="completed", item=CLEAR)
  desk.db.add(models.AgentWorkClaim(id="claim-1", acquisition_id="acq-1", owner_id=desk.owner.id, summary="merge",
                                    work_key=reviews.merge_work_key(row.targets_json[0]), owner_chat_id="desk-chat",
                                    owner_run_id="desk-run", completed_at=routes.now_naive_utc() if completed else None))
  desk.db.commit()
  why, _step = _not_the_way(desk)
  assert why == "Another conversation holds this exact merge, or already finished it."


def test_a_run_beside_an_unconfirmed_push_is_not_the_way_to_merge(desk):
  run(desk, status="completed", item=CLEAR)
  run(desk, "run-2", chat="other-chat", mode="review_fix_merge", status="completed",
      item={"state": "needs_you", "head_sha": SHA, "repair_attempts": [{"id": "push-1", "state": "push_unknown"}]})
  why, _step = _not_the_way(desk)
  assert why.startswith("An earlier public attempt in review run run-2")


def _proposed(desk, state, *, status="running"):
  row = run(desk, status=status, item={**CLEAR, "verdict_proposal": {
    "id": "proposal-1", "head_sha": SHA, "event": "APPROVE", "state": state, "body_sha256": "1" * 64}})
  row.options_json = {"post_review": True, "propose_verdict": True}
  desk.db.commit()


def test_a_run_waiting_for_the_owner_to_submit_its_approval_says_so(desk):
  _proposed(desk, "proposed")
  why, step = _not_the_way(desk)
  assert why.startswith("Submit or discard the proposed approval in Contribute.")
  waits = "review run run-1's proposed approval waits for the owner to submit it in Contribute, so do not ask again"
  assert step.startswith("Ready:") and waits in step
  # Where GitHub requires that approval, the merge guard refuses until the owner submits it.
  desk.github.checks.update(reviewDecision="REVIEW_REQUIRED", mergeStateStatus="BLOCKED")
  step = desk.snap()["next_step"]
  assert step.startswith("Blocked:") and waits in step


def test_a_run_whose_approval_the_owner_submitted_is_still_the_way_to_merge(desk):
  _proposed(desk, "posted")
  value = desk.snap()
  assert (value["runs"][0]["item_state"], value["runs"][0]["merge_refusal"]) == ("needs_you", None)
  assert "review run run-1 merges head" in value["next_step"]


@pytest.mark.parametrize("posted", [False, True])
def test_a_clear_run_nothing_will_continue_leaves_the_approved_card_as_the_way_to_merge(desk, posted):
  if posted:
    _proposed(desk, "posted", status="completed")
  else:
    run(desk, status="completed", item=CLEAR)
  card(desk, "card-1")
  why, step = _not_the_way(desk)
  assert why.startswith("Nothing will continue its conversation by itself")
  assert step.startswith("Ready:") and "approval card-1 approves merging head" in step


def test_a_run_that_holds_nothing_offers_no_release(desk):
  run(desk, status="completed", item={"state": "merged", "head_sha": SHA})
  assert desk.snap()["runs"][0]["release"] is None


def test_the_newest_review_is_the_last_verdict_the_platform_recorded_for_the_head(desk):
  # One run's reviewers in the order they reported, then a later run: never their start times.
  run(desk, "run-1", mode="review", status="completed", at=routes.now_naive_utc().replace(year=2026, month=1),
      item={"state": "needs_you", "head_sha": SHA,
            "independent_reviews": [receipt("needs_you", "late"), receipt("all_clear", "early")]})
  assert desk.snap()["review"]["state"] == "all_clear"
  run(desk, "run-2", mode="review", status="completed", item={"state": "needs_you", "head_sha": SHA,
                                               "independent_reviews": [receipt("needs_you", "third")]})
  value = desk.snap()
  assert (value["review"]["run_id"], value["review"]["state"]) == ("run-2", "needs_you")
  assert "the newest independent review of this head says needs_you" in value["next_step"]


def turn(desk, delegation, ended_at):
  desk.db.add(models.ChatRun(id=f"turn-{delegation}", chat_id="review-chat", status="completed", ended_at=ended_at))
  desk.db.commit()


def test_the_newest_review_is_the_one_whose_reviewers_turn_finished_last(desk):
  # Run 1 started first, but its reviewer finished after run 2's.
  now = routes.now_naive_utc().replace(day=1)
  run(desk, "run-1", mode="review", status="completed", at=now.replace(year=2026, month=1),
      item={"state": "needs_you", "head_sha": SHA, "independent_reviews": [receipt("needs_you", "slow")]})
  run(desk, "run-2", mode="review", status="completed",
      item={"state": "all_clear", "head_sha": SHA, "independent_reviews": [receipt("all_clear", "quick")]})
  turn(desk, "slow", now.replace(year=2026, month=3))
  turn(desk, "quick", now.replace(year=2026, month=2))
  assert (desk.snap()["review"]["run_id"], desk.snap()["review"]["state"]) == ("run-1", "needs_you")


def test_reviews_keep_the_recorded_order_when_a_turn_is_not_known(desk):
  now = routes.now_naive_utc().replace(day=1)
  run(desk, "run-1", mode="review", status="completed", at=now.replace(year=2026, month=1),
      item={"state": "needs_you", "head_sha": SHA, "independent_reviews": [receipt("needs_you", "slow")]})
  run(desk, "run-2", mode="review", status="completed",
      item={"state": "all_clear", "head_sha": SHA, "independent_reviews": [receipt("all_clear", "quick")]})
  turn(desk, "slow", now.replace(year=2026, month=3))
  assert desk.snap()["review"]["run_id"] == "run-2"


def test_a_review_of_another_head_asks_for_a_fresh_review(desk):
  run(desk, mode="review", status="completed", item={"state": "all_clear", "head_sha": OLD_HEAD,
                                      "independent_reviews": [receipt("all_clear", "one", OLD_HEAD)]})
  assert f"covers {OLD_HEAD[:12]} but the head is now {SHA[:12]}" in desk.snap()["next_step"]


# Citing a message the owner typed, by the status-approval routes' own checks

def test_a_cited_message_may_approve_a_merge_of_the_owners_own_green_pull_request(desk):
  assert desk.snap()["cited_message"]["merge"] == {"may_cite": True, "why": None}


def test_a_cited_message_is_refused_in_a_chat_whose_run_holds_no_independent_all_clear(desk):
  run(desk, chat="desk-chat", status="running", item={"state": "all_clear", "head_sha": SHA})
  assert desk.snap()["cited_message"]["merge"] == {"may_cite": False, "why": routes.CITED_NOT_REVIEWED}


def test_only_a_top_level_owner_chat_can_cite_a_message(desk):
  cited = desk.snap("helper")["cited_message"]["merge"]
  assert cited["may_cite"] is False and "top-level owner conversation" in cited["why"]


# Approval cards linked to the pull request

def test_an_approved_merge_card_for_the_live_head_is_named_as_the_way_to_merge(desk):
  card(desk, "card-1")
  card(desk, "card-2", head=OLD_HEAD, status="open")
  value = desk.snap()
  assert [(c["id"], c["action"], c["status"], c["live_head"]) for c in value["approvals"]] == [
    ("card-1", "merge", "approved", True), ("card-2", None, "waiting for the owner", None)]
  # A card for an unknown head still says what it asks, in the platform's words.
  assert value["approvals"][1]["asks"] == value["approvals"][0]["asks"] != ""
  assert "approval card-1 approves merging head" in value["next_step"]


def test_a_verdict_card_is_recognised_by_the_identity_the_platform_pins_on_it(desk):
  proposal = {"id": "proposal-1", "head_sha": SHA, "event": "APPROVE", "state": "proposed", "body_sha256": "1" * 64}
  row = run(desk, mode="review", status="completed", item={"state": "all_clear", "head_sha": SHA,
                                                           "verdict_proposal": proposal})
  desk.db.add(models.OwnerInputRequest(
    id="card-1", chat_id="desk-chat", key="pr-status-" + "2" * 64, revision=1, status="open", blocks_json={},
    spec_json={"kind": "approval", "prompt": f"Approve {NAME}#{NUMBER}", "work_key": "pr-status:" + "2" * 64,
               "acquisition": "acq-1", "platform_status": "2" * 64,
               "github_identity": routes.verdict_identity(row, proposal)}))
  desk.db.add(models.AgentWorkClaim(id="claim-1", acquisition_id="acq-1", owner_id=desk.owner.id,
                                    work_key="pr-status:" + "2" * 64, summary="verdict", owner_chat_id="desk-chat",
                                    owner_run_id="desk-run"))
  desk.db.commit()
  assert [(c["action"], c["status"], c["live_head"]) for c in desk.snap()["approvals"]] == [
    ("verdict", "waiting for the owner", True)]


def test_a_waiting_ready_card_on_a_draft_says_not_to_ask_again(desk):
  desk.github.pull.update(draft=True)
  card(desk, "card-1", action="ready", status="open")
  value = desk.snap()
  assert value["ready"] == {"refusal": None}
  assert "waits on approval card-1, already open for the owner" in value["next_step"]


# The script: a thin caller with documented exit codes

def script(*args, base="http://127.0.0.1:9", token="token"):
  env = {key: value for key, value in os.environ.items() if key not in ("API_BASE_URL", "AGENT_TOKEN")}
  env.update({"API_BASE_URL": base, "AGENT_TOKEN": token} if base else {})
  return subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True, env=env, timeout=60)


@pytest.fixture
def server():
  """A stand-in Möbius answering the snapshot route with one fixed status and body."""
  answer = {}

  class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
      answer["path"], answer["auth"] = self.path, self.headers.get("Authorization")
      body = json.dumps(answer["body"]).encode()
      self.send_response(answer["status"])
      self.send_header("Content-Type", "application/json")
      self.end_headers()
      self.wfile.write(body)

    def log_message(self, *args):
      pass

  httpd = http.server.HTTPServer(("127.0.0.1", 0), Handler)
  threading.Thread(target=httpd.serve_forever, daemon=True).start()

  def serve(status, body):
    answer.update(status=status, body=body)
    return f"http://127.0.0.1:{httpd.server_port}"
  yield SimpleNamespace(serve=serve, answer=answer)
  httpd.shutdown()


@pytest.mark.parametrize("args", [(), (NAME,), ("not a repo", "7"), (NAME, "0"), (NAME, "seven")])
def test_the_script_exits_2_on_a_usage_error(args):
  assert script(*args).returncode == 2


def test_the_script_exits_1_outside_an_agent_shell():
  result = script(NAME, "7", base=None)
  assert (result.returncode, result.stdout) == (1, "")
  assert result.stderr.count("\n") == 1 and "AGENT_TOKEN" in result.stderr


def test_the_script_exits_1_with_one_line_against_a_moebius_older_than_the_route(server):
  result = script(NAME, "7", base=server.serve(404, {"detail": "Not Found"}))
  assert (result.returncode, result.stdout) == (1, "")
  assert result.stderr == "pr-snapshot: this Möbius has no pull-request snapshot route yet; it needs a platform update and restart.\n"


def test_the_script_exits_1_when_the_route_refuses(server):
  result = script(NAME, "7", base=server.serve(403, {"detail": "secret detail"}))
  assert result.returncode == 1 and "HTTP 403" in result.stderr and "secret" not in result.stderr


def test_the_script_prints_the_routes_snapshot_and_exits_0(desk, server):
  card(desk, "card-1")
  run(desk)
  value = desk.snap()
  base = server.serve(200, value)
  text = script(NAME, "7", base=base)
  assert text.returncode == 0, text.stderr
  assert server.answer["path"] == f"{ROUTE}?repo=example%2Fproject&number=7"
  assert server.answer["auth"] == "Bearer token"
  assert "release: POST /api/github/review-runs/run-1/release" in text.stdout
  assert text.stdout.rstrip().endswith(value["next_step"])
  as_json = script("--json", NAME, "7", base=base)
  assert (as_json.returncode, json.loads(as_json.stdout)) == (0, value)


def test_the_script_prints_an_unknown_snapshot_and_still_exits_0(desk, server):
  desk.github.unreadable.add("pull")
  text = script(NAME, "7", base=server.serve(200, desk.snap()))
  assert text.returncode == 0
  assert "Next step: Unknown: GitHub could not be read" in text.stdout


def test_an_ordinary_approval_card_is_listed_but_never_named_as_the_way_to_merge(desk):
  desk.db.add(models.OwnerInputRequest(
    id="card-1", chat_id="desk-chat", key="merge-it", revision=1, status="open", blocks_json={},
    spec_json={"kind": "approval", "prompt": "Merge it?", "work_key": f"github:{NAME}:pr:{NUMBER}:{SHA}:merge"}))
  desk.db.commit()
  value = desk.snap()
  assert [(c["kind"], c["action"], c["live_head"], c["refusal"]) for c in value["approvals"]] == [
    ("approval card", "merge", True, None)]
  assert "card-1" not in value["next_step"]


def _refused(desk, card_id="card-1"):
  value = desk.snap()
  listed = next(c for c in value["approvals"] if c["id"] == card_id)
  assert card_id not in value["next_step"]
  return listed["refusal"]


def test_a_superseded_card_is_listed_with_why_and_not_named(desk):
  card(desk, "card-1")
  later = desk.db.get(models.OwnerInputRequest, "card-1")
  desk.db.add(models.OwnerInputRequest(id="card-2", chat_id="desk-chat", key=later.key, revision=1, status="withdrawn",
                                       spec_json={**later.spec_json}, blocks_json={},
                                       created_at=later.created_at.replace(year=later.created_at.year + 1)))
  desk.db.commit()
  assert _refused(desk) == "A later request superseded this approval."


@pytest.mark.parametrize("ending", ["released_at", "completed_at", "transferred"])
def test_a_card_whose_claim_ended_is_listed_with_why_and_not_named(desk, ending):
  card(desk, "card-1")
  claim = desk.db.get(models.AgentWorkClaim, "claim-card-1")
  if ending == "transferred":
    desk.db.add(create_chat(id="taker", title="Taker"))
    claim.owner_chat_id = "taker"
  else:
    setattr(claim, ending, routes.now_naive_utc())
  desk.db.commit()
  assert _refused(desk) == "This status approval's work is no longer held by this chat."


def test_a_card_from_a_deleted_chat_is_listed_with_why_and_not_named(desk):
  desk.db.add(create_chat(id="gone", title="Gone"))
  desk.db.commit()
  card(desk, "card-1", chat="gone")
  desk.db.get(models.Chat, "gone").deleted_at = routes.now_naive_utc()
  desk.db.commit()
  assert _refused(desk) == "The originating conversation is no longer live."


def _app_chat(desk):
  app = models.App(name="Weekly", slug="weekly", source_dir="test-weekly", token_nonce="weekly-nonce")
  desk.db.add(app)
  desk.db.flush()
  desk.db.get(models.Chat, "desk-chat").created_by_app_id = app.id
  desk.db.commit()


def test_an_app_created_chats_merge_card_is_judged_as_apply_judges_it(desk):
  _app_chat(desk)
  card(desk, "card-1")
  assert _refused(desk) == routes.APP_CHAT_NEEDS_OWNER_SESSION  # ticked in the app's own frame
  desk.db.get(models.OwnerInputRequest, "card-1").answer_json = {
    "selected": ["0"], routes.owner_input_requests.OWNER_SESSION_MARK: True}
  desk.db.commit()
  assert desk.snap()["approvals"][0]["refusal"] is None


def test_an_app_created_chats_open_merge_card_waits_for_the_owner(desk):
  _app_chat(desk)
  card(desk, "card-1", status="open")
  listed = desk.snap()["approvals"][0]
  assert (listed["status"], listed["refusal"]) == ("waiting for the owner", None)


def test_an_app_created_chat_may_cite_a_message_only_for_a_merge(desk):
  _app_chat(desk)
  cited = desk.snap()["cited_message"]
  assert cited["merge"]["may_cite"] is True
  assert cited["ready"] == {"may_cite": False, "why": routes.APP_CHAT_ONLY_MERGES}


def test_a_merge_method_the_repository_no_longer_allows_is_listed_with_why(desk):
  card(desk, "card-1", method="rebase")
  assert _refused(desk).startswith("This repository does not allow rebase merges.")


def test_a_merge_queue_that_chooses_the_method_is_listed_with_why(desk):
  card(desk, "card-1")
  desk.github.checks.update(isMergeQueueEnabled=True)
  assert _refused(desk) == direct_merge.QUEUE_CHOOSES_METHOD


@pytest.mark.parametrize("action", ["merge", "ready"])
def test_a_card_for_another_github_account_is_listed_with_why(desk, action):
  if action == "ready":
    desk.github.pull.update(draft=True)
  card(desk, "card-1", action=action, actor=99)
  assert _refused(desk) in (direct_merge.IDENTITY_CHANGED, pull_status.IDENTITY_CHANGED)


def by_message(desk, *, chat="review-chat", action="merge"):
  """An approval another live chat holds because the owner typed it there."""
  if desk.db.get(models.Chat, chat) is None:
    desk.db.add(create_chat(id=chat, title="Review"))
    desk.db.commit()
  card(desk, "card-1", action=action, by="owner_message", chat=chat)
  typed(desk, chat=chat)


def test_an_approval_the_owner_typed_in_another_chat_is_named_while_its_message_stands(desk):
  by_message(desk)
  value = desk.snap()
  assert [(c["by_message"], c["status"], c["refusal"]) for c in value["approvals"]] == [(True, "approved", None)]
  assert "approval card-1 approves merging head" in value["next_step"] and "(review-chat)" in value["next_step"]


def test_an_approval_whose_message_is_gone_is_listed_with_why_and_not_named(desk):
  by_message(desk)
  desk.db.query(models.ChatMessage).filter_by(chat_id="review-chat").delete()
  desk.db.commit()
  assert _refused(desk) == owner_typed_messages.NOT_FOUND


def test_an_approval_whose_message_was_rewritten_is_listed_with_why_and_not_named(desk):
  by_message(desk)
  row = desk.db.get(models.OwnerInputRequest, "card-1")
  row.answer_json = {**row.answer_json, "owner_message": {**row.answer_json["owner_message"], "content_sha256": "0" * 64}}
  desk.db.commit()
  assert _refused(desk) == owner_typed_messages.NOT_OWNER_TYPED


@pytest.mark.parametrize("action", ["merge", "ready"])
def test_a_typed_approval_of_someone_elses_pull_request_is_listed_with_why(desk, action):
  desk.github.pull.update(user={"id": 7, "login": "ben"}, draft=action == "ready")
  by_message(desk, action=action)
  assert _refused(desk) == routes.CITED_NOT_OWN_PULL


def test_a_typed_approval_needs_the_all_clear_of_its_own_chats_run(desk):
  """The run that counts is the approving chat's, not the reading chat's."""
  run(desk, status="completed", mode="review", item={"state": "all_clear", "head_sha": SHA})
  by_message(desk)
  assert desk.snap()["cited_message"]["merge"]["may_cite"] is True
  assert _refused(desk) == routes.CITED_NOT_REVIEWED


def test_a_typed_approval_is_still_the_way_to_merge_once_running_checks_pass(desk):
  _pending(desk, "BLOCKED")
  by_message(desk, chat="approving-chat")
  value = desk.snap()
  assert value["approvals"][0]["refusal"] == routes.CITED_CHECKS_NOT_GREEN
  assert value["next_step"].startswith("Wait for checks (backend); then approval card-1 approves merging head")
