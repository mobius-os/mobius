"""Exact owner-chat status approval: stored owner answer, one irreversible spend."""

import ast
import importlib
import inspect
import uuid
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi import HTTPException

from app import models, owner_input_requests as requests, owner_typed_messages, transcript_rows
from app.chat_writer import create_chat
from app.contribution_errors import ContributionSubmitError
from app.contribution_review_effects import NotDispatched, WriteWatch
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


def test_merge_card_says_when_tests_wait_for_a_person_and_still_offers_the_merge(client, chat, db, monkeypatch):
  auth = inputs.start_run(db, chat.id, f"merge-held-{chat.id}")
  github = StatusGitHub()
  github.held_runs = ["Tests", "Tests", "Image"]
  monkeypatch.setattr(routes, "_gh", github)
  body = {"action": "merge", "payload": {"repo": NAME, "number": NUMBER, "head_sha": SHA}}
  card = db.get(models.OwnerInputRequest, ask(client, auth, body)).spec_json
  assert "Tests not started: Someone must press Approve and run on GitHub for: Image, Tests." in card["context"]
  assert card["prompt"].startswith("Squash and merge ")


def test_merge_card_is_still_made_when_the_waiting_test_runs_cannot_be_read(client, chat, db, monkeypatch):
  auth = inputs.start_run(db, chat.id, f"merge-unread-{chat.id}")
  github = StatusGitHub()
  github.unreadable.add("held runs")
  monkeypatch.setattr(routes, "_gh", github)
  body = {"action": "merge", "payload": {"repo": NAME, "number": NUMBER, "head_sha": SHA}}
  card = db.get(models.OwnerInputRequest, ask(client, auth, body)).spec_json
  assert "Tests not started" not in card["context"]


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
  assert (response.status_code, response.json()["detail"]) == (
    409, "An agent is already working on this PR. Chat respond-7 holds it.")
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

  assert card["context"].split("\n") == ["“Trim silence”", *own]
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
  # Nothing was sent, so the card stands; it is still refused once the version moved.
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


def _merge_card(client, chat, db, monkeypatch, label):
  auth = inputs.start_run(db, chat.id, f"{label}-{chat.id}")
  github = StatusGitHub()
  monkeypatch.setattr(routes, "_gh", github)
  body = {"action": "merge", "payload": {"repo": NAME, "number": NUMBER, "head_sha": SHA, "method": "squash"}}
  approval_id = ask(client, auth, body)
  owner_answer(db, approval_id)
  return auth, github, body, approval_id


def _outcome(db, approval_id):
  db.expire_all()
  return db.get(models.OwnerInputRequest, approval_id).outcome_json


def test_a_busy_pull_request_leaves_the_merge_card_usable_once(client, chat, db, monkeypatch):
  auth, github, body, approval_id = _merge_card(client, chat, db, monkeypatch, "merge-busy")
  monkeypatch.setattr(routes, "_pr_job", lambda *a, **kw: {"kind": "review", "state": "running", "run_id": "stale"})
  busy = apply(client, auth, approval_id, body)
  assert busy.status_code == 409 and routes.APPROVAL_STANDS in busy.text
  assert github.merges == [] and _outcome(db, approval_id) is None
  monkeypatch.setattr(routes, "_pr_job", lambda *a, **kw: None)
  merged = apply(client, auth, approval_id, body)
  assert merged.status_code == 200 and merged.json()["state"] == "merged"
  assert apply(client, auth, approval_id, body).status_code == 409  # spent by the merge
  assert [merge["sha"] for merge in github.merges] == [SHA]


def test_a_failed_github_read_leaves_the_merge_card_usable(client, chat, db, monkeypatch):
  auth, github, body, approval_id = _merge_card(client, chat, db, monkeypatch, "merge-read")

  def down(cwd, *args, **kwargs):
    raise OSError("network is unreachable")

  monkeypatch.setattr(routes, "_gh", down)
  failed = apply(client, auth, approval_id, body)
  assert failed.status_code == 404 and routes.APPROVAL_STANDS in failed.text
  assert _outcome(db, approval_id) is None
  monkeypatch.setattr(routes, "_gh", github)
  assert apply(client, auth, approval_id, body).status_code == 200


