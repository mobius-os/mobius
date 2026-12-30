"""A member's chats in a remote project open inside their own Möbius.

The embedded chat frame's calls go through the member's Möbius to the host
(``routes/remote_project_chats``), under a key only the owner can get. Both
Möbius instances are this one test server: every outbound peer request is
looped back into the app with the headers and body the relay sent.
"""
from __future__ import annotations

import contextlib
import uuid
from urllib.parse import urlsplit

import httpx
import pytest

from app import frame_relay, models
from app.config import get_settings
from app.routes import project_handle_invites as invites
from app.routes import remote_project_chats, remote_projects

HOST = "ana.example"
INSTANCE = "remote-instance-0001"
GUEST_THEME = {"css": ":root{--guest:1}", "bg": "#123456", "mode": "dark"}


class _Upstream:
  """The host's answer, handed over the way an httpx stream is."""

  def __init__(self, response, chunks=None):
    self.status_code = response.status_code if response is not None else 200
    self.headers = httpx.Headers(response.headers if response is not None else {"content-type": "text/event-stream"})
    self._chunks = chunks if chunks is not None else [response.content]
    self.closed = False

  async def aread(self):
    return b"".join(self._chunks)

  async def aiter_raw(self):
    for chunk in self._chunks:
      yield chunk


@pytest.fixture
def peers(client, monkeypatch):
  monkeypatch.setattr(get_settings(), "frontend_origin", f"https://{HOST}")
  state = {"me": "ana", "calls": [], "streamed": [], "offline": False, "chunks": None, "upstreams": []}

  async def resolve(_db, _owner_id, _handle):
    return [HOST]

  async def own_handle(_db, _owner):
    return state["me"]

  async def federation(method, url, *, json=None, content=None, params=None, headers=None, **_):
    parts = urlsplit(url)
    state["calls"].append((method, parts.path, dict(headers or {})))
    if parts.netloc != HOST:
      raise httpx.ConnectError("unreachable")
    if parts.path.endswith("/inbox"):
      state["me"] = "bob"
    try:
      return client.request(method, parts.path, params=params, json=json, content=content, headers=headers)
    finally:
      if parts.path.endswith("/inbox"):
        state["me"] = "ana"

  @contextlib.asynccontextmanager
  async def stream(method, url, *, params=None, content=None, headers=None, **_):
    parts = urlsplit(url)
    state["streamed"].append((method, parts.path, dict(headers or {})))
    if parts.netloc != HOST or state["offline"]:
      raise httpx.ConnectError("unreachable")
    if state["chunks"] is not None:
      upstream = _Upstream(None, state["chunks"])
    else:
      upstream = _Upstream(client.request(method, parts.path, params=params, content=content, headers=headers))
    state["upstreams"].append(upstream)
    try:
      yield upstream
    finally:
      upstream.closed = True

  monkeypatch.setattr(invites, "resolve_handle_hosts", resolve)
  monkeypatch.setattr(invites, "owner_handle", own_handle)
  monkeypatch.setattr(invites, "federation_request", federation)
  monkeypatch.setattr(remote_projects, "federation_request", federation)
  monkeypatch.setattr(remote_project_chats, "federation_stream", stream)
  # The session answer carries this Möbius's theme (frame_relay.own_theme).
  monkeypatch.setattr(frame_relay, "theme_data", lambda _data_dir: GUEST_THEME)
  invites.inbox_limiter.reset()
  return state


@pytest.fixture
def joined(client, auth, db, peers):
  """Ana's project, which @bob joined by handle and whose relay is registered,
  so his chats there run on his own subscription."""
  project = client.post("/api/projects", headers=auth, json={"name": "Garden", "template_id": "blank"}).json()
  sent = client.post("/api/project-invites/send", headers=auth, json={
    "project_id": project["id"], "handle": "@bob",
  })
  assert sent.status_code == 200, sent.text
  invite = client.get("/api/project-invites", headers=auth).json()[0]
  peers["me"] = "bob"
  accepted = client.post(f"/api/project-invites/{invite['id']}/accept", headers=auth)
  assert accepted.status_code == 200, accepted.text
  member = db.query(models.ProjectMember).filter_by(project_id=project["id"]).one()
  member.relay_url = "https://bob.example"
  member.relay_secret_sealed = invites._seal("s" * 40)
  db.commit()
  return {"project": project["id"], "invite": invite["id"], "member": member.id}


def _member_token(db, invite_id):
  db.expire_all()
  return invites._unseal(db.get(models.ReceivedProjectInvite, invite_id).access_token_sealed)


def _root(client, auth, invite_id):
  opened = client.post(f"/api/remote-project-chats/{invite_id}/relay", headers=auth)
  assert opened.status_code == 200, opened.text
  return opened.json()["root"]


