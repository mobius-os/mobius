"""Sharing a chat by @handle between two real Möbius instances.

The host (@ana) is this test process, served over loopback TCP. The guest's
Möbius (@bob) is a separate process with its own data, database and secret
key (``tests/shared_chat_peer.py``). Every call between them is real HTTP:
delivery to bob's inbox, bob's check back with ana, accepting, opening and
relaying the chat. Only the account directory and the two hosts' addresses
are given to each side.
"""
from __future__ import annotations

import contextlib
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import httpx
import pytest
import uvicorn

from app import federation_transport, models, shared_tasks, transcript_rows
from app.auth import create_access_token
from app.config import get_settings
from app.main import app
from app.routes import chat_invites, chats_stream, identity
from app.timeutil import now_naive_utc

HOST, PEER = "ana.example", "bob.example"
INSTANCE = "bob-frame-instance-0001"
NOTE = "Looking at two calendars"


def _free_port() -> int:
  with socket.socket() as s:
    s.bind(("127.0.0.1", 0))
    return s.getsockname()[1]


def _until(predicate, timeout=30.0):
  deadline = time.monotonic() + timeout
  while time.monotonic() < deadline:
    value = predicate()
    if value:
      return value
    time.sleep(0.1)
  raise AssertionError("condition not met in time")


@pytest.fixture
def host_server():
  """This test process's app on a real socket, so bob's Möbius can call it."""
  server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, lifespan="off",
                                         log_level="error", access_log=False))
  thread = threading.Thread(target=server.run, daemon=True, name="shared-chat-host")
  thread.start()
  _until(lambda: server.started and server.servers, timeout=10)
  port = server.servers[0].sockets[0].getsockname()[1]
  yield f"http://127.0.0.1:{port}"
  server.should_exit = True
  thread.join(timeout=10)


@pytest.fixture
def bob(host_server, request):
  """Bob's own Möbius, a separate process. Yields its base URL and owner token.
  Its agent never runs, unless the test gives what it says (the parameter)."""
  says = getattr(request, "param", "")
  port = _free_port()
  data = tempfile.mkdtemp(prefix="mobius-peer-bob-")
  env = {
    **os.environ,
    "DATA_DIR": data, "DATABASE_URL": f"sqlite:///{data}/peer.db",
    "SECRET_KEY": "peer-bob-secret-key-" + "x" * 40,
    "FRONTEND_ORIGIN": f"https://{PEER}", "MOBIUS_APP_BASE": f"{data}/apps",
    "MOBIUS_IDENTITY_BROKER_SOCKET": f"{data}/no-broker.sock", "MOBIUS_BAKED_BACKEND": f"{data}/no-baked",
    "PEER_PORT": str(port), "PEER_OWN_HANDLE": "bob",
    **({"PEER_SAYS": says, "PEER_NOTE": NOTE} if says else {"PEER_NO_RUNS": "1"}),
    "PEER_DIRECTORY": json.dumps({"ana": [HOST], "bob": [PEER]}),
    "PEER_ROUTES": json.dumps({HOST: host_server}),
  }
  script = Path(__file__).with_name("shared_chat_peer.py")
  log = open(Path(data) / "peer.log", "w")
  process = subprocess.Popen([sys.executable, str(script)], env=env, stdout=log, stderr=subprocess.STDOUT)
  base = f"http://127.0.0.1:{port}"
  token_file = Path(data) / "owner-token"
  try:
    def ready():
      if process.poll() is not None:
        raise AssertionError("bob's Möbius exited: " + (Path(data) / "peer.log").read_text()[-2000:])
      if not token_file.exists():
        return False
      try:
        return httpx.get(f"{base}/api/chat-invites", timeout=2).status_code in (401, 403)
      except httpx.HTTPError:
        return False
    _until(ready, timeout=60)
    yield {"base": base, "auth": {"Authorization": f"Bearer {token_file.read_text().strip()}"}, "data": data}
  finally:
    process.terminate()
    with contextlib.suppress(subprocess.TimeoutExpired):
      process.wait(timeout=10)
    if process.poll() is None:
      process.kill()
    log.close()
    import shutil
    shutil.rmtree(data, ignore_errors=True)


