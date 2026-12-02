"""The project change stream: pushes, catch-up, access, and its limits."""

from __future__ import annotations

import hashlib
import json
from urllib.parse import urlsplit

import pytest
from starlette.websockets import WebSocketDisconnect

from app import models, project_feed


def _rev(text: str) -> str:
  return hashlib.sha256(text.encode()).hexdigest()


def _shared(client, auth):
  project = client.post("/api/projects", headers=auth, json={"name": "Live", "template_id": "blank"}).json()["id"]
  invite = client.post(f"/api/projects/{project}/invites", headers=auth,
                       json={"invitee_name": "Mo", "role": "editor"}).json()
  body = client.post("/api/projects/invites/redeem", json={
    "invite": urlsplit(invite["join_url"]).fragment, "display_name": "Mo",
  }).json()
  client.put(f"/api/projects/{project}/file?path=n.txt", headers=auth,
             json={"content": "one\n", "expected_revision": None})
  return project, body["member_id"], body["access_token"]


def _token(auth):
  return auth["Authorization"].split(" ", 1)[1]


def _save(client, headers, project, text, expected):
  response = client.put(f"/api/projects/{project}/file?path=n.txt", headers=headers, json={
    "content": text, "expected_revision": expected, "opened_revision": expected,
  })
  assert response.status_code == 200, response.text


def test_a_save_reaches_an_open_stream_without_polling(client, auth):
  project, _member, mo_token = _shared(client, auth)
  with client.websocket_connect(f"/api/projects/{project}/changes/stream") as ws:
    ws.send_text(json.dumps({"type": "hello", "token": _token(auth), "after": None}))
    first = json.loads(ws.receive_text())
    assert first["type"] == "changes" and first["changes"] == []
    _save(client, {"Authorization": f"Bearer {mo_token}"}, project, "two\n", _rev("one\n"))
    pushed = json.loads(ws.receive_text())
  assert pushed["type"] == "changes"
  [change] = pushed["changes"]
  assert (change["path"], change["revision"], change["display_name"]) == ("n.txt", _rev("two\n"), "Mo")
  assert pushed["cursor"] == change["id"] > first["cursor"]


def test_a_reconnecting_stream_catches_up_from_its_cursor(client, auth):
  project, _member, mo_token = _shared(client, auth)
  mo = {"Authorization": f"Bearer {mo_token}"}
  with client.websocket_connect(f"/api/projects/{project}/changes/stream") as ws:
    ws.send_text(json.dumps({"type": "hello", "token": mo_token, "after": None}))
    cursor = json.loads(ws.receive_text())["cursor"]
  _save(client, mo, project, "two\n", _rev("one\n"))
  _save(client, auth, project, "three\n", _rev("two\n"))
  with client.websocket_connect(f"/api/projects/{project}/changes/stream") as ws:
    ws.send_text(json.dumps({"type": "hello", "token": mo_token, "after": cursor}))
    missed = json.loads(ws.receive_text())
  assert [c["revision"] for c in missed["changes"]] == [_rev("two\n"), _rev("three\n")]
  assert not missed["truncated"]


def test_a_stream_without_a_valid_hello_is_closed(client, auth):
  project, _member, _mo = _shared(client, auth)
  for hello in ({"type": "hello", "token": "not-a-token", "after": None},
                {"type": "hello", "token": _token(auth), "after": -1},
                {"type": "other"},
                []):  # valid JSON but not an object: refused, not an unhandled crash
    with client.websocket_connect(f"/api/projects/{project}/changes/stream") as ws:
      ws.send_text(json.dumps(hello))
      with pytest.raises(WebSocketDisconnect) as closed:
        ws.receive_text()
    assert closed.value.code == 4401


def test_a_page_from_another_site_cannot_open_a_stream(client, auth):
  project, _member, _mo = _shared(client, auth)
  with client.websocket_connect(f"/api/projects/{project}/changes/stream",
                                headers={"origin": "https://evil.example"}) as ws:
    with pytest.raises(WebSocketDisconnect) as closed:
      ws.receive_text()
  assert closed.value.code == 4401


