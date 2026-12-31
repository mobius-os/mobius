"""A project shared by @handle stays on the inviting Möbius.

Accepting copies nothing: the invitee's Möbius keeps the project-only token
and renews it before it runs out, for as long as the membership lasts. Both
Möbius instances are this one test server; every outbound peer request is
looped back into the app.
"""
from __future__ import annotations

import asyncio
from datetime import timedelta
from urllib.parse import urlsplit

import httpx
import pytest

from app import auth as auth_tokens
from app import agent_relay, models, remote_project_access
from app.config import get_settings
from app.routes import project_handle_invites as invites
from app.timeutil import now_naive_utc
from tests._member_roles import set_member_role

HOST = "ana.example"


@pytest.fixture
def peers(client, monkeypatch):
  monkeypatch.setattr(get_settings(), "frontend_origin", f"https://{HOST}")
  state = {"me": "ana", "calls": []}

  async def resolve(_db, _owner_id, _handle):
    return [HOST]

  async def own_handle(_db, _owner):
    return state["me"]

  async def federation(method, url, *, json=None, headers=None, **_):
    parts = urlsplit(url)
    state["calls"].append((method, parts.path))
    if parts.netloc != HOST:
      raise httpx.ConnectError("unreachable")
    if parts.path.endswith("/inbox"):
      state["me"] = "bob"
    try:
      return client.request(method, parts.path, json=json, headers=headers)
    finally:
      if parts.path.endswith("/inbox"):
        state["me"] = "ana"

  monkeypatch.setattr(invites, "resolve_handle_hosts", resolve)
  monkeypatch.setattr(invites, "owner_handle", own_handle)
  monkeypatch.setattr(invites, "federation_request", federation)
  monkeypatch.setattr(remote_project_access, "federation_request", federation)
  monkeypatch.setattr(agent_relay, "federation_request", federation)
  invites.inbox_limiter.reset()
  return state


def _invite(client, auth, peers):
  project = client.post("/api/projects", headers=auth, json={"name": "Garden", "template_id": "blank"}).json()
  sent = client.post("/api/project-invites/send", headers=auth, json={
    "project_id": project["id"], "handle": "@bob",
  })
  assert sent.status_code == 200, sent.text
  invite = client.get("/api/project-invites", headers=auth).json()[0]
  peers["me"] = "bob"
  return project, invite


@pytest.fixture
def joined(client, auth, db, peers):
  """Ana's project, accepted by @bob as a viewer."""
  project, invite = _invite(client, auth, peers)
  accepted = client.post(f"/api/project-invites/{invite['id']}/accept", headers=auth)
  assert accepted.status_code == 200, accepted.text
  member = db.query(models.ProjectMember).filter_by(project_id=project["id"]).one()
  set_member_role(member.id, "viewer")
  db.expire_all()
  return {"project": project["id"], "invite": invite["id"], "member": member.id, "accepted": accepted.json()}


def _token(db, invite_id):
  db.expire_all()
  return invites._unseal(db.get(models.ReceivedProjectInvite, invite_id).access_token_sealed)


def _expire_in(db, invite_id, delta):
  row = db.get(models.ReceivedProjectInvite, invite_id)
  row.access_expires_at = now_naive_utc() + delta
  db.commit()


# -- joining ----------------------------------------------------------------------

def test_the_sender_offers_remote_projects(client, auth, peers):
  _project, invite = _invite(client, auth, peers)
  assert invite["remote_project"] is True
  checks = [path for method, path in peers["calls"] if path.endswith("/check")]
  assert checks


def test_accepting_copies_nothing_and_opens_the_project_where_it_lives(client, auth, db, peers):
  project, invite = _invite(client, auth, peers)
  before = db.query(models.Project).count()
  accepted = client.post(f"/api/project-invites/{invite['id']}/accept", headers=auth)
  assert accepted.status_code == 200, accepted.text
  body = accepted.json()
  assert body["remote_project"] is True
  assert body["remote_project_id"] == project["id"]
  assert body["open_url"].startswith(f"https://{HOST}/shared/project/{project['id']}#access=")
  assert db.query(models.Project).count() == before
  opened = client.post(f"/api/project-invites/{invite['id']}/open", headers=auth).json()
  assert opened["url"].startswith(f"https://{HOST}/shared/project/")
  listed = client.get("/api/project-invites", headers=auth).json()[0]
  assert listed["status"] == "accepted" and listed["remote_project_id"] == project["id"]