def _open_chat(client, auth, joined):
  """Start a chat and open it as the guest's screen does: (chat id, root,
  session, the frame's headers)."""
  base = f"/api/remote-projects/{joined['invite']}"
  chat = client.post(f"{base}/guest-chats", headers=auth)
  assert chat.status_code == 201, chat.text
  chat_id = chat.json()["id"]
  minted = client.post(f"{base}/guest-chats/{chat_id}/embed-capability", headers=auth, json={"instance_id": INSTANCE})
  assert minted.status_code == 200, minted.text
  root = _root(client, auth, joined["invite"])
  exchanged = client.post(
    f"{root}/app-chat-embeds/session", json={"instance_id": INSTANCE},
    headers={"Authorization": f"Bearer {minted.json()['capability']}"},
  )
  assert exchanged.status_code == 200, exchanged.text
  session = exchanged.json()
  return chat_id, root, session, {"Authorization": f"Bearer {session['token']}", "X-Mobius-Embed-Instance": INSTANCE}


# -- opening a chat ----------------------------------------------------------------

def test_a_members_chat_opens_through_their_own_mobius(client, auth, db, peers, joined):
  chat_id, root, session, headers = _open_chat(client, auth, joined)
  assert root.startswith(f"/api/remote-project-chats/{joined['invite']}/")
  assert (session["chat_id"], session["role"]) == (chat_id, "participant")
  # The chat looks like the guest's own screen, not the host's.
  assert session["theme"] == GUEST_THEME

  detail = client.get(f"{root}/chats/{chat_id}", headers=headers)
  assert detail.status_code == 200, detail.text
  assert detail.json()["id"] == chat_id

  # The frame's calls reached the host's ordinary routes with the frame's own
  # session; the member's project token never rode along.
  member_token = _member_token(db, joined["invite"])
  paths = [path for _method, path, _headers in peers["streamed"]]
  assert paths == ["/api/app-chat-embeds/session", f"/api/chats/{chat_id}"]
  sent = [h for _method, _path, h in peers["streamed"]]
  assert all(h["authorization"] != f"Bearer {member_token}" for h in sent)
  assert sent[1]["authorization"] == headers["Authorization"]
  assert sent[1]["x-mobius-embed-instance"] == INSTANCE
  assert all(upstream.closed for upstream in peers["upstreams"])


def test_the_session_still_reaches_only_its_own_chat(client, auth, db, peers, joined):
  chat_id, root, _session, headers = _open_chat(client, auth, joined)
  client.post(f"{root}/chats/{chat_id}/messages", headers=headers, json={"content": "hi"})
  other = client.post(f"/api/remote-projects/{joined['invite']}/guest-chats", headers=auth).json()
  assert other["id"] != chat_id
  assert client.get(f"{root}/chats/{other['id']}", headers=headers).status_code == 403


def test_only_a_chat_the_owner_acts_in_can_run_on_their_subscription(client, auth, db, peers, joined):
  from app import agent_relay

  grant = agent_relay.set_grant_secret(db, db.get(models.ReceivedProjectInvite, joined["invite"]), "r" * 40)
  db.commit()
  chat_id, root, _session, headers = _open_chat(client, auth, joined)

  def ticket(chat):
    return client.post(
      "/api/agent-relay/ticket", json={"run": "run-1", "provider": "claude", "chat": chat},
      headers={"X-Mobius-Relay": "r" * 40},
    ).status_code

  # Opening and reading a chat is not acting in it.
  client.get(f"{root}/chats/{chat_id}", headers=headers)
  assert ticket(chat_id) == 403
  client.post(f"{root}/chats/{chat_id}/messages", headers=headers, json={"content": "hi"})
  db.expire_all()
  assert [row.chat_id for row in db.query(models.AgentRelayChat).filter_by(grant_id=grant.id)] == [chat_id]
  assert ticket(chat_id) == 200
  other = client.post(f"/api/remote-projects/{joined['invite']}/guest-chats", headers=auth).json()["id"]
  assert other != chat_id
  assert ticket(other) == 403


