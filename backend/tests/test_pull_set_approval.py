"""The set card: one owner tick for several of their own pull requests.

The owner ticks one platform-written card; this conversation's agent may then,
for the ticked pull requests only, ask for reviews, push reviewed fixes and
merge each once its review and checks pass. Every step is still one exact
status approval, saved already answered by the card and spent once; a merge
adds its own conditions; a push is checked before anything is sent. GitHub
is fake here; storage, the owner's answer path and HTTP auth stay real.
"""
import asyncio
import copy
import hashlib
import json
import threading
import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import event

from app import contribution_review_runs as reviews, contribution_same_work as same_work
from app import models, owner_input_requests as requests
from app import pull_set_approval as cards
from app.chat_writer import create_chat
from app.database import SessionLocal
from app.deps import Principal, get_chat_view_principal_with_guests
from app.routes import chats_stream
from app.routes import contribution_owner_grants as sheets
from app.routes import contribution_reviews as routes
from app.routes import github as github_routes
from tests import owner_input_fixtures as inputs
from tests.owner_input_fixtures import no_wake  # noqa: F401
from tests.publication_confirmation import post_confirmed
from tests.test_github_routes import (
  _allow_synthetic_source_provenance, _app_token, _attempt_paths_exist, _forbid_publication_work,
  _prepared_existing_pr_update, _prepared_standalone_pr, _record_bytes, _reviewed_live_target, _rewrite_record,
  _write_token,
)

SHA, NEW = "a" * 40, "c" * 40
BASE = "b" * 40
REPO = "acme/widgets"
GREEN = {"headRefOid": SHA, "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": "SUCCESS"}}}]}}


def checks(state, head=SHA):
  return {"headRefOid": head, "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": state}}}]}}


class FakeGitHub:
  """The connected account, pull requests and reviews as GitHub would answer."""

  def __init__(self):
    self.user = {"id": 42, "login": "owner"}
    self.pulls = {}
    self.opinions = []
    self.checks = GREEN
    self.merges = []
    self.steps = []
    self.merge_queue = False
    self.queued = set()
    self.state_reads = 0
    self.base = BASE
    self.work = {}  # commit -> the lines it changes against the base; an unlisted one cannot be read
    for number, title in ((17, "Fix the widget"), (18, "Speed up search"), (19, "Tidy the docs")):
      self.add(number, title)

  def add(self, number, title="A change", *, author=42, repo=REPO):
    self.pulls[(repo, number)] = {
      "title": title, "user": {"id": author, "login": "owner" if author == 42 else "someone"},
      "state": "open", "merged": False, "head": {"sha": SHA}, "node_id": f"PR_{number}",
      "base": {"repo": {"full_name": repo}}, "changed_files": 3, "additions": 20, "deletions": 4}

  def read(self, endpoint):
    if endpoint == "user":
      return dict(self.user)
    owner, name, _pulls, number = endpoint.split("/")[1:5]
    pull = self.pulls.get((f"{owner}/{name}", int(number)))
    if pull is None:
      raise HTTPException(404, "not found")
    return copy.deepcopy(pull)

  def states(self, pulls):
    self.state_reads += 1
    found = {}
    for row_id, (repo, number) in pulls.items():
      pull = next(p for (r, n), p in self.pulls.items() if (r.lower(), n) == (repo, number))
      found[row_id] = ("merged" if pull["merged"] else "closed" if pull["state"] == "closed"
                       else "queued" if number in self.queued else "open")
    return found

  def facts(self, _gh, _cwd, body, action):
    pull = self.read(f"repos/{body.repo}/pulls/{body.number}")
    if pull["head"]["sha"] != body.head_sha:
      raise HTTPException(409, "changed")
    return {"actor_id": self.user["id"], "author_id": pull["user"]["id"], "base_sha": self.base,
            "checks": self.checks if action == "merge" else None}

  def compare(self, _gh, _cwd, _repo, base_sha, commit):
    if base_sha != self.base or commit not in self.work:
      return None
    return {"files": [{"filename": "a.py", "status": "modified", "additions": 1, "deletions": 0,
                       "patch": self.work[commit]}]}

  def approve(self, by="reviewer", commit=SHA, state="APPROVED", writer=True):
    self.opinions.append({"by": by, "state": state, "commit": commit, "writer": writer})


@pytest.fixture
def github(monkeypatch, client, chat, db):
  gh = FakeGitHub()
  monkeypatch.setattr(cards, "_read", gh.read)
  gh.real_states = cards._states_now
  monkeypatch.setattr(cards, "_states_now", gh.states)
  monkeypatch.setattr(cards, "review_opinions", lambda *_a: [dict(o) for o in gh.opinions])
  monkeypatch.setattr(routes, "_read_cited_facts", gh.facts)
  monkeypatch.setattr(same_work, "_compare", gh.compare)
  real_run_evidence = routes._run_evidence
  monkeypatch.setattr(routes, "_run_evidence", lambda *_a: None)

  async def sheet(_db, _principal, action, body):
    return {"headline": f"{action} {body.repo}#{body.number}", "context": f"What {action} does",
            "changes": None, "identity": {"repo": body.repo, "actor_id": gh.user["id"]}}

  async def step(_gh, _cwd, name, body, authorize, pr_job, *, expected_identity=None):
    authorize()
    gh.steps.append((name, body.number))
    return {"state": name, "repo": body.repo, "number": body.number, "head_sha": body.head_sha}

  async def merge(_gh, _cwd, body, authorize, _db, _owner, *, pr_job, expected_identity=None, guard=None):
    authorize()
    pull = gh.read(f"repos/{body.repo}/pulls/{body.number}")
    if guard is not None:
      checked = guard({"base_sha": gh.base}, pull, gh.checks)
      if asyncio.iscoroutine(checked):
        await checked
    authorize()
    gh.merges.append((body.number, body.head_sha))
    if gh.merge_queue:
      gh.queued.add(body.number)
      return {"state": "queued", "repo": body.repo, "number": body.number, "head_sha": body.head_sha}
    gh.pulls[(body.repo, body.number)]["merged"] = True
    return {"state": "merged", "repo": body.repo, "number": body.number, "head_sha": body.head_sha}

  monkeypatch.setattr(routes, "_chat_action_sheet", sheet)
  monkeypatch.setattr(routes.pull_status, "change_pull_status", step)
  monkeypatch.setattr(routes.direct_merge, "merge_exact_pull", merge)
  auth = inputs.start_run(db, chat.id, f"set-{chat.id}")
  return SimpleNamespace(gh=gh, client=client, chat=chat, db=db, auth=auth,
                         real_run_evidence=real_run_evidence)


def ask_card(env, *pulls, status=200):
  body = {"pulls": [p if isinstance(p, dict) else {"repo": REPO, "number": p} for p in pulls]}
  response = env.client.post("/api/github/pulls/set-approval", json=body, headers=env.auth)
  assert response.status_code == status, response.text
  return response.json().get("card_id") if status == 200 else response.json()["detail"]


def shown(db, card_id):
  row = db.get(models.OwnerInputRequest, card_id, populate_existing=True)
  row.shown_revision = row.revision
  db.commit()
  return row


def answer(env, card_id, rows=None, *, choice=cards.APPROVE, owner_session=True, owner=True, guest=False):
  """Stage the owner's answer as the chat writer does, and commit it."""
  row = shown(env.db, card_id)
  item = {"request_id": card_id, "revision": row.revision, "selected": [choice],
          **({"rows": rows} if rows is not None else {})}
  try:
    requests.stage_owner_answers(env.db, env.chat, [item], owner=owner, guest=guest, owner_session=owner_session)
  except Exception:
    env.db.rollback()
    raise
  env.db.commit()
  return env.db.get(models.OwnerInputRequest, card_id, populate_existing=True)


def approved(env, *numbers, ticked=None):
  card_id = ask_card(env, *numbers)
  row = env.db.get(models.OwnerInputRequest, card_id)
  ids = [r["id"] for r in row.spec_json["pull_set"]["rows"]]
  answer(env, card_id, ids if ticked is None else [ids[i] for i in ticked])
  return card_id


def step(env, action, number, card_id, *, head=SHA, auth=None, extra=None):
  """Ask a step under the card and apply it; the apply's response, or the ask's refusal."""
  payload = {"repo": REPO, "number": number, "head_sha": head, **(extra or {})}
  body = {"action": action, "payload": payload, "set_card": card_id}
  asked = env.client.post("/api/github/pulls/status-approval", json=body, headers=auth or env.auth)
  if asked.status_code != 200:
    return asked
  assert asked.json()["state"] == "approved_by_set_card", asked.text
  return env.client.post(f"/api/github/pulls/status-approval/{asked.json()['approval_id']}/apply",
                         json=body, headers=auth or env.auth)


def detail(response):
  return response.json()["detail"]