def test_an_agent_room_key_cannot_open_a_stream(client, auth, db):
  # The hello is invisible to AgentKeyScope, so the stream itself refuses
  # agent keys: a shared project's room key would otherwise act as the owner
  # on every project, including private ones its HTTP routes refuse.
  from tests.test_project_agent_access import _room_key
  shared, _member, _mo = _shared(client, auth)
  private = client.post("/api/projects", headers=auth, json={"name": "Private", "template_id": "blank"}).json()["id"]
  room_key, _chat, _run = _room_key(db, shared, "edit", "ask", "web")
  assert client.get(f"/api/projects/{private}/changes",
                    headers={"Authorization": f"Bearer {room_key}"}).status_code == 403
  for project, token, opens in ((private, room_key, False), (shared, room_key, False),
                                (private, _token(auth), True)):
    with client.websocket_connect(f"/api/projects/{project}/changes/stream") as ws:
      ws.send_text(json.dumps({"type": "hello", "token": token, "after": None}))
      if opens:
        assert json.loads(ws.receive_text())["type"] == "changes"
        continue
      with pytest.raises(WebSocketDisconnect) as closed:
        ws.receive_text()
    assert closed.value.code == 4401


def test_removing_a_collaborator_ends_their_open_stream(client, auth, db):
  project, member_id, mo_token = _shared(client, auth)
  with client.websocket_connect(f"/api/projects/{project}/changes/stream") as ws:
    ws.send_text(json.dumps({"type": "hello", "token": mo_token, "after": None}))
    json.loads(ws.receive_text())
    assert client.delete(f"/api/projects/{project}/members/{member_id}", headers=auth).status_code == 204
    assert json.loads(ws.receive_text()) == {"type": "ended"}
    with pytest.raises(WebSocketDisconnect) as closed:
      ws.receive_text()
  assert closed.value.code == 4403


def test_a_failed_wake_never_fails_the_save_that_caused_it(client, auth, db, monkeypatch):
  project, _member, mo_token = _shared(client, auth)

  def broken(_project_id):
    raise RuntimeError("wake failed")

  monkeypatch.setattr(project_feed, "wake", broken)
  _save(client, {"Authorization": f"Bearer {mo_token}"}, project, "two\n", _rev("one\n"))
  db.expire_all()
  assert db.query(models.ProjectChange).filter_by(project_id=project, revision=_rev("two\n")).count() == 1


def test_a_rolled_back_change_wakes_nobody(db, client, auth):
  from sqlalchemy.orm import Session
  project, _member, _mo = _shared(client, auth)
  woken = []
  original = project_feed.wake
  try:
    project_feed.wake = woken.append
    from app.project_activity import append_project_change
    append_project_change(db, project_id=project, kind="file_saved", path="n.txt", revision=None,
                          actor_key="owner", display_name="test")
    db.rollback()
    assert woken == []
    append_project_change(db, project_id=project, kind="file_saved", path="n.txt", revision=None,
                          actor_key="owner", display_name="test")
    db.commit()
    assert woken == [project]
  finally:
    project_feed.wake = original


def test_a_wake_while_a_follower_is_busy_is_not_missed():
  """A follower doing work (not waiting) when a change is announced still
  sees it at its next wait, at once: a live session taking in an earlier
  change never misses the next one."""
  import asyncio

  async def scenario():
    with project_feed.Follow("busy-project") as follow:
      project_feed.wake("busy-project")  # announced while nobody waits
      first = await follow.changed(5)
      second = await follow.changed(0.05)  # nothing new since
    return first, second

  assert asyncio.run(scenario()) == (True, False)


def test_projects_nobody_follows_keep_no_wake_state():
  project_feed.wake("unfollowed-project")
  assert "unfollowed-project" not in project_feed._wakes


# -- a live copy listens to the shared project's stream ----------------------------

