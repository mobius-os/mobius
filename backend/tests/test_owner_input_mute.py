"""The owner mutes open questions: they stop needing the owner, nothing else.

A muted request stays open, answerable and worded as it was; only the
"needs you" projections (drawer row, chat and runtime handoff, app chat
summaries, the shell's owner-input event) stop counting it. The agent's view
never changes. A reworded request and a new one need the owner again.
"""
import pytest

from app import models, owner_input_requests as requests
from app.chat_writer import Barrier, get_writer
from app.database import SessionLocal
from tests import owner_input_fixtures as inputs
from tests.owner_input_fixtures import isolated_restart_source, no_wake  # noqa: F401


CHOICE = {
  "prompt": "Which environment should the release go to?",
  "options": [
    {"label": "Staging", "description": "Deploy to staging only."},
    {"label": "Production", "description": "Deploy to production."},
  ],
}


@pytest.fixture
def run_auth(chat, db):
  return inputs.start_run(db, chat.id, f"mute-{chat.id}", "Ship it")


async def _shown_two(db, chat, monkeypatch):
  requests.record_request(db, chat_id=chat.id, run_id=None, goal_id=None,
                          key="release-target", spec=CHOICE)
  requests.record_request(db, chat_id=chat.id, run_id=None, goal_id=None, key="tone",
                          spec={"prompt": "How formal should the changelog be?"})
  chat_id = chat.id
  await inputs.complete_turn(chat_id, monkeypatch, f"mute-{chat_id}", "Two things for you.", db=db)
  return chat_id


def _mute(client, auth, chat_id, muted=True, keys=("release-target", "tone"), revision=None):
  return client.post(f"/api/chats/{chat_id}/input-requests/mute", headers=auth, json={
    "muted": muted,
    "requests": [{"request_id": inputs.request_row(key).id,
                  "revision": revision or inputs.request_row(key).revision} for key in keys],
  })


def _views(client, auth, chat_id):
  detail = client.get(f"/api/chats/{chat_id}", headers=auth).json()
  runtime = client.get(f"/api/chats/{chat_id}/runtime", headers=auth).json()
  listed = next(row for row in client.get("/api/chats", headers=auth).json() if row["id"] == chat_id)
  return detail, runtime, listed


def _agent_view(chat_id):
  get_writer().submit(Barrier()).result(timeout=5)
  with SessionLocal() as session:
    return (requests.list_snapshot(session, chat_id),
            requests.build_open_requests_context(session, chat_id))


def _without_mute(entries):
  return [{name: value for name, value in item.items() if name != "muted"} for item in entries]


@pytest.mark.asyncio
async def test_muting_clears_every_needs_you_projection_and_changes_nothing_else(
  client, auth, chat, db, run_auth, monkeypatch,
):
  published = []
  monkeypatch.setattr("app.owner_input.publish_owner_input_changed",
                      lambda chat_id, kind, **_: published.append((chat_id, kind)))
  chat_id = await _shown_two(db, chat, monkeypatch)
  detail, runtime, listed = _views(client, auth, chat_id)
  assert listed["owner_input_kind"] == "question"
  assert runtime["handoff"]["kind"] == "owner_input"
  agent_before = _agent_view(chat_id)
  shown_before = inputs.shown(chat_id)

  response = _mute(client, auth, chat_id)

  assert response.status_code == 200, response.text
  body = response.json()
  assert [item.get("muted") for item in body["requests"]] == [True, True]
  assert body["requests_version"] > runtime["owner_requests_version"]
  # The questions themselves: same ids, revisions, words, options, order.
  assert _without_mute(body["requests"]) == shown_before
  detail, runtime, listed = _views(client, auth, chat_id)
  assert listed["owner_input_kind"] is None
  for view in (detail, runtime, listed):
    assert view["handoff"]["kind"] != "owner_input"
  assert _without_mute(runtime["owner_requests"]) == shown_before
  assert detail["owner_requests"] == runtime["owner_requests"]
  assert published[-1] == (chat_id, None)
  with SessionLocal() as session:
    rows = requests.open_requests(session, chat_id)
    assert [row.status for row in rows] == ["open", "open"]
    assert requests.waiting_chat_ids(session, [chat_id]) == set()
    # What the agent's own facts read still counts them as shown.
    assert requests.shows_owner_requests(session, chat_id) is True
    assert requests.needs_owner(session, chat_id) is False
  # The agent is told nothing: its list and its turn context are as they were.
  assert _agent_view(chat_id) == agent_before
  assert "mute" not in repr(agent_before).lower()
  # Answering is untouched.
  answered = inputs.answer(client, auth, chat_id, inputs.item("tone", text="Plain"))
  assert answered.status_code == 202, answered.text


