"""Exact owner-chat status approval: stored owner answer, one irreversible spend."""

import uuid

import pytest
from fastapi import HTTPException

from app import models, owner_input_requests as requests
from app.chat_writer import create_chat
from app.routes import contribution_owner_grants as sheets
from app.routes import contribution_reviews as routes
from tests import owner_input_fixtures as inputs
from tests.owner_input_fixtures import no_wake
from tests.test_contribution_pull_status import StatusGitHub, looked_again, OLDER
from tests.test_contribution_respond_chat_job import respond_chat
from tests.test_contribution_review_runs import APPROVAL, TARGET
from tests.test_contribution_direct_merge import NAME, NUMBER


SHA = "a" * 40
BASE = {"repo": "acme/widgets", "number": 17, "head_sha": SHA}
CASES = [
  ("close", {}),
  ("draft", {}),
  ("request-review", {"reviewers": ["alice", "bob"]}),
  ("request-reviewers", {"reviewers": ["alice"]}),
  ("ask-approval", {"people": ["alice"], "note": "@alice please approve this exact version."}),
  ("ready", {}),
]


@pytest.fixture
def status_harness(monkeypatch, client, chat, db):
  """The two external boundaries are fake; storage and HTTP auth stay real."""
  auth = inputs.start_run(db, chat.id, f"status-{chat.id}")
  calls = []

  async def describe(ask, name, *, chat_approval=False):
    body = ask.body
    return {"headline": f"{name} {body.repo}#{body.number}", "facts": [],
            "verb": name, "tone": "caution", "context": f"What {name} shows", "changes": None,
            "identity": {"actor_id": 42, "pr_id": "PR_test", "repo": body.repo}}

  async def effect(_gh, _cwd, name, body, authorize, pr_job, *, expected_identity=None):
    authorize()
    calls.append((name, body.model_dump()))
    return {"state": name, "repo": body.repo, "number": body.number,
            "head_sha": body.head_sha, "observed_head_sha": body.head_sha}

  monkeypatch.setattr(sheets, "_describe_status", describe)
  monkeypatch.setattr(routes.pull_status, "change_pull_status", effect)
  return client, chat, db, auth, calls


def intent(action, extra=None):
  return {"action": action, "payload": {**BASE, **(extra or {})}}


def ask(client, auth, body):
  response = client.post("/api/github/pulls/status-approval", json=body, headers=auth)
  assert response.status_code == 200, response.text
  return response.json()["approval_id"]


def apply(client, auth, approval_id, body):
  return client.post(f"/api/github/pulls/status-approval/{approval_id}/apply",
                     json=body, headers=auth)


def owner_answer(db, approval_id, choice="0"):
  row = db.get(models.OwnerInputRequest, approval_id)
  assert row is not None
  assert requests.stage_answered(db, row, {"selected": [choice]}, revision=row.revision)
  db.commit()
  return row


@pytest.mark.parametrize("action,extra", CASES)
def test_exact_owner_yes_spends_once_for_each_status_action(status_harness, action, extra):
  client, _chat, db, auth, calls = status_harness
  body = intent(action, extra)
  approval_id = ask(client, auth, body)
  row = db.get(models.OwnerInputRequest, approval_id)
  assert row.status == "open" and row.spec_json["platform_status"]
  assert row.spec_json["context"] == f"What {action} shows"
  assert apply(client, auth, approval_id, body).status_code == 403  # pending
  owner_answer(db, approval_id)
  first = apply(client, auth, approval_id, body)
  assert first.status_code == 200, first.text
  assert calls == [(action, body["payload"])]
  assert apply(client, auth, approval_id, body).status_code == 409
  assert len(calls) == 1


@pytest.mark.parametrize("state", ["denied", "withdrawn", "stale"])
def test_no_effect_without_fresh_owner_yes(status_harness, state):
  client, _chat, db, auth, calls = status_harness
  body = intent("close")
  approval_id = ask(client, auth, body)
  row = db.get(models.OwnerInputRequest, approval_id)
  if state == "denied":
    owner_answer(db, approval_id, "1")
  elif state == "withdrawn":
    row.status = "withdrawn"
    db.commit()
  else:
    owner_answer(db, approval_id)
    row.revision += 1
    db.commit()
  assert apply(client, auth, approval_id, body).status_code == 403
  assert calls == []