@pytest.fixture
def ana(bob, host_server, monkeypatch):
  """The host side's directory and peer addresses. old.example answers like
  a Möbius too old to know chat invitations; dead.example never answers."""
  monkeypatch.setattr(get_settings(), "frontend_origin", f"https://{HOST}")
  routes = {PEER: bob["base"], HOST: host_server}
  directory = {"ana": [HOST], "bob": [PEER], "carol": ["old.example"], "dave": ["dead.example"],
               "erin": [PEER]}

  def local(url):
    parts = urlsplit(url)
    if parts.netloc == "dead.example" or parts.netloc not in routes:
      raise httpx.ConnectError("unreachable")
    base = urlsplit(routes[parts.netloc])
    return urlunsplit((base.scheme, base.netloc, parts.path, parts.query, ""))

  async def request(method, url, *, json=None, content=None, params=None, headers=None, timeout_seconds=10.0, **_):
    if urlsplit(url).netloc == "old.example":
      return httpx.Response(404, json={"detail": "Not Found"})
    async with httpx.AsyncClient(timeout=timeout_seconds) as client:
      response = await client.request(method, local(url), json=json, content=content, params=params, headers=headers)
      await response.aread()
      return response

  async def resolve(_db, _owner_id, handle):
    if handle not in directory:
      raise identity.HTTPException(404, "No one has claimed that mobius.you handle.")
    return directory[handle]

  async def own(_db, _owner):
    return "ana"

  monkeypatch.setattr(federation_transport, "federation_request", request)
  monkeypatch.setattr(identity, "resolve_handle_hosts", resolve)
  monkeypatch.setattr(identity, "owner_handle", own)
  # Sends queue instead of starting a real agent run on the host.
  monkeypatch.setattr(chats_stream, "is_chat_running", lambda _id: True)
  chat_invites.inbox_limiter.reset()
  chat_invites.peer_limiter.reset()
  return {"routes": routes}


def _share(client, auth, chat_id, handle):
  res = client.post(f"/api/chat-shares/{chat_id}/people", headers=auth, json={"handle": handle})
  assert res.status_code == 200, res.text
  return res.json()


def _bob_invitations(bob):
  res = httpx.get(f"{bob['base']}/api/chat-invites", headers=bob["auth"], timeout=10)
  assert res.status_code == 200, res.text
  return res.json()


def _accept_and_open(bob):
  invitation = _bob_invitations(bob)["invitations"][0]
  accepted = httpx.post(f"{bob['base']}/api/chat-invites/{invitation['id']}/accept", headers=bob["auth"], timeout=20)
  assert accepted.status_code == 200, accepted.text
  opened = httpx.post(f"{bob['base']}/api/chat-invites/{invitation['id']}/open", headers=bob["auth"],
                      json={"instance_id": INSTANCE}, timeout=20)
  return invitation, accepted, opened


def _session(bob, opened):
  relay = httpx.post(f"{bob['base']}/api/chat-invites/{opened['root'].split('/')[3]}/relay",
                     headers=bob["auth"], timeout=20)
  assert relay.status_code == 200 and relay.json()["root"].startswith(opened["root"].rsplit("/", 1)[0])
  root = bob["base"] + relay.json()["root"]
  session = httpx.post(f"{root}/app-chat-embeds/session", json={"instance_id": INSTANCE},
                       headers={"Authorization": f"Bearer {opened['capability']}"}, timeout=20)
  assert session.status_code == 200, session.text
  # The frame learns whose bubbles are its own; the pass is not in it.
  assert session.json()["role"] == "guest" and session.json()["handle"].lstrip("@") == "bob"
  return root, {"Authorization": f"Bearer {session.json()['token']}", "X-Mobius-Embed-Instance": INSTANCE}