@pytest.mark.asyncio
async def test_unmuting_restores_the_marker(client, auth, chat, db, run_auth, monkeypatch):
  chat_id = await _shown_two(db, chat, monkeypatch)
  assert _mute(client, auth, chat_id).status_code == 200

  response = _mute(client, auth, chat_id, muted=False)

  assert response.status_code == 200, response.text
  assert all("muted" not in item for item in response.json()["requests"])
  detail, runtime, listed = _views(client, auth, chat_id)
  assert listed["owner_input_kind"] == "question"
  assert runtime["handoff"]["kind"] == "owner_input"
  with SessionLocal() as session:
    assert requests.waiting_chat_ids(session, [chat_id]) == {chat_id}


@pytest.mark.asyncio
async def test_a_later_turn_end_keeps_the_mute_and_pushes_nothing(
  client, auth, chat, db, run_auth, monkeypatch,
):
  chat_id = await _shown_two(db, chat, monkeypatch)
  assert _mute(client, auth, chat_id).status_code == 200
  pushed = []

  async def record_push(chat_id, shown):
    pushed.append(shown)

  monkeypatch.setattr("app.owner_input.notify_owner_requests", record_push)
  assert inputs.start_turn(chat_id, "later-turn")
  await inputs.complete_turn(chat_id, monkeypatch, "later-turn", "Still working.", side_tasks=True)

  assert pushed == []
  assert [item.get("muted") for item in inputs.shown(chat_id)] == [True, True]
  _, _, listed = _views(client, auth, chat_id)
  assert listed["owner_input_kind"] is None


@pytest.mark.asyncio
async def test_a_reworded_or_new_question_needs_the_owner_again(
  client, auth, chat, db, run_auth, monkeypatch,
):
  chat_id = await _shown_two(db, chat, monkeypatch)
  assert _mute(client, auth, chat_id).status_code == 200
  assert inputs.start_turn(chat_id, "reword-turn")
  with SessionLocal() as session:
    agent = inputs.agent_auth(session, chat_id, "reword-turn")
  revised = inputs.edit(client, chat_id, agent, op="update", key="tone",
                        prompt="How formal should the changelog and the announcement be?")
  assert revised.status_code == 200, revised.text
  await inputs.complete_turn(chat_id, monkeypatch, "reword-turn", "Reworded.")

  view = inputs.shown(chat_id)
  assert inputs.entry(view, "release-target").get("muted") is True
  assert "muted" not in inputs.entry(view, "tone")
  _, _, listed = _views(client, auth, chat_id)
  assert listed["owner_input_kind"] == "question"

  # Muting again, then a new question: the chat needs the owner again.
  assert _mute(client, auth, chat_id).status_code == 200
  _, _, listed = _views(client, auth, chat_id)
  assert listed["owner_input_kind"] is None
  assert inputs.start_turn(chat_id, "ask-turn")
  with SessionLocal() as session:
    agent = inputs.agent_auth(session, chat_id, "ask-turn")
  added = inputs.edit(client, chat_id, agent, op="add", key="notes", prompt="Anything to add?")
  assert added.status_code == 200, added.text
  await inputs.complete_turn(chat_id, monkeypatch, "ask-turn", "One more.")
  view = inputs.shown(chat_id)
  assert "muted" not in inputs.entry(view, "notes")
  assert inputs.entry(view, "release-target").get("muted") is True
  _, _, listed = _views(client, auth, chat_id)
  assert listed["owner_input_kind"] == "question"


@pytest.mark.asyncio
async def test_a_mute_for_wording_not_shown_or_a_closed_request_changes_nothing(
  client, auth, chat, db, run_auth, monkeypatch, no_wake,
):
  chat_id = await _shown_two(db, chat, monkeypatch)
  version = client.get(f"/api/chats/{chat_id}/runtime", headers=auth).json()["owner_requests_version"]

  stale = _mute(client, auth, chat_id, keys=("tone",), revision=7)

  assert stale.status_code == 200, stale.text
  assert stale.json()["requests_version"] == version
  assert all("muted" not in item for item in stale.json()["requests"])
  closed_id = inputs.request_row("tone").id
  assert inputs.answer(client, auth, chat_id, inputs.item("tone", text="Plain")).status_code == 202
  after_answer = _mute(client, auth, chat_id, keys=("tone",))
  assert after_answer.status_code == 200
  with SessionLocal() as session:
    row = session.get(models.OwnerInputRequest, closed_id)
    assert row.status == "answered" and not requests.is_muted(row)