# ---- Asking -----------------------------------------------------------------------

def test_the_card_lists_each_own_open_pull_request_with_its_changes(github):
  card_id = ask_card(github, 17, 18)
  row = github.db.get(models.OwnerInputRequest, card_id)
  assert row.status == "open" and row.key.startswith(cards.KEY_PREFIX)
  assert row.spec_json["prompt"] == cards.PROMPT
  assert row.spec_json["pull_set"]["actor_id"] == "42"
  assert [(r["id"], r["number"], r["title"]) for r in row.spec_json["pull_set"]["rows"]] == [
    ("p1", 17, "Fix the widget"), ("p2", 18, "Speed up search")]
  fields = cards.entry_fields(row)["pull_set"]["rows"]
  assert fields[0]["changes"] == {"files": 3, "added": 20, "removed": 4}
  # Asking the same set again is the same card.
  assert ask_card(github, 17, 18) == card_id


def test_someone_elses_or_a_closed_pull_request_is_refused_at_ask_naming_it(github):
  github.gh.add(30, author=7)
  assert "acme/widgets#30 is not your pull request" in ask_card(github, 17, 30, status=403)
  github.gh.pulls[(REPO, 18)]["state"] = "closed"
  assert "acme/widgets#18 is closed" in ask_card(github, 17, 18, status=409)
  github.gh.pulls[(REPO, 19)]["merged"] = True
  assert "acme/widgets#19 is already merged" in ask_card(github, 19, status=409)
  assert github.db.query(models.OwnerInputRequest).count() == 0


def test_a_conversation_an_app_created_has_no_set_card(github, client, owner_token):
  """An app can show that conversation in its own frame, and a set card has no proof there of the owner's hand."""
  app_id, _token = _app_token(client, owner_token)
  card_id = approved(github, 17)
  github.db.query(models.Chat).filter_by(id=github.chat.id).update({"created_by_app_id": app_id})
  github.db.commit()
  assert ask_card(github, 18, status=403) == routes.APP_CHAT_REFUSED
  assert step(github, "request-review", 17, card_id, extra={"reviewers": ["sam"]}).status_code == 403


def test_a_helper_cannot_ask_for_a_set_card(github, monkeypatch):
  monkeypatch.setattr(routes, "_chat_status_actor", lambda *_a: (_ for _ in ()).throw(HTTPException(403, "no")))
  ask_card(github, 17, status=403)


def test_an_agent_cannot_make_or_answer_a_set_card_through_owner_input(github):
  for spec in ({"kind": "approval", "prompt": "Merge all?", "work_key": "x", "options": [
      {"label": "Yes"}, {"label": "No"}], "pull_set": {"actor_id": "42", "rows": []}},):
    with pytest.raises(ValueError):
      requests.normalize_spec(spec)
  response = inputs.edit(github.client, github.chat.id, github.auth, op="add", kind="approval",
                         key="pull-set-forged", prompt="Merge all?", work_key="pull-set:x",
                         options=[{"label": "Yes"}, {"label": "No"}])
  assert response.status_code == 403, response.text
  card_id = ask_card(github, 17)
  key = github.db.get(models.OwnerInputRequest, card_id).key
  for op in ("update", "resolve"):
    response = inputs.edit(github.client, github.chat.id, github.auth, op=op, key=key,
                           prompt="Merge anything", reason="agent", answer="yes", source="found")
    assert response.status_code == 403, response.text


# ---- The owner's answer -----------------------------------------------------------

def test_approve_stores_exactly_the_ticked_rows_and_reports_them(github):
  card_id = ask_card(github, 17, 18)
  row = shown(github.db, card_id)
  reports = requests.stage_owner_answers(github.db, github.chat, [
    {"request_id": card_id, "revision": row.revision, "selected": ["0"], "rows": ["p2"]}],
    owner=True, owner_session=True)
  github.db.commit()
  row = github.db.get(models.OwnerInputRequest, card_id, populate_existing=True)
  assert row.answer_json == {"selected": ["0"], "rows": ["p2"]} and row.status == "answered"
  assert reports[0]["ticked"] == [f"{REPO}#18"] and reports[0]["set_card"] == card_id
  assert f"Set card id (set_card): {card_id}" in requests.answers_message(reports, owner=True)


@pytest.mark.parametrize("rows", [None, [], ["p9"], ["p1", "p1"], [1]])
def test_approve_without_rows_or_with_rows_not_on_the_card_is_refused(github, rows):
  card_id = ask_card(github, 17, 18)
  with pytest.raises(requests.AnswerInvalid):
    answer(github, card_id, rows)
  assert github.db.get(models.OwnerInputRequest, card_id, populate_existing=True).status == "open"


@pytest.mark.parametrize("who", ["guest", "participant", "embed"])
def test_only_the_owners_own_session_answers_a_set_card(github, who):
  card_id = ask_card(github, 17)
  kwargs = {"guest": dict(owner=True, guest=True, owner_session=False),
            "participant": dict(owner=False, owner_session=False),
            "embed": dict(owner=True, owner_session=False)}[who]
  with pytest.raises(requests.AnswerInvalid):
    answer(github, card_id, ["p1"], **kwargs)
  assert github.db.get(models.OwnerInputRequest, card_id, populate_existing=True).status == "open"


def test_the_answer_route_lets_the_owner_session_and_refuses_an_embedded_frame(github, auth, no_wake,
                                                                                       monkeypatch):
  card_id = ask_card(github, 17)
  row = shown(github.db, card_id)
  item = {"request_id": card_id, "revision": row.revision, "selected": ["0"], "rows": ["p1"]}
  # This test isolates the route's owner-session rule; exact-chat embed access is covered elsewhere.
  monkeypatch.setattr(chats_stream, "get_active_chat_for_principal",
                      lambda db, chat_id, _principal, **_kw: chats_stream.get_active_chat_or_404(db, chat_id))
  owner = github.db.query(models.Owner).first()
  # A guest's own session is refused by the same rule (is_owner_typed_principal; the stage tests above).
  for principal in (
      Principal(owner=owner, app_id=1, scope="chat_embed", chat_id=github.chat.id, embed_role="owner",
                operations=frozenset({"chat:send"})),):
    github.client.app.dependency_overrides[get_chat_view_principal_with_guests] = lambda principal=principal: principal
    try:
      response = inputs.answer(github.client, auth, github.chat.id, item)
    finally:
      github.client.app.dependency_overrides.pop(get_chat_view_principal_with_guests, None)
    assert response.status_code == 409 and "own session" in response.text, response.text
    assert github.db.get(models.OwnerInputRequest, card_id, populate_existing=True).status == "open"
  response = inputs.answer(github.client, auth, github.chat.id, item)
  assert response.status_code == 202, response.text
  row = github.db.get(models.OwnerInputRequest, card_id, populate_existing=True)
  assert row.status == "answered" and row.answer_json["rows"] == ["p1"]


def test_typed_text_never_approves_a_set_card(github):
  card_id = ask_card(github, 17)
  row = shown(github.db, card_id)
  requests.stage_owner_answers(github.db, github.chat, [
    {"request_id": card_id, "revision": row.revision, "text": "yes merge them all"}],
    owner=True, owner_session=True)
  github.db.commit()
  assert github.db.get(models.OwnerInputRequest, card_id, populate_existing=True).status == "open"
  assert detail(step(github, "merge", 17, card_id)) == cards.ENDED["open"]
  # Nor may the agent settle it by those words: they name no pull requests.
  with pytest.raises(requests.RequestError, match="own tick"):
    requests.settle_by_typed_words(github.db, row, option="Approve these pull requests",
                                   cited={"revision": row.revision}, unchanged_since=row.updated_at)


def test_not_now_allows_nothing(github):
  card_id = ask_card(github, 17)
  answer(github, card_id, choice=cards.NOT_NOW)
  assert detail(step(github, "request-review", 17, card_id, extra={"reviewers": ["sam"]})) == cards.ENDED["declined"]
  assert github.gh.steps == []


# ---- Which steps a live card covers -------------------------------------------------

def test_ticked_pull_requests_get_review_requests_and_merges_without_another_ask(github):
  card_id = approved(github, 17, 18)
  github.gh.approve()
  assert step(github, "request-review", 17, card_id, extra={"reviewers": ["sam"]}).status_code == 200
  assert step(github, "request-reviewers", 18, card_id, extra={"reviewers": ["sam"]}).status_code == 200
  response = step(github, "merge", 17, card_id)
  assert response.status_code == 200, response.text
  assert github.gh.steps == [("request-review", 17), ("request-reviewers", 18)]
  assert github.gh.merges == [(17, SHA)]
  card = github.db.get(models.OwnerInputRequest, card_id, populate_existing=True)
  assert card.status == "answered" and cards.ended(card) is None  # the card itself is never spent
  assert cards.view(card)["rows"][0]["state"] == "merged"
  # Each step is its own one-use approval naming the card.
  spent = github.db.query(models.OwnerInputRequest).filter(
    models.OwnerInputRequest.key.like("pr-status-%")).all()
  assert len(spent) == 3 and all(r.answer_json["set_card"]["id"] == card_id for r in spent)
  assert all(r.outcome_json == {"status_effect": "spent"} for r in spent)


