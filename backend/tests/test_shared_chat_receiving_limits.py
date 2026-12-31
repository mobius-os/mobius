"""Limits on the receiving side and the relay.

Every declared rate limit answers 429 (one Limiter per route), the
relay bounds what a host it does not control can send back, odd decoded paths
never leave, a relayed upload gets the host's upload limit, and leaving tells
the host, which ends the pass and shows that the person left.
"""
from __future__ import annotations

import asyncio
import contextlib
import sys
import time
import uuid
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from slowapi import Limiter

from app import chat_authors, federation_transport, frame_relay, handle_delivery, models, request_body_limits, sealed_secrets
from app.deps import api_routes
from app.main import app
from app.net_utils import rate_limit_client
from app.routes import chat_invites, chat_public, identity
from app.routes import chat_shares as share_routes
from app.timeutil import now_naive_utc
from tests.test_shared_chat_guests import _directory, guest  # noqa: F401

CHAT = "host-chat-1"


# -- Every declared limit answers 429, the overall ones included -------------------------

def _limits(limiter: Limiter, endpoint) -> list:
  return limiter._route_limits[f"{endpoint.__module__}.{endpoint.__name__}"]


def _kind(limit) -> str:
  if limit.key_func is rate_limit_client:
    return "client"
  if limit.key_func is chat_public._link_key:
    return "link"
  return "everyone"


@pytest.fixture
def cheap_inbox(monkeypatch):
  """The flooder's cheapest path: the directory knows no host for the handle."""
  async def nobody(_db, _owner_id, _handle):
    return []

  monkeypatch.setattr(identity, "resolve_handle_hosts", nobody)


@pytest.fixture
def same_minute(monkeypatch):
  """Every request counts, however long a busy machine takes to send them."""
  now = time.time()
  monkeypatch.setattr("limits.storage.memory.time", SimpleNamespace(time=lambda: now))


_INVITE = {"format": "mobius-chat-invite-v1", "from_handle": "@ana",
           "invite_url": "https://ana.example/join-chat#" + "S" * 43}
LIMITED = [
  ("inbox", chat_invites.inbox_limiter, chat_invites.receive_invitation, "POST", "/api/chat-invites/inbox", _INVITE),
  ("check", chat_invites.peer_limiter, chat_invites.check_invitation, "POST", "/api/chat-invites/check",
   {"secret": "s" * 43}),
  ("decline", chat_invites.peer_limiter, chat_invites.decline_invitation, "POST", "/api/chat-invites/decline",
   {"secret": "s" * 43}),
  ("join", share_routes.join_limiter, share_routes.join, "POST", "/api/chat-guests/join", {"secret": "s" * 43}),
  ("public-read", chat_public.limiter, chat_public.read_public_chat, "GET", "/api/public-chats/{t}", None),
  ("public-image", chat_public.limiter, chat_public.read_public_image, "GET", "/api/public-chats/{t}/media/a.png",
   None),
  ("public-events", chat_public.limiter, chat_public.follow_public_chat, "GET", "/api/public-chats/{t}/events",
   None),
]


def _cases():
  for name, limiter, endpoint, method, path, body in LIMITED:
    for limit in _limits(limiter, endpoint):
      yield pytest.param(limiter, endpoint, method, path, body, limit, id=f"{name}-{_kind(limit)}")


