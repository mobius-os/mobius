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
    assert requests.needs_owner_chat_ids(session, [chat_id]) == set()
    # What the agent's own facts read still counts them as shown.
    assert requests.owner_waiting(session, chat_id) is True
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
    assert requests.needs_owner_chat_ids(session, [chat_id]) == {chat_id}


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
async def test_a_reword_muted_before_its_turn_ends_is_not_pushed(
  client, auth, chat, db, run_auth, monkeypatch,
):
  # Engaged in the block mid-run, the owner saw the reword at once and
  # set exactly that wording aside: the turn end stamps it shown, quietly.
  chat_id = await _shown_two(db, chat, monkeypatch)
  assert inputs.start_turn(chat_id, "reword-turn")
  with SessionLocal() as session:
    agent = inputs.agent_auth(session, chat_id, "reword-turn")
  assert inputs.edit(client, chat_id, agent, op="update", key="tone",
                     prompt="How formal should the notes be?").status_code == 200
  assert _mute(client, auth, chat_id, keys=("tone",)).status_code == 200
  pushed = []

  async def record_push(chat_id, shown):
    pushed.append(shown)

  monkeypatch.setattr("app.owner_input.notify_owner_requests", record_push)
  await inputs.complete_turn(chat_id, monkeypatch, "reword-turn", "Reworded.", side_tasks=True)
  assert pushed == []
  row = inputs.request_row("tone")
  assert (row.shown_revision, row.muted_revision) == (2, 2)
  assert inputs.entry(inputs.shown(chat_id), "tone").get("muted") is True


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
  # The new wording is shown at once, and needs the owner at once.
  view = inputs.shown(chat_id)
  assert "muted" not in inputs.entry(view, "tone")
  assert inputs.entry(view, "release-target").get("muted") is True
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
async def test_a_muted_request_stops_the_store_asking_about_a_blocked_update(
  client, auth, chat, db, run_auth, monkeypatch,
):
  """The Store asks for the owner while the chat list does, and still knows
  that the chat fixing the update waits for an answer afterwards."""
  from app.routes import apps
  chat_id = await _shown_two(db, chat, monkeypatch)
  app = models.App(name="Blocked", slug="blocked", description="", jsx_source="",
                   source_dir="/data/apps/blocked", conflict_resolver_chat_id=chat_id,
                   conflict_resolver_upstream_commit="a" * 40)
  db.add(app)
  db.commit()
  app_id = app.id

  def resolver():
    get_writer().submit(Barrier()).result(timeout=5)
    found = apps._pending_update_resolver(app_id, "a" * 40)
    return found.handoff, found.awaiting_owner, found.needs_owner

  assert resolver() == ("owner_input", True, True)
  assert _mute(client, auth, chat_id).status_code == 200
  assert resolver() == ("owner_input", True, False)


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


@pytest.mark.asyncio
async def test_a_mute_is_its_own_column_and_a_new_show_needs_the_owner_with_nothing_cleared(
  client, auth, chat, db, run_auth, monkeypatch,
):
  chat_id = await _shown_two(db, chat, monkeypatch)
  assert _mute(client, auth, chat_id, keys=("tone",)).status_code == 200
  with SessionLocal() as session:
    row = requests.open_request_by_key(session, chat_id, "tone")
    assert row.muted_revision == row.shown_revision == 1
    # No wording copy is kept any more, so no private key rides in one.
    assert row.shown_spec_json is None
    assert requests.needs_owner_chat_ids(session, [chat_id]) == {chat_id}

  assert _mute(client, auth, chat_id, keys=("release-target",)).status_code == 200
  with SessionLocal() as session:
    assert requests.needs_owner_chat_ids(session, [chat_id]) == set()
    assert requests.owner_waiting_chat_ids(session, [chat_id]) == {chat_id}

  assert inputs.start_turn(chat_id, "reword-turn")
  with SessionLocal() as session:
    agent = inputs.agent_auth(session, chat_id, "reword-turn")
  assert inputs.edit(client, chat_id, agent, op="update", key="tone",
                     prompt="How formal should the notes be?").status_code == 200
  await inputs.complete_turn(chat_id, monkeypatch, "reword-turn", "Reworded.")
  with SessionLocal() as session:
    row = requests.open_request_by_key(session, chat_id, "tone")
    # The old mute stays written; it no longer matches what is shown.
    assert (row.muted_revision, row.shown_revision) == (1, 2)
    assert requests.needs_owner_chat_ids(session, [chat_id]) == {chat_id}


