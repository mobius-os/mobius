"""The receiving side treats everything another Möbius sends as untrusted,
and its relay reaches only the accepted host and the chat-only routes.

Redirects (federation_transport refuses them), response sizes of single
answers (federation_request's bound) and the inert content policy on every
relayed answer (main.SecurityHeaders) are covered where they live; this file
covers what the receiving side itself decides.
"""
from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from pydantic import ValidationError

from app import auth as auth_module, frame_relay, models
from app.routes import chat_invites
from app.timeutil import now_naive_utc

CHAT = "host-chat-1"


@pytest.mark.parametrize("method,suffix", [
  ("POST", "/app-chat-embeds/session"),
  ("GET", "/events/system"),
  ("POST", "/chat/stop"),
  ("GET", f"/chats/{CHAT}"),
  ("GET", f"/chats/{CHAT}/stream"),
  ("GET", f"/chats/{CHAT}/media/a/b.png"),
  ("GET", f"/chats/{CHAT}/uploads/a.txt"),
  ("POST", f"/chats/{CHAT}/messages"),
  ("POST", f"/chats/{CHAT}/input-requests/answers"),
  ("PATCH", f"/chats/{CHAT}/pending/c1"),
  ("DELETE", f"/chats/{CHAT}/pending/c1"),
])
def test_the_relay_passes_on_the_chat_only_routes_of_the_accepted_chat(method, suffix):
  assert chat_invites.relay_allowed(method, suffix, CHAT)


@pytest.mark.parametrize("method,suffix", [
  ("GET", "/chats/another-chat"),                      # another chat of the host's
  ("GET", "/chats/another-chat/stream"),
  ("POST", "/chats/another-chat/messages"),
  ("GET", f"/chats/{CHAT}x"),                          # a prefix is not the chat
  ("DELETE", f"/chats/{CHAT}/goal"),                   # owner-only
  ("DELETE", f"/chats/{CHAT}/uploads/a.txt"),
  ("POST", f"/chats/{CHAT}/input-requests/mute"),
  ("GET", f"/chats/{CHAT}/helpers/h1"),
  ("GET", f"/chats/{CHAT}/tool-output/t1"),            # the agent's work
  ("GET", f"/chats/{CHAT}/activity"),
  ("GET", f"/agent-coordination/chats/{CHAT}/history"),
  ("POST", f"/secure-inputs/{CHAT}/x/submit"),
  ("GET", "/settings/models"),
  ("GET", "/chats"),
  ("PUT", f"/chats/{CHAT}"),
  ("GET", "/auth/providers-status"),
  ("POST", "/chat-guests/join"),
])
def test_the_relay_refuses_every_other_route(method, suffix):
  assert not chat_invites.relay_allowed(method, suffix, CHAT)


def test_the_relay_refuses_without_an_accepted_chat_id():
  assert not chat_invites.relay_allowed("GET", "/chats/x", None)
  assert not chat_invites.relay_allowed("GET", "/chats/a.b", "a.b")


@pytest.fixture
def accepted(db):
  row = models.ReceivedChatInvite(
    id=str(uuid.uuid4()), delivery_key=uuid.uuid4().hex, from_handle="@ana", from_host="ana.example",
    chat_title="Plans", received_at=now_naive_utc(), expires_at=now_naive_utc() + timedelta(days=1),
    status="accepted", remote_chat_id=CHAT,
  )
  db.add(row)
  db.commit()
  key, _ = frame_relay.relay_key(chat_invites.RELAY_PURPOSE, row.id)
  return f"/api/chat-invites/{row.id}/{key}"


@pytest.fixture
def forwarded(monkeypatch):
  from fastapi.responses import JSONResponse
  calls = []

  async def forward(request, *, host, suffix, **_kw):
    calls.append((request.method, host, suffix, request.headers.get("authorization")))
    return JSONResponse({"ok": True})

  monkeypatch.setattr(frame_relay, "forward", forward)
  return calls