@pytest.mark.parametrize("limiter,endpoint,method,path,body,limit", list(_cases()))
def test_every_declared_limit_answers_429(cheap_inbox, same_minute, limiter, endpoint, method, path, body, limit):
  """Spread requests so only the limit under test can fill: a new visitor
  before their own share fills, and (for the overall limit) a new link before
  the link's fills. Then the next request, from a fresh visitor, is 429."""
  kinds = {_kind(item): item.limit.amount for item in _limits(limiter, endpoint)}
  kind, amount = _kind(limit), limit.limit.amount
  per_client = kinds["client"] - 1
  per_link = kinds.get("link", amount + 1) - 1
  limiter.reset()
  serial = iter(range(10**6))

  def visitor():
    n = next(serial)
    return TestClient(app, client=(f"2001:db8:{n // 65536:x}:{n % 65536:x}::1", 40000))

  def call(client, token):
    url = path.replace("{t}", token)
    return client.request(method, url, json=body).status_code

  def token(n):
    return f"{n:064x}"

  client, sent, link = visitor(), 0, 0
  try:
    for i in range(amount):
      if kind != "client" and sent == per_client:
        client, sent = visitor(), 0
      if kind == "everyone" and i and i % per_link == 0:
        link += 1
      # A visitor's own share counts across links: a new token each time.
      assert call(client, token(i if kind == "client" else link)) != 429, (kind, i)
      sent += 1
    fresh_link = token(amount) if kind == "client" else token(link if kind == "link" else link + 1)
    over = call(client if kind == "client" else visitor(), fresh_link)
    assert over == 429, kind
  finally:
    limiter.reset()


@pytest.mark.parametrize("name,limiter,endpoint,method,path,body", LIMITED, ids=[case[0] for case in LIMITED])
def test_one_flooding_visitor_locks_nobody_else_out(
  cheap_inbox, same_minute, name, limiter, endpoint, method, path, body,
):
  """Requests refused by a visitor's own limit take nothing from the link's
  or everybody's allowance, however many are sent."""
  flood = max(item.limit.amount for item in _limits(limiter, endpoint))
  url = path.replace("{t}", "0" * 64)
  limiter.reset()
  try:
    flooder = TestClient(app, client=("8.8.8.8", 40000))
    codes = [flooder.request(method, url, json=body).status_code for _ in range(flood)]
    assert codes[-1] == 429
    bystander = TestClient(app, client=("1.1.1.1", 40000))
    assert bystander.request(method, url, json=body).status_code != 429
  finally:
    limiter.reset()


def test_no_route_carries_limits_on_two_limiters():
  """slowapi checks only the first Limiter that runs on a request; a route
  whose limits sit on two Limiters silently loses the second's."""
  api_routes(app)  # load every router
  seen: dict[str, int] = {}
  for module in list(sys.modules.values()):
    if not getattr(module, "__name__", "").startswith("app."):
      continue
    for value in vars(module).values():
      if isinstance(value, Limiter):
        for name in set(value._route_limits) | set(value._dynamic_route_limits):
          seen.setdefault(name, set()).add(id(value))
  stacked = sorted(name for name, owners in seen.items() if len(owners) > 1)
  assert stacked == []


# -- Relay fixtures: a host this owner does not control ----------------------------------

class _Body(httpx.AsyncByteStream):
  def __init__(self, chunks, pause=0.0):
    self.chunks, self.pause = chunks, pause

  async def __aiter__(self):
    for chunk in self.chunks:
      if self.pause:
        await asyncio.sleep(self.pause)
      yield chunk

  async def aclose(self):
    pass


@pytest.fixture
def host(monkeypatch):
  state = {"status": 200, "headers": {}, "chunks": [b"ok"], "pause": 0.0, "urls": []}

  @contextlib.asynccontextmanager
  async def stream(method, url, *, params=None, content=None, headers=None, timeout_seconds=10.0, json=None):
    state["urls"].append((method, url, content))
    yield httpx.Response(state["status"], headers=state["headers"], stream=_Body(state["chunks"], state["pause"]))

  monkeypatch.setattr(federation_transport, "federation_stream", stream)
  return state


def _accepted(db, guest_pass=None):
  row = models.ReceivedChatInvite(
    id=str(uuid.uuid4()), delivery_key=uuid.uuid4().hex, from_handle="@ana", from_host="ana.example",
    chat_title="Plans", received_at=now_naive_utc(), expires_at=now_naive_utc() + timedelta(days=1),
    status="accepted", remote_chat_id=CHAT,
    pass_sealed=sealed_secrets.seal(chat_invites.SEALED, guest_pass) if guest_pass else None,
  )
  db.add(row)
  db.commit()
  return row