@pytest.mark.asyncio
async def test_the_migration_keeps_a_mute_saved_in_the_shown_spec(
  client, auth, chat, db, run_auth, monkeypatch,
):
  from sqlalchemy import text
  from app.database import engine
  from app.schema_migrations import _add_owner_input_muted_revision
  chat_id = await _shown_two(db, chat, monkeypatch)
  with SessionLocal() as session:
    tone = requests.open_request_by_key(session, chat_id, "tone")
    target = requests.open_request_by_key(session, chat_id, "release-target")
    # As the previous release stored them: tone muted at its shown revision,
    # release-target muted at a revision since replaced.
    tone.shown_spec_json = {**tone.spec_json, "_muted_revision": 1}
    target.shown_spec_json = {**target.spec_json, "_muted_revision": 0}
    session.commit()
  # The previous release's table, without the column.
  with engine.begin() as conn:
    conn.execute(text("ALTER TABLE owner_input_requests DROP COLUMN muted_revision"))

  _add_owner_input_muted_revision(engine)
  _add_owner_input_muted_revision(engine)

  with SessionLocal() as session:
    assert requests.open_request_by_key(session, chat_id, "tone").muted_revision == 1
    assert requests.open_request_by_key(session, chat_id, "release-target").muted_revision == 0
  view = inputs.shown(chat_id)
  assert inputs.entry(view, "tone").get("muted") is True
  assert "muted" not in inputs.entry(view, "release-target")

  # Unmuted since, the request stays unmuted when the migration runs again
  # (an install that ran it under an earlier version id): the old key is
  # still in the shown spec, but a table with the column is never copied.
  assert _mute(client, auth, chat_id, muted=False, keys=("tone",)).status_code == 200
  _add_owner_input_muted_revision(engine)
  with SessionLocal() as session:
    assert requests.open_request_by_key(session, chat_id, "tone").muted_revision is None
  assert "muted" not in inputs.entry(inputs.shown(chat_id), "tone")


def _app_chat(client, owner_token, db, chat):
  """Make the test chat an app's hidden chat; the app's headers."""
  from test_app_fixtures import create_local_app
  owner = {"Authorization": f"Bearer {owner_token}"}
  app_id = create_local_app(client, owner, name="asking-app")["id"]
  token = client.post("/api/auth/app-token", json={"app_id": app_id}, headers=owner).json()["token"]
  row = db.get(models.Chat, chat.id)
  row.created_by_app_id = app_id
  db.commit()
  return {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
async def test_a_mute_keeps_an_app_chat_awaiting_its_owner_and_only_clears_needs_owner(
  client, auth, owner_token, chat, db, run_auth, monkeypatch, no_wake,
):
  """`awaiting_owner` is the chat's lifecycle (an app keeps a chat alive on
  it); `needs_owner` is the owner's attention, which a mute clears."""
  app = _app_chat(client, owner_token, db, chat)
  chat_id = await _shown_two(db, chat, monkeypatch)

  def summary():
    return next(row for row in client.get("/api/app-chats", headers=app).json() if row["id"] == chat_id)

  assert (summary()["awaiting_owner"], summary()["needs_owner"]) == (True, True)
  assert _mute(client, auth, chat_id).status_code == 200
  assert (summary()["awaiting_owner"], summary()["needs_owner"]) == (True, False)
  assert inputs.answer(client, auth, chat_id, inputs.item("tone", text="Plain"),
                       inputs.item("release-target", selected=["0"])).status_code == 202
  assert (summary()["awaiting_owner"], summary()["needs_owner"]) == (False, False)


@pytest.mark.asyncio
async def test_a_mute_response_never_pairs_older_rows_with_a_newer_version(
  client, auth, chat, db, run_auth, monkeypatch,
):
  """A change committed while the response is read can make its rows newer
  than its version, never older: a view keeps an equal version's rows, so
  older rows under a newer version would stick."""
  chat_id = await _shown_two(db, chat, monkeypatch)
  tone_id = inputs.request_row("tone").id
  real_entry, raced = requests._entry, []

  def entry_racing_a_concurrent_mute(row, receipt, wait):
    if not raced:
      raced.append(True)
      with SessionLocal() as other:
        other.get(models.OwnerInputRequest, tone_id).muted_revision = 1
        requests.bump_owner_requests_version(other, chat_id)
        other.commit()
        raced.append(other.get(models.Chat, chat_id).owner_requests_version)
    return real_entry(row, receipt, wait)

  # Race the response's own read, not the push's.
  monkeypatch.setattr("app.chat.publish_owner_requests_changed", lambda chat_id: None)
  monkeypatch.setattr(requests, "_entry", entry_racing_a_concurrent_mute)
  response = _mute(client, auth, chat_id, keys=("release-target",))

  assert response.status_code == 200, response.text
  body = response.json()
  version_after_race = raced[1]
  tone = next(item for item in body["requests"] if item["id"] == tone_id)
  assert body["requests_version"] < version_after_race or tone.get("muted") is True