def test_payload_drift_and_other_chat_cannot_spend(status_harness):
  client, _chat, db, auth, calls = status_harness
  body = intent("ask-approval", {"people": ["alice"], "note": "@alice review this version"})
  approval_id = ask(client, auth, body)
  owner_answer(db, approval_id)
  changed = intent("ask-approval", {"people": ["alice"], "note": "@alice approve this version"})
  assert apply(client, auth, approval_id, changed).status_code == 403
  changed = intent("ask-approval", {"people": ["bob"], "note": body["payload"]["note"]})
  assert apply(client, auth, approval_id, changed).status_code == 403
  changed = intent("ask-approval", {"people": ["alice"], "note": body["payload"]["note"]})
  changed["payload"]["head_sha"] = "b" * 40
  assert apply(client, auth, approval_id, changed).status_code == 403
  other = create_chat(id=str(uuid.uuid4()), title="Other", messages=[],
                      agent_settings_json={"model": "claude-opus-4-8"})
  db.add(other)
  db.commit()
  other_auth = inputs.start_run(db, other.id, f"status-{other.id}")
  assert apply(client, other_auth, approval_id, body).status_code == 403
  assert calls == []


def test_unknown_effect_burns_approval_and_never_replays(status_harness, monkeypatch):
  client, _chat, db, auth, _calls = status_harness
  body = intent("close")
  approval_id = ask(client, auth, body)
  owner_answer(db, approval_id)
  dispatched = []

  async def unknown(*args, **kwargs):
    dispatched.append(True)
    raise HTTPException(502, {"code": "close_unconfirmed"})

  monkeypatch.setattr(routes.pull_status, "change_pull_status", unknown)
  assert apply(client, auth, approval_id, body).status_code == 502
  assert apply(client, auth, approval_id, body).status_code == 409
  assert dispatched == [True]


def test_agent_cannot_rewrite_or_self_answer_platform_scope(status_harness):
  client, chat, db, auth, _calls = status_harness
  approval_id = ask(client, auth, intent("close"))
  row = db.get(models.OwnerInputRequest, approval_id)
  for op in ("update", "resolve"):
    response = inputs.edit(client, chat.id, auth, op=op, key=row.key,
                           prompt="Approve anything", reason="agent choice", answer="yes", source="found")
    assert response.status_code == 403, response.text
  response = inputs.edit(client, chat.id, auth, op="add", kind="approval", key=row.key,
                         prompt="Anything", work_key="pr-status:forged",
                         options=[{"label": "Yes"}, {"label": "No"}])
  assert response.status_code == 403
  # Withdrawing an unneeded request is cancellation, never an approval.
  withdrawn = inputs.edit(client, chat.id, auth, op="withdraw", key=row.key,
                          reason="No longer needed")
  assert withdrawn.status_code == 200
  assert apply(client, auth, approval_id, intent("close")).status_code == 403


@pytest.mark.parametrize("action,extra", CASES)
def test_real_guarded_status_effect_with_mock_github(client, chat, db, monkeypatch, action, extra):
  """The chat approval dispatches through the existing live PR-machine path."""
  auth = inputs.start_run(db, chat.id, f"github-status-{chat.id}")
  github = looked_again() if action == "ask-approval" else StatusGitHub(draft=action == "ready")
  if action == "request-reviewers":
    github.reviews = [{**APPROVAL, "commit": {"oid": OLDER}}]
  monkeypatch.setattr(routes, "_gh", github)
  payload = {"repo": NAME, "number": NUMBER, "head_sha": SHA, **extra}
  # A current approver is not askable for a new review; choose a fresh login.
  if action == "request-review":
    payload["reviewers"] = ["bob"]
  if action == "request-reviewers":
    payload["reviewers"] = ["sam"]
  if action == "ask-approval":
    payload["people"] = ["sam"]
    payload["note"] = "@sam please approve this exact version."
  body = {"action": action, "payload": payload}
  approval_id = ask(client, auth, body)
  owner_answer(db, approval_id)
  response = apply(client, auth, approval_id, body)
  assert response.status_code == 200, response.text
  assert response.json()["state"] == routes.pull_status.CHANGES[action].state
  assert github.writes_seen, "the guarded status effect must reach the mocked GitHub write"