@pytest.fixture
def root(db):
  row = _accepted(db)
  key, _ = frame_relay.relay_key(chat_invites.RELAY_PURPOSE, row.id)
  return f"/api/chat-invites/{row.id}/{key}"


# -- The session answer is read only up to 256 KiB ---------------------------------------

def test_a_huge_session_answer_is_refused_not_held(client, root, host):
  host["headers"] = {"content-type": "application/json"}
  host["chunks"] = [b"x" * (64 * 1024)] * 6  # 384 KiB, no declared length
  res = client.post(f"{root}/app-chat-embeds/session", json={"capability": "c" * 30})
  assert res.status_code == 502
  host["headers"] = {"content-type": "application/json", "content-length": str(10 * 1024 * 1024)}
  host["chunks"] = [b"{}"]
  assert client.post(f"{root}/app-chat-embeds/session", json={"capability": "c" * 30}).status_code == 502


def test_a_normal_session_answer_still_gets_this_mobius_theme(client, root, host):
  host["headers"] = {"content-type": "application/json"}
  host["chunks"] = [b'{"token": "t", "chat_id": "host-chat-1"}']
  res = client.post(f"{root}/app-chat-embeds/session", json={"capability": "c" * 30})
  assert res.status_code == 200 and res.json()["token"] == "t" and "theme" in res.json()


# -- Answers are capped, live streams end after a while ----------------------------------

def test_a_relayed_file_is_capped(client, root, host, monkeypatch):
  monkeypatch.setattr(chat_invites, "MAX_ANSWER_BYTES", 1024 * 1024)
  host["headers"] = {"content-type": "application/octet-stream"}
  host["chunks"] = [b"y" * (512 * 1024)] * 8
  res = client.get(f"{root}/chats/{CHAT}/media/big.bin")
  assert len(res.content) <= 1024 * 1024
  host["headers"] = {"content-type": "image/png", "content-length": str(4 * 1024 * 1024)}
  host["chunks"] = [b"p"]
  assert client.get(f"{root}/chats/{CHAT}/media/big.png").status_code == 502


def test_a_relayed_stream_ends_after_its_life(client, root, host, monkeypatch):
  monkeypatch.setattr(chat_invites, "STREAM_SECONDS", 0.05)
  host["headers"] = {"content-type": "text/event-stream"}
  host["chunks"] = [b"data: {}\n\n"] * 40
  host["pause"] = 0.02
  res = client.get(f"{root}/chats/{CHAT}/stream")
  assert res.status_code == 200
  assert 0 < res.content.count(b"data:") < 40


# -- Anything but pictures, sound and video is a download --------------------------------

@pytest.mark.parametrize("kind,disposition,expected", [
  ("text/html", None, "attachment"),
  ("image/svg+xml", None, "attachment"),
  ("application/pdf", 'inline; filename="a.pdf"', 'attachment; filename="a.pdf"'),
  ("text/plain; charset=utf-8", None, "attachment"),
  ("image/png", None, None),
  ("audio/mpeg", None, None),
  ("video/mp4", 'inline; filename="v.mp4"', 'inline; filename="v.mp4"'),
  ("application/json", None, None),
])
def test_relayed_content_is_offered_as_a_download_unless_media(client, root, host, kind, disposition, expected):
  host["headers"] = {"content-type": kind, **({"content-disposition": disposition} if disposition else {})}
  res = client.get(f"{root}/chats/{CHAT}/media/file")
  assert res.headers.get("content-disposition") == expected


# -- Odd characters in decoded path segments never leave ---------------------------------

@pytest.mark.parametrize("segment", ["x%3Fq%3D1", "a%23b", "a%5Cb", "%252e%252e", "a%0Ab", "a%7Fb", "a%25b"])
def test_odd_decoded_path_characters_never_leave(client, root, host, segment):
  assert client.get(f"{root}/chats/{CHAT}/media/{segment}").status_code == 404
  assert host["urls"] == []


