"""The guest's own Möbius as the model relay for a host's guest-agent runs.

A guest's agent runs on the host, but the guest's own subscription pays: the
host's Agent Gateway forwards each model request to the guest's Möbius, which
checks a per-run ticket and adds the guest's own login (``agent_relay``)."""

import uuid

import pytest

from app import agent_gateway, agent_relay, models, project_guest_chats
from app.agent_roles import AgentKey


def _project(client, auth, name="Shared project"):
  response = client.post(
    "/api/projects", headers=auth, json={"name": name, "template_id": "blank"},
  )
  assert response.status_code == 200, response.text
  return response.json()


def _member(db, project_id, handle="sam"):
  member = models.ProjectMember(
    id=str(uuid.uuid4()), project_id=project_id, display_name="Sam",
    role="editor", token_epoch=0, handle=handle,
  )
  db.add(member)
  db.commit()
  return member


def _guest_chat(db, project_id, member):
  project = db.get(models.Project, project_id)
  chat = project_guest_chats.create(db, project, member)
  db.commit()
  return chat


# --- the guest's Möbius: grants and tickets ---------------------------------

def _grant(db, secret="s" * 40):
  grant = agent_relay.set_grant_secret(db, "peer.example", "proj-1", secret)
  db.commit()
  return grant, secret


def test_grant_secret_round_trip(db):
  grant, secret = _grant(db)
  assert agent_relay.grant_for_secret(db, secret).id == grant.id
  assert agent_relay.grant_for_secret(db, "not-the-secret") is None


def test_a_new_secret_keeps_runs_in_progress_going(db):
  grant, first = _grant(db, "a" * 40)
  row = agent_relay.create_ticket(db, grant, run="run-1", provider="claude")
  db.commit()
  again = agent_relay.set_grant_secret(db, "peer.example", "proj-1", "b" * 40)
  db.commit()
  assert again.id == grant.id
  assert agent_relay.grant_for_secret(db, "a" * 40) is None
  assert agent_relay.grant_for_secret(db, "b" * 40).id == grant.id
  # The run that started under the old secret keeps its ticket.
  assert agent_relay.ticket_allows(db, agent_relay.ticket(db, row.id)) is True


def test_ticket_is_bound_and_capped(db):
  grant, _secret = _grant(db)
  row = agent_relay.create_ticket(db, grant, run="run-1", provider="claude")
  db.commit()
  assert agent_relay.ticket(db, row.id).run == "run-1"
  assert agent_relay.ticket(db, row.id).provider == "claude"
  assert agent_relay.ticket_allows(db, row) is True
  assert row.requests == 1


def test_expired_ticket_is_refused(db):
  from app.timeutil import now_naive_utc
  from datetime import timedelta

  grant, _secret = _grant(db)
  row = agent_relay.create_ticket(db, grant, run="run-1", provider="claude")
  row.expires_at = now_naive_utc() - timedelta(minutes=1)
  db.commit()
  assert agent_relay.ticket_allows(db, row) is False


# --- the guest's Möbius: the ticket route -----------------------------------

def test_ticket_route_needs_the_secret(client, db):
  _row, secret = _grant(db)
  ok = client.post(
    "/api/agent-relay/ticket", json={"run": "run-1", "provider": "claude"},
    headers={"X-Mobius-Relay": secret},
  )
  assert ok.status_code == 200, ok.text
  assert ok.json()["ticket"]
  bad = client.post(
    "/api/agent-relay/ticket", json={"run": "run-1", "provider": "claude"},
    headers={"X-Mobius-Relay": "wrong"},
  )
  assert bad.status_code == 403


def test_relay_route_refuses_an_unknown_ticket(client):
  response = client.post("/api/agent-relay/not-a-ticket/v1/messages", json={})
  assert response.status_code == 403


# --- the host's Möbius: registration and the gateway ------------------------