def test_an_unticked_pull_request_is_refused(github):
  card_id = approved(github, 17, 18, ticked=[0])
  response = step(github, "request-review", 18, card_id, extra={"reviewers": ["sam"]})
  assert response.status_code == 403 and "left acme/widgets#18 out" in detail(response)
  response = step(github, "merge", 19, card_id)
  assert response.status_code == 403 and "not on this set card" in detail(response)
  assert github.gh.steps == [] and github.gh.merges == []


@pytest.mark.parametrize("action", ["close", "draft", "ready", "ask-approval"])
def test_actions_a_set_card_never_covers_are_refused(github, action):
  card_id = approved(github, 17)
  extra = {"people": ["sam"], "note": "@sam please approve."} if action == "ask-approval" else {}
  response = step(github, action, 17, card_id, extra=extra)
  assert response.status_code == 422, response.text
  assert github.gh.steps == []


def test_a_card_from_another_chat_covers_nothing(github):
  card_id = approved(github, 17)
  other = create_chat(id=str(uuid.uuid4()), title="Other", messages=[],
                      agent_settings_json={"model": "claude-opus-4-8"})
  github.db.add(other)
  github.db.commit()
  other_auth = inputs.start_run(github.db, other.id, f"set-{other.id}")
  response = step(github, "request-review", 17, card_id, auth=other_auth, extra={"reviewers": ["sam"]})
  assert response.status_code == 403 and detail(response) == cards.NO_CARD
  assert github.gh.steps == []


def test_a_helper_cannot_use_the_card(github):
  card_id = approved(github, 17)
  owner = github.db.query(models.Owner).first()
  run = github.db.query(models.ChatRun).filter_by(chat_id=github.chat.id).first()
  helper = Principal(owner=owner, app_id=None, chat_id=github.chat.id, run_id=run.id, delegation_id="child")
  with pytest.raises(HTTPException) as caught:
    asyncio.run(routes.ask_chat_status_approval(routes.ChatStatusIntent(
      action="request-review", payload={"repo": REPO, "number": 17, "head_sha": SHA, "reviewers": ["sam"]},
      set_card=card_id), github.db, helper))
  assert caught.value.status_code == 403
  assert github.gh.steps == []


def test_a_helper_cannot_push_under_the_card(github, prepared):
  owner = github.db.query(models.Owner).first()
  run = github.db.query(models.ChatRun).filter_by(chat_id=github.chat.id, status="running").first()
  helper = Principal(owner=owner, app_id=None, chat_id=github.chat.id, run_id=run.id, delegation_id="child")
  with pytest.raises(HTTPException) as caught:
    asyncio.run(cards.require_push_approved(github.db, helper, prepared.card_id, app_id=prepared.app_id,
                                            record_id="set-new", record=prepared.record))
  assert caught.value.status_code == 403
  # The same call from the conversation's own agent is covered.
  agent = Principal(owner=owner, app_id=None, chat_id=github.chat.id, run_id=run.id)
  assert asyncio.run(cards.require_push_approved(github.db, agent, prepared.card_id, app_id=prepared.app_id,
                                                 record_id="set-new", record=prepared.record))["row"] == "p2"


def test_stop_ends_the_card_and_wins_between_ask_and_apply(github, auth):
  card_id = approved(github, 17, 18)
  body = {"action": "request-review", "payload": {"repo": REPO, "number": 17, "head_sha": SHA,
                                                    "reviewers": ["sam"]}, "set_card": card_id}
  asked = github.client.post("/api/github/pulls/status-approval", json=body, headers=github.auth).json()
  # The agent cannot press Stop; the owner's own session can, twice.
  assert github.client.post(f"/api/github/pulls/set-approval/{card_id}/stop", headers=github.auth).status_code == 403
  stopped = github.client.post(f"/api/github/pulls/set-approval/{card_id}/stop", headers=auth)
  assert stopped.status_code == 200 and stopped.json()["ended"] == "stopped"
  assert github.client.post(f"/api/github/pulls/set-approval/{card_id}/stop", headers=auth).json()["ended"] == "stopped"
  applied = github.client.post(f"/api/github/pulls/status-approval/{asked['approval_id']}/apply",
                               json=body, headers=github.auth)
  assert applied.status_code == 403 and detail(applied) == cards.ENDED["stopped"]
  assert detail(step(github, "merge", 18, card_id)) == cards.ENDED["stopped"]
  assert github.gh.steps == [] and github.gh.merges == []


def test_stop_inside_the_write_window_wins(github, auth, monkeypatch):
  """The apply rechecks the card inside authorize, right before the write."""
  card_id = approved(github, 17)
  real = routes.pull_status.change_pull_status

  async def stop_first(*args, **kwargs):
    cards.stop(github.db, card_id)
    return await real(*args, **kwargs)

  monkeypatch.setattr(routes.pull_status, "change_pull_status", stop_first)
  response = step(github, "request-review", 17, card_id, extra={"reviewers": ["sam"]})
  assert response.status_code == 403, response.text
  assert github.gh.steps == []


def test_seven_days_after_the_answer_the_card_has_expired(github):
  card_id = approved(github, 17)
  card = github.db.get(models.OwnerInputRequest, card_id)
  card.answered_at = card.answered_at - cards.LIFETIME - timedelta(seconds=1)
  github.db.commit()
  response = step(github, "request-review", 17, card_id, extra={"reviewers": ["sam"]})
  assert response.status_code == 403 and detail(response) == cards.ENDED["expired"]


def test_a_changed_github_account_is_refused(github):
  card_id = approved(github, 17)
  github.gh.user = {"id": 7, "login": "other"}
  response = step(github, "request-review", 17, card_id, extra={"reviewers": ["sam"]})
  assert response.status_code == 403 and detail(response) == cards.ACCOUNT_CHANGED
  assert github.gh.steps == []


def test_the_newest_approved_card_decides_for_each_pull_request_it_lists(github):
  older = approved(github, 17, 18)
  newer = approved(github, 18, 19, ticked=[1])  # leaves 18 out, ticks 19
  assert step(github, "request-review", 17, older, extra={"reviewers": ["sam"]}).status_code == 200
  response = step(github, "request-review", 18, older, extra={"reviewers": ["sam"]})
  assert response.status_code == 403 and "newer set card" in detail(response)
  assert detail(step(github, "request-review", 18, newer, extra={"reviewers": ["sam"]})).startswith(
    "The owner left")
  assert step(github, "request-review", 19, newer, extra={"reviewers": ["sam"]}).status_code == 200
  # A newer card decides nothing while it is open; answered Not now, it ends the older one's cover.
  open_card = ask_card(github, 17)
  assert step(github, "request-reviewers", 17, older, extra={"reviewers": ["sam"]}).status_code == 200
  answer(github, open_card, choice=cards.NOT_NOW)
  refused = step(github, "request-review", 17, older, extra={"reviewers": ["sam"]})
  assert refused.status_code == 403 and "newer set card" in detail(refused)
  assert github.gh.steps == [("request-review", 17), ("request-review", 19), ("request-reviewers", 17)]


def test_the_card_ends_when_every_ticked_pull_request_is_merged_or_closed(github, auth):
  card_id = approved(github, 17, 18, ticked=[0])
  github.gh.pulls[(REPO, 17)]["merged"] = True
  view = github.client.get(f"/api/github/pulls/set-approval/{card_id}", headers=auth).json()
  assert view["ended"] == "done" and [r["state"] for r in view["rows"]] == ["merged", "open"]
  assert [r["ticked"] for r in view["rows"]] == [True, False]


def test_a_view_reads_github_at_most_once_a_minute(github, auth):
  card_id = approved(github, 17)
  for _ in range(3):
    assert github.client.get(f"/api/github/pulls/set-approval/{card_id}", headers=auth).status_code == 200
  assert github.gh.state_reads == 1
  # This conversation's agent reads it; another conversation's agent does not.
  assert github.client.get(f"/api/github/pulls/set-approval/{card_id}", headers=github.auth).status_code == 200
  other = create_chat(id=str(uuid.uuid4()), title="Other", messages=[],
                      agent_settings_json={"model": "claude-opus-4-8"})
  github.db.add(other)
  github.db.commit()
  other_auth = inputs.start_run(github.db, other.id, f"set-{other.id}")
  assert github.client.get(f"/api/github/pulls/set-approval/{card_id}", headers=other_auth).status_code == 404