# -- A relayed upload gets the host's upload limit ---------------------------------------

def test_a_relayed_upload_over_one_mib_reaches_the_host(client, root, host):
  host["headers"] = {"content-type": "application/json"}
  host["chunks"] = [b"{}"]
  res = client.post(
    f"{root}/chats/{CHAT}/uploads", content=b"z" * (2 * 1024 * 1024),
    headers={"authorization": "Bearer host-session", "content-type": "application/octet-stream"},
  )
  assert res.status_code == 200 and len(host["urls"]) == 1


def test_only_the_relayed_upload_gets_the_bigger_limit():
  rule = request_body_limits._rule_for
  upload = rule("POST", f"/api/chat-invites/i/k/chats/{CHAT}/uploads")
  assert upload.max_bytes == request_body_limits.LARGEST_BODY_BYTES
  assert chat_invites.MAX_REQUEST_BYTES == request_body_limits.LARGEST_BODY_BYTES
  for method, path in (("POST", f"/api/chat-invites/i/k/chats/{CHAT}/messages"),
                       ("POST", "/api/chat-invites/inbox"), ("POST", "/api/chat-invites/i/k/chats/x/uploads/y")):
    assert rule(method, path).max_bytes == request_body_limits.DEFAULT_BODY_BYTES, path


# -- Leaving tells the host, which ends the pass and shows that they left ----------------

def test_leaving_tells_the_host_after_leaving_here(client, auth, db, monkeypatch):
  row_id = _accepted(db, guest_pass="GUEST-PASS-" + "p" * 40).id
  told = []

  async def federation_request(method, url, *, json=None, headers=None, **_k):
    told.append((method, url, headers.get("Authorization")))
    return httpx.Response(204)

  monkeypatch.setattr(federation_transport, "federation_request", federation_request)
  assert client.delete(f"/api/chat-invites/{row_id}", headers=auth).status_code == 204
  db.expire_all()
  assert db.get(models.ReceivedChatInvite, row_id) is None
  assert told == [("POST", "https://ana.example/api/chat-guests/leave", "Bearer GUEST-PASS-" + "p" * 40)]


def test_leaving_never_waits_on_the_host(client, auth, db, monkeypatch):
  row_id = _accepted(db, guest_pass="GUEST-PASS-" + "q" * 40).id

  async def unreachable(*_a, **_k):
    raise federation_transport.FederationTransportError("down")

  monkeypatch.setattr(federation_transport, "federation_request", unreachable)
  assert client.delete(f"/api/chat-invites/{row_id}", headers=auth).status_code == 204
  db.expire_all()
  assert db.get(models.ReceivedChatInvite, row_id) is None


def test_a_guest_who_leaves_loses_their_pass_and_shows_as_left(client, auth, chat, db, guest):
  bearer = {"Authorization": f"Bearer {guest['pass']}"}
  assert client.post("/api/chat-guests/leave", headers=bearer).status_code == 204
  again = client.post("/api/chat-guests/embed-capability", json={"instance_id": "guest-instance-0002"},
                      headers=bearer)
  assert again.status_code == 401
  assert client.get(f"/api/chats/{chat.id}", headers=guest["headers"]).status_code in (401, 403)
  people = client.get(f"/api/chat-shares/{chat.id}", headers=auth).json()["people"]
  assert [(p["id"], p["state"]) for p in people] == [(guest["member"], "left")]
  assert "a guest who left this chat" in chat_authors.people_note(db, chat.id)
  # The owner clears the row; it is not a removal of anyone still here.
  cleared = client.delete(f"/api/chat-shares/{chat.id}/people/{guest['member']}", headers=auth)
  assert cleared.status_code == 200 and cleared.json()["people"] == []


def test_leave_needs_the_guests_own_pass(client, guest):
  assert client.post("/api/chat-guests/leave").status_code == 401
  assert client.post("/api/chat-guests/leave", headers=guest["headers"]).status_code in (401, 403)


