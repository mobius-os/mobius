"""This Möbius reaches a project that lives on another Möbius for its owner.

Both Möbius instances are this one test server: the host's project and the
invitee's accepted invitation live here, and every outbound peer request is
looped back into the app with the headers and body the forwarder sent.
"""
from __future__ import annotations

import asyncio
import contextlib
from datetime import timedelta
from urllib.parse import urlsplit

import httpx
import pytest
from fastapi import HTTPException
from starlette.websockets import WebSocketDisconnect

from app import models, project_versions
from app.config import get_settings
from app.routes import project_handle_invites as invites
from app.routes import remote_projects
from app.timeutil import now_naive_utc
from tests._member_roles import set_member_role

HOST = "ana.example"


@pytest.fixture
def peers(client, monkeypatch):
  monkeypatch.setattr(get_settings(), "frontend_origin", f"https://{HOST}")
  state = {"me": "ana", "calls": [], "offline": False}

  async def resolve(_db, _owner_id, _handle):
    return [HOST]

  async def own_handle(_db, _owner):
    return state["me"]

  async def federation(method, url, *, json=None, content=None, params=None, headers=None, **_):
    parts = urlsplit(url)
    state["calls"].append((method, parts.path, dict(headers or {})))
    if parts.netloc != HOST or state["offline"]:
      raise httpx.ConnectError("unreachable")
    if parts.path.endswith("/inbox"):
      state["me"] = "bob"
    try:
      return client.request(method, parts.path, params=params, json=json, content=content, headers=headers)
    finally:
      if parts.path.endswith("/inbox"):
        state["me"] = "ana"

  monkeypatch.setattr(invites, "resolve_handle_hosts", resolve)
  monkeypatch.setattr(invites, "owner_handle", own_handle)
  monkeypatch.setattr(invites, "federation_request", federation)
  monkeypatch.setattr(remote_projects, "federation_request", federation)
  invites.inbox_limiter.reset()
  return state


def _joined(client, auth, db, peers, role="editor"):
  project = client.post("/api/projects", headers=auth, json={"name": "Garden", "template_id": "blank"}).json()
  client.put(f"/api/projects/{project['id']}/file", params={"path": "notes.txt"}, headers=auth,
             json={"content": "one\n", "expected_revision": None, "opened_revision": None})
  sent = client.post("/api/project-invites/send", headers=auth, json={
    "project_id": project["id"], "handle": "@bob",
  })
  assert sent.status_code == 200, sent.text
  invite = client.get("/api/project-invites", headers=auth).json()[0]
  peers["me"] = "bob"
  accepted = client.post(f"/api/project-invites/{invite['id']}/accept", headers=auth)
  assert accepted.status_code == 200, accepted.text
  member = db.query(models.ProjectMember).filter_by(project_id=project["id"]).one()
  set_member_role(member.id, role)
  db.expire_all()
  return {"project": project["id"], "invite": invite["id"], "member": member.id}


@pytest.fixture
def joined(client, auth, db, peers):
  return _joined(client, auth, db, peers)


def _member_token(db, invite_id):
  db.expire_all()
  return invites._unseal(db.get(models.ReceivedProjectInvite, invite_id).access_token_sealed)


# -- forwarding -------------------------------------------------------------------

def test_the_project_is_read_and_written_on_the_host_with_the_members_token(client, auth, db, peers, joined):
  base = f"/api/remote-projects/{joined['invite']}"
  detail = client.get(base, headers=auth)
  assert detail.status_code == 200, detail.text
  assert detail.json()["name"] == "Garden"
  read = client.get(f"{base}/file", params={"path": "notes.txt"}, headers=auth)
  assert read.status_code == 200, read.text
  saved = client.put(f"{base}/file", params={"path": "notes.txt"}, headers=auth, json={
    "content": "one\ntwo\n", "expected_revision": project_versions.revision_of(b"one\n"),
    "opened_revision": project_versions.revision_of(b"one\n"),
  })
  assert saved.status_code == 200, saved.text
  on_host = client.get(f"/api/projects/{joined['project']}/file", params={"path": "notes.txt"}, headers=auth).json()
  assert on_host["content"] == "one\ntwo\n"
  # Every forwarded call carried the member's token, never this owner's login.
  token = _member_token(db, joined["invite"])
  forwarded = [h for _m, path, h in peers["calls"] if path.startswith(f"/api/projects/{joined['project']}")]
  assert forwarded and all(h["Authorization"] == f"Bearer {token}" for h in forwarded)
  # The change the member made is credited to them on the host.
  change = db.query(models.ProjectChange).filter_by(project_id=joined["project"]).order_by(models.ProjectChange.id.desc()).first()
  assert change is not None and change.actor_key == f"member:{joined['member']}"


