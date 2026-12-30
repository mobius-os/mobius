"""A shared chat's public read-only link shows an allow-list and nothing else.

The server builds every field the public page receives (``chat_public_view``):
people's words with their authors and the replies' prose, plus the images
those show from the chat's own media. Thinking, tools, files, hidden and
product rows, requests, usage and model never leave the server. The link is
unguessable, a new one after off and on, never cached, indexed or referred,
and turning it off ends open streams.
"""
from __future__ import annotations

import asyncio
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from app import chat_writer, guest_responses, models, transcript_rows
from app.chat_writer import AppendPending, AppendSteeredUserMessage, PromotePending, StartTurn, get_writer
from app.config import get_settings
from app.routes import chat_public
from app.routes import chat_shares as share_routes

SECRET_WORDS = ("THINKING-SECRET", "TOOL-OUTPUT-SECRET", "HIDDEN-SECRET", "AGENT-QUEUED-SECRET",
                "CONTINUATION-SECRET", "claude-opus-4-8", "/data/uploads/report.pdf", "QUESTION-SECRET")


@pytest.fixture(autouse=True)
def _owner_handle(monkeypatch):
  async def handle(_db, _owner):
    return "olivia"
  monkeypatch.setattr(share_routes, "_owner_handle", handle)


def _media(chat_id: str, name: str) -> Path:
  folder = Path(get_settings().data_dir) / "chats" / chat_id / "media"
  folder.mkdir(parents=True, exist_ok=True)
  path = folder / name
  path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)
  return path


def _converse(db, chat):
  transcript_rows.replace_all(db, chat, [
    {"role": "user", "content": "Plan the garden\n\n[Files in this session:\n- /data/uploads/report.pdf (12 KB)\n]", "ts": 1, "cid": "u1"},
    {"role": "user", "content": "HIDDEN-SECRET", "hidden": True, "ts": 2, "cid": "h1"},
    {"role": "user", "content": "CONTINUATION-SECRET", "kind": "continuation", "ts": 3, "cid": "c1"},
    {"role": "user", "content": "AGENT-QUEUED-SECRET", "_agent_input": True, "ts": 4, "cid": "a1"},
    {"role": "user", "content": "Add tomatoes", "ts": 5, "cid": "g1",
     "_author": {"role": "guest", "handle": "@alice", "member": "m1"}},
    {"role": "assistant", "content": "x", "ts": 6, "model": "claude-opus-4-8", "blocks": [
      {"type": "thinking", "content": "THINKING-SECRET"},
      {"type": "text", "content": "I'll measure the garden."},
      {"type": "tool", "name": "Bash", "output": "TOOL-OUTPUT-SECRET"},
      {"type": "question", "question": "QUESTION-SECRET"},
      {"type": "text", "content": f"Beds by the fence. ![plan](/api/chats/{chat.id}/media/plan.png)"},
    ]},
  ])
  chat.has_messages = True
  db.commit()


def _link_on(client, auth, chat_id):
  res = client.put(f"/api/chat-shares/{chat_id}/link", headers=auth, json={"on": True})
  assert res.status_code == 200, res.text
  url = res.json()["link"]["url"]
  assert urlsplit(url).path == "/view-chat"
  return urlsplit(url).fragment


def test_the_public_page_shows_only_the_allow_list(client, auth, chat, db):
  _converse(db, chat)
  token = _link_on(client, auth, chat.id)
  res = client.get(f"/api/public-chats/{token}")
  assert res.status_code == 200, res.text
  body = res.json()
  assert set(body) == {"title", "messages"}
  assert [(m["role"], m["author"], m["text"]) for m in body["messages"]] == [
    ("user", {"handle": "@olivia", "role": "owner"}, "Plan the garden"),
    ("user", {"handle": "@alice", "role": "guest"}, "Add tomatoes"),
    ("assistant", None, f"I'll measure the garden.\n\nBeds by the fence. ![plan](/api/public-chats/{token}/media/plan.png)"),
  ]
  assert all(set(m) == {"cid", "role", "ts", "author", "text"} for m in body["messages"])
  for secret in SECRET_WORDS:
    assert secret not in res.text
  assert res.headers["cache-control"] == "no-store"
  assert "noindex" in res.headers["x-robots-tag"]
  assert res.headers["referrer-policy"] == "no-referrer"
  assert "authorization" not in {k.lower() for k in res.headers}