@pytest.mark.parametrize("drift", ["connected-account", "pull-identity"])
def test_connected_account_or_immutable_pr_identity_drift_blocks_write(
  client, chat, db, monkeypatch, drift,
):
  auth = inputs.start_run(db, chat.id, f"identity-{chat.id}")
  github = StatusGitHub()
  monkeypatch.setattr(routes, "_gh", github)
  body = {"action": "close", "payload": {"repo": NAME, "number": NUMBER, "head_sha": SHA}}
  approval_id = ask(client, auth, body)
  owner_answer(db, approval_id)
  if drift == "connected-account":
    original = github.__call__

    def changed_account(cwd, *args, **kwargs):
      if args == ("api", "user"):
        return github._answer({"id": 999, "login": "another-user", "type": "User"})
      return original(cwd, *args, **kwargs)

    monkeypatch.setattr(routes, "_gh", changed_account)
  else:
    github.pull["node_id"] = "PR_replaced"
    # Keep the fake's unrelated check query working for the changed node;
    # the production identity guard, not the fake's fixture assertion, must refuse.
    original_graphql = github._graphql
    github._graphql = lambda flags: original_graphql({**flags, "id": TARGET["pr_id"]})
  response = apply(client, auth, approval_id, body)
  assert response.status_code == 409, response.text
  assert github.writes_seen == []

@pytest.mark.asyncio
async def test_panel_approval_authorizes_resumed_owner_chat_not_the_finished_turn(
    status_harness, auth, monkeypatch, no_wake):
  client, chat, db, agent, calls = status_harness
  body = intent("close")
  approval_id = ask(client, agent, body)
  key = db.get(models.OwnerInputRequest, approval_id).key
  await inputs.complete_turn(chat.id, monkeypatch, f"status-{chat.id}")
  approved = inputs.answer(client, auth, chat.id, inputs.item(key, selected=["0"]))
  assert approved.status_code == 202, approved.text
  assert apply(client, agent, approval_id, body).status_code != 200
  assert not calls
  assert inputs.start_turn(chat.id, "apply-approved-close")
  resumed = inputs.agent_auth(db, chat.id, "apply-approved-close")
  assert apply(client, resumed, approval_id, body).status_code == 200
  assert calls == [("close", body["payload"])]


def test_newer_decline_supersedes_an_unspent_yes(status_harness):
  client, _chat, db, auth, calls = status_harness
  body = intent("close")
  previous = ask(client, auth, body)
  owner_answer(db, previous)
  current = ask(client, auth, body)
  owner_answer(db, current, "1")
  assert apply(client, auth, previous, body).status_code == 409
  assert calls == []

def test_platform_status_approval_uses_normal_show_anchor(status_harness):
  client, chat, db, auth, _calls = status_harness
  approval_id = ask(client, auth, intent("close"))
  row = db.get(models.OwnerInputRequest, approval_id)
  assert row.shown_revision is None
  run = db.get(models.ChatRun, f"status-{chat.id}")
  shown = requests.stage_shown(db, chat, run=run, restart_requirement=None, stopped=False)
  db.commit()
  db.refresh(row)
  db.refresh(chat)
  assert [entry.id for entry in shown] == [approval_id]
  assert row.shown_revision == row.revision == 1
  assert requests.owner_requests(db, chat)[0]["asking_run_id"] == run.id
  # Showing never moves the block site; the run's end does.
  assert chat.owner_block_run_id is None
  assert chat.owner_requests_version > 0
  version = chat.owner_requests_version
  run.status = "completed"
  db.commit()
  db.refresh(chat)
  assert chat.owner_block_run_id == run.id
  assert chat.owner_requests_version == version + 1


