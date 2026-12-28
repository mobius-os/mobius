"""Owner requests recorded before a project was shared may hold what an agent
read with the owner's whole reach. The project's room never gets them or their
answers; the owner still sees and answers them, and an agent they trust again
gets them back."""

import re
from datetime import timedelta

import pytest

from app import (
  chat as chat_module, models, owner_input_requests as requests, project_agent_access, transcript_rows,
)
from app.chat_writer import (
  AppendPending, RecoverWedgedRun, StartContinuation, StartTurn, get_writer,
)
from app.compaction_context import compaction_context
from app.routes.chats_stream import _content_with_uploads
from app.timeutil import now_naive_utc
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


def _answer(chat, *answers, files=()):
  """The owner's answers, queued as the route does; ``files`` name them by position."""
  attachments = [{"name": name, "request_id": given["request_id"]}
                 for given, name in zip(answers, files)]
  get_writer().submit(AppendPending(
    chat_id=chat.id, front=True, owner_answers=list(answers), owner_input=True,
    user_msg={"role": "user", "hidden": True, "kind": "continuation", "attachments": attachments,
              "continuation_reason": "question_answer",
              "content": _content_with_uploads(chat, "", attachments)},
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


def _upload(client, auth, chat, name):
  sent = client.post(f"/api/chats/{chat.id}/uploads", headers=auth,
                     files=[("files", (name, name.encode(), "text/plain"))])
  assert sent.status_code == 200, sent.text


def _given(call):
  """The files a room's agent can open; its messages list no others."""
  folder = call["app_room"].uploads
  assert str(folder) in call["app_room"].fence_args() and folder.name != "uploads"
  names = {path.name for path in folder.iterdir()}
  listed = re.findall(r"^- (\S+) → (\S+) \(text/plain, ", call["user_message"], re.MULTILINE)
  assert all(path == str(folder / name) and name in names for name, path in listed)
  assert all((folder / name).read_text() == name for name in names)
  return names


@pytest.mark.asyncio
@pytest.mark.parametrize("together", [False, True])
async def test_a_file_answering_an_earlier_request_stays_private(
  client, auth, db, monkeypatch, together,
):
  project = _project(client, auth)
  chat = _bare_chat(db, project["id"])
  _ask(db, chat, "secret-open", _run(db, chat))
  _share(client, auth, project["id"])
  await _run_turn(chat.id, monkeypatch)
  _ask(db, chat, "colour", _room_run(db, chat), prompt="Which colour?")
  for name in ("SECRET.txt", "blue.txt"):
    _upload(client, auth, chat, name)

  db.expire_all()
  chat = db.get(models.Chat, chat.id)
  secret, colour = item("secret-open", text=TYPED), item("colour", text="Blue")
  if together:
    _answer(chat, secret, colour, files=["SECRET.txt", "blue.txt"])
  else:
    _answer(chat, secret, files=["SECRET.txt"])
    told = await _run_turn(chat.id, monkeypatch, queued=True)
    assert "SECRET" not in _told(told) and _given(told) == set()
    db.expire_all()
    _answer(db.get(models.Chat, chat.id), colour, files=["blue.txt"])
  told = await _run_turn(chat.id, monkeypatch, queued=True)
  assert "SECRET" not in _told(told) and _given(told) == {"blue.txt"}
  assert "- blue.txt → " in told["user_message"] and "> Blue" in told["user_message"]
  later = await _run_turn(chat.id, monkeypatch)
  assert "SECRET" not in _told(later) and _given(later) == {"blue.txt"}


@pytest.mark.asyncio
async def test_a_file_sent_before_sharing_stays_private(client, auth, db, monkeypatch):
  project = _project(client, auth)
  chat = _bare_chat(db, project["id"])

  async def send(name, cid):
    _upload(client, auth, chat, name)
    db.expire_all()
    files = [{"name": name}, {"name": "../../../outside.txt"}]
    get_writer().submit(AppendPending(chat_id=chat.id, user_msg={
      "role": "user", "cid": cid, "ts": 5, "attachments": files,
      "content": _content_with_uploads(db.get(models.Chat, chat.id), "Read it.", files),
    })).result(timeout=5)
    return await _run_turn(chat.id, monkeypatch, queued=True)

  assert "SECRET.txt" in (await send("SECRET.txt", "before"))["user_message"]
  member = _share(client, auth, project["id"])
  shared = await send("plan.txt", "after")
  assert "SECRET" not in _told(shared) and _given(shared) == {"plan.txt"}
  assert "- plan.txt → " in shared["user_message"]
  _upload(client, auth, chat, "draft.txt")
  assert _given(await _run_turn(chat.id, monkeypatch)) == {"plan.txt"}
  _unshare(client, auth, project["id"], member)
  _trust(client, auth, project["id"])
  assert "/uploads/SECRET.txt" in (await send("last.txt", "again"))["user_message"]


@pytest.mark.asyncio
async def test_a_file_sent_into_a_running_turn_is_given_to_the_room(client, auth, db, monkeypatch):
  from app.room_files import steered_into_room
  project = _project(client, auth)
  chat = _bare_chat(db, project["id"])
  _upload(client, auth, chat, "SECRET.txt")
  _upload(client, auth, chat, "plan.txt")
  db.expire_all()
  chat = db.get(models.Chat, chat.id)
  chat.uploads = [{**entry, "claimed": True} for entry in chat.uploads]
  db.commit()
  files = [{"name": "plan.txt"}]
  row = {"role": "user", "attachments": files, "content": _content_with_uploads(chat, "This one.", files)}
  assert steered_into_room(db, chat.id, [row], row["content"]) == row["content"]

  _share(client, auth, project["id"])
  room = (await _run_turn(chat.id, monkeypatch))["app_room"]
  db.expire_all()
  steered = steered_into_room(db, chat.id, [row], row["content"])
  assert "SECRET" not in steered and f"→ {room.uploads / 'plan.txt'} (" in steered
  assert "attached to this message" in steered
  assert [path.name for path in room.uploads.iterdir()] == ["plan.txt"]


@pytest.mark.asyncio
@pytest.mark.parametrize("resumed", ["by the owner", "by itself"])
@pytest.mark.parametrize("first", [True, False])
async def test_a_turn_paused_before_it_started_still_gets_its_file(
  client, auth, db, monkeypatch, first, resumed,
):
  project = _project(client, auth)
  chat = _bare_chat(db, project["id"])

  def message(name):
    _upload(client, auth, chat, name)
    db.expire_all()
    files = [{"name": name}]
    return {"role": "user", "cid": name, "ts": 5, "attachments": files,
            "content": _content_with_uploads(db.get(models.Chat, chat.id), f"Read {name}.", files)}

  def start(name):
    sent = message(name)
    return lambda run_id: StartTurn(chat_id=chat.id, run_token=run_id, user_msg=sent)

  def replied(ts):  # as every turn that reached its agent
    db.expire_all()
    transcript_rows.append(db, db.get(models.Chat, chat.id), {
      "role": "assistant", "id": f"reply-{ts}", "content": "Done.", "ts": ts})
    db.commit()

  await _run_turn(chat.id, monkeypatch, start=start("SECRET.txt"))
  replied(6)
  _share(client, auth, project["id"])
  if not first:
    await _run_turn(chat.id, monkeypatch)
    replied(7)
  get_writer().submit(start("plan.txt")("paused")).result(timeout=5)
  due = now_naive_utc() + timedelta(seconds=60)
  get_writer().submit(RecoverWedgedRun(
    chat_id=chat.id, run_token="paused", parked_until=due, park_reason="storage",
    interruption_block=chat_module._park_event("Waiting for space.", due, "storage"),
  )).result(timeout=5)

  def resume(run_id):
    if resumed == "by the owner":
      return StartTurn(chat_id=chat.id, run_token=run_id, resume_run_id="paused", owner_input=True, user_msg={
        "role": "user", "content": "", "kind": "continuation", "continuation_reason": "manual",
        "cid": "resume", "ts": 10})
    return StartContinuation(chat_id=chat.id, run_token=run_id, root_run_id="paused", cid="resume",
                             reason="storage", supersedes_run_token="paused")

  if resumed == "by itself":
    db.expire_all()
    db.get(models.ChatRun, "paused").status = "resume_pending"
    db.commit()
  told = await _run_turn(chat.id, monkeypatch, start=resume)
  assert "Read plan.txt." in told["user_message"] and "- plan.txt → " in told["user_message"]
  assert "SECRET" not in _told(told) and _given(told) == {"plan.txt"}
  later = await _run_turn(chat.id, monkeypatch)
  assert "SECRET" not in _told(later) and _given(later) == {"plan.txt"}


def test_a_rooms_edits_never_reach_an_earlier_request(client, auth, db):
  project = _project(client, auth)
  chat = _bare_chat(db, project["id"])
  private = _run(db, chat)
  earlier = _ask(db, chat, "colour", private)
  _share(client, auth, project["id"])
  key, _chat, run = _room_key(db, project["id"], "edit", "ask", PACKAGES, "web", chat=chat)
  project_agent_access.start_in_room(
    db, chat.id, run.id, project["id"], project_agent_access.place_in_room(db, chat, run.id, 0, None))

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
  persist_goal_fixture(db, run, plan={"tasks": [{"id": "build", "title": "Build", "status": "pending"}]})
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
  with pytest.raises(requests.RequestError, match="the owner has to answer") as held:
    requests.require_tasks_not_waiting_on_owner(db, goal, [], completing=True)
  assert "secret-open" not in str(held.value) and "withdraw" not in str(held.value)


def test_too_many_requests_says_which_ones_the_agent_can_withdraw(client, auth, db, monkeypatch):
  monkeypatch.setattr(requests, "MAX_OPEN_REQUESTS", 2)
  project = _project(client, auth)
  chat = _bare_chat(db, project["id"])
  private = _run(db, chat)
  _ask(db, chat, "secret-1", private)
  _ask(db, chat, "secret-2", private, prompt="Other SECRET")

  def refusal():
    with pytest.raises(requests.RequestError, match="already has 2 open requests") as refused:
      requests.require_can_add(db, chat.id, {"prompt": "Which colour?"})
    return str(refused.value)

  assert "withdraw or merge" in refusal()
  _share(client, auth, project["id"])
  assert "only the owner can answer" in refusal() and "withdraw" not in refusal()


def test_an_earlier_approval_is_not_named_when_its_action_is_completed(client, auth, db):
  project = _project(client, auth)
  chat = _bare_chat(db, project["id"])
  _ask(db, chat, "secret-approval", _run(db, chat), spec={
    "kind": "approval", "work_key": "site:publish",
    "options": [{"label": "Publish"}, {"label": "Not now"}]})
  with pytest.raises(requests.RequestError, match="secret-approval"):
    requests.require_approval_answered(db, chat.id, "site:publish")
  _share(client, auth, project["id"])
  with pytest.raises(requests.RequestError, match="from before this project was shared") as refused:
    requests.require_approval_answered(db, chat.id, "site:publish")
  assert "secret-approval" not in str(refused.value)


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