@pytest.mark.parametrize("arrives", ["starts a turn", "waits in the queue", "joins a running reply"])
def test_what_another_agent_or_a_shared_browser_sent_never_reads_as_the_owners_words(
  client, auth, chat, db, monkeypatch, arrives,
):
  """As the writer saves it, not as a test would mark it."""
  monkeypatch.setattr(chat_writer, "_require_browser_grant", lambda *_a: None)

  def send(cid, **by):
    command = {"chat_id": chat.id, "user_msg": {"role": "user", "content": cid, "ts": 1, "cid": cid}, **by}
    if arrives == "starts a turn":
      result = StartTurn(run_token=f"run-{cid}", **command)
    else:
      queued = get_writer().submit(AppendPending(run_token="", **command)).result(timeout=5)["stored"]
      result = PromotePending(chat_id=chat.id, run_token=f"run-{cid}")
      if arrives == "joins a running reply":
        result = AppendSteeredUserMessage(chat_id=chat.id, user_msgs=[queued], consume_pending_cids=[cid])
    get_writer().submit(result).result(timeout=5)
    db.expire_all()
    db.query(models.ChatRun).filter_by(chat_id=chat.id).update({"status": "completed"})
    db.commit()

  send("from an agent")
  send("from the owner", owner_input=True)
  send("from a shared browser", browser_grant_id="a-browser-grant")
  page = client.get(f"/api/public-chats/{_link_on(client, auth, chat.id)}").json()
  assert [(m["author"]["role"], m["text"]) for m in page["messages"]] == [
    ("owner", "from the owner"), ("browser_guest", "from a shared browser"),
  ]
  shown = guest_responses.rows(transcript_rows.read_all(db, chat))
  assert [(row["content"], bool(row.get("hidden"))) for row in shown] == [
    ("", True), ("from the owner", False), ("from a shared browser", False),
  ]


def test_the_page_itself_stays_out_of_search_engines(client):
  headers = client.get("/view-chat").headers
  assert "noindex" in headers["x-robots-tag"]
  assert headers["referrer-policy"] == "no-referrer"
  assert "x-robots-tag" not in client.get("/shell/").headers


def test_a_public_page_serves_only_images_a_shown_message_displays(client, auth, chat, db):
  _converse(db, chat)
  _media(chat.id, "plan.png")
  _media(chat.id, "private.png")
  other = chat_writer.create_chat(id=str(uuid.uuid4()), title="Other", messages=[])
  db.add(other)
  db.commit()
  _media(other.id, "plan.png")
  token = _link_on(client, auth, chat.id)
  shown = client.get(f"/api/public-chats/{token}/media/plan.png")
  assert shown.status_code == 200 and shown.headers["content-type"] == "image/png"
  assert shown.headers["cache-control"] == "no-store"
  for name in ("private.png", "..%2Fplan.png", "../../db/ultimate.db", f"..%2F..%2F{other.id}%2Fmedia%2Fplan.png"):
    assert client.get(f"/api/public-chats/{token}/media/{name}").status_code == 404, name


def test_a_public_page_shows_an_image_with_an_encoded_name_and_none_from_a_card(client, auth, chat, db):
  """The page leaves cards out, with what the reply says above them."""
  media = f"/api/chats/{chat.id}/media"
  transcript_rows.replace_all(db, chat, [{"role": "assistant", "content": "x", "ts": 1, "blocks": [
    {"type": "text", "content": f"![plan]({media}/Garden%20plan.png)"},
    {"type": "question", "question_id": "q1", "message": f"CARD-SECRET ![draft]({media}/draft.png)"},
  ]}])
  db.commit()
  for name in ("Garden plan.png", "draft.png"):
    _media(chat.id, name)
  token = _link_on(client, auth, chat.id)
  page = f"/api/public-chats/{token}"
  assert [m["text"] for m in client.get(page).json()["messages"]] == [f"![plan]({page}/media/Garden%20plan.png)"]
  assert client.get(f"{page}/media/Garden%20plan.png").status_code == 200
  assert client.get(f"{page}/media/draft.png").status_code == 404


def test_turning_the_link_off_and_on_makes_a_new_link_and_kills_the_old(client, auth, chat, db):
  first = _link_on(client, auth, chat.id)
  listed = client.get("/api/chats", headers=auth).json()
  rows = listed if isinstance(listed, list) else listed.get("chats", listed)
  row = next(r for r in rows if r["id"] == chat.id)
  assert (row["shared"], row["shared_with"]) == (True, [])
  off = client.put(f"/api/chat-shares/{chat.id}/link", headers=auth, json={"on": False})
  assert off.json()["link"] == {"on": False, "url": None}
  assert off.json()["listed_as_shared"] is False
  assert client.get(f"/api/public-chats/{first}").status_code == 404
  second = _link_on(client, auth, chat.id)
  assert second != first
  assert client.get(f"/api/public-chats/{first}").status_code == 404
  assert client.get(f"/api/public-chats/{second}").status_code == 200