def test_registration_stores_the_relay(client, auth, db, monkeypatch):
  from app.routes import project_agent_relay

  monkeypatch.setattr(project_agent_relay, "validate_url_safe", lambda url: (url, "", ""))
  project = _project(client, auth)
  member = _member(db, project["id"])
  from app import auth as tokens

  owner = db.query(models.Owner).first()
  token = tokens.create_project_collaborator_token(
    owner_username=owner.username, owner_epoch=owner.token_epoch,
    project_id=project["id"], member_id=member.id, member_epoch=0,
  )
  response = client.post(
    f"/api/projects/{project['id']}/agent-relay",
    json={"url": "https://guest.example", "secret": "s" * 40},
    headers={"Authorization": f"Bearer {token}"},
  )
  assert response.status_code == 200, response.text
  db.expire_all()
  stored = db.get(models.ProjectMember, member.id)
  assert stored.relay_url == "https://guest.example"
  assert stored.relay_secret_sealed


def test_registration_refuses_the_owner(client, auth, db):
  project = _project(client, auth)
  response = client.post(
    f"/api/projects/{project['id']}/agent-relay",
    json={"url": "https://guest.example", "secret": "s" * 40},
    headers=auth,
  )
  assert response.status_code == 403


def test_registration_refuses_a_bad_url(client, auth, db):
  project = _project(client, auth)
  member = _member(db, project["id"])
  from app import auth as tokens

  owner = db.query(models.Owner).first()
  token = tokens.create_project_collaborator_token(
    owner_username=owner.username, owner_epoch=owner.token_epoch,
    project_id=project["id"], member_id=member.id, member_epoch=0,
  )
  response = client.post(
    f"/api/projects/{project['id']}/agent-relay",
    json={"url": "http://guest.example", "secret": "s" * 40},
    headers={"Authorization": f"Bearer {token}"},
  )
  assert response.status_code == 422


def test_gateway_forwards_a_guest_run_to_the_guest(client, auth, db, monkeypatch):
  project = _project(client, auth)
  member = _member(db, project["id"])
  chat = _guest_chat(db, project["id"], member)
  from app.routes.project_handle_invites import _seal

  member.relay_url = "https://guest.example"
  member.relay_secret_sealed = _seal("s" * 40)
  db.commit()

  async def fake_ticket(url, secret, key):
    assert url == "https://guest.example"
    assert secret == "s" * 40
    return "ticket-1"

  monkeypatch.setattr(agent_gateway, "_relay_ticket", fake_ticket)
  key = AgentKey(
    app_id=0, role="edit", tools=frozenset({"ask", "web"}), provider="claude",
    chat=chat.id, run="run-1", project=project["id"],
  )
  import asyncio

  upstream = asyncio.run(
    agent_gateway.upstream(key, "v1/messages", "", {}, data_dir="/tmp")
  )
  assert upstream.url == "https://guest.example/api/agent-relay/ticket-1/v1/messages"
  assert "Authorization" not in upstream.headers


def test_gateway_leaves_a_non_guest_run_alone(db, monkeypatch):
  key = AgentKey(
    app_id=0, role="edit", tools=frozenset(), provider="claude",
    chat="no-such-chat", run="run-1", project="p",
  )
  assert agent_gateway._relay_member(key.chat) is None


def test_register_with_host_sends_the_secret(db, monkeypatch):
  import asyncio

  import httpx


  seen = {}

  async def fake(method, url, *, json=None, headers=None, timeout_seconds=10.0, **_):
    seen.update(url=url, json=json, headers=headers)
    return httpx.Response(200, json={"ok": True})

  monkeypatch.setattr(agent_relay, "federation_request", fake)
  ok = asyncio.run(agent_relay.register_with_host("peer.example", "proj-1", "tok"))
  assert ok is True
  assert seen["url"] == "https://peer.example/api/projects/proj-1/agent-relay"
  assert seen["headers"]["Authorization"] == "Bearer tok"
  assert seen["json"]["secret"]
  assert agent_relay.grant_for_secret(db, seen["json"]["secret"]) is not None


def test_register_with_host_keeps_the_old_secret_when_the_host_refuses(db, monkeypatch):
  import asyncio

  import httpx


  _grant(db, "a" * 40)

  async def refused(method, url, **_):
    return httpx.Response(503, json={})

  monkeypatch.setattr(agent_relay, "federation_request", refused)
  ok = asyncio.run(agent_relay.register_with_host("peer.example", "proj-1", "tok"))
  assert ok is False
  db.expire_all()
  assert agent_relay.grant_for_secret(db, "a" * 40) is not None


# --- the host's Möbius: whose subscription carries a guest's run ------------