# -- renewing on the sender's side -----------------------------------------------------

def test_any_member_who_joined_by_handle_can_renew_their_access(client, auth, db, joined):
  renew = f"/api/projects/{joined['project']}/member-access/renew"
  bob = {"Authorization": f"Bearer {_token(db, joined['invite'])}"}
  renewed = client.post(renew, headers=bob)
  assert renewed.status_code == 200, renewed.text
  assert renewed.headers["cache-control"] == "no-store"
  fresh = {"Authorization": f"Bearer {renewed.json()['access_token']}"}
  assert client.get(f"/api/projects/{joined['project']}", headers=fresh).status_code == 200


def test_a_removed_member_and_an_expired_token_cannot_renew(client, auth, db, joined):
  renew = f"/api/projects/{joined['project']}/member-access/renew"
  owner = db.query(models.Owner).first()
  expired = auth_tokens.create_project_collaborator_token(
    owner_username=owner.username, owner_epoch=owner.token_epoch, project_id=joined["project"],
    member_id=joined["member"], member_epoch=0, expires_delta=timedelta(seconds=-5),
  )
  assert client.post(renew, headers={"Authorization": f"Bearer {expired}"}).status_code == 401
  bob = {"Authorization": f"Bearer {_token(db, joined['invite'])}"}
  client.delete(f"/api/projects/{joined['project']}/members/{joined['member']}", headers=auth)
  assert client.post(renew, headers=bob).status_code == 401


# -- renewing on the invitee's side ----------------------------------------------------

def test_the_list_says_access_ended_once_the_owner_removed_them(client, auth, db, peers, joined):
  listed = lambda: client.get("/api/project-invites", headers=auth).json()[0]
  assert listed()["access_expired"] is False
  removed = client.delete(f"/api/projects/{joined['project']}/members/{joined['member']}", headers=auth)
  assert removed.status_code in (200, 204), removed.text
  # Asked a moment ago, and again once that is no longer recent.
  assert listed()["access_expired"] is False
  invites._asked_at.clear()
  listed()
  assert listed()["access_expired"] is True


def _renewals(peers):
  return [path for _method, path in peers["calls"] if path.endswith("/member-access/renew")]


@pytest.mark.parametrize("left", [timedelta(days=28, hours=23), timedelta(days=2)])
def test_access_a_day_old_is_renewed_so_weeks_offline_never_end_it(client, auth, db, peers, joined, left):
  asyncio.run(remote_project_access.renew_due())
  assert _renewals(peers) == []  # a fresh token is left alone
  _expire_in(db, joined["invite"], left)
  asyncio.run(remote_project_access.renew_due())
  assert len(_renewals(peers)) == 1
  db.expire_all()
  row = db.get(models.ReceivedProjectInvite, joined["invite"])
  assert row.access_expires_at > now_naive_utc() + timedelta(days=29)
  new = _token(db, joined["invite"])
  assert new
  assert client.get(f"/api/projects/{joined['project']}", headers={"Authorization": f"Bearer {new}"}).status_code == 200
  asyncio.run(remote_project_access.renew_due())
  assert len(_renewals(peers)) == 1  # not again until that one is a day old


def test_an_expired_or_refused_renewal_leaves_access_as_it_was(client, auth, db, peers, joined):
  _expire_in(db, joined["invite"], timedelta(seconds=-5))
  asyncio.run(remote_project_access.renew_due())
  assert _renewals(peers) == []  # an expired token can't be renewed
  _expire_in(db, joined["invite"], timedelta(days=2))
  client.delete(f"/api/projects/{joined['project']}/members/{joined['member']}", headers=auth)
  before = _token(db, joined["invite"])
  asyncio.run(remote_project_access.renew_due())
  assert len(_renewals(peers)) == 1
  assert _token(db, joined["invite"]) == before


def test_invitations_from_an_older_sender_are_not_renewed_here(client, auth, db, peers, monkeypatch):
  monkeypatch.setattr(invites, "offered_features", lambda: [])
  _project, invite = _invite(client, auth, peers)
  assert invite["remote_project"] is False
  client.post(f"/api/project-invites/{invite['id']}/accept", headers=auth)
  _expire_in(db, invite["id"], timedelta(days=2))
  asyncio.run(remote_project_access.renew_due())
  assert _renewals(peers) == []