def test_merge_card_merges_the_exact_version_once_through_the_owner_merge_path(client, chat, db, monkeypatch):
  auth = inputs.start_run(db, chat.id, f"merge-{chat.id}")
  github = StatusGitHub()
  monkeypatch.setattr(routes, "_gh", github)
  body = {"action": "merge", "payload": {"repo": NAME, "number": NUMBER, "head_sha": SHA, "method": "squash"}}
  approval_id = ask(client, auth, body)
  card = db.get(models.OwnerInputRequest, approval_id).spec_json
  assert card["prompt"] == f"Squash and merge {NAME}#{NUMBER}"
  assert card["github_identity"] == {"repo": NAME, "pr_id": TARGET["pr_id"], "method": "squash", "actor_id": 42}
  assert apply(client, auth, approval_id, body).status_code == 403
  assert github.merges == []
  owner_answer(db, approval_id)
  other_method = {**body, "payload": {**body["payload"], "method": "merge"}}
  assert apply(client, auth, approval_id, other_method).status_code == 403
  response = apply(client, auth, approval_id, body)
  assert response.status_code == 200, response.text
  assert response.json()["state"] == "merged"
  assert apply(client, auth, approval_id, body).status_code == 409
  assert [merge["sha"] for merge in github.merges] == [SHA]


def test_merge_approval_is_not_spent_while_github_recomputes_mergeability(client, chat, db, monkeypatch):
  """A transient UNKNOWN (GitHub still recomputing after a base move) must refuse
  without burning the owner's one-use yes, which still works once it settles."""
  auth = inputs.start_run(db, chat.id, f"merge-pending-{chat.id}")
  github = StatusGitHub()
  monkeypatch.setattr(routes, "_gh", github)
  body = {"action": "merge", "payload": {"repo": NAME, "number": NUMBER, "head_sha": SHA, "method": "squash"}}
  approval_id = ask(client, auth, body)          # card minted while mergeability is clear
  owner_answer(db, approval_id)
  github.checks["mergeable"] = "UNKNOWN"          # GitHub starts recomputing after a base move
  pending = apply(client, auth, approval_id, body)
  assert pending.status_code == 409
  assert "ask again" in pending.json()["detail"]
  assert github.merges == []                       # nothing was sent
  assert db.get(models.OwnerInputRequest, approval_id).outcome_json is None  # the yes is not spent
  github.checks["mergeable"] = "MERGEABLE"         # the recompute settles
  done = apply(client, auth, approval_id, body)    # the same yes still works
  assert done.status_code == 200, done.text
  assert done.json()["state"] == "merged"
  assert [merge["sha"] for merge in github.merges] == [SHA]


def test_merge_card_is_not_made_for_a_pull_request_the_merge_guard_will_refuse(client, chat, db, monkeypatch):
  auth = inputs.start_run(db, chat.id, f"merge-unstable-{chat.id}")
  github = StatusGitHub()
  github.checks["mergeStateStatus"] = "UNSTABLE"
  monkeypatch.setattr(routes, "_gh", github)
  body = {"action": "merge", "payload": {"repo": NAME, "number": NUMBER, "head_sha": SHA}}
  response = client.post("/api/github/pulls/status-approval", json=body, headers=auth)
  assert response.status_code == 409
  assert db.query(models.OwnerInputRequest).filter_by(chat_id=chat.id).count() == 0
  assert github.merges == []


def test_merge_card_is_not_made_while_an_agent_is_working_on_the_pull_request(client, chat, db, monkeypatch):
  auth = inputs.start_run(db, chat.id, f"merge-busy-{chat.id}")
  monkeypatch.setattr(routes, "_gh", StatusGitHub())
  respond_chat(db, scope=f"contribute-address:{NAME}#{NUMBER}", pending_question_id="question-1")
  body = {"action": "merge", "payload": {"repo": NAME, "number": NUMBER, "head_sha": SHA}}
  response = client.post("/api/github/pulls/status-approval", json=body, headers=auth)
  assert (response.status_code, response.json()["detail"]) == (409, "An agent is already working on this PR.")
  assert db.query(models.OwnerInputRequest).filter_by(chat_id=chat.id).count() == 0