def test_a_request_github_received_and_refused_spends_the_card(client, chat, db, monkeypatch):
  """The owner keeps the approval only for failures before anything is sent."""
  auth = inputs.start_run(db, chat.id, f"refused-{chat.id}")
  github = StatusGitHub()
  github.answers["close"] = ContributionSubmitError("gh: Validation Failed (HTTP 422)")
  monkeypatch.setattr(routes, "_gh", github)
  body = {"action": "close", "payload": {"repo": NAME, "number": NUMBER, "head_sha": SHA}}
  approval_id = ask(client, auth, body)
  owner_answer(db, approval_id)
  refused = apply(client, auth, approval_id, body)
  assert refused.status_code == 409 and routes.APPROVAL_STANDS not in refused.text
  assert [name for name, _sent in github.writes_seen] == ["close"]
  assert _outcome(db, approval_id) == {"status_effect": "spent"}
  assert apply(client, auth, approval_id, body).status_code == 409
  assert len(github.writes_seen) == 1


def test_a_failure_after_a_write_started_keeps_the_card_spent(status_harness, monkeypatch):
  client, _chat, db, auth, _calls = status_harness
  body = intent("close")
  approval_id = ask(client, auth, body)
  owner_answer(db, approval_id)
  monkeypatch.setattr(routes, "_gh", lambda *a, **kw: None)

  async def lost(gh, cwd, *args, **kwargs):
    gh(cwd, "api", "--method", "PATCH", "repos/acme/widgets/pulls/17")
    raise RuntimeError("lost after dispatch")

  monkeypatch.setattr(routes.pull_status, "change_pull_status", lost)
  with pytest.raises(RuntimeError):
    apply(client, auth, approval_id, body)
  assert _outcome(db, approval_id) == {"status_effect": "spent"}
  assert apply(client, auth, approval_id, body).status_code == 409


@pytest.mark.parametrize("args, read", [
  (("api", "repos/a/b/pulls/1"), True),
  (("api", "--method", "GET", "repos/a/b", "-f", "per_page=1"), True),
  (("api", "graphql", "-f", "query=query($id:ID!){node(id:$id){id}}", "-f", "id=1"), True),
  (("api", "graphql", "-f", "query=mutation($id:ID!){x(id:$id){id}}"), False),
  (("api", "graphql", "-F", "query=@file"), False),
  (("api", "graphql"), False),
  (("api", "--method", "PUT", "repos/a/b/pulls/1/merge"), False),
  (("api", "-XPATCH", "repos/a/b"), False),
  (("api", "--method=DELETE", "repos/a/b"), False),
  (("api", "repos/a/b/issues/1/comments", "-f", "body=hi"), False),
  (("api", "repos/a/b/issues/1/comments", "--input", "-"), False),
  (("pr", "merge", "1"), False),
  (("api", "-X", "GET", "-X", "POST", "repos/a/b"), False),
  (("api", "graphql", "-f", "query=query{viewer{login}}", "--input", "-"), False),
  (("api", "graphql", "-f", "query=query{viewer{login}}", "--input=body.json"), False),
  (("api", "graphql", "-f", "query=query{viewer{login}}", "-fquery=mutation{x(id:1){id}}"), False),
  (("api", "graphql", "-f", "query=query{viewer{login}}", "--raw-field=query=mutation{x(id:1){id}}"), False),
  (("api", "graphql", "--field=query=query{viewer{login}}"), False),
  (("api", "graphql", "-Fquery=@file"), False),
  (("api", "-iXPOST", "repos/a/b"), False),
  (("api", "-iX", "POST", "repos/a/b"), False),
  (("api", "repos/a/b/issues/1/comments", "-if", "body=hi"), False),
  (("api", "repos/a/b/issues/1/comments", "-iF", "body=hi"), False),
  (("api", "repos/a/b", "repos/c/d"), False),
  (("api", "graphql", "--method", "GET", "-f", "query=query{viewer{login}}"), False),
  (("api", "--method"), False),
])
def test_only_a_recognised_read_leaves_the_watch_unsent(args, read):
  sent = []
  watch = WriteWatch(lambda cwd, *a, **kw: sent.append(a))
  watch(None, *args)
  assert sent == [args] and watch.close_unsent() is read


@pytest.mark.parametrize("module", ["contribution_direct_merge", "contribution_pull_status",
                                    "contribution_review_merge_actions", "contribution_pr_facts",
                                    "contribution_review_public", "contribution_review_runs",
                                    "contribution_pr_machine", "contribution_same_work", "settled"])
def test_a_chat_approved_action_reaches_github_only_through_the_runner_it_is_handed(module):
  """The hand-back reads the watch over that runner, so no action module may reach GitHub another way."""
  tree = ast.parse(inspect.getsource(importlib.import_module(f"app.{module}")))
  imported = {alias.name for node in ast.walk(tree) if isinstance(node, (ast.Import, ast.ImportFrom))
              for alias in node.names} | {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
  attributes = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
  processes = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)
               and isinstance(node.value, ast.Name) and node.value.id in ("subprocess", "asyncio")}
  assert "_gh" not in imported | attributes
  assert not {"app.github_contribution_git", "github_contribution_git"} & imported
  assert not {"run", "Popen", "check_output", "check_call", "call", "create_subprocess_exec",
              "create_subprocess_shell"} & processes