def test_a_pull_request_in_the_merge_queue_is_shown_even_after_stop(github, auth):
  """GitHub merges a queued pull request by itself, so a stopped card must not say that nothing more happens."""
  card_id = approved(github, 17, 18)
  github.gh.approve()
  github.gh.merge_queue = True
  url = f"/api/github/pulls/set-approval/{card_id}"
  assert step(github, "merge", 17, card_id).json()["state"] == "queued"
  states = lambda response: [row["state"] for row in response.json()["rows"]]
  # GitHub's own confirmation says it, before any read of the states.
  card = github.db.get(models.OwnerInputRequest, card_id, populate_existing=True)
  assert card.outcome_json["states"] == {"p1": "queued"} and github.gh.state_reads == 0
  # One the owner queued themselves is found by Stop's own read.
  github.gh.queued.add(18)
  stopped = github.client.post(f"{url}/stop", headers=auth)
  assert stopped.json()["ended"] == "stopped" and states(stopped) == ["queued", "queued"]
  # It is followed until it leaves the queue, though the card has ended.
  github.gh.pulls[(REPO, 17)]["merged"] = True
  github.gh.queued.clear()
  _states_are_old(github, card_id)
  assert states(github.client.get(url, headers=auth)) == ["merged", "open"]
  _states_are_old(github, card_id)
  reads = github.gh.state_reads
  assert github.client.get(url, headers=auth).json()["ended"] == "stopped" and github.gh.state_reads == reads


def _states_are_old(env, card_id):
  card = env.db.get(models.OwnerInputRequest, card_id, populate_existing=True)
  card.outcome_json = {**card.outcome_json, "states_read_at": "2026-01-01T00:00:00Z"}
  env.db.commit()


def test_the_states_of_every_row_are_one_github_read(github, monkeypatch):
  asked = []

  def gh(_cwd, *args, check=True):
    asked.append(args[-1])
    return SimpleNamespace(stdout=json.dumps({"data": {
      "p1": {"pullRequest": {"state": "OPEN", "mergeQueueEntry": {"id": "Q"}}},
      "p2": {"pullRequest": {"state": "OPEN", "mergeQueueEntry": None}},
      "p3": {"pullRequest": {"state": "MERGED", "mergeQueueEntry": None}},
      "p4": None}, "errors": [{"path": ["p4"]}]}))

  monkeypatch.setattr(routes, "_gh", gh)
  pulls = {f"p{n}": ("acme/widgets", 16 + n) for n in range(1, 5)}
  assert github.gh.real_states(pulls) == {"p1": "queued", "p2": "open", "p3": "merged"}
  assert len(asked) == 1 and 'p1:repository(owner:"acme",name:"widgets"){pullRequest(number:17)' in asked[0]
  monkeypatch.setattr(routes, "_gh", lambda *_a, **_k: SimpleNamespace(stdout="rate limited"))
  assert github.gh.real_states(pulls) == {}


@pytest.mark.parametrize("save", ["states", "merge", "opened"])
def test_a_stop_saved_beside_another_change_is_never_lost(github, prepared, save):
  """Stop is saved on another thread after the other change read the card and right before its own write."""
  pressed = []

  def press_stop():
    with SessionLocal() as db:
      cards.stop(db, prepared.card_id)

  def stop_first(_conn, _cursor, statement, *_rest):
    if statement.startswith("UPDATE owner_input_requests") and not pressed:
      pressed.append(True)
      thread = threading.Thread(target=press_stop)
      thread.start()
      thread.join()

  event.listen(github.db.get_bind(), "before_cursor_execute", stop_first)
  try:
    if save == "states":
      asyncio.run(cards.read_view(github.db, prepared.card_id))
    elif save == "merge":
      cards.note_merge(github.db, prepared.card_id, REPO, 17, "queued")
    else:
      cards.bind_opened(github.db, prepared.app_id, "set-new", "https://github.com/mobius-os/app-demo/pull/77", 77)
  finally:
    event.remove(github.db.get_bind(), "before_cursor_execute", stop_first)
  card = github.db.get(models.OwnerInputRequest, prepared.card_id, populate_existing=True)
  assert pressed and cards.ended(card) == "stopped"
  assert card.outcome_json["bound" if save == "opened" else "states"], "the other change is kept too"


# ---- Merging under a card -----------------------------------------------------------

def test_a_merge_needs_an_approval_of_the_exact_head_by_another_account(github):
  card_id = approved(github, 17)
  github.gh.approve(by="owner")  # the author's own approval is not a review
  response = step(github, "merge", 17, card_id)
  assert response.status_code == 403 and detail(response) == cards.NOT_REVIEWED
  github.gh.approve(by="reviewer", commit="d" * 40)  # a review of another version
  assert detail(step(github, "merge", 17, card_id)) == cards.NOT_REVIEWED
  github.gh.approve(by="passer-by", writer=False)  # anyone on GitHub can approve a public pull request
  assert detail(step(github, "merge", 17, card_id)) == cards.NOT_REVIEWED
  assert github.gh.merges == []


def test_a_new_version_merges_only_after_a_review_of_that_version(github):
  card_id = approved(github, 17)
  github.gh.approve(commit=SHA)
  github.gh.pulls[(REPO, 17)]["head"]["sha"] = NEW  # a reviewed fix was pushed
  github.gh.checks = checks("SUCCESS", NEW)
  response = step(github, "merge", 17, card_id, head=NEW)
  assert response.status_code == 403 and detail(response) == cards.NOT_REVIEWED
  # Naming the old head is refused too: the pull request moved.
  assert step(github, "merge", 17, card_id, head=SHA).status_code == 409
  github.gh.approve(commit=NEW)
  assert step(github, "merge", 17, card_id, head=NEW).status_code == 200
  assert github.gh.merges == [(17, NEW)]


def test_an_outstanding_change_request_is_refused(github):
  card_id = approved(github, 17)
  github.gh.approve(by="reviewer")
  github.gh.approve(by="maintainer", state="CHANGES_REQUESTED", commit="d" * 40)
  response = step(github, "merge", 17, card_id)
  assert response.status_code == 403 and detail(response) == cards.CHANGES_REQUESTED
  assert github.gh.merges == []


@pytest.mark.parametrize("state", ["FAILURE", "PENDING", None])
def test_red_or_pending_checks_are_refused(github, state):
  card_id = approved(github, 17)
  github.gh.approve()
  github.gh.checks = checks(state) if state else {"headRefOid": SHA, "commits": {"nodes": [
    {"commit": {"statusCheckRollup": None}}]}}
  response = step(github, "merge", 17, card_id)
  assert response.status_code == 403 and detail(response) == routes.CITED_CHECKS_NOT_GREEN
  assert github.gh.merges == []


def test_someone_elses_pull_request_is_refused_at_merge(github):
  card_id = approved(github, 17)
  github.gh.approve()
  github.gh.pulls[(REPO, 17)]["user"] = {"id": 7, "login": "someone"}
  response = step(github, "merge", 17, card_id)
  assert response.status_code == 403 and detail(response) == routes.CITED_NOT_OWN_PULL
  assert github.gh.merges == []


def test_the_merge_rechecks_its_conditions_on_its_own_read(github, monkeypatch):
  """A change request landing between the ask and the merge's own read stops it."""
  card_id = approved(github, 17)
  github.gh.approve()
  real = routes.direct_merge.merge_exact_pull

  async def review_lands_first(*args, **kwargs):
    github.gh.approve(by="maintainer", state="CHANGES_REQUESTED")
    return await real(*args, **kwargs)

  monkeypatch.setattr(routes.direct_merge, "merge_exact_pull", review_lands_first)
  response = step(github, "merge", 17, card_id)
  # Refused by the merge's own guard, which says the step's approval is still unused.
  assert response.status_code == 403 and detail(response).startswith(cards.CHANGES_REQUESTED)
  assert detail(response) != cards.CHANGES_REQUESTED
  assert github.gh.merges == []


def test_in_this_conversations_review_run_its_all_clear_is_needed(github, monkeypatch):
  card_id = approved(github, 17)
  evidence = {"review_run_id": "run", "github_actor_id": 42, "independent_receipt_id": "r", "base_sha": BASE}
  monkeypatch.setattr(routes, "_run_evidence", lambda *_a: dict(evidence))
  # No GitHub approval is needed then; an outstanding change request still stops it.
  github.gh.approve(by="maintainer", state="CHANGES_REQUESTED")
  assert detail(step(github, "merge", 17, card_id)) == cards.CHANGES_REQUESTED
  github.gh.opinions.clear()
  assert step(github, "merge", 17, card_id).status_code == 200


def moved_to(github, head, *, old="+fix", new="+fix"):
  """The branch gained ``head``; what it and the approved version change against the base."""
  github.gh.pulls[(REPO, 17)]["head"]["sha"] = head
  github.gh.checks = checks("SUCCESS", head)
  github.gh.work = {SHA: old, head: new}