def test_a_live_copy_syncs_on_each_push_and_looks_again_when_the_stream_ends(monkeypatch):
  """The first page only fixes the cursor; each later page wakes a pass, and
  when the stream ends a pass runs at once and the copy reconnects."""
  import asyncio
  import contextlib
  from pathlib import Path

  from app import live_copy_sync

  copy = live_copy_sync._Copy(
    project_id="copy-1", root=Path("/nonexistent"), host="shared.example",
    remote_project_id="remote-1", from_handle="ana", cursor=None, token="pass", live=True,
  )
  monkeypatch.setattr(live_copy_sync, "_load_copy", lambda _id: copy)
  runtime = live_copy_sync._runtime("copy-1")
  sent, wakes = [], []
  pages = [
    {"type": "changes", "cursor": 1, "changes": [], "truncated": False},
    {"type": "ping"},
    {"type": "changes", "cursor": 2, "changes": [{"id": 2}], "truncated": False},
    {"type": "ended"},
  ]

  class _Stream:
    async def send(self, text):
      sent.append(json.loads(text))

    def __aiter__(self):
      return self._frames()

    async def _frames(self):
      for page in pages:
        was = runtime.wake.is_set()
        yield json.dumps(page)
        wakes.append((page["type"], runtime.wake.is_set() and not was))
        runtime.wake.clear()

  @contextlib.asynccontextmanager
  async def fake_socket(url):
    assert url == "https://shared.example/api/projects/remote-1/changes/stream"
    yield _Stream()

  async def stop(_delay):
    raise asyncio.CancelledError

  monkeypatch.setattr(live_copy_sync, "federation_websocket", fake_socket)
  monkeypatch.setattr(live_copy_sync.asyncio, "sleep", stop)
  try:
    with pytest.raises(asyncio.CancelledError):
      asyncio.run(live_copy_sync._listen_for_pushes("copy-1"))
    assert sent == [{"type": "hello", "token": "pass", "after": None}]
    assert wakes == [("changes", False), ("ping", False), ("changes", True)]
    assert runtime.wake.is_set()  # the stream ended: a pass looks now
    assert runtime.pushed is False
  finally:
    live_copy_sync._runtimes.pop("copy-1", None)


def test_an_edit_arriving_during_a_pass_drives_an_immediate_next_pass(monkeypatch):
  """A wake set while ``sync_once`` runs (an edit made after the pass has
  already read the remote feed and scanned local files) must survive the pass
  and trigger an immediate next pass, not be cleared and left to wait out the
  idle interval."""
  import asyncio

  from app import live_copy_sync

  runtime = live_copy_sync._Runtime()
  sweeps: list[bool] = []

  async def fake_sync_once(project_id, *, sweep):
    assert project_id == "copy-1"
    sweeps.append(sweep)
    if len(sweeps) == 1:
      # An edit lands mid-pass, after the feed and scan were already read.
      runtime.wake.set()
      return live_copy_sync.Outcome("connected", moved=0)
    return live_copy_sync.Outcome("ended")

  monkeypatch.setattr(live_copy_sync, "sync_once", fake_sync_once)
  # The idle interval is seconds long; only a wake that survives the pass
  # makes the second pass run inside this short bound.
  asyncio.run(asyncio.wait_for(
    live_copy_sync._sync_until_done("copy-1", runtime), timeout=0.5))
  assert len(sweeps) == 2


def test_an_open_stream_keeps_the_idle_pass_at_the_normal_cap(monkeypatch):
  """The idle pass is the only local-file scan, so even while the shared
  project's stream is open (``pushed``), its cadence must stay at
  ``IDLE_MAX_S``. A longer push-fallback cap would delay a project agent's
  direct edits reaching the shared project, since those write no change-log
  row to wake ``_follow_local_changes`` until the agent's turn ends."""
  import asyncio

  from app import live_copy_sync

  runtime = live_copy_sync._Runtime()
  runtime.pushed = True
  delays: list[float] = []

  async def fake_sync_once(project_id, *, sweep):
    return live_copy_sync.Outcome("connected", moved=0)  # idle: nothing moved

  async def fake_wait_for(awaitable, timeout):
    if asyncio.iscoroutine(awaitable):
      awaitable.close()  # we never actually wait on the wake here
    delays.append(timeout)
    if len(delays) >= 12:  # enough iterations to reach and hold the cap
      raise asyncio.CancelledError
    return None

  monkeypatch.setattr(live_copy_sync, "sync_once", fake_sync_once)
  monkeypatch.setattr(live_copy_sync.asyncio, "wait_for", fake_wait_for)
  with pytest.raises(asyncio.CancelledError):
    asyncio.run(live_copy_sync._sync_until_done("copy-1", runtime))
  assert delays
  assert max(delays) <= live_copy_sync.IDLE_MAX_S
  assert delays[-1] == live_copy_sync.IDLE_MAX_S  # it does reach the cap