NOTE = "@alice please approve this exact version."


def test_a_card_asked_in_the_older_long_wording_still_shows_what_it_sends():
  asked = {"platform_status": "b", "context": f"Pull request: {NAME}#1: A\nAsking: alice\nNote, exactly as posted: {NOTE}\nGitHub account: owner"}
  assert requests.shown_whole(asked)
  assert not requests.shown_whole({**asked, "context": f"Pull request: {NAME}#1: A\nVersion: abc\nGitHub account: owner"})
  assert not requests.shown_whole({"context": asked["context"]}), "an agent's own words are never the platform's"


@pytest.mark.parametrize("action, payload, prompt, own", [
  ("close", {}, "Close pull request: {pr}", []),
  ("draft", {}, None, []),
  ("ready", {"draft": True}, None, []),
  ("request-review", {"reviewers": ["alice"]}, None, ["Asking: alice"]),
  ("request-reviewers", {"reviewers": ["alice"]}, None, ["Asking: alice"]),
  ("ask-approval", {"people": ["alice", "bob"], "note": NOTE}, None,
   ["Asking: alice, bob", f"Note, exactly as posted: {NOTE}"]),
  ("merge", {"method": "squash"}, "Squash and merge {pr}", []),
  ("merge", {"queue": True}, "Add {pr} to the merge queue", []),
])
def test_a_card_says_the_title_the_size_and_only_what_the_action_itself_sends(
  client, chat, db, monkeypatch, action, payload, prompt, own,
):
  auth = inputs.start_run(db, chat.id, f"words-{chat.id}")
  github = StatusGitHub(draft=bool(payload.pop("draft", False)))
  github.pull |= {"title": "Trim silence", "changed_files": 3, "additions": 40, "deletions": 15}
  github.checks["isMergeQueueEnabled"] = bool(payload.pop("queue", False))
  monkeypatch.setattr(routes, "_gh", github)
  body = {"action": action, "payload": {"repo": NAME, "number": NUMBER, "head_sha": SHA, **payload}}

  card = db.get(models.OwnerInputRequest, ask(client, auth, body)).spec_json

  assert card["context"].split("\n") == ["Trim silence", *own]
  assert card["changes"] == {"files": 3, "added": 40, "removed": 15}
  assert requests.shown_whole(card) is bool(own)
  if prompt:
    assert card["prompt"] == prompt.format(pr=f"{NAME}#{NUMBER}")


def test_merge_card_refuses_a_changed_account_or_version_without_writing(client, chat, db, monkeypatch):
  auth = inputs.start_run(db, chat.id, f"merge-drift-{chat.id}")
  github = StatusGitHub()
  monkeypatch.setattr(routes, "_gh", github)
  body = {"action": "merge", "payload": {"repo": NAME, "number": NUMBER, "head_sha": SHA}}
  approval_id = ask(client, auth, body)
  owner_answer(db, approval_id)
  original = github.__call__

  def changed_account(cwd, *args, **kwargs):
    if args == ("api", "user"):
      return github._answer({"id": 999, "login": "another-user", "type": "User"})
    return original(cwd, *args, **kwargs)

  monkeypatch.setattr(routes, "_gh", changed_account)
  assert apply(client, auth, approval_id, body).status_code == 409
  monkeypatch.setattr(routes, "_gh", github)
  # The refused card is spent; a fresh one is refused when the version moved.
  approval_id = ask(client, auth, body)
  owner_answer(db, approval_id)
  github.pull["head"] = {"sha": "e" * 40}
  assert apply(client, auth, approval_id, body).status_code == 409
  assert github.merges == []


