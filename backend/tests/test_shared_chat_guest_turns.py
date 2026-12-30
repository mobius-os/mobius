"""A guest's turns, ids, files and public reach.

A guest's Stop ends only a live turn guests alone started; a guest's message
id has the shell's format and a repeated id is a retry only for the same
sender; a guest's direct steer follows the chat's steering and the owner's
queue; public stream counts come back however a response ends; public media
comes only from the agent's prose; a guest's files are their own; and a
guest's words never name the chat.
"""
from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest

from app import chat as chat_module
from app import chat_authors, models
from app.chat_writer import AppendPending, AppendSteeredUserMessage, PromotePending, PromoteRunToGoal, get_writer
from app.config import get_settings
from app.main import app
from app.routes import chat_public, chats_stream
from tests.test_shared_chat_guests import _directory, guest  # noqa: F401

PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 64


def _cid() -> str:
  return str(uuid.uuid4())


def _pending(db, chat_id):
  db.expire_all()
  return db.get(models.Chat, chat_id).pending_messages or []


def _member(db, guest):
  member = db.get(models.ChatShareMember, guest["member"])
  return chat_authors.author("guest", member.handle, member.id)


def _run(db, chat, run_id, status="running", **fields):
  run = models.ChatRun(id=run_id, root_run_id=run_id, chat_id=chat.id, status=status,
                       started_at=datetime.now(UTC), provider="claude", **fields)
  db.add(run)
  db.commit()
  return run


# -- A guest's Stop ends only a live turn guests alone started ---------------------------

@pytest.mark.parametrize("status,reason", [("parked", "rate_limit"), ("resume_pending", None)])
def test_a_guests_stop_leaves_a_parked_or_resume_pending_run(client, chat, db, guest, status, reason):
  _run(db, chat, "owner-parked", status=status, park_reason=reason, started_by_guests=True)
  res = client.post("/api/chat/stop", headers=guest["headers"], json={"chat_id": chat.id})
  assert res.status_code == 200, res.text
  assert res.json()["stopped"] is False
  db.expire_all()
  assert db.get(models.ChatRun, "owner-parked").status == status


@pytest.mark.parametrize("started_by_guests,expected", [(None, False), (False, False), (True, True)])
def test_a_guests_stop_needs_a_live_turn_guests_alone_started(
  client, chat, db, guest, monkeypatch, started_by_guests, expected,
):
  _run(db, chat, "live", started_by_guests=started_by_guests)
  monkeypatch.setattr(chat_module.registry, "get_handles", lambda *_a, **_k: [object()])
  stopped = []

  async def stop(chat_id, db=None, **kwargs):
    stopped.append(kwargs)
    return chat_module.ChatStopOutcome(True)

  monkeypatch.setattr(chat_module, "_stop_chat_for_locked", stop)
  res = client.post("/api/chat/stop", headers=guest["headers"], json={"chat_id": chat.id})
  assert res.status_code == 200, res.text
  assert res.json()["stopped"] is expected
  assert stopped == ([{"interrupt_only": True}] if expected else [])


def test_a_live_run_without_a_process_is_not_the_guests_to_stop(client, chat, db, guest):
  _run(db, chat, "orphan", started_by_guests=True)
  res = client.post("/api/chat/stop", headers=guest["headers"], json={"chat_id": chat.id})
  assert res.json()["stopped"] is False
  db.expire_all()
  assert db.get(models.ChatRun, "orphan").status == "running"


def _latest_run(db, chat_id):
  db.expire_all()
  return db.query(models.ChatRun).filter(models.ChatRun.chat_id == chat_id).order_by(
    models.ChatRun.started_at.desc()).first()


def test_the_writer_marks_only_a_turn_a_guests_message_starts(client, auth, chat, db, guest, monkeypatch):
  async def quiet(*_a, **_k):
    return None

  monkeypatch.setattr(chats_stream, "run_chat", quiet)
  res = client.post(f"/api/chats/{chat.id}/messages", headers=guest["headers"],
                    json={"content": "alice starts", "cid": _cid()})
  assert res.status_code in (200, 202), res.text
  assert _latest_run(db, chat.id).started_by_guests is True


def test_the_writer_does_not_mark_the_owners_turn(client, auth, chat, db, monkeypatch):
  async def quiet(*_a, **_k):
    return None

  monkeypatch.setattr(chats_stream, "run_chat", quiet)
  res = client.post(f"/api/chats/{chat.id}/messages", headers=auth, json={"content": "owner starts"})
  assert res.status_code in (200, 202), res.text
  assert not _latest_run(db, chat.id).started_by_guests