def test_a_closed_watch_never_sends_a_late_write():
  sent = []
  watch = WriteWatch(lambda cwd, *a, **kw: sent.append(a))
  assert watch.close_unsent() is True
  with pytest.raises(NotDispatched):
    watch(None, "api", "--method", "PUT", "repos/a/b/pulls/1/merge")
  watch(None, "api", "user")
  assert sent == [("api", "user")]


@pytest.mark.parametrize("action", ["close", "ready"])
def test_a_status_action_refused_before_its_write_leaves_the_card_usable(client, chat, db, monkeypatch, action):
  auth = inputs.start_run(db, chat.id, f"status-busy-{action}-{chat.id}")
  github = StatusGitHub(draft=action == "ready")
  monkeypatch.setattr(routes, "_gh", github)
  body = {"action": action, "payload": {"repo": NAME, "number": NUMBER, "head_sha": SHA}}
  approval_id = ask(client, auth, body)
  owner_answer(db, approval_id)
  monkeypatch.setattr(routes, "_pr_job", lambda *a, **kw: {"kind": "review", "state": "running", "run_id": "stale"})
  busy = apply(client, auth, approval_id, body)
  assert busy.status_code == 409 and routes.APPROVAL_STANDS in busy.text
  assert github.writes_seen == [] and _outcome(db, approval_id) is None


def test_an_unexpected_failure_before_the_merge_is_a_503_that_keeps_the_card(client, chat, db, monkeypatch):
  auth, github, body, approval_id = _merge_card(client, chat, db, monkeypatch, "merge-crash")
  real = routes.direct_merge.merge_exact_pull

  async def crashes(*_args, **_kwargs):
    raise RuntimeError("a bug before the write")

  monkeypatch.setattr(routes.direct_merge, "merge_exact_pull", crashes)
  failed = apply(client, auth, approval_id, body)
  assert failed.status_code == 503 and routes.APPROVAL_STANDS in failed.text
  assert github.merges == [] and _outcome(db, approval_id) is None
  monkeypatch.setattr(routes.direct_merge, "merge_exact_pull", real)
  assert apply(client, auth, approval_id, body).status_code == 200
  assert [merge["sha"] for merge in github.merges] == [SHA]


def test_an_approval_given_in_the_owners_message_is_handed_back_too(status_harness, monkeypatch):
  """Nothing sent: the cited message's approval stays usable, and the next apply proves the message again."""
  client, chat, db, auth, calls = status_harness
  message = {"role": "user", "content": "Close it.", "ts": 5, "cid": "close-it"}
  owner_typed_messages.stamp(chat.id, message, db.query(models.Owner).one().id)
  transcript_rows.append(db, chat.id, message)
  db.commit()
  body = intent("close")
  approval_id = ask(client, auth, {**body, "owner_message": {"chat_id": chat.id, "cid": "close-it"}})
  assert db.get(models.OwnerInputRequest, approval_id).answered_by == requests.OWNER_MESSAGE_ANSWER
  real = routes.pull_status.change_pull_status

  async def refuses(_gh, _cwd, _name, _body, authorize, *_args, **_kwargs):
    authorize()
    raise HTTPException(409, "Busy for now.")

  monkeypatch.setattr(routes.pull_status, "change_pull_status", refuses)
  refused = apply(client, auth, approval_id, body)
  assert refused.status_code == 409 and routes.APPROVAL_STANDS in refused.text
  assert calls == [] and _outcome(db, approval_id) is None
  monkeypatch.setattr(routes.pull_status, "change_pull_status", real)
  done = apply(client, auth, approval_id, body)
  assert done.status_code == 200 and done.json()["owner_message"]["cid"] == "close-it"
  assert calls == [("close", body["payload"])]


def test_a_502_from_the_action_is_believed_and_keeps_the_card_spent(status_harness, monkeypatch):
  """A 502 is the action's own word that its write may have landed, even when the watch saw none."""
  client, _chat, db, auth, calls = status_harness
  body = intent("close")
  approval_id = ask(client, auth, body)
  owner_answer(db, approval_id)

  async def unconfirmed(_gh, _cwd, _name, _body, authorize, *_args, **_kwargs):
    authorize()
    raise HTTPException(502, "GitHub did not confirm the change.")

  monkeypatch.setattr(routes.pull_status, "change_pull_status", unconfirmed)
  failed = apply(client, auth, approval_id, body)
  assert failed.status_code == 502 and routes.APPROVAL_STANDS not in failed.text
  assert _outcome(db, approval_id) == {"status_effect": "spent"}
  assert apply(client, auth, approval_id, body).status_code == 409