def test_a_mute_names_at_least_one_request(client, auth, chat):
  response = client.post(f"/api/chats/{chat.id}/input-requests/mute", headers=auth,
                         json={"muted": True, "requests": []})
  assert response.status_code == 422


@pytest.mark.asyncio
async def test_a_goal_waiting_only_on_muted_questions_still_waits_and_says_so_quietly(
  client, auth, chat, db, monkeypatch,
):
  from app.chat_writer import StartTurn
  from app.goal_plans import presented_goal

  goal_run = "goal-mute-run"
  get_writer().submit(StartTurn(
    chat_id=chat.id, run_token=goal_run,
    user_msg={"role": "user", "content": "Finish the release", "ts": 1},
  )).result(timeout=5)
  run = db.get(models.ChatRun, goal_run)
  run.goal_id, run.goal_objective, run.provider_execution_admitted = (
    "goal-mute", "Finish the release", True)
  db.add(models.ChatGoal(id="goal-mute", chat_id=chat.id, objective="Finish the release",
                         status="open", revision=1, plan_json={"version": 1, "tasks": [
                           {"id": "deploy", "title": "Deploy", "status": "running",
                            "depends_on": []}]}))
  db.commit()
  for key, spec in (("release-target", CHOICE), ("tone", {"prompt": "How formal?"})):
    requests.record_request(db, chat_id=chat.id, run_id=None, goal_id="goal-mute", key=key, spec=spec)
  chat_id = chat.id
  await inputs.complete_turn(chat_id, monkeypatch, goal_run, "Waiting on you.", db=db)

  def handoff():
    get_writer().submit(Barrier()).result(timeout=5)
    with SessionLocal() as session:
      return (presented_goal(session, chat_id)["handoff"],
              requests.goal_waits_on_owner_requests(session, chat_id, "goal-mute"))

  assert handoff() == ({"kind": "owner_input", "reason": "saved_card"}, True)
  assert _mute(client, auth, chat_id, keys=("release-target",)).status_code == 200
  # One of two muted: it still asks for the owner.
  assert handoff() == ({"kind": "owner_input", "reason": "saved_card"}, True)
  assert _mute(client, auth, chat_id, keys=("tone",)).status_code == 200
  # All muted: settlement still sees the owner's move; only the label is quiet.
  assert handoff() == ({"kind": "owner_input", "reason": "saved_card", "muted": True}, True)


@pytest.mark.asyncio
async def test_only_the_owner_mutes(client, auth, chat, db, run_auth, monkeypatch):
  chat_id = await _shown_two(db, chat, monkeypatch)
  assert inputs.start_turn(chat_id, "agent-turn")
  with SessionLocal() as session:
    agent = inputs.agent_auth(session, chat_id, "agent-turn")

  refused = _mute(client, agent, chat_id)

  assert refused.status_code in (401, 403), refused.text
  assert all("muted" not in item for item in inputs.shown(chat_id))


@pytest.mark.asyncio
async def test_a_shared_browser_guest_cannot_mute(client, auth, chat, db, run_auth, monkeypatch):
  from types import SimpleNamespace
  from fastapi import HTTPException
  from app import schemas
  from app.deps import Principal
  from app.routes import chats_stream
  chat_id = await _shown_two(db, chat, monkeypatch)
  row = inputs.request_row("tone")
  guest = Principal(owner=None, app_id=None, scope="owner", browser=SimpleNamespace(grant_id="grant"))
  body = schemas.OwnerRequestsMute(muted=True, requests=[{"request_id": row.id, "revision": row.revision}])

  with pytest.raises(HTTPException) as refused:
    await chats_stream.mute_owner_requests(body, chat_id, guest, db)

  assert refused.value.status_code == 403
  assert all("muted" not in item for item in inputs.shown(chat_id))


@pytest.mark.asyncio
async def test_a_muted_request_keeps_a_review_chats_next_move(
  client, auth, chat, db, run_auth, monkeypatch,
):
  """Contribute's review lifecycle reads the agent's situation, not the
  owner's attention: muting must not make a waiting review chat look ended."""
  from app.routes import contribution_reviews
  chat_id = await _shown_two(db, chat, monkeypatch)

  def review_view():
    get_writer().submit(Barrier()).result(timeout=5)
    with SessionLocal() as session:
      row = session.get(models.Chat, chat_id)
      return (contribution_reviews._chat_handoff(session, row)["kind"],
              contribution_reviews._has_next_move(session, row),
              contribution_reviews._listed_chat_handoffs(session, {chat_id})(row)["kind"])

  assert review_view() == ("owner_input", True, "owner_input")
  assert _mute(client, auth, chat_id).status_code == 200

  assert review_view() == ("owner_input", True, "owner_input")