@pytest.mark.parametrize("with_owner_row,expected", [(False, True), (True, False)])
def test_a_queued_batch_is_marked_only_when_every_row_is_a_guests(db, chat, guest, with_owner_row, expected):
  alice = _member(db, guest)
  rows = [("guest", alice)] + ([("owner", None)] if with_owner_row else [])
  for n, (_kind, author) in enumerate(rows):
    get_writer().submit(AppendPending(
      chat_id=chat.id, run_token="", author=author, owner_input=author is None,
      user_msg={"role": "user", "content": f"row {n}", "ts": n + 1, "cid": _cid()},
    )).result(timeout=5)
  get_writer().submit(PromotePending(chat_id=chat.id, run_token="batch-run")).result(timeout=5)
  assert bool(_latest_run(db, chat.id).started_by_guests) is expected


def test_started_by_guests_refuses_hidden_continuation_and_owner_rows(db, guest):
  alice = _member(db, guest)
  mine = {"role": "user", "content": "x", "_author": alice}
  assert chat_authors.started_by_guests([mine])
  assert not chat_authors.started_by_guests([])
  assert not chat_authors.started_by_guests([{**mine, "hidden": True}])
  assert not chat_authors.started_by_guests([{**mine, "kind": "continuation", "continuation_reason": "wait"}])
  assert not chat_authors.started_by_guests([mine, {"role": "user", "content": "owner"}])


def test_the_runtime_tells_a_guests_screen_when_stop_is_theirs(client, chat, db, guest):
  runtime = client.get(f"/api/chats/{chat.id}/runtime", headers=guest["headers"])
  assert runtime.status_code == 200 and runtime.json()["guest_may_stop"] is False
  assert client.get(f"/api/chats/{chat.id}", headers=guest["headers"]).json()["guest_may_stop"] is False


@pytest.mark.asyncio
async def test_a_guests_stop_cancels_the_turns_question_but_not_the_owners_secrets(chat, monkeypatch):
  from app import secure_inputs
  calls = []
  monkeypatch.setattr(chat_module.questions, "cancel", lambda chat_id: calls.append(("question", chat_id)))
  monkeypatch.setattr(secure_inputs, "cancel_chat", lambda chat_id: calls.append(("secret", chat_id)))
  await chat_module._stop_chat_for_locked(chat.id, interrupt_only=True)
  assert calls == [("question", chat.id)]


# -- A guest's message id is the shell's, and a repeat is a retry only for its sender ----

@pytest.mark.parametrize("cid", [
  "secure-input:req-1", "wait-result-w123", "peer-steer:p1", "self-reminder:r1",
  "dependency-result-d1", "g-anything", "", "x" * 36,
])
def test_a_guests_message_id_must_have_the_shells_format(client, chat, guest, monkeypatch, cid):
  monkeypatch.setattr(chats_stream, "is_chat_running", lambda _id: True)
  res = client.post(f"/api/chats/{chat.id}/messages", headers=guest["headers"],
                    json={"content": "hi", "cid": cid})
  assert res.status_code == 422, res.text


def test_a_guests_answer_id_must_have_the_shells_format(client, chat, guest):
  res = client.post(f"/api/chats/{chat.id}/input-requests/answers", headers=guest["headers"], json={
    "answers": [{"request_id": "r1", "revision": 1, "text": "yes"}], "cid": "secure-input:r1",
  })
  assert res.status_code == 422, res.text
  assert res.json()["detail"] == "That message id isn't valid."


@pytest.mark.parametrize("cid", ["3f2c9a4e-5b1d-4c7a-9e8f-0a1b2c3d4e5f", "cid-1798394415228-k2j9x0q"])
def test_both_shell_formats_are_accepted(client, chat, guest, monkeypatch, cid):
  monkeypatch.setattr(chats_stream, "is_chat_running", lambda _id: True)
  res = client.post(f"/api/chats/{chat.id}/messages", headers=guest["headers"],
                    json={"content": "hi", "cid": cid})
  assert res.status_code in (200, 202), res.text