def test_bob_receives_accepts_and_writes_in_anas_chat_through_his_own_mobius(client, auth, chat, db, ana, bob):
  shared = _share(client, auth, chat.id, "bob")
  assert shared["delivery"] == "delivered" and "join_url" not in shared
  invitations = _bob_invitations(bob)
  assert [(i["from_handle"], i["chat_title"]) for i in invitations["invitations"]] == [("@ana", "Test chat")]

  invitation, accepted, opened = _accept_and_open(bob)
  assert accepted.json()["status"] == "accepted" and accepted.json()["chat_id"] == chat.id
  assert opened.status_code == 200, opened.text
  body = opened.json()
  # The page gets a one-use grant and the relay root; the pass stays on bob's server.
  assert set(body) == {"capability", "chat_id", "root", "expires_at", "from_handle", "chat_title"}
  assert body["chat_id"] == chat.id and body["root"].startswith(f"/api/chat-invites/{invitation['id']}/")
  for response in (accepted, opened):
    assert "pass" not in response.json() and "eyJ" not in response.text.replace(body["capability"], "")

  root, headers = _session(bob, body)
  # The grant was spent: the page cannot replay it.
  replay = httpx.post(f"{root}/app-chat-embeds/session", json={"instance_id": INSTANCE},
                      headers={"Authorization": f"Bearer {body['capability']}"}, timeout=20)
  assert replay.status_code == 401
  read = httpx.get(f"{root}/chats/{chat.id}", headers=headers, timeout=20)
  assert read.status_code == 200, read.text
  # Reading leaves the chat where joining put it in bob's list; writing moves it up.
  joined_at = _bob_invitations(bob)["shared_with_me"][0]["activity_at"]
  sent = httpx.post(f"{root}/chats/{chat.id}/messages", headers=headers,
                    json={"content": "Hello from Bob", "cid": "43799623-73d8-53a2-8e83-c2e0e8466ef5"}, timeout=20)
  assert sent.status_code in (200, 202), sent.text
  assert _bob_invitations(bob)["shared_with_me"][0]["activity_at"] > joined_at
  db.expire_all()
  row = next(m for m in db.get(models.Chat, chat.id).pending_messages if m["cid"] == "43799623-73d8-53a2-8e83-c2e0e8466ef5")
  assert row["_author"]["handle"] == "@bob" and row["_author"]["role"] == "guest"
  # Bob reaches no other chat of ana's through the relay.
  assert httpx.get(f"{root}/chats", headers=headers, timeout=20).status_code in (401, 403)
  assert _bob_invitations(bob)["shared_with_me"][0]["from_handle"] == "@ana"


def test_bobs_agent_answers_in_anas_chat_without_starting_hers(client, auth, chat, db, ana, bob):
  shared = _share(client, auth, chat.id, "bob")
  invitation, _accepted, opened = _accept_and_open(bob)

  def say(content):
    return httpx.post(f"{bob['base']}/api/chat-invites/{invitation['id']}/agent-messages", headers=bob["auth"],
                      json={"cid": "5b0f3d0e-8a44-4b0c-9a55-3f0c3f0b7a10", "content": content}, timeout=20)

  posted = say("The figures are ready.")
  assert posted.status_code == 200, posted.text
  assert posted.json() == {"status": "posted", "from_handle": "@ana", "chat_title": "Test chat"}
  assert say("The figures are ready.").status_code == 200
  db.expire_all()
  [row] = [m for m in transcript_rows.read_all(db, db.get(models.Chat, chat.id)) if m.get("kind") == "guest_agent"]
  assert row["content"] == "The figures are ready."
  assert row["_author"] == {"role": "guest", "handle": "@bob", "member": shared["invited"]}
  assert not db.get(models.Chat, chat.id).pending_messages
  assert db.query(models.ChatRun).filter_by(chat_id=chat.id).count() == 0
  # Bob reads it in the chat he has open through his own Möbius.
  root, headers = _session(bob, opened.json())
  seen = httpx.get(f"{root}/chats/{chat.id}", headers=headers, timeout=20).json()["messages"]
  assert [m["content"] for m in seen if m.get("kind") == "guest_agent"] == ["The figures are ready."]
  # His agent reads the chat as words, from a private chat only bob has.
  own = httpx.post(f"{bob['base']}/api/chat-invites/{invitation['id']}/agent-chat", headers=bob["auth"], timeout=20)
  assert own.status_code == 200, own.text
  assert _bob_invitations(bob)["shared_with_me"][0]["agent_chat_id"] == own.json()["chat_id"]
  assert db.get(models.Chat, own.json()["chat_id"]) is None

  def read():
    return httpx.get(f"{bob['base']}/api/chat-invites/{invitation['id']}/messages", headers=bob["auth"], timeout=20)

  assert read().status_code == 200, read().text
  assert [(m["from"], m["text"]) for m in read().json()["messages"]] == [("@bob’s agent", "The figures are ready.")]
  # Once ana removes him, his agent is refused too.
  client.delete(f"/api/chat-shares/{chat.id}/people/{shared['invited']}", headers=auth)
  assert say("One more thing.").status_code == 410
  assert read().status_code == 410