def test_a_chat_under_an_earlier_invitation_cannot_open_a_newer_memberships_relay(client, auth, db, peers, joined):
  """After the owner rejoins a project, the frame of a chat opened under the
  earlier invitation still works here until this Möbius learns of the
  removal; asking for work there opens nothing for the new membership."""
  import uuid
  from datetime import timedelta

  from app import agent_relay
  from app.timeutil import now_naive_utc

  chat_id, root, _session, headers = _open_chat(client, auth, joined)
  rejoined = models.ReceivedProjectInvite(
    id=str(uuid.uuid4()), delivery_key=str(uuid.uuid4()), role="editor",
    from_handle="ana", from_host=HOST, project_name="Garden",
    status="accepted", remote_project=True, remote_project_id=joined["project"],
    access_token_sealed=invites._seal("n" * 40),
    access_expires_at=now_naive_utc() + timedelta(days=30),
    received_at=now_naive_utc(), expires_at=now_naive_utc(),
    responded_at=now_naive_utc() + timedelta(seconds=1),
  )
  db.add(rejoined)
  db.commit()
  grant = agent_relay.set_grant_secret(db, rejoined, "r" * 40)
  db.commit()

  client.post(f"{root}/chats/{chat_id}/messages", headers=headers, json={"content": "hi"})
  db.expire_all()
  assert db.query(models.AgentRelayChat).filter_by(grant_id=grant.id).count() == 0
  for chat in (chat_id, None):
    body = {"run": "run-1", "provider": "claude", **({"chat": chat} if chat else {})}
    assert client.post(
      "/api/agent-relay/ticket", json=body, headers={"X-Mobius-Relay": "r" * 40},
    ).status_code == 403


def test_pausing_a_chats_work_neither_opens_nor_extends_its_relay(client, auth, db, peers, joined):
  from datetime import timedelta

  from app import agent_relay

  grant = agent_relay.set_grant_secret(db, db.get(models.ReceivedProjectInvite, joined["invite"]), "r" * 40)
  db.commit()
  chat_id, root, _session, headers = _open_chat(client, auth, joined)

  def acted():
    db.expire_all()
    return db.query(models.AgentRelayChat).filter_by(grant_id=grant.id).all()

  # Stopping work is not asking for it: nothing opens.
  client.post(f"{root}/chats/{chat_id}/compact-stop", headers=headers)
  assert acted() == []
  client.post(f"{root}/chats/{chat_id}/messages", headers=headers, json={"content": "hi"})
  [row] = acted()
  row.acted_at -= agent_relay.ACTION_WINDOW + timedelta(minutes=1)
  db.commit()
  expired_at = row.acted_at
  # Nor does pausing a lapsed window renew it.
  client.post(f"{root}/chats/{chat_id}/compact-stop", headers=headers)
  assert [r.acted_at for r in acted()] == [expired_at]
  assert client.post(
    "/api/agent-relay/ticket", json={"run": "run-1", "provider": "claude", "chat": chat_id},
    headers={"X-Mobius-Relay": "r" * 40},
  ).status_code == 403


def test_a_reply_is_passed_on_as_it_arrives(client, auth, peers, joined):
  root = _root(client, auth, joined["invite"])
  peers["chunks"] = [b"event: delta\ndata: {\"text\": \"Hel\"}\n\n", b"event: delta\ndata: {\"text\": \"lo\"}\n\n"]
  with client.stream("GET", f"{root}/chats/c1/stream", headers={"Authorization": "Bearer s"}) as reply:
    assert reply.status_code == 200
    assert reply.headers["content-type"].startswith("text/event-stream")
    received = list(reply.iter_bytes())
  assert b"".join(received) == b"".join(peers["chunks"])
  assert peers["upstreams"][-1].closed
  # Nothing to unpack on the way: the host is asked not to compress.
  assert peers["streamed"][-1][2]["accept-encoding"] == "identity"


# -- who reaches it ----------------------------------------------------------------

def test_only_this_mobiuss_owner_gets_a_key(client, auth, peers, joined):
  assert client.post(f"/api/remote-project-chats/{joined['invite']}/relay").status_code == 401
  assert client.post("/api/remote-project-chats/no-such-invite/relay", headers=auth).status_code == 404


@pytest.mark.parametrize("key", ["", "nonsense", "9999999999.forged", "1.whatever"])
def test_a_call_without_a_valid_key_never_leaves(client, auth, peers, joined, key):
  path = f"/api/remote-project-chats/{joined['invite']}/{key}/chats/c1" if key else f"/api/remote-project-chats/{joined['invite']}//chats/c1"
  response = client.get(path, headers={"Authorization": "Bearer s"})
  assert response.status_code in (403, 404)
  assert peers["streamed"] == []


def test_a_key_works_for_its_own_invitation_and_only_until_it_expires(monkeypatch):
  key, expires = remote_project_chats.relay_key("invite-a", now=1000)
  assert expires == 1000 + remote_project_chats.KEY_TTL_S
  assert remote_project_chats.key_valid("invite-a", key, now=1001)
  assert not remote_project_chats.key_valid("invite-b", key, now=1001)
  assert not remote_project_chats.key_valid("invite-a", key, now=expires)
  stamp, _, signature = key.partition(".")
  assert not remote_project_chats.key_valid("invite-a", f"{int(stamp) + 60}.{signature}", now=1001)