def test_an_approval_still_counts_after_only_the_target_branch_was_merged_in(github):
  card_id = approved(github, 17)
  github.gh.approve(commit=SHA)
  moved_to(github, NEW)
  assert step(github, "merge", 17, card_id, head=NEW).status_code == 200
  assert github.gh.merges == [(17, NEW)]


@pytest.mark.parametrize("case", ["own change differs", "cannot be compared", "no write access", "the author's own"])
def test_an_approval_of_an_earlier_version_is_refused_without_proof(github, case):
  card_id = approved(github, 17)
  github.gh.approve(by="owner" if case == "the author's own" else "reviewer", writer=case != "no write access")
  moved_to(github, NEW, new="+other" if case == "own change differs" else "+fix")
  if case == "cannot be compared":
    github.gh.work.pop(SHA)
  # An approval that does not count, on the head itself, neither stands in for the proof nor hides its absence.
  github.gh.approve(by="passer-by", commit=NEW, writer=False)
  response = step(github, "merge", 17, card_id, head=NEW)
  assert response.status_code == 403 and detail(response) == cards.NOT_REVIEWED
  assert github.gh.merges == []


def test_an_outsiders_approval_of_the_head_does_not_hide_a_carried_one(github):
  card_id = approved(github, 17)
  github.gh.approve(commit=SHA)
  github.gh.approve(by="passer-by", commit=NEW, writer=False)
  moved_to(github, NEW)
  assert step(github, "merge", 17, card_id, head=NEW).status_code == 200


def review_run(github, *receipts, state="all_clear", request="r1"):
  """A review run of this conversation naming #17, holding (state, head, base[, purpose]) independent verdicts."""
  rows = [{"id": f"{request}-{i}", "delegation_id": f"{request}-{i}", "state": verdict, "head_sha": head,
           "base_sha": base, "tests_passed": True, **({"purpose": purpose[0]} if purpose else {})}
          for i, (verdict, head, base, *purpose) in enumerate(receipts)]
  head = github.gh.pulls[(REPO, 17)]["head"]["sha"]
  run = models.ContributionReviewRun(
    id=f"run-{request}", owner_id=github.db.query(models.Owner).first().id, request_id=request, mode="review",
    github_actor_id="42", chat_id=github.chat.id, targets_json=[{"repo": REPO, "number": 17, "head_sha": head,
                                                                 "base_sha": BASE}],
    outcomes_json={f"{REPO}#17": {"state": state, "head_sha": head, "independent_reviews": rows,
                                  "independent_receipt_id": rows[-1]["id"] if rows else None}})
  github.db.add(run)
  github.db.commit()
  return run


@pytest.fixture
def real_runs(github, monkeypatch):
  monkeypatch.setattr(routes, "_run_evidence", github.real_run_evidence)
  return github


def test_a_review_run_the_target_branch_outran_leaves_the_approval_to_decide(real_runs):
  github = real_runs
  card_id = approved(github, 17)
  review_run(github, ("all_clear", SHA, BASE))
  github.gh.base = "e" * 40  # the target branch moved after the all-clear
  assert detail(step(github, "merge", 17, card_id)) == cards.NOT_REVIEWED
  github.gh.approve()
  assert step(github, "merge", 17, card_id).status_code == 200


def test_a_review_run_without_a_verdict_leaves_the_approval_to_decide(real_runs):
  github = real_runs
  card_id = approved(github, 17)
  review_run(github, state="reviewing")
  assert detail(step(github, "merge", 17, card_id)) == cards.NOT_REVIEWED
  github.gh.approve()
  assert step(github, "merge", 17, card_id).status_code == 200


def test_a_version_this_conversations_review_found_problems_in_is_refused_despite_an_approval(real_runs):
  github = real_runs
  card_id = approved(github, 17)
  github.gh.approve()
  review_run(github, ("needs_you", SHA, BASE), state="needs_you")
  review_run(github, state="reviewing", request="r2")  # a newer run without a verdict hides nothing
  response = step(github, "merge", 17, card_id)
  assert response.status_code == 403 and detail(response) == cards.FINDINGS_OPEN
  # Merging the target branch in fixes nothing: the approval of that version does not carry over either.
  moved_to(github, NEW)
  assert detail(step(github, "merge", 17, card_id, head=NEW)) == cards.NOT_REVIEWED
  github.gh.approve(commit=NEW)  # the new version was reviewed itself
  assert step(github, "merge", 17, card_id, head=NEW).status_code == 200


def test_findings_in_a_version_between_the_approval_and_the_head_stop_the_approval_carrying_over(real_runs):
  github = real_runs
  card_id = approved(github, 17)
  github.gh.approve()
  moved_to(github, NEW)
  review_run(github, ("needs_you", "d" * 40, BASE), state="needs_you")
  assert detail(step(github, "merge", 17, card_id, head=NEW)) == cards.NOT_REVIEWED
  assert github.gh.merges == []


def test_a_later_all_clear_of_the_same_version_lifts_the_earlier_findings(real_runs):
  github = real_runs
  card_id = approved(github, 17)
  github.gh.approve()
  review_run(github, ("needs_you", SHA, BASE), ("all_clear", SHA, BASE))
  github.gh.base = "e" * 40
  assert step(github, "merge", 17, card_id).status_code == 200


@pytest.mark.parametrize("found_in, refusal", [(SHA, cards.FINDINGS_OPEN), ("d" * 40, cards.NOT_REVIEWED)])
def test_newer_findings_outweigh_the_all_clear_the_run_names(real_runs, found_in, refusal):
  """In this version or an older one."""
  github = real_runs
  card_id = approved(github, 17)
  run = review_run(github, ("all_clear", SHA, BASE), ("needs_you", found_in, BASE))
  outcome = run.outcomes_json[f"{REPO}#17"]
  run.outcomes_json = {f"{REPO}#17": {**outcome, "independent_receipt_id": outcome["independent_reviews"][0]["id"]}}
  github.db.commit()
  assert detail(step(github, "merge", 17, card_id)) == refusal
  assert github.gh.merges == []


def report(github, run, **result):
  return github.client.post(f"/api/github/review-runs/{run.id}/outcomes", headers=github.auth, json={
    "repo": REPO, "number": 17, "head_sha": SHA, "state": "needs_you", "summary": "P1: deletes the owner's data", **result})


def reported(github, run, *, head=SHA, **result):
  """The review chat reports its own result on the run, without a reviewer helper."""
  run.targets_json = [{**run.targets_json[0], "head_sha": head}]
  github.db.commit()
  response = report(github, run, head_sha=head, **result)
  assert response.status_code == 200, response.text
  github.db.refresh(run)
  return run.outcomes_json[f"{REPO}#17"]


@pytest.mark.parametrize("receipts", [(), (("all_clear", SHA, BASE),)], ids=["alone", "after a helper's all-clear"])
def test_findings_the_review_chat_reports_itself_stop_the_merge(real_runs, receipts):
  github = real_runs
  card_id = approved(github, 17)
  github.gh.approve()
  reported(github, review_run(github, *receipts, state="reviewing"))
  assert detail(step(github, "merge", 17, card_id)) == cards.FINDINGS_OPEN
  moved_to(github, NEW)  # nor does the approval carry over a merge of the target branch
  assert detail(step(github, "merge", 17, card_id, head=NEW)) == cards.NOT_REVIEWED
  assert github.gh.merges == []


def add_verdict(github, run, receipt):
  item = run.outcomes_json[f"{REPO}#17"]
  run.outcomes_json = {f"{REPO}#17": {**item, "independent_reviews": [*item["independent_reviews"], receipt]}}
  github.db.commit()


def test_only_a_later_independent_all_clear_lifts_what_the_review_chat_reported(real_runs):
  github = real_runs
  card_id = approved(github, 17)
  github.gh.approve()
  run = review_run(github, state="reviewing")
  reported(github, run)
  reported(github, run, blocked="The tests could not start")  # an unfinished review takes nothing back
  reported(github, run, blocking=False, summary="Only a nit")
  assert reported(github, run, state="all_clear", scope=sorted(routes.SCOPE), tests="ran",
                  tests_passed=True)["state"] == "all_clear"
  assert detail(step(github, "merge", 17, card_id)) == cards.FINDINGS_OPEN
  add_verdict(github, run, {"id": "later", "delegation_id": "later", "state": "all_clear", "head_sha": SHA,
                            "base_sha": BASE, "tests_passed": True})
  assert step(github, "merge", 17, card_id).status_code == 200


ALL_CLEAR = {"state": "all_clear", "scope": sorted(routes.SCOPE), "tests": "ran", "tests_passed": True}