@pytest.mark.parametrize("change", ["default-method", "merge-queue"])
def test_merge_card_refuses_a_method_other_than_the_one_shown(client, chat, db, monkeypatch, change):
  auth = inputs.start_run(db, chat.id, f"merge-method-{chat.id}")
  github = StatusGitHub()
  monkeypatch.setattr(routes, "_gh", github)
  body = {"action": "merge", "payload": {"repo": NAME, "number": NUMBER, "head_sha": SHA}}
  approval_id = ask(client, auth, body)
  assert db.get(models.OwnerInputRequest, approval_id).spec_json["prompt"].startswith("Squash and merge ")
  owner_answer(db, approval_id)
  if change == "default-method":
    github.repo["allow_squash_merge"] = False
  else:
    github.checks["isMergeQueueEnabled"] = True
  assert apply(client, auth, approval_id, body).status_code == 409
  assert github.merges == [] and github.enqueues == []


# ---------------------------------------------------------------------------
# "Merge all": one card, several already-eligible pull requests, each still
# merged through the exact guarded single-merge path, presented once.
# ---------------------------------------------------------------------------

BATCH_URL = "/api/github/pulls/status-approval/batch-merge"


def ask_batch(client, auth, merges):
  return client.post(BATCH_URL, json={"merges": merges}, headers=auth)


def apply_batch(client, auth, approval_id, merges):
  return client.post(f"/api/github/pulls/status-approval/{approval_id}/apply-batch-merge",
                     json={"merges": merges}, headers=auth)


def merge_payloads(numbers, method="squash"):
  return [{"repo": NAME, "number": n, "head_sha": SHA, "method": method} for n in numbers]


def batch_seams(monkeypatch):
  """Per-PR control of the three live seams the batch endpoints call: the ask-time
  eligibility read (_merge_precheck), the apply-time transient recompute check
  (_merge_mergeability_pending) and the guarded single merge (merge_exact_pull).
  Keeps the batch orchestration — which PRs land on the card, which merge, when the
  one yes is spent — under test without re-faking all of GitHub for several PRs."""
  state, merged = {}, []
  default_reason = "GitHub has not cleared this pull request for a normal merge; check its rules or merge queue."

  def add(number, *, method="squash", title=None, changes=None, eligible=True,
          exclude_reason=default_reason, pending_at_ask=False, pending_at_apply=False,
          refuse=None, identity=None, identity_now="same"):
    ident = identity or {"repo": NAME, "pr_id": f"PR_{number}", "method": method, "actor_id": 42}
    state[number] = {"method": method, "title": title or f"PR {number}", "changes": changes,
                     "eligible": eligible, "exclude_reason": exclude_reason,
                     "pending_at_ask": pending_at_ask, "pending_at_apply": pending_at_apply,
                     "refuse": refuse, "identity": ident,
                     "identity_now": ident if identity_now == "same" else identity_now, "merged": False}
    return state[number]

  async def precheck(db, principal, body):
    st = state[body.number]
    if st["pending_at_ask"]:
      raise HTTPException(409, routes.reviews.MERGEABILITY_PENDING)
    if not st["eligible"]:
      raise HTTPException(409, st["exclude_reason"])
    pull = {"title": st["title"]}
    if st["changes"]:
      pull.update(changed_files=st["changes"]["files"], additions=st["changes"]["added"],
                  deletions=st["changes"]["removed"])
    return st["method"], st["identity"], pull

  async def pending(cwd, body):
    return bool(state[body.number]["pending_at_apply"])

  async def merge(gh, cwd, body, authorize, db, owner_id, *, pr_job, expected_identity=None, guard=None):
    authorize()
    st = state[body.number]
    if st["merged"]:
      raise HTTPException(409, "This pull request is already merged.")
    if expected_identity is not None and st["identity_now"] != expected_identity:
      raise HTTPException(409, "The repository, pull request, merge method or connected GitHub "
                               "account changed. Nothing was sent.")
    if st["refuse"]:
      raise HTTPException(409, st["refuse"])
    st["merged"] = True
    merged.append(body.number)
    return {"state": "merged", "merge_sha": "c" * 40, "method": body.method,
            "repo": body.repo, "number": body.number, "head_sha": body.head_sha}

  monkeypatch.setattr(routes, "_merge_precheck", precheck)
  monkeypatch.setattr(routes, "_merge_mergeability_pending", pending)
  monkeypatch.setattr(routes.direct_merge, "merge_exact_pull", merge)
  return state, add, merged


