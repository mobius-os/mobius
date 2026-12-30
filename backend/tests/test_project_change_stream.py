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
                       json={"invitee_name": "Mo"}).json()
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


def test_a_member_is_never_told_the_title_of_the_chat_an_agent_worked_in(client, auth, db):
  """A change recorded before agents lost their chat's title still holds it."""
  project, _member, mo_token = _shared(client, auth)
  db.add(models.ProjectChange(
    project_id=project, kind="agent_run_completed", actor_key="agent:private", display_name="Selling the shop",
  ))
  db.commit()
  page = client.get(f"/api/projects/{project}/changes?after=0", headers={"Authorization": f"Bearer {mo_token}"})
  with client.websocket_connect(f"/api/projects/{project}/changes/stream") as ws:
    ws.send_text(json.dumps({"type": "hello", "token": mo_token, "after": 0}))
    pushed = json.loads(ws.receive_text())
  for changes in (page.json()["changes"], pushed["changes"]):
    assert (changes[-1]["kind"], changes[-1]["display_name"]) == ("agent_run_completed", "Project agent")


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
  assert "unfollowed-project" not in project_feed._followers



def test_a_member_sees_people_change_without_polling(client, auth):
  """What is not a file reaches an open stream as `touched` topics: here the
  owner inviting someone else."""
  project, _member, mo_token = _shared(client, auth)
  with client.websocket_connect(f"/api/projects/{project}/changes/stream") as ws:
    ws.send_text(json.dumps({"type": "hello", "token": mo_token, "after": None}))
    assert json.loads(ws.receive_text())["type"] == "changes"
    invited = client.post(f"/api/projects/{project}/invites", headers=auth, json={"invitee_name": "Kim"})
    assert invited.status_code == 200, invited.text
    assert json.loads(ws.receive_text()) == {"type": "touched", "topics": ["members"]}


def test_touches_wake_only_followers_that_asked_for_them():
  import asyncio

  async def scenario():
    with project_feed.Follow("topics-project") as files_only, \
        project_feed.Follow("topics-project", topics=True) as everything:
      project_feed.touch("topics-project", "chats", "not-a-topic")
      return (
        await files_only.changed(0.05),
        await everything.changed(1),
        everything.take_topics(),
        everything.take_topics(),
      )

  assert asyncio.run(scenario()) == (False, True, ["chats"], [])