@pytest.mark.parametrize("review", [None, "not_dispatched", "posted"],
                         ids=["private", "its all-clear not posted yet", "its all-clear posted"])
@pytest.mark.parametrize("receipts", [(), (("all_clear", SHA, BASE),)], ids=["alone", "after a helper's all-clear"])
def test_problems_found_after_the_review_chats_own_all_clear_stop_the_merge(real_runs, review, receipts):
  """The all-clear itself stays as it was given."""
  github = real_runs
  card_id = approved(github, 17)
  github.gh.approve()
  run = review_run(github, *receipts, state="reviewing")
  item = reported(github, run, **ALL_CLEAR)
  if review:
    run.options_json = {"post_review": True}
    run.outcomes_json = {f"{REPO}#17": {**item, "public_review": {"state": review}}}
    github.db.commit()
  late = report(github, run, publish=bool(review))
  assert late.status_code == (409 if review else 200), late.text
  github.db.refresh(run)
  assert run.outcomes_json[f"{REPO}#17"]["state"] == "all_clear"
  github.gh.base = "e" * 40  # the target branch outran the all-clear, so the approval would decide
  assert detail(step(github, "merge", 17, card_id)) == cards.FINDINGS_OPEN
  moved_to(github, NEW)
  assert detail(step(github, "merge", 17, card_id, head=NEW)) == cards.NOT_REVIEWED
  assert github.gh.merges == []


def test_a_posted_verdict_sent_again_finds_nothing_new(real_runs):
  github = real_runs
  card_id = approved(github, 17)
  github.gh.approve()
  run = review_run(github, state="reviewing")
  item = reported(github, run)
  run.options_json = {"post_review": True}
  run.outcomes_json = {f"{REPO}#17": {**item, "public_review": {"state": "posted"}}}
  add_verdict(github, run, {"id": "later", "delegation_id": "later", "state": "all_clear", "head_sha": SHA,
                            "base_sha": BASE, "tests_passed": True})
  assert report(github, run, publish=True).status_code == 200
  assert step(github, "merge", 17, card_id).status_code == 200


@pytest.fixture
def takeover_run(real_runs, monkeypatch):
  """Asks a repair of #17 in a "Review, fix & merge" run holding these independent verdicts."""
  from app import contribution_review_repairs as repairs
  github = real_runs
  monkeypatch.setattr(routes.repair_actions, "sweep_checkout_receipts_once", lambda: None)
  monkeypatch.setattr(reviews, "read", lambda *_a: {"id": 42})
  monkeypatch.setattr(reviews, "base_head", lambda *_a: BASE)

  def ask(*receipts, prepared=True):
    def prepare(*_a):
      if not prepared:
        raise HTTPException(409, "The branch cannot be checked out.")
      return {"checkout": "/fake/repair", "initial_head_sha": SHA, "allowed_files": ["a.py"]}
    monkeypatch.setattr(repairs, "prepare_checkout", prepare)
    run = review_run(github, *receipts, state="reviewing")
    run.mode, run.options_json = "review_fix_merge", {"confirmation_scope": routes.TAKEOVER_SCOPE, "max_rounds": 2}
    run.targets_json = [{**run.targets_json[0], "base_ref": "main", "head_repo": REPO, "head_ref": "topic",
                         "allowed_files": ["a.py"]}]
    github.db.commit()
    response = github.client.post(f"/api/github/review-runs/{run.id}/repair-checkout", headers=github.auth, json={
      "repo": REPO, "number": 17, "head_sha": SHA, "findings": "P1: deletes the owner's data"})
    assert response.status_code == (200 if prepared else 409), response.text
    github.db.refresh(run)
    return run
  return ask


@pytest.mark.parametrize("case", ["alone", "after a helper's all-clear", "repair not prepared", "asked before they were kept"])
def test_problems_the_review_chat_asks_to_repair_stop_the_merge(real_runs, takeover_run, case):
  github = real_runs
  card_id = approved(github, 17)
  github.gh.approve()
  run = takeover_run(*([("all_clear", SHA, "e" * 40)] if "helper" in case else []), prepared=case != "repair not prepared")
  if case == "asked before they were kept":
    item = dict(run.outcomes_json[f"{REPO}#17"])
    del item["repair_findings"]
    run.outcomes_json = {f"{REPO}#17": item}
    github.db.commit()
  assert detail(step(github, "merge", 17, card_id)) == cards.FINDINGS_OPEN
  moved_to(github, NEW)
  assert detail(step(github, "merge", 17, card_id, head=NEW)) == cards.NOT_REVIEWED
  assert github.gh.merges == []


@pytest.mark.parametrize("change, status", [("+fix", 200), ("+other", 403)],
                         ids=["only the target branch merged in", "the pull request's own lines changed"])
def test_a_pushed_repair_lifts_only_the_problems_it_was_asked_for(real_runs, takeover_run, change, status):
  """A repair may only merge the target branch in, to resolve a conflict: the earlier approval still carries over."""
  github = real_runs
  card_id = approved(github, 17)
  github.gh.approve()
  run = takeover_run()
  pushed = {"id": "repair-1", "state": "pushed", "from_sha": SHA, "head_sha": NEW, "base_sha": BASE}
  run.outcomes_json = {f"{REPO}#17": reviews.confirmed_successor(run.outcomes_json[f"{REPO}#17"], [pushed], pushed)}
  github.db.commit()
  moved_to(github, NEW, new=change)
  assert step(github, "merge", 17, card_id, head=NEW).status_code == status


def test_a_pushed_repair_keeps_the_problems_the_review_chat_reported(real_runs, takeover_run):
  github = real_runs
  card_id = approved(github, 17)
  github.gh.approve()
  run = takeover_run()
  item = {**run.outcomes_json[f"{REPO}#17"], "reported_findings": {"head_sha": SHA, "after": 0}}
  pushed = {"id": "repair-1", "state": "pushed", "from_sha": SHA, "head_sha": NEW, "base_sha": BASE}
  run.outcomes_json = {f"{REPO}#17": reviews.confirmed_successor(item, [pushed], pushed)}
  github.db.commit()
  moved_to(github, NEW)
  assert detail(step(github, "merge", 17, card_id, head=NEW)) == cards.NOT_REVIEWED


@pytest.mark.parametrize("result", [{"blocked": "The tests could not start"}, {"blocking": False}])
def test_a_result_that_holds_nothing_up_leaves_the_approval_to_decide(real_runs, result):
  github = real_runs
  card_id = approved(github, 17)
  github.gh.approve()
  reported(github, review_run(github, state="reviewing"), **result)
  assert step(github, "merge", 17, card_id).status_code == 200


def test_the_servers_own_needs_you_is_not_a_finding(real_runs):
  """It writes that state when the target branch outruns an all-clear."""
  github = real_runs
  card_id = approved(github, 17)
  github.gh.approve()
  run = review_run(github, state="reviewing")
  item = reported(github, run, state="all_clear", scope=sorted(routes.SCOPE), tests="ran", tests_passed=True)
  run.outcomes_json = {f"{REPO}#17": {**item, "state": "needs_you", "summary": "The target branch moved."}}
  github.db.commit()
  assert step(github, "merge", 17, card_id).status_code == 200


def test_findings_reported_before_they_were_kept_apart_still_count(real_runs):
  github = real_runs
  card_id = approved(github, 17)
  github.gh.approve()
  run = review_run(github, state="reviewing")
  item = reported(github, run)
  del item["reported_findings"]
  run.outcomes_json = {f"{REPO}#17": item}
  github.db.commit()
  assert detail(step(github, "merge", 17, card_id)) == cards.FINDINGS_OPEN


def test_a_private_all_clear_never_lifts_findings(real_runs):
  github = real_runs
  card_id = approved(github, 17)
  github.gh.approve()
  moved_to(github, NEW)
  review_run(github, ("needs_you", SHA, BASE), ("all_clear", NEW, BASE, reviews.PRIVATE_REVIEW))
  assert detail(step(github, "merge", 17, card_id, head=NEW)) == cards.NOT_REVIEWED
  moved_to(github, SHA)  # the branch is back at the version with the findings
  assert detail(step(github, "merge", 17, card_id)) == cards.FINDINGS_OPEN
  assert github.gh.merges == []


@pytest.mark.parametrize("moment", ["before the guard", "after the guard"])
def test_findings_recorded_while_the_merge_runs_stop_it(real_runs, monkeypatch, moment):
  github = real_runs
  card_id = approved(github, 17)
  github.gh.approve()
  real = cards.merge_guard

  def verdict_lands(*args):
    guard = real(*args)

    async def around(*facts):
      if moment == "before the guard":
        review_run(github, ("needs_you", SHA, BASE), state="needs_you")
      await guard(*facts)
      if moment == "after the guard":
        review_run(github, ("needs_you", SHA, BASE), state="needs_you")
    return around

  monkeypatch.setattr(cards, "merge_guard", verdict_lands)
  response = step(github, "merge", 17, card_id)
  assert response.status_code == 409 and detail(response).startswith("The review evidence changed.")
  assert github.gh.merges == []