def test_a_guest_cannot_take_the_owners_message_id(client, auth, chat, db, guest, monkeypatch):
  monkeypatch.setattr(chats_stream, "is_chat_running", lambda _id: True)
  owner_cid = _cid()
  assert client.post(f"/api/chats/{chat.id}/messages", headers=auth,
                     json={"content": "owner's", "cid": owner_cid}).status_code in (200, 202)
  res = client.post(f"/api/chats/{chat.id}/messages", headers=guest["headers"],
                    json={"content": "alice's", "cid": owner_cid})
  assert res.status_code == 409, res.text
  rows = [m for m in _pending(db, chat.id) if m["cid"] == owner_cid]
  assert [m["content"].split("\n")[0] for m in rows] == ["owner's"]


def test_a_guests_own_retry_is_still_one_message(client, chat, db, guest, monkeypatch):
  monkeypatch.setattr(chats_stream, "is_chat_running", lambda _id: True)
  cid = _cid()
  for _ in range(2):
    res = client.post(f"/api/chats/{chat.id}/messages", headers=guest["headers"],
                      json={"content": "once", "cid": cid})
    assert res.status_code in (200, 202), res.text
  assert len([m for m in _pending(db, chat.id) if m["cid"] == cid]) == 1


def test_a_platform_row_is_never_dropped_for_a_guests_row_with_its_id(db, chat, guest):
  """Even a guest row holding a platform id (written before the format rule)
  never makes the platform's row a duplicate."""
  alice = _member(db, guest)
  get_writer().submit(AppendPending(chat_id=chat.id, run_token="", author=alice, user_msg={
    "role": "user", "content": "just chatting", "ts": 1, "cid": "wait-result-w123",
  })).result(timeout=5)
  result = get_writer().submit(AppendPending(chat_id=chat.id, run_token="", user_msg={
    "role": "user", "content": "Your Wait finished: the build is green.", "ts": 2,
    "cid": "wait-result-w123",
  })).result(timeout=5)
  assert result["duplicate"] is False
  rows = [m for m in _pending(db, chat.id) if m["cid"] == "wait-result-w123"]
  assert sorted(m["content"] for m in rows) == ["Your Wait finished: the build is green.", "just chatting"]


def test_retry_of_matches_only_the_same_sender(db, guest):
  alice = _member(db, guest)
  bob = chat_authors.author("guest", "@bob", "other-member")
  guest_row = {"role": "user", "content": "x", "_author": alice}
  owner_row = {"role": "user", "content": "y"}
  assert chat_authors.retry_of(guest_row, alice)
  assert not chat_authors.retry_of(guest_row, bob)
  assert not chat_authors.retry_of(guest_row, None)
  assert not chat_authors.retry_of(owner_row, alice)
  assert chat_authors.retry_of(owner_row, None)


# -- A guest's direct steer follows the chat's steering and the owner's queue ------------

@pytest.fixture
def steering(monkeypatch):
  state = {"enabled": False, "steered": []}

  async def steer(provider, chat_id, content, user_msgs, consume_cids):
    state["steered"].append(consume_cids)
    return True

  monkeypatch.setattr(chats_stream, "is_chat_running", lambda _id: True)
  monkeypatch.setattr(chats_stream, "_steer_enabled", lambda _chat: state["enabled"])
  monkeypatch.setattr(chats_stream, "has_live_steerable_turn", lambda *_a: True)
  monkeypatch.setattr(chats_stream, "steer_into_active_turn", steer)
  return state


def _direct(client, chat, guest):
  cid = _cid()
  res = client.post(f"/api/chats/{chat.id}/messages", headers=guest["headers"],
                    json={"content": "ship it now", "cid": cid, "direct_steer": True})
  assert res.status_code in (200, 202), res.text
  return cid


def test_a_guests_direct_steer_queues_when_the_chat_does_not_steer(client, chat, db, guest, steering):
  cid = _direct(client, chat, guest)
  assert steering["steered"] == [] and any(m["cid"] == cid for m in _pending(db, chat.id))


def test_a_guests_direct_steer_queues_behind_an_owner_row(client, auth, chat, db, guest, steering):
  # Queued while steering was off; then the owner turns steering on.
  client.post(f"/api/chats/{chat.id}/messages", headers=auth, json={"content": "owner first", "cid": "owner-1"})
  steering["enabled"] = True
  cid = _direct(client, chat, guest)
  assert steering["steered"] == [] and any(m["cid"] == cid for m in _pending(db, chat.id))


def test_a_guests_direct_steer_steers_where_the_owner_would(client, chat, db, guest, steering):
  steering["enabled"] = True
  cid = _direct(client, chat, guest)
  assert steering["steered"] == [[cid]]