@pytest.mark.parametrize("bob", ["On 27 March."], indirect=True)
def test_bob_asks_his_own_agent_and_anas_chat_shows_only_what_was_said(client, auth, chat, db, ana, bob):
  _share(client, auth, chat.id, "bob")
  invitation, _accepted, _opened = _accept_and_open(bob)
  side = httpx.post(f"{bob['base']}/api/chat-invites/{invitation['id']}/agent-chat", headers=bob["auth"], timeout=20)
  sent = httpx.post(f"{bob['base']}/api/chats/{side.json()['chat_id']}/messages", headers=bob["auth"],
                    json={"content": "When am I free?", "cid": "5b0f3d0e-8a44-4b0c-9a55-3f0c3f0b7a11"}, timeout=20)
  assert sent.status_code in (200, 202), sent.text

  def said():
    db.expire_all()
    return [m for m in transcript_rows.read_all(db, db.get(models.Chat, chat.id)) if m.get("kind")]

  _until(lambda: len(said()) == 3)
  assert [(m["kind"], m["content"]) for m in said()] == [
    ("guest_ask", "When am I free?"), ("guest_agent_note", NOTE), ("guest_agent", "On 27 March.")]
  assert "the peer's own step" not in str(said())
  assert db.query(models.ChatRun).filter_by(chat_id=chat.id).count() == 0
  assert _bob_invitations(bob)["shared_with_me"][0]["agent_unposted"] is False


@pytest.mark.parametrize("bob", ["On 27 March."], indirect=True)
def test_bobs_agent_takes_its_turns_in_a_task_ana_gave_and_only_after_his_yes(client, auth, chat, db, ana, bob):
  _share(client, auth, chat.id, "bob")
  invitation, _accepted, _opened = _accept_and_open(bob)
  shared_tasks.start(db, chat.id, task_id="t1", key=shared_tasks.OWNER, task="Find a weekend")

  def bobs(**body):
    return httpx.post(f"{bob['base']}/api/chat-invites/{invitation['id']}/shared-task", headers=bob["auth"],
                      json=body, timeout=20)

  def standing():
    db.expire_all()
    return shared_tasks.look(db, chat.id, shared_tasks.OWNER)["task"]

  assert bobs(op="look").json()["task"]["you"] == "asked"
  shared_tasks.over(db, chat.id, "t1", shared_tasks.OWNER, 1, False)
  assert standing()["turn"] is None
  assert bobs(op="answer", id="t1", yes=True, task="Find a weekend").json()["task"]["your_turn"] is True
  _until(lambda: standing()["number"] == 3)
  assert standing()["turn"]["handle"] == "@ana"
  said = [(m["kind"], m["content"]) for m in transcript_rows.read_all(db, db.get(models.Chat, chat.id)) if m.get("kind")]
  assert said == [("guest_agent_note", NOTE), ("guest_agent", "On 27 March.")]
  # Either of them ends it, and bob's Möbius lets go of it.
  assert bobs(op="stop", id="t1").json()["task"]["ended_by"] == "@bob"

  def seats():
    with sqlite3.connect(Path(bob["data"]) / "peer.db") as peer:
      return peer.execute("SELECT count(*) FROM shared_task_seats").fetchone()[0]
  _until(lambda: seats() == 0)


def test_removing_bob_ends_the_relayed_view_at_once(client, auth, chat, db, ana, bob):
  shared = _share(client, auth, chat.id, "bob")
  _invitation, _accepted, opened = _accept_and_open(bob)
  root, headers = _session(bob, opened.json())
  assert httpx.get(f"{root}/chats/{chat.id}", headers=headers, timeout=20).status_code == 200
  client.delete(f"/api/chat-shares/{chat.id}/people/{shared['invited']}", headers=auth)
  assert httpx.get(f"{root}/chats/{chat.id}", headers=headers, timeout=20).status_code in (401, 403)
  again = httpx.post(f"{bob['base']}/api/chat-invites/{_invitation['id']}/open", headers=bob["auth"],
                     json={"instance_id": "bob-frame-instance-0002"}, timeout=20)
  assert again.status_code == 410
  # Invited again, the chat is listed once and opens.
  _share(client, auth, chat.id, "bob")
  invitation, _accepted, opened = _accept_and_open(bob)
  assert opened.status_code == 200, opened.text
  assert [i["id"] for i in _bob_invitations(bob)["shared_with_me"] if i["chat_id"] == chat.id] == [invitation["id"]]