def test_a_reviewers_write_access_is_read_from_github():
  asked = []

  def gh(_cwd, *args):
    asked.append(" ".join(args))
    nodes = [{"state": "APPROVED", "author": {"login": name}, "commit": {"oid": SHA}, **access} for name, access in (
      ("maintainer", {"authorCanPushToRepository": True}), ("passer-by", {"authorCanPushToRepository": False}),
      ("unsaid", {}))]
    return SimpleNamespace(stdout=__import__("json").dumps({"data": {"node": {"latestOpinionatedReviews": {
      "pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": nodes}}}}))

  assert [o["writer"] for o in cards.review_opinions(gh, None, "PR_1")] == [True, False, False]
  assert "authorCanPushToRepository" in asked[0]


def test_unreadable_reviews_fail_closed():
  pages = iter([{"data": {"node": {"latestOpinionatedReviews": {
    "pageInfo": {"hasNextPage": True, "endCursor": "x"}, "nodes": [{"state": "APPROVED"}]}}}},
    {"errors": [{"message": "rate limited"}]}])
  gh = lambda *_a: SimpleNamespace(stdout=__import__("json").dumps(next(pages)))
  with pytest.raises(HTTPException) as caught:
    cards.review_opinions(gh, None, "PR_1")
  assert caught.value.detail == cards.REVIEWS_UNREADABLE


# ---- Pushing under a card -----------------------------------------------------------

def _review_names_the_diff(record):
  record["quality_review"]["reviewed_diff_sha256"] = record["plan"]["diff_sha256"]


@pytest.fixture
def prepared(github, owner_token, monkeypatch):
  """A prepared new pull request in Contribute, listed on an approved card."""
  _write_token(login="owner", user_id=42)
  app_id, _token = _app_token(github.client, owner_token, github_access=True)
  monkeypatch.setattr(sheets, "_contribute_install", lambda _db: SimpleNamespace(id=app_id))
  record = _prepared_standalone_pr(app_id, "set-new")
  record = _rewrite_record(app_id, "set-new", _review_names_the_diff)
  card_id = ask_card(github, 17, {"record_id": "set-new"})
  rows = github.db.get(models.OwnerInputRequest, card_id).spec_json["pull_set"]["rows"]
  assert rows[1]["record_id"] == "set-new" and rows[1]["number"] is None
  assert cards.entry_fields(github.db.get(models.OwnerInputRequest, card_id))["pull_set"]["rows"][1]["prepared"]
  answer(github, card_id, ["p1", "p2"])
  return SimpleNamespace(app_id=app_id, record=record, card_id=card_id)


def submit(github, prepared, **extra):
  return post_confirmed(github.client, f"/api/github/contributions/{prepared.app_id}/set-new/submit",
                        headers=github.auth, json={"publication_stage": "ready", "set_card": prepared.card_id,
                                                   **extra})


@pytest.mark.parametrize("gap", ["other head", "diff not named"])
def test_a_push_with_an_unreviewed_head_is_refused_before_anything_is_sent(github, prepared, monkeypatch, gap):
  def unreviewed(record):
    if gap == "other head":
      record["quality_review"]["reviewed_head_sha"] = "e" * 40
    else:  # the ordinary Send accepts a verdict that names no diff; a set card does not
      record["quality_review"].pop("reviewed_diff_sha256")

  _rewrite_record(prepared.app_id, "set-new", unreviewed)
  before = _record_bytes(prepared.app_id, ["set-new"])
  calls = _forbid_publication_work(monkeypatch)
  response = submit(github, prepared)
  assert response.status_code == 403 and detail(response) == cards.REVIEW_MISSING
  assert calls == [] and _record_bytes(prepared.app_id, ["set-new"]) == before
  assert _attempt_paths_exist(prepared.app_id, ["set-new"]) == [False]


def test_a_push_needs_the_card_to_cover_this_record(github, prepared, monkeypatch):
  calls = _forbid_publication_work(monkeypatch)
  cards.stop(github.db, prepared.card_id)
  response = submit(github, prepared)
  assert response.status_code == 403 and detail(response) == cards.ENDED["stopped"]
  assert calls == []


@pytest.mark.parametrize("changed", [
  {"repo": "someone/elsewhere"}, {"branch": "main"}, {"title": "Something else"}, {"body_draft": "Other words."},
  {"labels": ["bug"]}, {"screenshots": [{"name": "a.png", "sha256": "f" * 64}]}])
def test_a_new_pull_request_opens_only_as_the_owner_approved_it(github, prepared, monkeypatch, changed):
  """The record file is the agent's to write; the tick fixes where it opens and every public word."""
  def rewrite(record):
    record["plan"].update(changed)
    record.update({key: value for key, value in changed.items() if key in ("repo", "branch", "title")})

  _rewrite_record(prepared.app_id, "set-new", rewrite)
  calls = _forbid_publication_work(monkeypatch)
  response = submit(github, prepared)
  assert response.status_code == 403 and detail(response) == cards.SHAPE_CHANGED
  assert calls == []


def test_a_push_under_a_set_card_is_limited_to_a_new_branch(github, prepared, monkeypatch):
  _allow_synthetic_source_provenance(monkeypatch)
  monkeypatch.setattr(github_routes, "_assert_personal_publication_source", lambda *_a, **_k: None)
  monkeypatch.setattr(github_routes, "_record_pending_equivalence_locked", lambda *_a, **_k: asyncio.sleep(0))
  asked = []
  monkeypatch.setattr(github_routes, "_submit_prepared_pr", lambda *_a, **k: asked.append(k["new_branch_only"]) or (
    "https://github.com/mobius-os/app-demo/pull/77", 77, {}))
  assert submit(github, prepared).status_code == 200
  assert asked == [True]


@pytest.mark.parametrize("ending", ["stop", "newer Not now", "expiry"])
def test_a_push_asks_the_card_again_right_before_it_is_sent(github, prepared, monkeypatch, ending):
  """The push waits for locks, GitHub reads and its own checks after the card was read once."""
  _allow_synthetic_source_provenance(monkeypatch)
  monkeypatch.setattr(github_routes, "_assert_personal_publication_source", lambda *_a, **_k: None)
  sent = []

  def push(*_args, before_write, **_kwargs):
    before_write()  # the card still stands here
    if ending == "stop":
      cards.stop(github.db, prepared.card_id)
    elif ending == "expiry":
      card = github.db.get(models.OwnerInputRequest, prepared.card_id, populate_existing=True)
      card.answered_at -= cards.LIFETIME
      github.db.commit()
    else:
      answer(github, ask_card(github, {"record_id": "set-new"}), choice=cards.NOT_NOW)
    before_write()
    sent.append("pushed")

  monkeypatch.setattr(github_routes, "_submit_prepared_pr", push)
  if ending == "newer Not now":
    newer = ask_card(github, {"record_id": "set-new"})  # listed while the record is still prepared
    monkeypatch.setitem(globals(), "ask_card", lambda *_a: newer)
  response = submit(github, prepared)
  assert response.status_code == 403, response.text
  assert sent == []
  assert {"stop": cards.ENDED["stopped"], "expiry": cards.ENDED["expired"]}.get(ending, "newer set card") in str(detail(response))
  # Nothing was sent, so nothing holds the record: another approval may send it.
  assert _attempt_paths_exist(prepared.app_id, ["set-new"]) == [False]


def test_an_update_asks_the_card_again_right_before_it_is_sent(github, owner_token, monkeypatch):
  _write_token(login="owner", user_id=42)
  _allow_synthetic_source_provenance(monkeypatch)
  app_id, _token = _app_token(github.client, owner_token, github_access=True)
  _prepared_existing_pr_update(app_id, "set-update-late")
  record = _rewrite_record(app_id, "set-update-late", _review_names_the_diff)
  github.gh.add(58, repo="mobius-os/app-demo")
  card_id = approved_rows(github, {"repo": "mobius-os/app-demo", "number": 58})
  monkeypatch.setattr(github_routes, "_autopilot_live_target", lambda *_a: _reviewed_live_target(
    record, head_sha="9" * 40, base_branch="release"))
  monkeypatch.setattr(github_routes, "_assert_reviewed_update_contains_live_head", lambda *_a: None)
  sent = []

  def push(*_args, before_write, **_kwargs):
    before_write()  # the card still stands here
    cards.stop(github.db, card_id)
    before_write()
    sent.append("pushed")

  monkeypatch.setattr(github_routes, "_submit_prepared_pr", push)
  response = post_confirmed(github.client, f"/api/github/contributions/{app_id}/set-update-late/update-existing",
                            headers=github.auth, json={"set_card": card_id})
  assert response.status_code == 403 and cards.ENDED["stopped"] in str(detail(response)), response.text
  assert sent == []