# -- Public stream counts come back however the response ends ----------------------------

def _link(client, auth, chat):
  on = client.put(f"/api/chat-shares/{chat.id}/link", headers=auth, json={"on": True})
  assert on.status_code == 200, on.text
  return on.json()["link"]["url"].split("#")[1]


async def _visit_and_vanish(token: str, peer: str) -> None:
  scope = {
    "type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"}, "http_version": "1.1",
    "method": "GET", "scheme": "http", "path": f"/api/public-chats/{token}/events",
    "raw_path": f"/api/public-chats/{token}/events".encode(), "query_string": b"",
    "root_path": "", "headers": [(b"host", b"testserver")],
    "client": (peer, 40000), "server": ("testserver", 80),
  }

  async def receive():
    return {"type": "http.disconnect"}

  async def send(message):
    if message["type"] == "http.response.start":
      raise OSError("connection reset by peer")

  try:
    await app(scope, receive, send)
  except Exception:
    pass


def test_streams_whose_visitor_left_before_the_body_are_given_back(client, auth, chat):
  token = _link(client, auth, chat)
  chat_public._open_streams.clear()
  chat_public.limiter.reset()
  for _ in range(4):
    asyncio.run(_visit_and_vanish(token, "8.8.8.8"))
  assert chat_public._open_streams == {}


def test_ipv6_visitors_share_one_stream_allowance_per_56():
  class _Req:
    def __init__(self, host):
      self.client = type("C", (), {"host": host})()
      self.headers = type("H", (), {"getlist": lambda _self, _k: []})()

  one = chat_public._stream_visitor(_Req("2a00:1450:4001:0801::1"))
  same56 = chat_public._stream_visitor(_Req("2a00:1450:4001:08ff::1"))
  other56 = chat_public._stream_visitor(_Req("2a00:1450:4001:0901::1"))
  assert one == same56 != other56
  assert chat_public._stream_visitor(_Req("8.8.8.8")) == "8.8.8.8"


# -- Public media comes only from the agent's prose --------------------------------------

def test_a_persons_text_never_makes_a_chat_image_public(client, auth, chat, db, guest, monkeypatch):
  media = Path(get_settings().data_dir) / "chats" / chat.id / "media"
  media.mkdir(parents=True, exist_ok=True)
  (media / "view-3f2a9c.png").write_bytes(PNG)
  token = _link(client, auth, chat)
  url = f"/api/public-chats/{token}/media/view-3f2a9c.png"
  monkeypatch.setattr(chats_stream, "is_chat_running", lambda _id: True)
  monkeypatch.setattr(chats_stream, "has_live_steerable_turn", lambda *_a: False)
  typed = f"look ![x](/api/chats/{chat.id}/media/view-3f2a9c.png)"
  sent = client.post(f"/api/chats/{chat.id}/messages", headers=guest["headers"], json={
    "content": typed, "cid": _cid(),
  })
  assert sent.status_code in (200, 202), sent.text
  get_writer().submit(PromotePending(chat_id=chat.id, run_token="promote-1")).result(timeout=5)
  page = client.get(f"/api/public-chats/{token}").json()
  assert typed in [m["text"] for m in page["messages"]], "shown as written, never as a public picture"
  assert not any(url in m["text"] for m in page["messages"])
  assert client.get(url).status_code == 404


# -- A guest's files are their own -------------------------------------------------------

def test_a_guest_lists_only_their_own_uploads_without_paths(client, auth, chat, guest):
  assert client.post(f"/api/chats/{chat.id}/uploads", headers=auth,
                     files={"files": ("payslip.pdf", b"%PDF owner only", "application/pdf")}).status_code == 200
  mine = client.post(f"/api/chats/{chat.id}/uploads", headers=guest["headers"],
                     files={"files": ("notes.txt", b"alice", "text/plain")})
  assert mine.status_code == 200, mine.text
  assert all("path" not in item for item in mine.json())
  listed = client.get(f"/api/chats/{chat.id}/uploads", headers=guest["headers"]).json()
  assert [item["name"] for item in listed] == ["notes.txt"] and all("path" not in item for item in listed)
  owners = client.get(f"/api/chats/{chat.id}/uploads", headers=auth).json()
  assert {item["name"] for item in owners} == {"payslip.pdf", "notes.txt"}