def test_an_unreachable_host_is_named(client, auth, peers, joined):
  root = _root(client, auth, joined["invite"])
  peers["offline"] = True
  response = client.get(f"{root}/chats/c1", headers={"Authorization": "Bearer s"})
  assert response.status_code == 502
  assert "@ana" in response.json()["detail"]


def test_a_path_cannot_climb_out(client, auth, peers, joined):
  root = _root(client, auth, joined["invite"])
  assert client.get(f"{root}/chats/%2e%2e/secrets", headers={"Authorization": "Bearer s"}).status_code == 404
  assert peers["streamed"] == []


# -- the member's own models -------------------------------------------------------

def test_the_model_picker_reads_this_mobiuss_own_models(client, auth, peers, joined):
  root = _root(client, auth, joined["invite"])
  frame = {"Authorization": "Bearer host-session"}
  listed = client.get(f"{root}/models", headers=frame)
  assert listed.status_code == 200, listed.text
  assert listed.json() == client.get("/api/models", headers=auth).json()
  statuses = client.get(f"{root}/auth/providers/status", headers=frame)
  assert statuses.status_code == 200, statuses.text
  assert set(statuses.json()) == set(client.get("/api/auth/providers/status", headers=auth).json())
  # Nothing only the owner sees reaches the frame.
  assert all("trial" not in row and "login_expires_at" not in row for row in statuses.json().values())
  prefs = client.get(f"{root}/owner/model-prefs", headers=frame)
  assert prefs.status_code == 200, prefs.text
  assert "hidden_ids" in prefs.json()
  # None of them went to the host.
  assert peers["streamed"] == []


def test_a_new_chat_starts_on_the_members_own_model(client, auth, db, peers, joined):
  started = client.post(
    f"/api/remote-projects/{joined['invite']}/guest-chats", headers=auth,
    json={"provider": "codex", "model": "gpt-5.1-codex"},
  )
  assert started.status_code == 201, started.text
  chat = db.get(models.Chat, started.json()["id"])
  assert chat.provider == "codex"
  assert chat.agent_settings_json["model"] == "gpt-5.1-codex"
  refused = client.post(
    f"/api/remote-projects/{joined['invite']}/guest-chats", headers=auth,
    json={"provider": "nonsense", "model": "x"},
  )
  assert refused.status_code == 422


def test_a_member_starts_as_many_chats_as_they_ask_for(client, auth, db, peers, joined):
  start = f"/api/remote-projects/{joined['invite']}/guest-chats"
  named = [str(uuid.uuid4()) for _ in range(3)]
  # The page names each New chat before it exists, and may ask again for one.
  for chat_id in [*named, named[0]]:
    started = client.post(start, headers=auth, json={"id": chat_id})
    assert started.status_code == 201, started.text
    assert started.json()["id"] == chat_id
  assert {row.chat_id for row in db.query(models.ProjectGuestChat)} == set(named)


def test_a_new_chat_refuses_a_model_a_project_chat_cannot_run(client, auth, db, peers, joined):
  start = f"/api/remote-projects/{joined['invite']}/guest-chats"
  # Project chats run confined, which Gemini doesn't support.
  gemini = client.post(start, headers=auth, json={"provider": "gemini", "model": "gemini-4-neon"})
  assert gemini.status_code == 422
  assert "Claude, Codex or Möbius" in gemini.json()["detail"]
  # A model that belongs to another provider is refused, as the chat picker refuses it.
  mismatched = client.post(start, headers=auth, json={"provider": "codex", "model": "claude-opus-5-5"})
  assert mismatched.status_code == 422
  # Nothing was started on this Möbius's own choice instead.
  assert db.query(models.ProjectGuestChat).count() == 0


def test_an_untouched_chat_follows_the_members_current_model(client, auth, db, peers, joined):
  start = f"/api/remote-projects/{joined['invite']}/guest-chats"
  first = client.post(start, headers=auth, json={"provider": "claude", "model": "claude-opus-5-5"})
  assert first.status_code == 201, first.text
  again = client.post(start, headers=auth, json={"provider": "codex", "model": "gpt-5.5"})
  assert again.status_code == 201, again.text
  # Still one blank chat, now on the member's current choice.
  assert again.json()["id"] == first.json()["id"]
  db.expire_all()
  chat = db.get(models.Chat, again.json()["id"])
  assert chat.provider == "codex"
  assert chat.agent_settings_json["model"] == "gpt-5.5"
  assert chat.agent_settings_json["drawer_hidden"] is True