def test_a_structured_refusal_before_any_write_says_the_card_is_unspent(status_harness, monkeypatch):
  client, _chat, db, auth, calls = status_harness
  body = intent("close")
  approval_id = ask(client, auth, body)
  owner_answer(db, approval_id)

  async def refuses(_gh, _cwd, _name, _body, authorize, *_args, **_kwargs):
    authorize()
    raise HTTPException(409, {"message": "Busy for now.", "code": "busy"})

  monkeypatch.setattr(routes.pull_status, "change_pull_status", refuses)
  refused = apply(client, auth, approval_id, body)
  assert refused.status_code == 409
  assert refused.json()["detail"] == {"message": "Busy for now.", "code": "busy", "approval": "unspent"}
  assert calls == [] and _outcome(db, approval_id) is None


def test_an_approval_withdrawn_during_the_action_is_not_handed_back(client, chat, db, monkeypatch):
  """A released claim ends the approval, so its refusal never tells the agent to apply it again."""
  auth, github, body, approval_id = _merge_card(client, chat, db, monkeypatch, "merge-withdrawn")

  async def releases_then_refuses(gh, cwd, body, authorize, *args, **kwargs):
    claims = db.query(models.AgentWorkClaim).filter_by(owner_chat_id=chat.id, released_at=None)
    claims.update({"released_at": db.get(models.OwnerInputRequest, approval_id).created_at})
    db.commit()
    authorize()

  monkeypatch.setattr(routes.direct_merge, "merge_exact_pull", releases_then_refuses)
  refused = apply(client, auth, approval_id, body)
  assert refused.status_code == 409 and routes.APPROVAL_STANDS not in refused.text
  assert _outcome(db, approval_id) == {"status_effect": "spent"}


# -- A conversation an app created -------------------------------------------------

@pytest.fixture
def app_chat(client, chat, db, monkeypatch):
  """A conversation an app created, with its live agent and a mocked GitHub."""
  app = models.App(slug="weekly", source_dir="/tmp/mobius-tests/weekly", name="Weekly", description="",
                   jsx_source="export default () => null")
  db.add(app)
  db.flush()
  db.get(models.Chat, chat.id).created_by_app_id = app.id
  db.commit()
  github = StatusGitHub()
  monkeypatch.setattr(routes, "_gh", github)
  body = {"action": "merge", "payload": {"repo": NAME, "number": NUMBER, "head_sha": SHA, "method": "squash"}}
  return inputs.start_run(db, chat.id, f"app-chat-{chat.id}"), github, body


@pytest.mark.asyncio
async def test_an_app_created_chat_merges_once_on_a_tick_in_the_owners_own_shell(
    app_chat, client, chat, db, auth, monkeypatch, no_wake):
  agent, github, body = app_chat
  approval_id = ask(client, agent, body)
  key = db.get(models.OwnerInputRequest, approval_id).key
  await inputs.complete_turn(chat.id, monkeypatch, f"app-chat-{chat.id}")
  answered = inputs.answer(client, auth, chat.id, inputs.item(key, selected=["0"]))
  assert answered.status_code == 202, answered.text
  assert inputs.start_turn(chat.id, "apply-merge")
  resumed = inputs.agent_auth(db, chat.id, "apply-merge")
  merged = apply(client, resumed, approval_id, body)
  assert merged.status_code == 200, merged.text
  assert apply(client, resumed, approval_id, body).status_code == 409
  assert [merge["sha"] for merge in github.merges] == [SHA]


@pytest_asyncio.fixture
async def framed_card(client, owner_token, db, monkeypatch, no_wake):
  """An open merge card in a chat its app shows in its own frame."""
  from tests.test_chat_embed_capability import _embed_headers, _session
  app_id, _, chat_id, _, framed = _session(client, owner_token)
  github = StatusGitHub()
  monkeypatch.setattr(routes, "_gh", github)
  body = {"action": "merge", "payload": {"repo": NAME, "number": NUMBER, "head_sha": SHA, "method": "squash"}}
  approval_id = ask(client, inputs.start_run(db, chat_id, "framed"), body)
  await inputs.complete_turn(chat_id, monkeypatch, "framed")
  return SimpleNamespace(app_id=app_id, chat_id=chat_id, frame=_embed_headers(framed), github=github, body=body,
                         approval_id=approval_id, key=db.get(models.OwnerInputRequest, approval_id).key)