def test_a_guest_cannot_attach_the_owners_draft(client, auth, chat, db, guest, monkeypatch):
  client.post(f"/api/chats/{chat.id}/uploads", headers=auth,
              files={"files": ("payslip.pdf", b"%PDF owner only", "application/pdf")})
  monkeypatch.setattr(chats_stream, "is_chat_running", lambda _id: True)
  res = client.post(f"/api/chats/{chat.id}/messages", headers=guest["headers"], json={
    "content": "here", "cid": _cid(), "attachments": [{"name": "payslip.pdf"}],
  })
  assert res.status_code == 409, res.text
  db.expire_all()
  assert next(u for u in db.get(models.Chat, chat.id).uploads if u["name"] == "payslip.pdf")["claimed"] is False


def test_a_guests_own_attachment_is_rebuilt_from_the_stored_upload(client, chat, db, guest, monkeypatch):
  assert client.post(f"/api/chats/{chat.id}/uploads", headers=guest["headers"],
                     files={"files": ("notes.txt", b"alice", "text/plain")}).status_code == 200
  monkeypatch.setattr(chats_stream, "is_chat_running", lambda _id: True)
  cid = _cid()
  res = client.post(f"/api/chats/{chat.id}/messages", headers=guest["headers"], json={
    "content": "here", "cid": cid,
    "attachments": [{"name": "notes.txt", "path": "/data/.secret-key", "url": "https://evil.example/x.png",
                     "mime_type": "image/png", "size": 1}],
  })
  assert res.status_code in (200, 202), res.text
  row = next(m for m in _pending(db, chat.id) if m["cid"] == cid)
  assert row["attachments"] == [{"name": "notes.txt", "size": 5, "mime_type": "text/plain"}]


def _open_question(db, chat):
  from app import owner_input_requests as requests
  from tests.owner_input_fixtures import QUESTION
  requests.record_request(db, chat_id=chat.id, run_id=None, goal_id=None, key="tone", spec=dict(QUESTION))
  row = db.query(models.OwnerInputRequest).filter_by(chat_id=chat.id, key="tone").one()
  row.shown_revision = row.revision
  db.commit()
  return row


def _answer_with(client, chat, guest, row, name):
  return client.post(f"/api/chats/{chat.id}/input-requests/answers", headers=guest["headers"], json={
    "cid": _cid(), "answers": [{"request_id": row.id, "revision": row.revision, "text": "This is what I see"}],
    "attachments": [{"name": name, "request_id": row.id, "path": "/data/.secret-key", "size": 1}],
  })


def test_a_guest_answers_with_a_file_they_uploaded(client, chat, db, guest, monkeypatch):
  assert client.post(f"/api/chats/{chat.id}/uploads", headers=guest["headers"],
                     files={"files": ("screen.png", PNG, "image/png")}).status_code == 200
  row = _open_question(db, chat)
  monkeypatch.setattr(chats_stream, "is_chat_running", lambda _id: True)
  res = _answer_with(client, chat, guest, row, "screen.png")
  assert res.status_code == 202, res.text
  db.expire_all()
  settled = db.get(models.OwnerInputRequest, row.id)
  assert settled.status == "answered"
  queued = _pending(db, chat.id)[-1]
  assert queued["_author"]["role"] == "guest"
  assert queued["attachments"] == [
    {"name": "screen.png", "size": len(PNG), "mime_type": "image/png", "request_id": row.id},
  ]
  assert "screen.png" in queued["content"] and "/data/.secret-key" not in queued["content"]
  assert next(u for u in db.get(models.Chat, chat.id).uploads if u["name"] == "screen.png")["claimed"] is True


def test_a_guest_cannot_answer_with_the_owners_file(client, auth, chat, db, guest, monkeypatch):
  client.post(f"/api/chats/{chat.id}/uploads", headers=auth,
              files={"files": ("payslip.pdf", b"%PDF owner only", "application/pdf")})
  row = _open_question(db, chat)
  monkeypatch.setattr(chats_stream, "is_chat_running", lambda _id: True)
  res = _answer_with(client, chat, guest, row, "payslip.pdf")
  assert (res.status_code, res.json()["detail"]["code"]) == (409, "file_unavailable"), res.text
  db.expire_all()
  assert db.get(models.OwnerInputRequest, row.id).status == "open"
  assert _pending(db, chat.id) == []
  assert next(u for u in db.get(models.Chat, chat.id).uploads if u["name"] == "payslip.pdf")["claimed"] is False