def states_by_number(response):
  return {row["number"]: row["state"] for row in response["results"]}


def test_batch_card_merges_a_single_eligible_pull_through_the_real_guarded_path(client, chat, db, monkeypatch):
  """The real wiring: live eligibility read, real merge_exact_pull with its
  DirectMergeAttempt, and the one owner yes spent once."""
  auth = inputs.start_run(db, chat.id, f"batch-real-{chat.id}")
  github = StatusGitHub()
  monkeypatch.setattr(routes, "_gh", github)
  merges = merge_payloads([NUMBER])
  asked = ask_batch(client, auth, merges)
  assert asked.status_code == 200, asked.text
  data = asked.json()
  approval_id = data["approval_id"]
  assert data["eligible"] == merges and data["excluded"] == []
  card = db.get(models.OwnerInputRequest, approval_id).spec_json
  assert card["prompt"] == "Merge 1 pull request"
  assert [row["pr"] for row in card["batch"]] == [f"{NAME}#{NUMBER}"]
  assert card["batch_merges"][0]["github_identity"] == {
    "repo": NAME, "pr_id": TARGET["pr_id"], "method": "squash", "actor_id": 42}
  assert apply_batch(client, auth, approval_id, merges).status_code == 403  # not answered yet
  owner_answer(db, approval_id)
  done = apply_batch(client, auth, approval_id, merges)
  assert done.status_code == 200, done.text
  assert done.json()["spent"] is True
  assert states_by_number(done.json()) == {NUMBER: "merged"}
  assert [merge["sha"] for merge in github.merges] == [SHA]
  # Re-apply after full success is a no-op: the yes is spent, nothing merges twice.
  assert apply_batch(client, auth, approval_id, merges).status_code == 409
  assert [merge["sha"] for merge in github.merges] == [SHA]


def test_batch_card_lists_only_eligible_pulls_and_reports_the_rest(client, chat, db, monkeypatch):
  auth = inputs.start_run(db, chat.id, f"batch-elig-{chat.id}")
  _state, add, _merged = batch_seams(monkeypatch)
  add(17, title="One", changes={"files": 3, "added": 40, "removed": 15})
  add(18, eligible=False, exclude_reason="This pull request is still a draft.")
  add(19, pending_at_ask=True)
  asked = ask_batch(client, auth, merge_payloads([17, 18, 19])).json()
  assert [pr["number"] for pr in asked["eligible"]] == [17]
  reasons = {entry["number"]: entry["reason"] for entry in asked["excluded"]}
  assert reasons == {18: "This pull request is still a draft.", 19: routes.reviews.MERGEABILITY_PENDING}
  card = db.get(models.OwnerInputRequest, asked["approval_id"]).spec_json
  assert [row["pr"] for row in card["batch"]] == [f"{NAME}#17"]
  assert card["batch"][0]["method"] == "Squash and merge"
  assert card["batch"][0]["changes"] == {"files": 3, "added": 40, "removed": 15}
  assert [entry["payload"]["number"] for entry in card["batch_merges"]] == [17]


def test_no_card_is_minted_when_no_pull_is_eligible(client, chat, db, monkeypatch):
  auth = inputs.start_run(db, chat.id, f"batch-none-{chat.id}")
  _state, add, _merged = batch_seams(monkeypatch)
  add(17, eligible=False, exclude_reason="This pull request is still a draft.")
  asked = ask_batch(client, auth, merge_payloads([17])).json()
  assert asked["state"] == "no_eligible_pulls"
  assert [entry["number"] for entry in asked["excluded"]] == [17]
  assert db.query(models.OwnerInputRequest).filter_by(chat_id=chat.id).count() == 0


