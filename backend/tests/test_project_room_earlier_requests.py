"""Owner requests recorded before a project was shared may hold what an agent
read with the owner's whole reach. The project's room never gets them or their
answers; the owner still sees and answers them, and an agent they trust again
gets them back."""

import pytest

from app import models, owner_input_requests as requests, project_agent_access, transcript_rows
from app.chat_writer import AppendPending, get_writer
from app.compaction_context import compaction_context
from tests.goal_fixtures import persist_goal_fixture
from tests.owner_input_fixtures import item
from tests.test_project_agent_access import (
  PACKAGES, _bare_chat, _project, _room_key, _run_turn, _share, _talked, _trust, _unshare,
)

ASKED = "SECRET question from the owner's other files"
OPTION = "SECRET option"
TYPED = "SECRET reply"


def _run(db, chat, run_id="private-run"):
  db.add(models.ChatRun(id=run_id, root_run_id=run_id, chat_id=chat.id, provider="claude",
                        status="completed"))
  db.commit()
  return run_id


def _ask(db, chat, key, run_id, prompt=ASKED, **more):
  row, _ = requests.record_request(
    db, chat_id=chat.id, run_id=run_id, goal_id=more.pop("goal_id", None), key=key,
    spec={"prompt": prompt, **more.pop("spec", {})}, **more)
  row.shown_revision = row.revision
  db.commit()
  return row


def _answer(chat, *answers):
  get_writer().submit(AppendPending(
    chat_id=chat.id, front=True, owner_answers=list(answers), owner_input=True,
    user_msg={"role": "user", "hidden": True, "kind": "continuation",
              "continuation_reason": "question_answer", "content": ""},
  )).result(timeout=5)


def _room_run(db, chat):
  db.expire_all()
  return db.get(models.Chat, chat.id).room_start["run"]


def _told(call):
  return call["user_message"] + call["skill_text"]