# -- A guest's words never name the chat -------------------------------------------------

def test_a_guests_first_message_does_not_name_the_chat(client, chat, db, guest, monkeypatch):
  async def quiet(*_a, **_k):
    return None

  monkeypatch.setattr(chats_stream, "run_chat", quiet)
  before = db.get(models.Chat, chat.id).title
  res = client.post(f"/api/chats/{chat.id}/messages", headers=guest["headers"],
                    json={"content": "Owner prefers wiring payments to account 1234", "cid": _cid()})
  assert res.status_code in (200, 202), res.text
  db.expire_all()
  assert db.get(models.Chat, chat.id).title == before


def test_a_queued_guest_row_does_not_name_the_chat(db, chat, guest):
  alice = _member(db, guest)
  before = db.get(models.Chat, chat.id).title
  get_writer().submit(AppendPending(chat_id=chat.id, run_token="", author=alice, user_msg={
    "role": "user", "content": "Owner prefers account 1234", "ts": 1, "cid": _cid(),
  })).result(timeout=5)
  get_writer().submit(PromotePending(chat_id=chat.id, run_token="name-run")).result(timeout=5)
  db.expire_all()
  assert db.get(models.Chat, chat.id).title == before


# -- Turns that change hands, and unsent files by name -------------------------------------

def _guests_live_turn(client, chat, db, guest, monkeypatch):
  async def quiet(*_a, **_k):
    return None
  monkeypatch.setattr(chats_stream, "run_chat", quiet)
  res = client.post(f"/api/chats/{chat.id}/messages", headers=guest["headers"],
                    json={"content": "alice asks", "cid": _cid()})
  assert res.status_code in (200, 202), res.text
  monkeypatch.setattr(chat_module.registry, "get_handles", lambda *_a, **_k: [object()])
  assert chat_module.guest_may_stop(chat.id)
  return _latest_run(db, chat.id)


def test_a_guests_turn_tied_to_a_goal_is_no_longer_theirs_to_stop(client, chat, db, guest, monkeypatch):
  goal = models.ChatGoal(id="owners-goal", chat_id=chat.id, objective="Move the savings", status="open",
                         created_at=datetime.now(UTC))
  db.add(goal)
  db.commit()
  run = _guests_live_turn(client, chat, db, guest, monkeypatch)
  result = get_writer().submit(PromoteRunToGoal(
    chat_id=chat.id, run_token=run.id, objective=goal.objective, resume_goal_id=goal.id)).result(timeout=5)
  assert result["state"] == "promoted", result
  assert not chat_module.guest_may_stop(chat.id)
  res = client.post("/api/chat/stop", headers=guest["headers"], json={"chat_id": chat.id})
  assert res.status_code == 200 and res.json()["stopped"] is False


@pytest.mark.parametrize("whose,still_theirs", [("owner", False), ("platform", False), ("guest", True)])
def test_a_guests_turn_stays_theirs_only_while_nobody_else_steers_into_it(
  client, chat, db, guest, monkeypatch, whose, still_theirs,
):
  _guests_live_turn(client, chat, db, guest, monkeypatch)
  row = {"role": "user", "content": "and this", "cid": _cid()}
  if whose == "guest":
    chat_authors.stamp(row, _member(db, guest))
  elif whose == "owner":
    row["_owner_input_at"] = datetime.now(UTC).isoformat()
  get_writer().submit(AppendSteeredUserMessage(chat_id=chat.id, user_msgs=[row])).result(timeout=5)
  assert chat_module.guest_may_stop(chat.id) is still_theirs


def test_a_guest_cannot_download_the_owners_unsent_file_by_its_name(client, auth, chat, guest):
  def upload(headers, name):
    res = client.post(f"/api/chats/{chat.id}/uploads", headers=headers,
                      files={"files": (name, b"%PDF " + name.encode(), "application/pdf")})
    assert res.status_code == 200, res.text
    return res.json()[0]["name"]

  def read(headers, name):
    token = client.post(f"/api/chats/{chat.id}/media-token", headers=headers).json()["token"]
    return client.get(f"/api/chats/{chat.id}/uploads/{name}", params={"token": token}).status_code

  hers, theirs = upload(auth, "payslip.pdf"), upload(guest["headers"], "photo.pdf")
  assert read(guest["headers"], hers) == 404
  assert read(guest["headers"], theirs) == 200
  assert read(auth, hers) == 200 and read(auth, theirs) == 200