def test_a_set_card_never_switches_on_following(github, prepared, monkeypatch):
  calls = _forbid_publication_work(monkeypatch)
  response = submit(github, prepared, autopilot=True)
  assert response.status_code == 403 and "does not switch on following" in detail(response)
  assert calls == []


def test_a_push_with_another_github_account_is_refused(github, prepared, monkeypatch):
  calls = _forbid_publication_work(monkeypatch)
  github.gh.user = {"id": 7, "login": "other"}
  response = submit(github, prepared)
  assert response.status_code == 403 and detail(response) == cards.ACCOUNT_CHANGED
  assert calls == []


def test_a_push_under_a_card_is_held_to_the_approved_account(github, prepared, monkeypatch):
  """No tick of its own is spent, and every later command must use the token of the account the owner approved."""
  monkeypatch.setattr(github_routes, "_spend_publish_approval", lambda *_a, **_k: pytest.fail("spent a tick"))
  held = []
  monkeypatch.setattr(github_routes, "approved_account", SimpleNamespace(set=held.append))
  owner = github.db.query(models.Owner).first()
  run = github.db.query(models.ChatRun).filter_by(chat_id=github.chat.id, status="running").first()
  agent = Principal(owner=owner, app_id=None, chat_id=github.chat.id, run_id=run.id)
  accept = lambda: asyncio.run(github_routes._accept_set_card(
    github.db, agent, prepared.card_id, prepared.app_id, "set-new", prepared.record))
  accept()
  assert [account[0] for account in held] == ["42"]
  # The connection changed between GitHub's answer and the token the push would use.
  monkeypatch.setattr(github_routes.github_auth, "connected_account", lambda: ("7", "other-token"))
  with pytest.raises(HTTPException) as caught:
    accept()
  assert caught.value.detail == cards.ACCOUNT_CHANGED and len(held) == 1


def test_an_update_pushes_only_to_a_ticked_open_pull_request(github, owner_token, monkeypatch):
  _write_token(login="owner", user_id=42)
  app_id, _token = _app_token(github.client, owner_token, github_access=True)
  _prepared_existing_pr_update(app_id, "set-update")
  record = _rewrite_record(app_id, "set-update", _review_names_the_diff)
  github.gh.add(58, repo="mobius-os/app-demo")
  card_id = ask_card(github, 17, {"repo": "mobius-os/app-demo", "number": 58})
  answer(github, card_id, ["p1"])
  calls = _forbid_publication_work(monkeypatch)
  response = post_confirmed(github.client, f"/api/github/contributions/{app_id}/set-update/update-existing",
                            headers=github.auth, json={"set_card": card_id})
  assert response.status_code == 403 and "left mobius-os/app-demo#58 out" in detail(response)
  assert calls == []
  ticked = approved_rows(github, 17, {"repo": "mobius-os/app-demo", "number": 58})
  owner = github.db.query(models.Owner).first()
  run = github.db.query(models.ChatRun).filter_by(chat_id=github.chat.id, status="running").first()
  agent = Principal(owner=owner, app_id=None, chat_id=github.chat.id, run_id=run.id)
  covered = asyncio.run(cards.require_push_approved(github.db, agent, ticked, app_id=app_id,
                                                    record_id="set-update", record=record))
  assert covered == {"id": ticked, "row": "p2", "actor_id": "42"}
  # The tick allows code: words, labels, screenshots or a replaced branch need their own approval.
  for change, refusal in ((lambda r: r["plan"].update(title="Another title"), cards.WORDS_CHANGE),
                          (lambda r: r["plan"].update(body_draft="Other words."), cards.WORDS_CHANGE),
                          (lambda r: r["plan"].update(labels=["bug"]), cards.WORDS_CHANGE),
                          (lambda r: r["plan"].update(screenshots=[{"name": "a.png"}]), cards.WORDS_CHANGE),
                          (lambda r: r["plan"].update(successor={"old_head_sha": SHA}), "replaces the branch")):
    altered = copy.deepcopy(record)
    change(altered)
    with pytest.raises(HTTPException) as refused:
      asyncio.run(cards.require_push_approved(github.db, agent, ticked, app_id=app_id, record_id="set-update",
                                              record=altered))
    assert refused.value.status_code == 403 and refusal in refused.value.detail
  # A label the pull request already carries is no change.
  github.gh.pulls[("mobius-os/app-demo", 58)]["labels"] = [{"name": "Bug"}]
  labelled = copy.deepcopy(record)
  labelled["plan"]["labels"] = ["bug"]
  assert asyncio.run(cards.require_push_approved(github.db, agent, ticked, app_id=app_id, record_id="set-update",
                                                 record=labelled)) == covered


def approved_rows(env, *pulls):
  """A newer card ticking every pull request listed."""
  card_id = ask_card(env, *pulls)
  answer(env, card_id, [r["id"] for r in env.db.get(models.OwnerInputRequest, card_id).spec_json["pull_set"]["rows"]])
  return card_id


def test_a_not_yet_open_row_is_bound_to_the_number_github_returned(github, prepared, monkeypatch, auth):
  _allow_synthetic_source_provenance(monkeypatch)
  monkeypatch.setattr(github_routes, "_assert_personal_publication_source", lambda *_a, **_k: None)
  monkeypatch.setattr(github_routes, "_record_pending_equivalence_locked", lambda *_a, **_k: asyncio.sleep(0))
  monkeypatch.setattr(github_routes, "_submit_prepared_pr", lambda *_a, **_k: (
    "https://github.com/mobius-os/app-demo/pull/77", 77, {}))
  response = submit(github, prepared)
  assert response.status_code == 200, response.text
  card = github.db.get(models.OwnerInputRequest, prepared.card_id, populate_existing=True)
  assert card.outcome_json["bound"] == {"p2": 77}
  github.gh.add(77, repo="mobius-os/app-demo")
  row = next(r for r in github.client.get(f"/api/github/pulls/set-approval/{prepared.card_id}",
                                          headers=auth).json()["rows"] if r["id"] == "p2")
  assert row["number"] == 77 and row["state"] == "open"
  # Now open, the row covers that pull request's steps, and a second submit is refused.
  assert cards.require_step(github.db, github.chat.id, prepared.card_id, "mobius-os/app-demo", 77, 42)
  again = submit(github, prepared)
  assert again.status_code == 409 and "already open as mobius-os/app-demo#77" in detail(again)
  cards.bind_opened(github.db, prepared.app_id, "set-new", "https://github.com/mobius-os/app-demo/pull/78", 78)
  assert github.db.get(models.OwnerInputRequest, prepared.card_id, populate_existing=True).outcome_json[
    "bound"] == {"p2": 77}  # never moved to another number


def test_binding_trusts_only_a_github_url_for_the_rows_repository(github, prepared):
  for url, number in (("https://github.com/other/repo/pull/5", 5), ("https://example.com/x/y/pull/5", 5),
                      ("https://github.com/mobius-os/app-demo/pull/5", 6),
                      ("https://github.com/mobius-os/app-demo/pull/5", "5")):
    cards.bind_opened(github.db, prepared.app_id, "set-new", url, number)
  card = github.db.get(models.OwnerInputRequest, prepared.card_id, populate_existing=True)
  assert not (card.outcome_json or {}).get("bound")


# ---- Unchanged without the card -----------------------------------------------------

def test_routes_without_a_set_card_behave_as_before(github):
  body = {"action": "request-review", "payload": {"repo": REPO, "number": 17, "head_sha": SHA,
                                                    "reviewers": ["sam"]}}
  asked = github.client.post("/api/github/pulls/status-approval", json=body, headers=github.auth)
  assert asked.status_code == 200 and asked.json()["state"] == "waiting_for_owner"
  assert "set_card" not in asked.json()
  row = github.db.get(models.OwnerInputRequest, asked.json()["approval_id"])
  assert row.status == "open" and "pull_set" not in row.spec_json
  assert not cards.entry_fields(row)
  # The ordinary approval's answer takes no rows.
  with pytest.raises(requests.AnswerInvalid):
    answer(github, row.id, ["p1"])
  assert github.gh.steps == []


def test_a_set_card_is_answered_in_its_chat_not_in_notifications(github):
  card_id = ask_card(github, 17)
  shown(github.db, card_id)
  body = {"action": "request-review", "payload": {"repo": REPO, "number": 18, "head_sha": SHA, "reviewers": ["sam"]}}
  single = github.client.post("/api/github/pulls/status-approval", json=body, headers=github.auth).json()["approval_id"]
  shown(github.db, single)
  listed = [r["id"] for chat in requests.open_approvals(github.db) for r in chat["requests"]]
  assert single in listed and card_id not in listed