@pytest.mark.asyncio
async def test_a_room_gets_its_own_requests_and_none_from_before_it(client, auth, db, monkeypatch):
  project = _project(client, auth)
  chat = _bare_chat(db, project["id"])
  private = _run(db, chat)
  _ask(db, chat, "secret-open", private, spec={"options": [{"label": OPTION}]})
  _ask(db, chat, "secret-done", private, prompt="Other SECRET")
  _answer(chat, item("secret-done", text=TYPED))
  chat.pending_messages = []
  db.commit()
  member = _share(client, auth, project["id"])

  first = await _run_turn(chat.id, monkeypatch)
  assert "SECRET" not in _told(first) and "secret-" not in _told(first)
  _ask(db, chat, "room-open", _room_run(db, chat), prompt="Which colour?")
  second = await _run_turn(chat.id, monkeypatch)
  assert "Which colour?" in second["user_message"]
  assert "SECRET" not in _told(second) and "secret-" not in _told(second)
  # The same after a compaction, and for the owner's tool list.
  assert "Which colour?" in (refreshed := compaction_context(db, chat.id, None, delegated=False))
  assert "secret-" not in refreshed
  assert [row["key"] for row in requests.list_snapshot(db, chat.id)["open"]] == ["room-open"]
  # The owner still sees both.
  assert {row["key"] for row in requests.owner_requests(db, db.get(models.Chat, chat.id))} == {
    "secret-open", "room-open"}

  _unshare(client, auth, project["id"], member)
  assert "SECRET" not in _told(await _run_turn(chat.id, monkeypatch))
  _trust(client, auth, project["id"])
  trusted = await _run_turn(chat.id, monkeypatch)
  assert ASKED in trusted["user_message"] and "Which colour?" in trusted["user_message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("answered", ["before sharing", "after sharing"])
async def test_an_answer_to_an_earlier_request_stays_private(
  client, auth, db, monkeypatch, answered,
):
  project = _project(client, auth)
  chat = _talked(db, project["id"], ("user", 1), ("assistant", 2))
  _ask(db, chat, "secret-typed", _run(db, chat))
  if answered == "before sharing":  # and still queued when the room starts
    _answer(chat, item("secret-typed", text=TYPED))
  _share(client, auth, project["id"])
  if answered == "after sharing":
    await _run_turn(chat.id, monkeypatch)
    _answer(chat, item("secret-typed", text=TYPED))

  told = await _run_turn(chat.id, monkeypatch, queued=True)
  assert "SECRET" not in _told(told) and "secret-typed" not in _told(told)
  assert "from before this project was shared" in told["user_message"]
  # Nor when a later turn recalls the conversation.
  db.expire_all()
  transcript_rows.append(db, db.get(models.Chat, chat.id), {
    "role": "assistant", "kind": "compaction", "content": "All of it.", "ts": 20, "id": "brief"})
  db.commit()
  later = await _run_turn(chat.id, monkeypatch)
  assert "from before this project was shared" in later["user_message"]
  assert "SECRET" not in _told(later)
  # The owner's own record keeps both.
  [saved] = [row for row in transcript_rows.history(db.get(models.Chat, chat.id))
             if row.get("owner_answers")]
  assert ASKED in saved["content"] and TYPED in saved["content"]


@pytest.mark.asyncio
async def test_a_room_gets_the_answers_to_its_own_requests(client, auth, db, monkeypatch):
  project = _project(client, auth)
  chat = _bare_chat(db, project["id"])
  _ask(db, chat, "secret-open", _run(db, chat))
  _share(client, auth, project["id"])
  await _run_turn(chat.id, monkeypatch)
  room = _room_run(db, chat)
  _ask(db, chat, "colour", room, prompt="Which colour?")
  _ask(db, chat, "size", room, prompt="Which size?")

  _answer(chat, item("secret-open", text=TYPED), item("colour", text="Blue"))
  _answer(chat, item("size", text="Large"))
  told = (await _run_turn(chat.id, monkeypatch, queued=True))["user_message"]
  db.expire_all()
  if db.get(models.Chat, chat.id).pending_messages:
    told += (await _run_turn(chat.id, monkeypatch, queued=True))["user_message"]
  assert "Which colour?" in told and "> Blue" in told
  assert "Which size?" in told and "> Large" in told
  assert "SECRET" not in told and "from before this project was shared" in told


@pytest.mark.asyncio
async def test_an_answer_to_a_turn_ending_card_from_before_sharing_stays_private(
  client, auth, db, monkeypatch,
):
  project = _project(client, auth)
  chat = _bare_chat(db, project["id"])
  private = _run(db, chat)
  _share(client, auth, project["id"])
  chat.pending_messages = [{
    "role": "user", "hidden": True, "kind": "continuation", "ts": 5, "cid": "card",
    "continuation_reason": "question_answer", "source_work_id": private,
    "content": f"- {ASKED}: {TYPED}",
  }]
  db.commit()
  told = await _run_turn(chat.id, monkeypatch, queued=True)
  assert "SECRET" not in _told(told)
  assert "from before this project was shared" in told["user_message"]


def test_a_rooms_edits_never_reach_an_earlier_request(client, auth, db):
  project = _project(client, auth)
  chat = _bare_chat(db, project["id"])
  private = _run(db, chat)
  earlier = _ask(db, chat, "colour", private)
  _share(client, auth, project["id"])
  key, _chat, run = _room_key(db, project["id"], "edit", "ask", PACKAGES, "web", chat=chat)
  project_agent_access.start_in_room(
    db, chat.id, project_agent_access.place_in_room(db, chat, run.id, 0, None))

  def edit(**body):
    return client.post(f"/api/chats/{chat.id}/input-requests",
                       headers={"Authorization": f"Bearer {key}"}, json=body)

  for body in (
    {"op": "add", "key": "colour", "prompt": "Which colour?"},
    {"op": "update", "key": "colour", "prompt": "Which colour?"},
    {"op": "withdraw", "key": "colour", "reason": "Not needed"},
    {"op": "resolve", "key": "colour", "answer": "Blue", "source": "found", "reason": "Guess"},
  ):
    refused = edit(**body)
    assert refused.status_code == 422 and "use another key" in refused.text, refused.text
    assert "SECRET" not in refused.text
  db.refresh(earlier)
  assert (earlier.status, earlier.revision, earlier.spec_json["prompt"]) == ("open", 1, ASKED)

  added = edit(op="add", key="paint", prompt="Which colour?")
  assert added.status_code == 200, added.text
  assert [row["key"] for row in added.json()["open"]] == ["paint"]
  assert edit(op="withdraw", key="paint", reason="Not needed").status_code == 200


def test_an_earlier_request_still_holds_its_task_without_naming_itself(client, auth, db):
  project = _project(client, auth)
  chat = _bare_chat(db, project["id"])
  run = db.get(models.ChatRun, _run(db, chat))
  run.goal_id, run.goal_objective = "goal", "Build the site"
  persist_goal_fixture(db, run)
  _ask(db, chat, "secret-open", run.id, goal_id="goal")
  goal = db.get(models.ChatGoal, "goal")
  row = db.query(models.OwnerInputRequest).one()
  row.blocks_json = {"tasks": ["build"]}
  db.commit()
  edits = [{"id": "build", "status": "completed"}]
  with pytest.raises(requests.RequestError, match="secret-open"):
    requests.require_tasks_not_waiting_on_owner(db, goal, edits, completing=False)
  _share(client, auth, project["id"])
  with pytest.raises(requests.RequestError, match="from before this project was shared") as held:
    requests.require_tasks_not_waiting_on_owner(db, goal, edits, completing=False)
  assert "secret-open" not in str(held.value)


@pytest.mark.asyncio
async def test_a_room_started_before_places_named_their_run_keeps_its_requests(
  client, auth, db, monkeypatch,
):
  project = _project(client, auth)
  chat = _bare_chat(db, project["id"])
  _ask(db, chat, "secret-open", _run(db, chat))
  _share(client, auth, project["id"])
  await _run_turn(chat.id, monkeypatch)
  room = _room_run(db, chat)
  _ask(db, chat, "room-open", room, prompt="Which colour?")
  chat = db.get(models.Chat, chat.id)
  transcript_rows.append(db, chat, {"role": "assistant", "id": room, "content": "Done.", "ts": 9})
  # As the 0144 migration saved it.
  chat.room_start = {k: v for k, v in chat.room_start.items() if k in ("access", "rows")}
  db.commit()
  assert [row["key"] for row in requests.list_snapshot(db, chat.id)["open"]] == ["room-open"]