def test_one_owner_yes_merges_all_eligible_pulls_once(client, chat, db, monkeypatch):
  auth = inputs.start_run(db, chat.id, f"batch-all-{chat.id}")
  _state, add, merged = batch_seams(monkeypatch)
  for number in (17, 18, 19):
    add(number)
  merges = merge_payloads([17, 18, 19])
  approval_id = ask_batch(client, auth, merges).json()["approval_id"]
  assert apply_batch(client, auth, approval_id, merges).status_code == 403  # not answered yet
  owner_answer(db, approval_id)
  done = apply_batch(client, auth, approval_id, merges)
  assert done.status_code == 200, done.text
  assert done.json()["spent"] is True
  assert states_by_number(done.json()) == {17: "merged", 18: "merged", 19: "merged"}
  assert sorted(merged) == [17, 18, 19]
  # Re-apply after full success merges nothing again.
  assert apply_batch(client, auth, approval_id, merges).status_code == 409
  assert sorted(merged) == [17, 18, 19]


def test_partial_failure_merges_the_rest_and_the_yes_reapplies_for_a_transient_pending(client, chat, db, monkeypatch):
  auth = inputs.start_run(db, chat.id, f"batch-partial-{chat.id}")
  state, add, merged = batch_seams(monkeypatch)
  add(17, refuse="GitHub still requires a review or has requested changes.")  # a hard refusal mid-batch
  add(18, pending_at_apply=True)  # only transiently recomputing
  add(19)  # merges
  merges = merge_payloads([17, 18, 19])
  approval_id = ask_batch(client, auth, merges).json()["approval_id"]
  owner_answer(db, approval_id)
  first = apply_batch(client, auth, approval_id, merges)
  assert first.status_code == 200, first.text
  assert states_by_number(first.json()) == {17: "refused", 18: "retry-pending", 19: "merged"}
  assert first.json()["spent"] is False          # a transient PR keeps the owner's yes
  assert merged == [19]
  assert db.get(models.OwnerInputRequest, approval_id).outcome_json is None
  # The transient settles; re-applying merges only the PR not yet merged.
  state[18]["pending_at_apply"] = False
  second = apply_batch(client, auth, approval_id, merges)
  assert second.status_code == 200, second.text
  second_states = states_by_number(second.json())
  assert second_states[18] == "merged" and second_states[17] == "refused"
  assert second_states[19] == "refused"          # already merged, so a no-op refusal
  assert second.json()["spent"] is True          # nothing transient now; the yes is spent
  assert sorted(merged) == [18, 19]
  assert db.get(models.OwnerInputRequest, approval_id).outcome_json == {"status_effect": "spent"}


def test_identity_drift_on_one_pull_refuses_only_that_one(client, chat, db, monkeypatch):
  auth = inputs.start_run(db, chat.id, f"batch-drift-{chat.id}")
  _state, add, merged = batch_seams(monkeypatch)
  add(17)
  add(18, identity_now={"repo": NAME, "pr_id": "PR_18", "method": "squash", "actor_id": 999})
  add(19)
  merges = merge_payloads([17, 18, 19])
  approval_id = ask_batch(client, auth, merges).json()["approval_id"]
  owner_answer(db, approval_id)
  done = apply_batch(client, auth, approval_id, merges)
  assert done.status_code == 200, done.text
  assert states_by_number(done.json()) == {17: "merged", 18: "refused", 19: "merged"}
  assert done.json()["spent"] is True
  assert sorted(merged) == [17, 19]


def test_apply_refuses_a_batch_other_than_the_one_approved(client, chat, db, monkeypatch):
  auth = inputs.start_run(db, chat.id, f"batch-bind-{chat.id}")
  _state, add, merged = batch_seams(monkeypatch)
  add(17)
  add(18)
  merges = merge_payloads([17, 18])
  approval_id = ask_batch(client, auth, merges).json()["approval_id"]
  owner_answer(db, approval_id)
  assert apply_batch(client, auth, approval_id, merge_payloads([17])).status_code == 403
  assert apply_batch(client, auth, approval_id, merge_payloads([17, 18], method="merge")).status_code == 403
  assert merged == []
  # The exact approved batch still applies.
  assert apply_batch(client, auth, approval_id, merges).status_code == 200
  assert sorted(merged) == [17, 18]