def test_a_guessed_or_deleted_chats_link_opens_nothing(client, auth, chat, db):
  for token in ("0" * 64, "not-a-token", "A" * 64):
    assert client.get(f"/api/public-chats/{token}").status_code == 404
  token = _link_on(client, auth, chat.id)
  client.delete(f"/api/chats/{chat.id}", headers=auth)
  assert client.get(f"/api/public-chats/{token}").status_code == 404


def test_only_the_owner_turns_the_link_on(client, chat, db):
  from datetime import timedelta
  from app import auth as auth_mod
  owner = db.query(models.Owner).first()
  db.add(models.ChatRun(id="agent-run", chat_id=chat.id, status="running"))
  db.commit()
  agent = auth_mod.create_agent_token(chat_id=chat.id, owner_username=owner.username,
                                      token_epoch=owner.token_epoch, run_id="agent-run",
                                      expires_delta=timedelta(minutes=5))
  res = client.put(f"/api/chat-shares/{chat.id}/link", json={"on": True},
                   headers={"Authorization": f"Bearer {agent}"})
  assert res.status_code == 403
  assert db.get(models.ChatShare, chat.id) is None


def test_turning_the_link_off_ends_an_open_stream(client, auth, chat, db, monkeypatch):
  token = _link_on(client, auth, chat.id)
  monkeypatch.setattr(chat_public, "CHECK_SECONDS", 0.01)

  class Visitor:
    path_params = {"token": token}

    async def is_disconnected(self):
      return False

  async def follow():
    first = await asyncio.to_thread(chat_public._state, token)
    seen = []
    async for chunk in chat_public._events(Visitor(), token, first):
      seen.append(chunk)
      if len(seen) == 1:
        await asyncio.to_thread(
          lambda: client.put(f"/api/chat-shares/{chat.id}/link", headers=auth, json={"on": False}))
    return seen

  seen = asyncio.run(asyncio.wait_for(follow(), timeout=10))
  assert seen[-1] == 'data: {"type": "gone"}\n\n'
  assert all("changed" in chunk or "gone" in chunk or chunk.startswith("retry") for chunk in seen)


def _told(monkeypatch, states, *, running):
  """The events an open page is sent while the link's state reads ``states``
  in turn, one per check, on a clock that moves only by the stream's sleeps."""
  import json
  from app import broadcast

  class Reply:
    pass

  class Request:
    async def is_disconnected(self):
      return False

  clock = [0.0]

  async def sleep(seconds):
    clock[0] += seconds

  reply = Reply()
  reply.running = running
  states = iter(states)
  monkeypatch.setattr(chat_public, "_state", lambda _token: next(states))
  monkeypatch.setattr(broadcast, "get_broadcast", lambda _chat_id: reply)
  monkeypatch.setattr(chat_public.asyncio, "sleep", sleep)
  monkeypatch.setattr(chat_public, "_clock", lambda: clock[0])

  async def told():
    return [json.loads(chunk[6:])["type"] async for chunk in
            chat_public._events(Request(), "token", ("c", "t0", 1)) if chunk.startswith("data: ")]
  return asyncio.run(told())


def test_an_open_page_is_not_told_of_a_chat_that_has_not_moved(monkeypatch):
  assert _told(monkeypatch, [("c", "t0", 1)] * 5 + [None], running=False) == ["gone"]


def test_a_reply_saved_every_second_is_reported_at_most_every_few_seconds(monkeypatch):
  """The page re-reads the whole view on `changed`, against a per-visitor
  read limit, so a running reply's saves are batched, and the last is told."""
  saves = [("c", f"t{n}", 1) for n in range(1, 21)]
  quiet = [saves[-1]] * 10
  events = _told(monkeypatch, saves + quiet + [None], running=True)
  # 30 checks a second apart (half of CHECK_SECONDS while the reply runs).
  seconds = len(saves + quiet) * chat_public.CHECK_SECONDS / 2
  assert events[-1] == "gone"
  assert 2 <= events.count("changed") <= seconds // chat_public.CHANGED_EVERY_SECONDS + 1