def test_a_relayed_call_goes_only_to_the_accepted_host(client, accepted, forwarded):
  res = client.get(f"{accepted}/chats/{CHAT}", headers={"Authorization": "Bearer host-session-token"})
  assert res.status_code == 200
  assert forwarded == [("GET", "ana.example", f"/chats/{CHAT}", "Bearer host-session-token")]


def test_a_relayed_call_outside_the_chat_never_leaves(client, accepted, forwarded):
  for method, path in [("GET", "/chats/other"), ("GET", "/settings/models"), ("DELETE", f"/chats/{CHAT}/goal")]:
    assert client.request(method, f"{accepted}{path}").status_code == 403
  assert forwarded == []


def test_this_mobiuss_own_token_never_goes_to_the_host(client, accepted, forwarded, auth):
  assert client.get(f"{accepted}/chats/{CHAT}", headers=auth).status_code == 403
  own_media = auth_module.create_access_token({"sub": "owner"})
  assert client.get(f"{accepted}/chats/{CHAT}/media/a.png", params={"token": own_media}).status_code == 403
  assert forwarded == []


def test_an_oversized_relayed_body_is_refused_before_it_is_read(client, accepted, forwarded):
  res = client.post(
    f"{accepted}/chats/{CHAT}/uploads", content=b"x",
    headers={"content-length": str(chat_invites.MAX_REQUEST_BYTES + 1)},
  )
  assert res.status_code == 413 and forwarded == []


def test_a_hosts_title_is_one_plain_line():
  assert chat_invites.clean_title("Plans\u202e gnp.exe\n\x00 now") == "Plans gnp.exe now"
  assert chat_invites.clean_title("\u200b\u2066") == "Chat"
  assert chat_invites.clean_title("Москва и 東京") == "Москва и 東京"
  assert len(chat_invites.clean_title("a" * 300)) == chat_invites.TITLE_MAX


def test_a_hosts_capability_must_be_a_plain_token():
  good = {"capability": "A" * 30, "expires_at": "2026-12-27T10:00:00+00:00", "chat_id": CHAT, "pass": "p" * 30}
  chat_invites.Capability.model_validate(good)
  for bad in ({"capability": "A" * 30 + "\"><script>"}, {"chat_id": "../x"}, {"expires_at": "<b>"}):
    with pytest.raises(ValidationError):
      chat_invites.Capability.model_validate({**good, **bad})


def test_one_caller_cannot_use_up_everyones_invitation_checks(client):
  from fastapi.testclient import TestClient
  from app.main import app
  chat_invites.peer_limiter.reset()
  noisy = TestClient(app, client=("203.0.113.7", 40000))
  other = TestClient(app, client=("198.51.100.9", 40000))
  body = {"secret": "s" * 43}
  codes = [noisy.post("/api/chat-invites/check", json=body).status_code for _ in range(35)]
  assert 429 in codes
  assert other.post("/api/chat-invites/check", json=body).status_code == 410


def test_accepting_again_replaces_only_that_senders_entry_for_that_chat(db):
  def row(handle="@ana", host="ana.example", chat=CHAT, status="accepted"):
    entry = models.ReceivedChatInvite(
      id=str(uuid.uuid4()), delivery_key=uuid.uuid4().hex, from_handle=handle, from_host=host,
      chat_title="Plans", received_at=now_naive_utc(), expires_at=now_naive_utc() + timedelta(days=1),
      status=status, remote_chat_id=chat if status == "accepted" else None,
    )
    db.add(entry)
    db.commit()
    return entry.id
  ended = row()
  kept = {row(chat="another"), row(handle="@eve"), row(host="eve.example")}
  again = row(status="pending")
  chat_invites._mark_accepted(again, CHAT, "pass")
  db.expire_all()
  assert {r.id for r in db.query(models.ReceivedChatInvite)} == kept | {again}
  assert db.get(models.ReceivedChatInvite, ended) is None