@pytest.mark.asyncio
async def test_a_yes_in_the_apps_own_frame_never_merges_even_once_the_app_is_erased(client, auth, db, framed_card):
  card = framed_card
  refused = inputs.answer(client, card.frame, card.chat_id, inputs.item(card.key, selected=["0"]))
  assert (refused.status_code, refused.json()["detail"]["code"]) == (403, "owner_session_required")
  db.expire_all()
  row = db.get(models.OwnerInputRequest, card.approval_id)
  assert (row.status, row.answer_json) == ("open", None)

  assert client.delete(f"/api/apps/{card.app_id}", headers=auth).status_code == 204
  assert client.delete(f"/api/apps/{card.app_id}/permanent", headers=auth).status_code == 204
  db.expire_all()
  assert db.get(models.Chat, card.chat_id).created_by_app_id is None
  assert inputs.start_turn(card.chat_id, "after-erase")
  agent = inputs.agent_auth(db, card.chat_id, "after-erase")
  assert apply(client, agent, card.approval_id, card.body).status_code == 403
  assert card.github.merges == []


@pytest.mark.asyncio
async def test_the_apps_own_frame_can_still_decline_a_merge(client, db, framed_card):
  card = framed_card
  declined = inputs.answer(client, card.frame, card.chat_id, inputs.item(card.key, selected=["1"]))
  assert declined.status_code == 202, declined.text
  db.expire_all()
  row = db.get(models.OwnerInputRequest, card.approval_id)
  assert (row.status, row.answer_json) == ("answered", {"selected": ["1"]})


def test_an_app_created_chat_merges_on_a_message_the_owner_typed_and_on_no_other(app_chat, client, chat, db, monkeypatch):
  from tests.test_owner_message_approval import say
  agent, github, body = app_chat

  async def met(*_args, **_kwargs):
    return None, {}

  monkeypatch.setattr(routes, "_cited_conditions", met)
  monkeypatch.setattr(routes, "_cited_merge_guard", lambda *_args: None)
  owner_id = db.query(models.Owner).first().id
  say(db, chat.id, owner_id, cid="embedded", typed=False)
  say(db, chat.id, owner_id, cid="typed")

  def cite(cid):
    return client.post("/api/github/pulls/status-approval", headers=agent,
                       json={**body, "owner_message": {"chat_id": chat.id, "cid": cid}})

  assert cite("embedded").status_code == 403
  asked = cite("typed")
  assert asked.status_code == 200, asked.text
  assert apply(client, agent, asked.json()["approval_id"], body).status_code == 200
  assert [merge["sha"] for merge in github.merges] == [SHA]


@pytest.mark.parametrize("action,reviewer", [("request-review", "bob"), ("request-reviewers", "sam")])
def test_an_app_created_chat_asks_for_a_review_on_a_message_the_owner_typed_and_on_no_other(
    app_chat, client, chat, db, action, reviewer):
  from tests.test_owner_message_approval import say
  agent, github, _ = app_chat
  if action == "request-reviewers":  # asks again someone who reviewed an earlier version
    github.reviews = [{**APPROVAL, "commit": {"oid": OLDER}}]
  body = {"action": action, "payload": {"repo": NAME, "number": NUMBER, "head_sha": SHA, "reviewers": [reviewer]}}
  owner_id = db.query(models.Owner).first().id
  say(db, chat.id, owner_id, cid="embedded", typed=False)
  say(db, chat.id, owner_id, cid="typed")

  def cite(cid):
    return client.post("/api/github/pulls/status-approval", headers=agent,
                       json={**body, "owner_message": {"chat_id": chat.id, "cid": cid}})

  assert cite("embedded").status_code == 403
  assert github.writes_seen == []
  asked = cite("typed")
  assert asked.status_code == 200, asked.text
  sent = apply(client, agent, asked.json()["approval_id"], body)
  assert sent.status_code == 200, sent.text
  assert len(github.writes_seen) == 1


@pytest.mark.parametrize("action", ["close", "ready", "draft"])
def test_an_app_created_chat_cannot_change_a_pull_requests_status(app_chat, client, db, action):
  agent, github, body = app_chat
  body = {"action": action, "payload": {"repo": NAME, "number": NUMBER, "head_sha": SHA}}
  refused = client.post("/api/github/pulls/status-approval", json=body, headers=agent)
  assert (refused.status_code, refused.json()["detail"]) == (403, routes.APP_CHAT_REFUSED)
  assert github.writes_seen == []
  assert db.query(models.OwnerInputRequest).count() == 0