def test_a_save_sent_again_after_a_lost_answer_is_recognized_by_the_host(client, auth, db, peers, joined):
  base = f"/api/remote-projects/{joined['invite']}/file"
  save = {"content": "mine\n", "expected_revision": project_versions.revision_of(b"one\n")}
  headers = {**auth, "X-Mobius-Transaction": "save-0001"}
  assert client.put(base, params={"path": "notes.txt"}, headers=headers, json=save).status_code == 200
  client.put(f"/api/projects/{joined['project']}/file", params={"path": "notes.txt"}, headers=auth, json={
    "content": "theirs\n", "expected_revision": project_versions.revision_of(b"mine\n"),
  }).raise_for_status()
  again = client.put(base, params={"path": "notes.txt"}, headers=headers, json=save)
  assert (again.status_code, again.json()["content"]) == (200, "theirs\n")


def test_the_invitation_is_looked_up_off_the_event_loop(client, auth, peers, joined, monkeypatch):
  # Every remote-project screen goes through this lookup: on the event loop, one
  # slow read under disk pressure would freeze every request and stream.
  seen = []
  real_remote_for = remote_projects.remote_for

  def remote_for(db, invite_id):
    try:
      asyncio.get_running_loop()
      seen.append("event loop")
    except RuntimeError:
      seen.append("worker")
    return real_remote_for(db, invite_id)

  monkeypatch.setattr(remote_projects, "remote_for", remote_for)
  base = f"/api/remote-projects/{joined['invite']}"
  assert client.get(base, headers=auth).status_code == 200
  assert client.get(f"{base}/file", params={"path": "notes.txt"}, headers=auth).status_code == 200
  assert seen == ["worker", "worker"]


def test_an_upload_keeps_its_create_only_check_on_the_host(client, auth, db, peers, joined):
  url = f"/api/remote-projects/{joined['invite']}/file-bytes"
  upload = {**auth, "Content-Type": "application/octet-stream", "If-None-Match": "*"}
  created = client.put(url, params={"path": "upload.txt"}, headers=upload, content=b"first\n")
  assert created.status_code == 200, created.text
  on_host = f"/api/projects/{joined['project']}/file"
  assert client.get(on_host, params={"path": "upload.txt"}, headers=auth).json()["content"] == "first\n"
  # A second create-only upload of the same path is refused, not an overwrite.
  again = client.put(url, params={"path": "upload.txt"}, headers=upload, content=b"second\n")
  assert again.status_code == 409, again.text
  assert client.get(on_host, params={"path": "upload.txt"}, headers=auth).json()["content"] == "first\n"


def test_the_hosts_answer_decides_what_a_role_may_do(client, auth, db, peers):
  viewer = _joined(client, auth, db, peers, role="viewer")
  refused = client.put(f"/api/remote-projects/{viewer['invite']}/file", params={"path": "notes.txt"}, headers=auth,
                       json={"content": "x\n", "expected_revision": None, "opened_revision": None})
  assert refused.status_code == 403


def test_ended_access_is_forbidden_not_a_logout(client, auth, db, peers, joined):
  peers["me"] = "ana"
  client.delete(f"/api/projects/{joined['project']}/members/{joined['member']}", headers=auth)
  answer = client.get(f"/api/remote-projects/{joined['invite']}", headers=auth)
  assert answer.status_code == 403
  assert answer.json()["detail"] == "Your access to this project ended. Ask @ana to invite you again."


def test_an_unreachable_host_is_named(client, auth, db, peers, joined):
  peers["offline"] = True
  answer = client.get(f"/api/remote-projects/{joined['invite']}", headers=auth)
  assert answer.status_code == 502
  assert "@ana" in answer.json()["detail"]


def test_only_an_accepted_remote_project_with_live_access_is_reached(client, auth, db, peers, joined):
  assert client.get("/api/remote-projects/nope", headers=auth).status_code == 404
  row = db.get(models.ReceivedProjectInvite, joined["invite"])
  row.access_expires_at = now_naive_utc() - timedelta(seconds=5)
  db.commit()
  assert client.get(f"/api/remote-projects/{joined['invite']}", headers=auth).status_code == 410
  row.access_expires_at = now_naive_utc() + timedelta(days=20)
  row.remote_project = False
  db.commit()
  assert client.get(f"/api/remote-projects/{joined['invite']}", headers=auth).status_code == 409
  assert client.get(f"/api/remote-projects/{joined['invite']}").status_code == 401


@pytest.mark.parametrize("path", ["..", "a/../b", "a//b", "./x"])
def test_a_path_cannot_climb_out_of_the_project(path):
  with pytest.raises(HTTPException) as refused:
    remote_projects._clean_path(path)
  assert refused.value.status_code == 404


# -- the change stream ---------------------------------------------------------------

class _ClosedByHost(Exception):
  def __init__(self, code):
    super().__init__(code)


class _Upstream:
  def __init__(self, frames, close_code, stay_open=False):
    self.frames, self.close_code, self.sent = list(frames), close_code, []
    self.stay_open = stay_open

  async def send(self, raw):
    self.sent.append(raw)

  async def recv(self):
    if self.frames:
      return self.frames.pop(0)
    if self.stay_open:
      await asyncio.Event().wait()  # the host has nothing more to say
    raise _ClosedByHost(self.close_code)