# -- A host that answers badly or never finishes ------------------------------------------

def _invited(db):
  row = models.ReceivedChatInvite(
    id=str(uuid.uuid4()), delivery_key=uuid.uuid4().hex, from_handle="@ana", from_host="ana.example",
    chat_title="Plans", received_at=now_naive_utc(), expires_at=now_naive_utc() + timedelta(days=1), status="pending",
    invite_secret_sealed=sealed_secrets.seal(chat_invites.SEALED, "s" * 43),
  )
  db.add(row)
  db.commit()
  return row


@pytest.mark.parametrize("answer", ["not JSON", "a byte at a time"])
def test_joining_through_a_bad_host_says_it_could_not_be_reached(client, auth, db, monkeypatch, answer):
  row_id = _invited(db).id

  async def federation_request(*_a, **_k):
    if answer == "not JSON":
      raise federation_transport.FederationTransportError("Peer response is not JSON.")
    await asyncio.sleep(30)

  monkeypatch.setattr(federation_transport, "federation_request", federation_request)
  monkeypatch.setattr(chat_invites, "PEER_TOTAL_S", 0.05)
  res = client.post(f"/api/chat-invites/{row_id}/accept", headers=auth)
  assert res.status_code == 502 and "Couldn't reach @ana's Möbius" in res.json()["detail"]
  db.expire_all()
  assert db.get(models.ReceivedChatInvite, row_id).status == "pending"


@pytest.mark.asyncio
async def test_a_delivery_that_never_finishes_ends_and_may_have_landed(monkeypatch):
  monkeypatch.setattr(handle_delivery, "DELIVERY_TIMEOUT_S", 0.02)
  monkeypatch.setattr(handle_delivery, "DELIVERY_GRACE_S", 0.02)
  asked = []

  async def post(host, _timeout):
    asked.append(host)
    if host == "slow.example":
      await asyncio.sleep(30)
    return "refused", None

  sent = await handle_delivery.deliver_to_first(["slow.example", "old.example"], post, handle_delivery.Delivery())
  assert asked == ["slow.example", "slow.example", "old.example"]
  assert sent.delivered_to is None and sent.in_flight is None
  assert sent.unconfirmed == "slow.example" and sent.may_have_landed


# -- Where a received chat sits in the owner's own list ----------------------

def test_a_chat_received_before_the_column_keeps_its_place(tmp_path):
  from sqlalchemy import create_engine, inspect, text

  from app.schema_migrations import _add_received_chat_last_wrote
  eng = create_engine(f"sqlite:///{tmp_path}/old.db")
  with eng.begin() as conn:
    conn.execute(text("CREATE TABLE received_chat_invites (id VARCHAR(64) PRIMARY KEY, responded_at DATETIME)"))
    conn.execute(text("INSERT INTO received_chat_invites VALUES ('i-1', '2026-12-01 10:00:00')"))
  _add_received_chat_last_wrote(eng)
  _add_received_chat_last_wrote(eng)
  assert "last_wrote_at" in {c["name"] for c in inspect(eng).get_columns("received_chat_invites")}
  with eng.connect() as conn:
    assert conn.execute(text("SELECT id, last_wrote_at FROM received_chat_invites")).all() == [("i-1", None)]


@pytest.mark.parametrize("path,status,moves", [
  (f"chats/{CHAT}/messages", 202, True),
  (f"chats/{CHAT}/input-requests/answers", 202, True),
  (f"chats/{CHAT}/messages", 409, False),
  (f"chats/{CHAT}/uploads", 200, False),
])
def test_only_what_the_owner_sent_moves_a_received_chat(client, root, host, db, path, status, moves):
  host["status"] = status
  assert client.post(f"{root}/{path}", json={"content": "hi"}).status_code == status
  db.expire_all()
  assert (db.query(models.ReceivedChatInvite).one().last_wrote_at is not None) is moves