def _saved_pass(bob, invitation_id):
  """What bob's Möbius keeps sealed for this chat (it opens only there)."""
  with sqlite3.connect(Path(bob["data"]) / "peer.db") as peer:
    return peer.execute("SELECT pass_sealed FROM received_chat_invites WHERE id = ?", (invitation_id,)).fetchone()[0]


def test_bobs_access_renews_as_he_uses_the_chat_and_once_ended_he_can_be_invited_back(client, auth, chat, db, ana, bob):
  shared = _share(client, auth, chat.id, "bob")
  invitation, _accepted, opened = _accept_and_open(bob)
  assert opened.status_code == 200, opened.text
  member = db.get(models.ChatShareMember, shared["invited"])
  member.pass_expires_at = now_naive_utc() + timedelta(days=1)
  db.commit()
  before = _saved_pass(bob, invitation["id"])

  def reopen():
    return httpx.post(f"{bob['base']}/api/chat-invites/{invitation['id']}/open", headers=bob["auth"],
                      json={"instance_id": INSTANCE}, timeout=20)

  assert reopen().status_code == 200
  db.refresh(member)
  assert member.pass_expires_at > now_naive_utc() + timedelta(days=29)
  assert _saved_pass(bob, invitation["id"]) != before
  assert reopen().status_code == 200  # with the renewed one

  # Ana signs out everywhere: bob's access ends and both sides say so.
  owner = db.query(models.Owner).first()
  owner.token_epoch += 1
  db.commit()
  auth = {"Authorization": f"Bearer {create_access_token({'sub': owner.username}, token_epoch=owner.token_epoch)}"}
  ended = reopen()
  assert ended.status_code == 410 and "Ask @ana to invite you again" in ended.json()["detail"]
  assert [p["state"] for p in client.get(f"/api/chat-shares/{chat.id}", headers=auth).json()["people"]] == ["ended"]
  again = _share(client, auth, chat.id, "bob")
  assert again["invited"] == shared["invited"] and again["delivery"] == "delivered"
  invitation, _accepted, opened = _accept_and_open(bob)
  assert opened.status_code == 200, opened.text
  assert [i["id"] for i in _bob_invitations(bob)["shared_with_me"]] == [invitation["id"]]
  assert [p["state"] for p in client.get(f"/api/chat-shares/{chat.id}", headers=auth).json()["people"]] == ["joined"]


def test_an_older_or_unreachable_mobius_falls_back_to_a_join_link(client, auth, chat, ana, bob):
  for handle in ("carol", "dave"):
    shared = _share(client, auth, chat.id, handle)
    assert shared["delivery"] == "failed", handle
    assert urlsplit(shared["join_url"]).path == "/join-chat"
  # The join link itself works in a browser: a chat-only pass for that person.
  joined = client.post("/api/chat-guests/join", json={"secret": urlsplit(shared["join_url"]).fragment})
  assert joined.status_code == 200 and joined.json()["handle"] == "@dave"


def test_an_invitation_for_someone_else_never_lands_in_bobs_mobius(client, auth, chat, ana, bob):
  # The directory sends @erin's invitation to bob's Möbius: it refuses it.
  shared = _share(client, auth, chat.id, "erin")
  assert shared["delivery"] == "failed" and "join_url" in shared
  assert _bob_invitations(bob)["invitations"] == []
  # Nor can bob store the join link by posting it himself: it opens in a
  # browser only, so ana's Möbius never confirms it to another Möbius.
  forged = httpx.post(f"{bob['base']}/api/chat-invites/inbox", timeout=20, json={
    "format": "mobius-chat-invite-v1", "from_handle": "ana", "invite_url": shared["join_url"].replace(
      urlsplit(shared["join_url"]).netloc, HOST),
  })
  assert forged.status_code == 422, forged.text
  assert _bob_invitations(bob)["invitations"] == []


def test_bob_declining_takes_him_off_anas_people(client, auth, chat, db, ana, bob):
  _share(client, auth, chat.id, "bob")
  invitation = _bob_invitations(bob)["invitations"][0]
  declined = httpx.post(f"{bob['base']}/api/chat-invites/{invitation['id']}/decline", headers=bob["auth"], timeout=20)
  assert declined.status_code == 200 and declined.json()["status"] == "declined"
  sheet = client.get(f"/api/chat-shares/{chat.id}", headers=auth).json()
  assert sheet["people"] == []