def test_a_handle_guest_without_a_relay_is_refused_not_billed_to_the_host(client, auth, db):
  project = _project(client, auth)
  member = _member(db, project["id"])
  chat = _guest_chat(db, project["id"], member)
  with pytest.raises(agent_gateway.GatewayError) as refused:
    agent_gateway._relay_member(chat.id)
  assert refused.value.status == 403
  assert "own AI subscription" in refused.value.message


def test_a_link_guest_runs_on_the_hosts_subscription(client, auth, db):
  project = _project(client, auth)
  member = _member(db, project["id"], handle=None)
  chat = _guest_chat(db, project["id"], member)
  assert agent_gateway._relay_member(chat.id) is None


def _link_member(client, auth):
  from urllib.parse import urlsplit

  project = _project(client, auth)["id"]
  invite = client.post(
    f"/api/projects/{project}/invites", headers=auth,
    json={"invitee_name": "Sam", "role": "editor"},
  ).json()
  body = client.post("/api/projects/invites/redeem", json={
    "invite": urlsplit(invite["join_url"]).fragment, "display_name": "Sam",
  }).json()
  return project, body["member_id"], {"Authorization": f"Bearer {body['access_token']}"}


def test_a_handle_guest_has_chats_only_once_their_relay_is_registered(client, auth, db):
  from app.routes.project_handle_invites import _seal

  project, member_id, headers = _link_member(client, auth)
  assert client.get(f"/api/projects/{project}/guest-chats", headers=headers).status_code == 200

  member = db.get(models.ProjectMember, member_id)
  member.handle = "sam"
  db.commit()
  refused = client.get(f"/api/projects/{project}/guest-chats", headers=headers)
  assert refused.status_code == 403
  assert "own AI subscription" in refused.json()["detail"]

  member.relay_url = "https://guest.example"
  member.relay_secret_sealed = _seal("s" * 40)
  db.commit()
  assert client.get(f"/api/projects/{project}/guest-chats", headers=headers).status_code == 200


def test_a_host_holds_a_bounded_number_of_live_tickets(db, monkeypatch):
  monkeypatch.setattr(agent_relay, "MAX_LIVE_TICKETS", 2)
  grant, _secret = _grant(db)
  for run in ("run-1", "run-2"):
    agent_relay.create_ticket(db, grant, run=run, provider="claude")
  db.commit()
  with pytest.raises(agent_relay.TooManyTickets):
    agent_relay.create_ticket(db, grant, run="run-3", provider="claude")


def test_an_unconfirmed_relay_is_registered_later(db, monkeypatch):
  import asyncio
  from datetime import timedelta

  from app.routes.project_handle_invites import _seal
  from app.timeutil import now_naive_utc

  def invite(remote_project_id, host):
    row = models.ReceivedProjectInvite(
      id=str(uuid.uuid4()), delivery_key=str(uuid.uuid4()), role="editor",
      from_handle="host", from_host=host,
      project_name="Shared", status="accepted", remote_project=True,
      remote_project_id=remote_project_id, access_token_sealed=_seal("tok-" + host),
      received_at=now_naive_utc(), expires_at=now_naive_utc() + timedelta(days=1),
    )
    db.add(row)

  invite("proj-1", "peer.example")
  invite("proj-2", "other.example")
  agent_relay.set_grant_secret(db, "other.example", "proj-2", "s" * 40)
  db.commit()

  calls = []

  async def register(host, project_id, token):
    calls.append((host, project_id, token))
    return True

  monkeypatch.setattr(agent_relay, "register_with_host", register)
  asyncio.run(agent_relay.register_missing())
  assert calls == [("peer.example", "proj-1", "tok-peer.example")]


def test_a_handle_members_chat_pays_its_own_way(client, auth, db):
  project = _project(client, auth)
  by_handle = _guest_chat(db, project["id"], _member(db, project["id"]))
  by_link = _guest_chat(db, project["id"], _member(db, project["id"], handle=None))
  # The host's own sign-in plays no part in a run the guest pays for.
  assert agent_relay.pays_own_way(by_handle.id) is True
  assert agent_relay.pays_own_way(by_link.id) is False
  assert agent_relay.pays_own_way("an-owner-chat") is False