def _fake_stream(monkeypatch, frames, close_code=4403, stay_open=False):
  opened = {}
  upstream = _Upstream(frames, close_code, stay_open)

  @contextlib.asynccontextmanager
  async def stream(url, **_):
    opened["url"] = url
    yield upstream

  monkeypatch.setattr(remote_projects, "federation_websocket", stream)
  return opened, upstream


def test_the_change_stream_is_relayed_with_the_members_token(client, auth, db, peers, joined, monkeypatch):
  page = '{"type": "changes", "cursor": 7, "changes": [], "truncated": false}'
  opened, upstream = _fake_stream(monkeypatch, [page, "not json", "[1]", '{"type": "ping"}'])
  owner_token = auth["Authorization"].split(" ", 1)[1]
  with client.websocket_connect(f"/api/remote-projects/{joined['invite']}/changes/stream") as browser:
    browser.send_text(f'{{"type": "hello", "token": "{owner_token}", "after": 3}}')
    assert browser.receive_json() == {"type": "changes", "cursor": 7, "changes": [], "truncated": False}
    assert browser.receive_json() == {"type": "ping"}  # malformed frames are dropped
    with pytest.raises(WebSocketDisconnect) as closed:
      browser.receive_text()
  assert closed.value.code == remote_projects.CLOSE_ACCESS_ENDED
  assert opened["url"] == f"https://{HOST}/api/projects/{joined['project']}/changes/stream"
  hello = upstream.sent[0]
  assert _member_token(db, joined["invite"]) in hello and '"after": 3' in hello
  assert owner_token not in hello


def test_only_the_owner_opens_a_relayed_change_stream(client, auth, db, peers, joined, monkeypatch):
  _fake_stream(monkeypatch, [])
  member = _member_token(db, joined["invite"])
  with client.websocket_connect(f"/api/remote-projects/{joined['invite']}/changes/stream") as browser:
    browser.send_text(f'{{"type": "hello", "token": "{member}", "after": null}}')
    with pytest.raises(WebSocketDisconnect) as closed:
      browser.receive_text()
  assert closed.value.code == remote_projects.CLOSE_UNAUTHORIZED


def _hello(browser, token):
  browser.send_text(f'{{"type": "hello", "token": "{token}", "after": null}}')


def _closed_with(browser):
  with pytest.raises(WebSocketDisconnect) as closed:
    while True:
      browser.receive_text()
  return closed.value.code


def test_access_ended_here_is_refused_at_hello_as_access_not_login(client, auth, db, peers, joined, monkeypatch):
  _fake_stream(monkeypatch, [])
  owner_token = auth["Authorization"].split(" ", 1)[1]
  row = db.get(models.ReceivedProjectInvite, joined["invite"])
  row.access_expires_at = now_naive_utc() - timedelta(seconds=5)
  db.commit()
  with client.websocket_connect(f"/api/remote-projects/{joined['invite']}/changes/stream") as browser:
    _hello(browser, owner_token)
    assert _closed_with(browser) == remote_projects.CLOSE_ACCESS_ENDED
  with client.websocket_connect("/api/remote-projects/nope/changes/stream") as browser:
    _hello(browser, owner_token)
    assert _closed_with(browser) == remote_projects.CLOSE_ACCESS_ENDED


def test_the_hosts_too_many_streams_is_passed_on(client, auth, db, peers, joined, monkeypatch):
  _fake_stream(monkeypatch, [], close_code=remote_projects.CLOSE_TOO_MANY)
  owner_token = auth["Authorization"].split(" ", 1)[1]
  with client.websocket_connect(f"/api/remote-projects/{joined['invite']}/changes/stream") as browser:
    _hello(browser, owner_token)
    assert _closed_with(browser) == remote_projects.CLOSE_TOO_MANY


def test_signing_out_everywhere_closes_an_open_relay(client, auth, db, peers, joined, monkeypatch):
  monkeypatch.setattr(remote_projects, "RECHECK_S", 0.05)
  _fake_stream(monkeypatch, ['{"type": "ping"}'], stay_open=True)
  owner_token = auth["Authorization"].split(" ", 1)[1]
  with client.websocket_connect(f"/api/remote-projects/{joined['invite']}/changes/stream") as browser:
    _hello(browser, owner_token)
    assert browser.receive_json() == {"type": "ping"}
    owner = db.query(models.Owner).one()
    owner.token_epoch += 1
    db.commit()
    assert _closed_with(browser) == remote_projects.CLOSE_UNAUTHORIZED


def test_removing_the_invitation_closes_an_open_relay(client, auth, db, peers, joined, monkeypatch):
  monkeypatch.setattr(remote_projects, "RECHECK_S", 0.05)
  _fake_stream(monkeypatch, ['{"type": "ping"}'], stay_open=True)
  owner_token = auth["Authorization"].split(" ", 1)[1]
  with client.websocket_connect(f"/api/remote-projects/{joined['invite']}/changes/stream") as browser:
    _hello(browser, owner_token)
    assert browser.receive_json() == {"type": "ping"}
    assert client.delete(f"/api/project-invites/{joined['invite']}", headers=auth).status_code == 204
    assert browser.receive_json() == {"type": "ended"}
    assert _closed_with(browser) == remote_projects.CLOSE_ACCESS_ENDED
