"""Co-editing: several editors typing in one file through one session.

Covers the change-set arithmetic CodeMirror's collaboration protocol relies
on, the WebSocket protocol (ordering, rebasing, catch-up), durability of an
accepted change before it is confirmed, recovery after a crash, outside
changes reaching open editors (never overwritten by the session), renames,
deletes, line breaks, one author per checkpoint, and access.
"""

from __future__ import annotations

import hashlib
import json
import time
from urllib.parse import urlsplit

import anyio
import pytest
from starlette.websockets import WebSocketDisconnect

from app import models, text_sessions
from app.text_sessions import apply_changes, changes_between, map_position


def _rev(text: str) -> str:
  return hashlib.sha256(text.encode()).hexdigest()


async def _checkpoint_now(session):
  async with session.lock:
    await text_sessions._checkpoint(session)


@pytest.fixture
def live(client, monkeypatch):
  """One event loop for every socket of a test (as in production), and a
  clean set of sessions afterwards."""
  monkeypatch.setattr(text_sessions, "CHECKPOINT_QUIET_S", 0.1)
  with anyio.from_thread.start_blocking_portal(**client.async_backend) as portal:
    client.portal = portal
    try:
      yield client
    finally:
      async def _stop():
        for session in list(text_sessions._sessions.values()):
          if session.task is not None:
            session.task.cancel()
        text_sessions._sessions.clear()
        text_sessions._opening.clear()
        from app.routes import project_documents
        project_documents._connections.clear()
      portal.call(_stop)
      client.portal = None


def _shared(client, auth, text="one\ntwo\n"):
  project = client.post("/api/projects", headers=auth, json={"name": "Live", "template_id": "blank"}).json()["id"]
  invite = client.post(f"/api/projects/{project}/invites", headers=auth,
                       json={"invitee_name": "Mo"}).json()
  body = client.post("/api/projects/invites/redeem", json={
    "invite": urlsplit(invite["join_url"]).fragment, "display_name": "Mo",
  }).json()
  assert client.put(f"/api/projects/{project}/file?path=n.txt", headers=auth,
                    json={"content": text, "expected_revision": None}).status_code == 200
  return project, body["member_id"], body["access_token"]


def _token(auth):
  return auth["Authorization"].split(" ", 1)[1]


def _open(ws, token, path="n.txt"):
  ws.send_text(json.dumps({"type": "hello", "token": token, "path": path}))
  doc = json.loads(ws.receive_text())
  assert doc["type"] == "doc", doc
  return doc


def _push(ws, version, changes, client_id):
  ws.send_text(json.dumps({"type": "push", "version": version,
                           "updates": [{"clientID": client_id, "changes": changes}]}))


def _until(ws, kind):
  while True:
    message = json.loads(ws.receive_text())
    if message["type"] == kind:
      return message


def _accepted(ws):
  """Read until a push's answer and its broadcast both arrived (either order)."""
  seen, result = False, None
  while result is None or not seen:
    message = json.loads(ws.receive_text())
    if message["type"] == "push-result":
      result = message
    elif message["type"] == "updates":
      seen = True
  return result


def _file(client, auth, project):
  return client.get(f"/api/projects/{project}/file?path=n.txt", headers=auth).json()["content"]


def _file_changes(client, auth, project, path="n.txt"):
  return [c for c in client.get(f"/api/projects/{project}/changes?after=0", headers=auth).json()["changes"]
          if c["path"] == path]


def _named_in_a_commit(db, project, path="n.txt"):
  from app.routes.projects import _member_edits
  db.expire_all()
  return {edit.name for edit in _member_edits(db, db.get(models.Project, project)) if path in edit.paths}


def _eventually(check, timeout=5.0):
  deadline = time.monotonic() + timeout
  while True:
    if check():
      return
    assert time.monotonic() < deadline, "timed out"
    time.sleep(0.05)


# -- change sets -----------------------------------------------------------------------

def test_change_sets_count_utf16_units_like_codemirror():
  text = "a😀b\nc"
  # 😀 is two UTF-16 units: retain "a😀" (3), replace "b" with "B", keep the rest.
  assert apply_changes(text, [3, [1, "B"], 2]) == "a😀B\nc"
  assert apply_changes("x", [[1, "one", "two"]]) == "one\ntwo"
  assert apply_changes("abc", [1, [1], 1]) == "ac"


def test_a_change_set_for_another_text_is_refused():
  for bad in ([5], [1], [2, [1, "x"]], ["no"], [[-1, "x"]]):
    with pytest.raises(ValueError):
      apply_changes("abcd", bad)


@pytest.mark.parametrize("old,new", [
  ("", "hello"), ("hello", ""), ("same", "same"), ("one\ntwo\n", "one\n2\nthree\n"),
  ("a😀c", "a😁c"), ("😀😀", "😀"), ("abab", "ab"),
])
def test_changes_between_turns_one_text_into_the_other(old, new):
  assert apply_changes(old, changes_between(old, new)) == new


# -- the protocol ----------------------------------------------------------------------

def test_two_editors_type_in_one_file_and_both_see_every_change(live, auth):
  client = live
  project, _member, mo_token = _shared(client, auth)
  with client.websocket_connect(f"/api/projects/{project}/document") as owner, \
      client.websocket_connect(f"/api/projects/{project}/document") as mo:
    doc = _open(owner, _token(auth))
    assert (doc["text"], doc["version"]) == ("one\ntwo\n", 0)
    assert _open(mo, mo_token)["version"] == 0

    _push(owner, 0, [0, [0, "A"], 8], "owner-1")  # "Aone\ntwo\n"
    assert _until(owner, "push-result") == {"type": "push-result", "ok": True, "version": 1}
    seen = _until(mo, "updates")
    assert seen["version"] == 1 and seen["updates"][0]["clientID"] == "owner-1"

    # Mo typed on version 0 too: refused, then rebased on version 1.
    _push(mo, 0, [8, [0, "B"]], "mo-1")
    assert _until(mo, "push-result")["ok"] is False
    _push(mo, 1, [9, [0, "B"]], "mo-1")
    assert _until(mo, "push-result") == {"type": "push-result", "ok": True, "version": 2}
    _until(owner, "updates")

  _eventually(lambda: _file(client, auth, project) == "Aone\ntwo\nB")


def test_an_accepted_change_is_stored_before_it_is_confirmed(live, auth, db, monkeypatch):
  monkeypatch.setattr(text_sessions, "CHECKPOINT_QUIET_S", 60)
  client = live
  project, _member, _mo = _shared(client, auth)
  with client.websocket_connect(f"/api/projects/{project}/document") as owner:
    _open(owner, _token(auth))
    _push(owner, 0, [[3, "ONE"], 5], "owner-1")
    assert _until(owner, "push-result")["ok"] is True
    rows = db.query(models.TextSessionUpdate).filter_by(project_id=project, path="n.txt").all()
    assert [(row.version, row.client_id) for row in rows] == [(1, "owner-1")]
  assert _file(client, auth, project) == "one\ntwo\n"  # not checkpointed yet


def test_typing_accepted_before_a_crash_reaches_the_file_at_boot(live, auth, monkeypatch):
  monkeypatch.setattr(text_sessions, "CHECKPOINT_QUIET_S", 60)
  monkeypatch.setattr(text_sessions, "UNLOAD_IDLE_S", 600)
  client = live
  project, _member, mo_token = _shared(client, auth)
  with client.websocket_connect(f"/api/projects/{project}/document") as mo:
    _open(mo, mo_token)
    _push(mo, 0, [4, [3, "TWO"], 1], "mo-1")
    assert _until(mo, "push-result")["ok"] is True

  async def _crash_and_boot():
    for session in list(text_sessions._sessions.values()):
      session.task.cancel()
    text_sessions._sessions.clear()  # everything in memory is gone
    return await text_sessions.recover_unsaved()

  assert client.portal.call(_crash_and_boot) == 1
  assert _file(client, auth, project) == "one\nTWO\n"
  change = client.get(f"/api/projects/{project}/changes?after=0", headers=auth).json()["changes"][-1]
  assert (change["path"], change["display_name"]) == ("n.txt", "Mo")
  assert client.portal.call(text_sessions.recover_unsaved) == 0

  # The next editor continues from the recovered text and version.
  with client.websocket_connect(f"/api/projects/{project}/document") as owner:
    doc = _open(owner, _token(auth))
  assert (doc["text"], doc["version"]) == ("one\nTWO\n", 1)


def test_typing_of_a_session_that_failed_reaches_the_file_on_the_versions_pass(live, auth, monkeypatch):
  """A session that failed before writing, and that nobody reopened, has
  its accepted typing written by the next versions pass; one still open is
  left to write its own."""
  monkeypatch.setattr(text_sessions, "CHECKPOINT_QUIET_S", 60)
  monkeypatch.setattr(text_sessions, "UNLOAD_IDLE_S", 600)
  client = live
  project, _member, mo_token = _shared(client, auth)
  with client.websocket_connect(f"/api/projects/{project}/document") as mo:
    _open(mo, mo_token)
    _push(mo, 0, [4, [3, "TWO"], 1], "mo-1")
    assert _until(mo, "push-result")["ok"] is True
    assert client.portal.call(text_sessions.recover_unsaved) == 0  # open: its own to write
    assert _file(client, auth, project) == "one\ntwo\n"

    async def _fail_all():
      for session in list(text_sessions._sessions.values()):
        session.task.cancel()
        text_sessions._fail(session)
    client.portal.call(_fail_all)
  assert client.portal.call(text_sessions.recover_unsaved) == 1
  assert _file(client, auth, project) == "one\nTWO\n"
  assert client.portal.call(text_sessions.recover_unsaved) == 0  # once


def _refused_typing_note(client, project, token):
  """The note a person sees for typing of theirs the file did not take."""
  notes = client.get(f"/api/projects/{project}/clashes", headers={"Authorization": f"Bearer {token}"})
  assert notes.status_code == 200, notes.text
  return notes.json()["notes"]


# The file grown directly since the typing, past what a version holds: the
# typing combines with it into text too large to write (``REFUSED``).
GROWN = b"one\ntwo\n" + b"x" * 64 + b"\n"


def test_typing_that_would_combine_into_a_file_too_large_is_kept_and_its_typist_told(live, auth, db, monkeypatch):
  """A member's checkpoint the write path refuses (combined with what was
  added to the file directly, it would be larger than any version) never
  writes over the file and never loses the typing: it is kept, its typist
  gets the replaced-edit note, the session ends, and recovery has nothing
  left to write."""
  from app import project_versions
  from app.routes.projects import _project_root
  monkeypatch.setattr(text_sessions, "CHECKPOINT_QUIET_S", 60)
  monkeypatch.setattr(text_sessions, "UNLOAD_IDLE_S", 600)
  client = live
  project, _member, mo_token = _shared(client, auth)
  root = _project_root(db.get(models.Project, project))
  db.rollback()
  with client.websocket_connect(f"/api/projects/{project}/document") as mo:
    _open(mo, mo_token)
    _push(mo, 0, [4, [3, "TWO"], 1], "mo-1")
    assert _until(mo, "push-result")["ok"] is True
    # The file grows past what a version holds, written directly.
    monkeypatch.setattr(project_versions, "MAX_VERSION_BYTES", 32)
    (root / "n.txt").write_bytes(GROWN)
    [session] = text_sessions._sessions.values()
    client.portal.call(_checkpoint_now, session)
    assert session.closed
    with pytest.raises(WebSocketDisconnect) as ended:
      _until(mo, "never")
    assert ended.value.code == text_sessions.CLOSE_SESSION_ENDED
  assert (root / "n.txt").read_bytes() == GROWN
  assert project_versions.read(project, _rev("one\nTWO\n")) == b"one\nTWO\n"
  [note] = _refused_typing_note(client, project, mo_token)
  assert note["path"] == "n.txt"
  clash = db.get(models.ProjectEditClash, note["id"])
  assert (clash.replaced_revision, clash.base_revision) == (_rev("one\nTWO\n"), _rev("one\ntwo\n"))
  db.rollback()
  assert client.portal.call(text_sessions.recover_unsaved) == 0
  assert (root / "n.txt").read_bytes() == GROWN


def test_an_editor_reconnecting_after_a_refused_checkpoint_gets_the_whole_text_and_edits_it_in_place(
  live, auth, db, monkeypatch,
):
  """A refused checkpoint names the file it left standing, too large for a
  version, so once the file is small again its text at that version is
  unknown. The session rebuilt
  then never reuses the version for other text: an editor still at it gets
  the whole text (a reset), its stale push is not accepted, and its next
  edit lands where it was typed."""
  from app import project_versions
  from app.routes.projects import _project_root
  monkeypatch.setattr(text_sessions, "CHECKPOINT_QUIET_S", 60)
  monkeypatch.setattr(text_sessions, "UNLOAD_IDLE_S", 600)
  client = live
  project, _member, mo_token = _shared(client, auth)
  root = _project_root(db.get(models.Project, project))
  db.rollback()
  with client.websocket_connect(f"/api/projects/{project}/document") as mo:
    _open(mo, mo_token)
    _push(mo, 0, [4, [3, "TWO"], 1], "mo-1")
    assert _until(mo, "push-result")["version"] == 1
    monkeypatch.setattr(project_versions, "MAX_VERSION_BYTES", 32)
    (root / "n.txt").write_bytes(GROWN)
    [session] = text_sessions._sessions.values()
    client.portal.call(_checkpoint_now, session)
    assert session.closed
  # The file is small again, with other text of the same length.
  (root / "n.txt").write_text("uno\ndos\n")
  with client.websocket_connect(f"/api/projects/{project}/document") as mo:
    doc = _open(mo, mo_token)
    assert doc["text"] == "uno\ndos\n"
    assert doc["version"] > 1
    # The editor that was at version 1 catches up: the whole text, not "nothing new".
    mo.send_text(json.dumps({"type": "pull", "version": 1}))
    reset = _until(mo, "reset")
    assert (reset["version"], reset["text"]) == (doc["version"], "uno\ndos\n")
    # Typing sent on top of version 1 is not taken as typed on this text.
    _push(mo, 1, [4, [3, "DOS"], 1], "mo-1")
    assert _until(mo, "push-result")["ok"] is False
    # Rebased on the whole text, the edit lands where it was typed.
    _push(mo, doc["version"], [4, [3, "DOS"], 1], "mo-1")
    assert _until(mo, "push-result")["ok"] is True
    [session] = text_sessions._sessions.values()
    client.portal.call(_checkpoint_now, session)
  assert (root / "n.txt").read_text() == "uno\nDOS\n"


def test_a_push_whose_turn_checkpoint_is_refused_is_not_accepted_into_the_ended_session(
  live, auth, db, monkeypatch,
):
  """A push that starts a new turn checkpoints the last one first; when that
  checkpoint is refused the session has ended, so the push is turned away
  (its editor reconnects) instead of being stored after the typing that was
  just accounted for."""
  from app import project_versions
  from app.routes.projects import _project_root
  monkeypatch.setattr(text_sessions, "CHECKPOINT_QUIET_S", 60)
  client = live
  project, _member, mo_token = _shared(client, auth)
  root = _project_root(db.get(models.Project, project))
  db.rollback()
  with client.websocket_connect(f"/api/projects/{project}/document") as mo:
    _open(mo, mo_token)
    _push(mo, 0, [4, [3, "TWO"], 1], "mo-1")
    assert _until(mo, "push-result")["ok"] is True
    monkeypatch.setattr(project_versions, "MAX_VERSION_BYTES", 32)
    (root / "n.txt").write_bytes(GROWN)
    [session] = text_sessions._sessions.values()
    session.last_change -= text_sessions.TURN_GAP_S  # the owner's push starts a new turn
    with pytest.raises(text_sessions.SessionClosed):
      client.portal.call(
        text_sessions.push, session, 1, [{"clientID": "owner-1", "changes": [8, [0, "three", ""]]}], "owner", "Owner",
      )
  versions = [row.version for row in db.query(models.TextSessionUpdate).filter_by(project_id=project, path="n.txt")]
  db.rollback()
  assert versions == [1]
  assert (root / "n.txt").read_bytes() == GROWN


def test_a_save_from_elsewhere_reaches_open_editors(live, auth):
  client = live
  project, _member, mo_token = _shared(client, auth)
  with client.websocket_connect(f"/api/projects/{project}/document") as owner:
    _open(owner, _token(auth))
    response = client.put(f"/api/projects/{project}/file?path=n.txt", headers={"Authorization": f"Bearer {mo_token}"},
                          json={"content": "one\ntwo\nthree\n", "expected_revision": _rev("one\ntwo\n"),
                                "opened_revision": _rev("one\ntwo\n")})
    assert response.status_code == 200
    seen = _until(owner, "updates")
  assert seen["updates"][0]["clientID"] == "server"
  assert apply_changes("one\ntwo\n", seen["updates"][0]["changes"]) == "one\ntwo\nthree\n"


def test_a_save_landing_while_the_session_loads_still_reaches_its_editors(live, auth, monkeypatch):
  """A save committed after the session read the file but before it started
  following the project's changes is neither in the loaded text nor woken
  for: the session must still take it in, not keep the old text for a later
  checkpoint to write over it."""
  client = live
  project, _member, mo_token = _shared(client, auth)
  keep = text_sessions.project_versions.keep
  landed = []

  def keep_with_a_save_landing(project_id, raw):
    if not landed:
      landed.append(True)
      response = client.put(f"/api/projects/{project}/file?path=n.txt", headers={"Authorization": f"Bearer {mo_token}"},
                            json={"content": "one\ntwo\nthree\n", "expected_revision": _rev("one\ntwo\n"),
                                  "opened_revision": _rev("one\ntwo\n")})
      assert response.status_code == 200
    return keep(project_id, raw)

  monkeypatch.setattr(text_sessions.project_versions, "keep", keep_with_a_save_landing)
  with client.websocket_connect(f"/api/projects/{project}/document") as owner:
    doc = _open(owner, _token(auth))
    assert landed and doc["text"] == "one\ntwo\n"
    session = text_sessions._sessions[(project, "n.txt")]
    _eventually(lambda: session.text == "one\ntwo\nthree\n", timeout=3)
    seen = _until(owner, "updates")
  assert apply_changes("one\ntwo\n", seen["updates"][0]["changes"]) == "one\ntwo\nthree\n"
  assert _file(client, auth, project) == "one\ntwo\nthree\n"


def test_a_save_from_elsewhere_combines_with_typing_not_yet_written(live, auth, monkeypatch):
  monkeypatch.setattr(text_sessions, "CHECKPOINT_QUIET_S", 60)
  client = live
  project, _member, mo_token = _shared(client, auth, "one\nmiddle\nlast\n")
  with client.websocket_connect(f"/api/projects/{project}/document") as owner:
    _open(owner, _token(auth))
    _push(owner, 0, [[3, "ONE"], 13], "owner-1")
    assert _accepted(owner)["ok"] is True
    response = client.put(f"/api/projects/{project}/file?path=n.txt", headers={"Authorization": f"Bearer {mo_token}"},
                          json={"content": "one\nmiddle\nLAST\n", "expected_revision": _rev("one\nmiddle\nlast\n"),
                                "opened_revision": _rev("one\nmiddle\nlast\n")})
    assert response.status_code == 200
    seen = _until(owner, "updates")
    assert apply_changes("ONE\nmiddle\nlast\n", seen["updates"][0]["changes"]) == "ONE\nmiddle\nLAST\n"
  assert _file(client, auth, project) == "ONE\nmiddle\nLAST\n"


def test_typing_blocked_by_a_folder_is_held_until_the_folder_is_gone(live, auth, db, monkeypatch):
  """A checkpoint the write path cannot make yet holds the session like a
  storage refusal: its editors are told, and the typing lands once it can."""
  from app import project_mutations as pm
  from app.routes.projects import _project_root
  assert set(text_sessions._NOT_MADE) == {pm.BLOCKED, pm.NO_ROOM}
  monkeypatch.setattr(text_sessions, "CHECKPOINT_QUIET_S", 60)
  monkeypatch.setattr(text_sessions, "UNLOAD_IDLE_S", 600)
  client = live
  project, _member, mo_token = _shared(client, auth)
  root = _project_root(db.get(models.Project, project))
  db.rollback()
  with client.websocket_connect(f"/api/projects/{project}/document") as mo:
    _open(mo, mo_token)
    _push(mo, 0, [4, [3, "TWO"], 1], "mo-1")
    assert _until(mo, "push-result")["ok"] is True
    (root / "n.txt").unlink()
    (root / "n.txt").mkdir()
    [session] = text_sessions._sessions.values()
    client.portal.call(_checkpoint_now, session)
    assert _until(mo, "held")["code"] == "blocked"
    assert (project, "n.txt") in text_sessions._unsaved_sessions()
    (root / "n.txt").rmdir()
    (root / "n.txt").write_text("one\ntwo\n")
    client.portal.call(_checkpoint_now, session)
    assert session.held is None
  assert _file(client, auth, project) == "one\nTWO\n"


def test_typing_refused_for_room_stays_pending_through_recovery_until_there_is_room(live, auth, db, monkeypatch):
  """A member's checkpoint refused for room holds the session: its editors
  are told, no new typing is stored, and recovery while the disk is low
  neither writes the typing nor marks it written; once there is room, it
  lands."""
  from app import project_member_storage
  monkeypatch.setattr(text_sessions, "CHECKPOINT_QUIET_S", 60)
  monkeypatch.setattr(text_sessions, "UNLOAD_IDLE_S", 600)
  client = live
  project, _member, mo_token = _shared(client, auth)
  with client.websocket_connect(f"/api/projects/{project}/document") as mo:
    _open(mo, mo_token)
    _push(mo, 0, [4, [3, "TWO"], 1], "mo-1")
    assert _until(mo, "push-result")["ok"] is True
    monkeypatch.setattr(project_member_storage, "has_room_for", lambda _needed: False)
    [session] = text_sessions._sessions.values()
    client.portal.call(_checkpoint_now, session)
    held = _until(mo, "held")
    assert held["code"] == "storage_low"
    _push(mo, 1, [4, [3, "Two"], 1], "mo-1")
    assert _until(mo, "push-result")["refused"] == "held"

  async def _crash():
    for session in list(text_sessions._sessions.values()):
      session.task.cancel()
    text_sessions._sessions.clear()

  client.portal.call(_crash)
  assert client.portal.call(text_sessions.recover_unsaved) == 0
  assert _file(client, auth, project) == "one\ntwo\n"
  assert db.get(models.TextSessionCheckpoint, (project, "n.txt")).version == 0
  db.rollback()
  monkeypatch.setattr(project_member_storage, "has_room_for", lambda _needed: True)
  assert client.portal.call(text_sessions.recover_unsaved) == 1
  assert _file(client, auth, project) == "one\nTWO\n"


@pytest.mark.parametrize("session_open", [True, False])
def test_the_owner_saves_typing_held_for_want_of_members_room(live, auth, db, monkeypatch, session_open):
  """Typing held for room waits for the project owner no longer than she
  wants: she writes it as her own save, whether its session is still open or
  was unloaded. A member cannot, and gets no way around the limit."""
  from app import project_member_storage
  monkeypatch.setattr(text_sessions, "CHECKPOINT_QUIET_S", 60)
  monkeypatch.setattr(text_sessions, "UNLOAD_IDLE_S", 600)
  client = live
  project, _member, mo_token = _shared(client, auth)
  mo_headers = {"Authorization": f"Bearer {mo_token}"}
  save = f"/api/projects/{project}/document/save?path=n.txt"
  with client.websocket_connect(f"/api/projects/{project}/document") as mo:
    _open(mo, mo_token)
    _push(mo, 0, [4, [3, "TWO"], 1], "mo-1")
    assert _until(mo, "push-result")["ok"] is True
    monkeypatch.setattr(project_member_storage, "has_room_for", lambda _needed: False)
    [session] = text_sessions._sessions.values()
    client.portal.call(_checkpoint_now, session)
    assert "press Edit" in _until(mo, "held")["message"]
  if not session_open:
    async def _crash():
      for open_session in list(text_sessions._sessions.values()):
        open_session.task.cancel()
      text_sessions._sessions.clear()

    client.portal.call(_crash)
  assert client.post(save, headers=mo_headers).status_code == 403
  assert _file(client, auth, project) == "one\ntwo\n"
  saved = client.post(save, headers=auth)
  assert saved.status_code == 200, saved.text
  assert saved.json() == {"held": None}
  assert _file(client, auth, project) == "one\nTWO\n"
  assert client.get(f"/api/projects/{project}/file?path=n.txt", headers=mo_headers).json()["held"] is None
  # Her save, naming who typed it; a member's limits are not charged for it.
  change = _file_changes(client, auth, project)[-1]
  assert "Mo" in change["display_name"]
  assert _named_in_a_commit(db, project) == {"Mo"}
  # Nothing held: nothing more is written.
  assert client.post(save, headers=auth).json() == {"held": None}
  assert _file_changes(client, auth, project)[-1]["id"] == change["id"]


def test_a_file_read_says_whether_shared_typing_is_held_until_it_lands(live, auth, db, monkeypatch):
  """Each read of the file says whether typing people shared on it is held,
  not yet written: while the session holds it, while it is stored with no
  session open (after a restart, a recovery that could not write it), and
  no longer once it lands, also when it lands combined with an edit made
  elsewhere meanwhile. An editor goes by this, whatever view it shows."""
  from app import project_member_storage, workspace_files
  monkeypatch.setattr(text_sessions, "CHECKPOINT_QUIET_S", 60)
  monkeypatch.setattr(text_sessions, "UNLOAD_IDLE_S", 600)
  client = live
  project, _member, mo_token = _shared(client, auth, "one\ntwo\nthree\n")
  mo_headers = {"Authorization": f"Bearer {mo_token}"}

  def read():
    response = client.get(f"/api/projects/{project}/file?path=n.txt", headers=mo_headers)
    assert response.status_code == 200, response.text
    return response.json()

  assert read()["held"] is None
  with client.websocket_connect(f"/api/projects/{project}/document") as mo:
    _open(mo, mo_token)
    _push(mo, 0, [4, [3, "TWO"], 7], "mo-1")
    assert _until(mo, "push-result")["ok"] is True
    assert read()["held"] is None  # typing in progress is not held
    monkeypatch.setattr(project_member_storage, "has_room_for", lambda _needed: False)
    [session] = text_sessions._sessions.values()
    client.portal.call(_checkpoint_now, session)
    assert _until(mo, "held")["code"] == "storage_low"
    assert read()["held"]["code"] == "storage_low"

  async def _crash():
    for open_session in list(text_sessions._sessions.values()):
      open_session.task.cancel()
    text_sessions._sessions.clear()

  client.portal.call(_crash)
  assert read()["held"] is not None  # stored, unwritten, no session open
  assert client.portal.call(text_sessions.recover_unsaved) == 0
  assert read()["held"] is not None
  # An edit made elsewhere meanwhile: the typing lands combined with it.
  assert client.put(f"/api/projects/{project}/file?path=n.txt", headers=auth,
                    json={"content": "one\ntwo\nTHREE\n", "expected_revision": _rev("one\ntwo\nthree\n")}).status_code == 200
  monkeypatch.setattr(project_member_storage, "has_room_for", lambda _needed: True)
  read_file = workspace_files.read_file

  def lands_meanwhile(*args):
    before = read_file(*args)
    assert client.portal.call(text_sessions.recover_unsaved) == 1
    return before

  # It lands just after a read took the file: that answer, without the
  # typing, must not say that nothing is held any more.
  with monkeypatch.context() as during:
    during.setattr(workspace_files, "read_file", lands_meanwhile)
    before = read()
  assert before["content"] == "one\ntwo\nTHREE\n"
  assert before["held"] is not None
  landed = read()
  assert landed["content"] == "one\nTWO\nTHREE\n"
  assert landed["held"] is None


def test_held_typing_is_released_before_anyone_hears_it_landed(live, auth, db, monkeypatch):
  """An editor reads the file when it hears of a write: by then the
  session's hold is gone, so that read releases its typing."""
  from app import project_member_storage
  monkeypatch.setattr(text_sessions, "CHECKPOINT_QUIET_S", 60)
  monkeypatch.setattr(text_sessions, "UNLOAD_IDLE_S", 600)
  client = live
  project, _member, mo_token = _shared(client, auth)
  heard = []
  real_publish = text_sessions._publish

  def publish(project_id, outcome):
    heard.append(text_sessions.held_now(project_id, outcome.path))
    real_publish(project_id, outcome)

  monkeypatch.setattr(text_sessions, "_publish", publish)
  with client.websocket_connect(f"/api/projects/{project}/document") as mo:
    _open(mo, mo_token)
    _push(mo, 0, [4, [3, "TWO"], 1], "mo-1")
    assert _until(mo, "push-result")["ok"] is True
    monkeypatch.setattr(project_member_storage, "has_room_for", lambda _needed: False)
    [session] = text_sessions._sessions.values()
    client.portal.call(_checkpoint_now, session)
    assert _until(mo, "held")["code"] == "storage_low"
    monkeypatch.setattr(project_member_storage, "has_room_for", lambda _needed: True)
    client.portal.call(_checkpoint_now, session)
  assert heard == [None]
  assert _file(client, auth, project) == "one\nTWO\n"


def _stored_versions(db, project):
  versions = [row.version for row in db.query(models.TextSessionUpdate).filter_by(project_id=project, path="n.txt")]
  db.rollback()
  return sorted(versions)


def test_a_push_whose_turn_checkpoint_is_refused_for_room_is_not_stored(live, auth, db, monkeypatch):
  """A new typist's push first checkpoints the last turn; when the write
  path refuses that turn, the session is held and the push that started it
  is refused too, never stored on top."""
  from app import project_member_storage
  monkeypatch.setattr(text_sessions, "CHECKPOINT_QUIET_S", 60)
  monkeypatch.setattr(text_sessions, "TURN_GAP_S", 0.2)
  client = live
  project, _member, mo_token = _shared(client, auth)
  with client.websocket_connect(f"/api/projects/{project}/document") as owner, \
      client.websocket_connect(f"/api/projects/{project}/document") as mo:
    _open(owner, _token(auth))
    _open(mo, mo_token)
    _push(mo, 0, [8, [0, "B"]], "mo-1")
    assert _until(mo, "push-result")["ok"] is True
    monkeypatch.setattr(project_member_storage, "has_room_for", lambda _needed: False)
    time.sleep(0.3)
    _push(owner, 1, [[0, "A"], 9], "owner-1")
    seen = {}
    while len(seen) < 2:
      message = json.loads(owner.receive_text())
      if message["type"] in ("held", "push-result"):
        seen[message["type"]] = message
    assert (seen["held"]["code"], seen["push-result"]["refused"]) == ("storage_low", "held")
  assert _stored_versions(db, project) == [1]
  assert _file(client, auth, project) == "one\ntwo\n"


def test_a_session_reopened_on_refused_typing_is_held_before_anyone_types(live, auth, db, monkeypatch):
  """The hold lives in memory: a session rebuilt from stored typing (after a
  restart) tries it first, so while it is still refused a joining editor is
  told before it gets the text (it does not join a held session) and cannot
  store more on top."""
  from app import project_member_storage
  monkeypatch.setattr(text_sessions, "CHECKPOINT_QUIET_S", 60)
  client = live
  project, _member, mo_token = _shared(client, auth)
  with client.websocket_connect(f"/api/projects/{project}/document") as mo:
    _open(mo, mo_token)
    _push(mo, 0, [4, [3, "TWO"], 1], "mo-1")
    assert _until(mo, "push-result")["ok"] is True

  async def _crash():
    for session in list(text_sessions._sessions.values()):
      session.task.cancel()
    text_sessions._sessions.clear()

  client.portal.call(_crash)
  monkeypatch.setattr(project_member_storage, "has_room_for", lambda _needed: False)
  with client.websocket_connect(f"/api/projects/{project}/document") as mo:
    mo.send_text(json.dumps({"type": "hello", "token": mo_token, "path": "n.txt"}))
    held = json.loads(mo.receive_text())
    assert (held["type"], held["code"]) == ("held", "storage_low")
    doc = json.loads(mo.receive_text())
    assert (doc["type"], doc["text"]) == ("doc", "one\nTWO\n")
    _push(mo, doc["version"], [[0, "x"], 8], "mo-2")
    refused = _until(mo, "push-result")
    assert (refused["refused"], refused["message"]) == ("held", held["message"])
  assert _stored_versions(db, project) == [1]
  assert _file(client, auth, project) == "one\ntwo\n"


def test_people_taking_turns_are_credited_one_checkpoint_each(live, auth, monkeypatch):
  monkeypatch.setattr(text_sessions, "CHECKPOINT_QUIET_S", 3)  # Mo's turn comes before it
  monkeypatch.setattr(text_sessions, "TURN_GAP_S", 0.2)
  client = live
  project, _member, mo_token = _shared(client, auth)
  with client.websocket_connect(f"/api/projects/{project}/document") as owner, \
      client.websocket_connect(f"/api/projects/{project}/document") as mo:
    _open(owner, _token(auth))
    _open(mo, mo_token)
    _push(owner, 0, [[0, "A"], 8], "owner-1")
    assert _until(owner, "push-result")["ok"] is True
    time.sleep(0.3)
    _push(mo, 1, [9, [0, "B"]], "mo-1")
    assert _until(mo, "push-result")["ok"] is True
  # The write path puts the file on disk before it records the change, so
  # wait for the record itself, not for the file's text.
  _eventually(lambda: _file_changes(client, auth, project)[-1]["revision"] == _rev("Aone\ntwo\nB"))
  changes = _file_changes(client, auth, project)
  assert [(c["revision"], c["display_name"]) for c in changes[-2:]] == [
    (_rev("Aone\ntwo\n"), "test"), (_rev("Aone\ntwo\nB"), "Mo"),
  ]


def test_a_push_cancelled_while_it_is_stored_still_reaches_the_session(live, auth, monkeypatch):
  """An editor whose connection is cancelled mid-push (its access ended)
  leaves the change both stored and applied, so the next push is on a new
  version rather than colliding with the stored one."""
  from tests.cancel_helpers import BlockedWorker, cancel_while_worker_blocked
  monkeypatch.setattr(text_sessions, "CHECKPOINT_QUIET_S", 60)
  monkeypatch.setattr(text_sessions, "TURN_GAP_S", 60)
  client = live
  project, _member, _mo = _shared(client, auth)
  with client.websocket_connect(f"/api/projects/{project}/document") as owner:
    _open(owner, _token(auth))
    session = text_sessions._sessions[(project, "n.txt")]
    worker = BlockedWorker(wraps=text_sessions._store_updates)
    monkeypatch.setattr(text_sessions, "_store_updates", worker)

    async def _cancel_mid_store():
      return await cancel_while_worker_blocked(session.lock, lambda: text_sessions.push(
        session, 0, [{"clientID": "mo-1", "changes": [[0, "A"], 8]}], "member:mo", "Mo",
      ), worker)
    assert isinstance(client.portal.call(_cancel_mid_store), BaseException)
    assert (session.version, session.text) == (1, "Aone\ntwo\n")
    assert _until(owner, "updates")["version"] == 1
    _push(owner, 1, [9, [0, "B"]], "owner-1")
    assert _until(owner, "push-result") == {"type": "push-result", "ok": True, "version": 2}


def test_a_typed_file_moved_onto_a_deleted_files_path_keeps_its_typing(live, auth, db, monkeypatch):
  """An open file moved onto the path of a deleted co-edited file replaces
  what that file's session left there, carrying its own accepted typing."""
  monkeypatch.setattr(text_sessions, "UNLOAD_IDLE_S", 0.2)
  client = live
  project, _member, _mo = _shared(client, auth)
  with client.websocket_connect(f"/api/projects/{project}/document") as owner:
    _open(owner, _token(auth))
    _push(owner, 0, [[0, "A"], 8], "owner-1")
    assert _accepted(owner)["ok"] is True
  _eventually(lambda: (project, "n.txt") not in text_sessions._sessions)
  # Deleted with no session open: its stored state is still at the path.
  assert client.delete(f"/api/projects/{project}/file?path=n.txt", headers=auth).status_code in (200, 204)
  assert db.query(models.TextSessionUpdate).filter_by(project_id=project, path="n.txt").count() == 1

  monkeypatch.setattr(text_sessions, "CHECKPOINT_QUIET_S", 60)  # typing not yet written when it moves
  assert client.put(f"/api/projects/{project}/file?path=b.txt", headers=auth,
                    json={"content": "bee\n", "expected_revision": None}).status_code == 200
  with client.websocket_connect(f"/api/projects/{project}/document") as owner:
    _open(owner, _token(auth), "b.txt")
    _push(owner, 0, [[0, "X"], 4], "owner-2")
    assert _accepted(owner)["ok"] is True
    moved = client.post(f"/api/projects/{project}/move", headers=auth, json={"from_path": "b.txt", "to_path": "n.txt"})
    assert moved.status_code == 200, moved.text
    _eventually(lambda: (project, "n.txt") in text_sessions._sessions)
    client.portal.call(_checkpoint_now, text_sessions._sessions[(project, "n.txt")])
  assert _file(client, auth, project) == "Xbee\n"
  db.expire_all()
  assert db.query(models.TextSessionUpdate).filter_by(project_id=project, path="b.txt").count() == 0


def test_people_typing_at_the_same_moment_share_one_checkpoint_naming_them_all(live, auth, monkeypatch):
  monkeypatch.setattr(text_sessions, "CHECKPOINT_QUIET_S", 60)  # one checkpoint, when asked
  monkeypatch.setattr(text_sessions, "TURN_GAP_S", 60)
  client = live
  project, _member, mo_token = _shared(client, auth)
  with client.websocket_connect(f"/api/projects/{project}/document") as owner, \
      client.websocket_connect(f"/api/projects/{project}/document") as mo:
    _open(owner, _token(auth))
    _open(mo, mo_token)
    _push(owner, 0, [[0, "A"], 8], "owner-1")
    assert _accepted(owner)["ok"] is True
    _push(mo, 1, [9, [0, "B"]], "mo-1")
    assert _accepted(mo)["ok"] is True
    _push(mo, 2, [10, [0, "C"]], "mo-1")
    assert _accepted(mo)["ok"] is True
    client.portal.call(_checkpoint_now, text_sessions._sessions[(project, "n.txt")])
  _eventually(lambda: _file(client, auth, project) == "Aone\ntwo\nBC")
  changes = [c for c in client.get(f"/api/projects/{project}/changes?after=0", headers=auth).json()["changes"]
             if c["path"] == "n.txt"]
  assert [(c["revision"], c["display_name"]) for c in changes[1:]] == [(_rev("Aone\ntwo\nBC"), "test, Mo")]


def test_a_commit_names_a_member_who_typed_less_than_the_owner(live, auth, db, monkeypatch):
  monkeypatch.setattr(text_sessions, "CHECKPOINT_QUIET_S", 60)  # one checkpoint, when asked
  monkeypatch.setattr(text_sessions, "TURN_GAP_S", 60)
  client = live
  project, member, mo_token = _shared(client, auth)
  with client.websocket_connect(f"/api/projects/{project}/document") as owner, \
      client.websocket_connect(f"/api/projects/{project}/document") as mo:
    _open(owner, _token(auth))
    _open(mo, mo_token)
    for version, text in enumerate("ABC"):
      _push(owner, version, [[0, text], 8 + version], "owner-1")
      assert _accepted(owner)["ok"] is True
    assert _named_in_a_commit(db, project) == set()
    _push(mo, 3, [11, [0, "D"]], "mo-1")
    assert _accepted(mo)["ok"] is True
    client.portal.call(_checkpoint_now, text_sessions._sessions[(project, "n.txt")])
  _eventually(lambda: _file(client, auth, project) == "CBAone\ntwo\nD")
  assert _file_changes(client, auth, project)[-1]["actor_key"] != f"member:{member}"
  assert _named_in_a_commit(db, project) == {"Mo"}


def test_an_editor_far_behind_gets_the_whole_text(live, auth, monkeypatch):
  client = live
  project, _member, _mo = _shared(client, auth)
  with client.websocket_connect(f"/api/projects/{project}/document") as owner:
    _open(owner, _token(auth))
    for version in range(3):
      _push(owner, version, [[0, "x"], 8 + version], "owner-1")
      assert _accepted(owner)["ok"] is True
    owner.send_text(json.dumps({"type": "pull", "version": 1}))
    caught_up = _until(owner, "updates")
    assert caught_up["version"] == 3 and len(caught_up["updates"]) == 2
    text_sessions._sessions[(project, "n.txt")].log_from = 2
    owner.send_text(json.dumps({"type": "pull", "version": 1}))
    reset = _until(owner, "reset")
  assert reset == {"type": "reset", "version": 3, "text": "xxxone\ntwo\n", "line_break": "lf"}


def test_a_project_nobody_else_works_on_keeps_the_ordinary_editor(live, auth):
  client = live
  project = client.post("/api/projects", headers=auth, json={"name": "Solo", "template_id": "blank"}).json()["id"]
  client.put(f"/api/projects/{project}/file?path=n.txt", headers=auth, json={"content": "x", "expected_revision": None})
  with client.websocket_connect(f"/api/projects/{project}/document") as ws:
    ws.send_text(json.dumps({"type": "hello", "token": _token(auth), "path": "n.txt"}))
    assert json.loads(ws.receive_text())["type"] == "unavailable"
    with pytest.raises(WebSocketDisconnect) as closed:
      ws.receive_text()
  assert closed.value.code == 4404


def test_binary_files_and_strangers_are_turned_away(live, auth):
  client = live
  project, _member, _mo = _shared(client, auth)
  client.put(f"/api/projects/{project}/file?path=b.bin", headers=auth,
             json={"content": "x", "expected_revision": None})
  for hello, code in (({"type": "hello", "token": "nope", "path": "n.txt"}, 4401),
                      ({"type": "hello", "token": _token(auth), "path": "../x"}, 4401),
                      ({"type": "hello", "token": _token(auth), "path": "missing.txt"}, 4404)):
    with client.websocket_connect(f"/api/projects/{project}/document") as ws:
      ws.send_text(json.dumps(hello))
      with pytest.raises(WebSocketDisconnect) as closed:
        while True:
          ws.receive_text()
    assert closed.value.code == code, hello


def test_removing_a_member_ends_their_editing(live, auth):
  client = live
  project, member_id, mo_token = _shared(client, auth)
  with client.websocket_connect(f"/api/projects/{project}/document") as mo:
    _open(mo, mo_token)
    assert client.delete(f"/api/projects/{project}/members/{member_id}", headers=auth).status_code == 204
    _push(mo, 0, [[0, "x"], 8], "mo-1")
    assert _until(mo, "ended") == {"type": "ended"}
    with pytest.raises(WebSocketDisconnect) as closed:
      mo.receive_text()
  assert closed.value.code == 4403
  assert _file(client, auth, project) == "one\ntwo\n"


def test_history_a_checkpoint_holds_is_forgotten_after_a_day(live, auth, db):
  client = live
  project, _member, _mo = _shared(client, auth)
  with client.websocket_connect(f"/api/projects/{project}/document") as owner:
    _open(owner, _token(auth))
    for version in range(2):
      _push(owner, version, [[0, "x"], 8 + version], "owner-1")
      assert _accepted(owner)["ok"] is True
    _eventually(lambda: _file(client, auth, project) == "xxone\ntwo\n")

    def noted():  # the checkpoint is noted just after the file is written
      db.expire_all()
      row = db.get(models.TextSessionCheckpoint, (project, "n.txt"))
      return row is not None and row.version == 2
    _eventually(noted)
    db.query(models.TextSessionUpdate).update({"created_at": models.TextSessionUpdate.created_at - __import__("datetime").timedelta(days=2)})
    db.commit()
    assert text_sessions.prune_history() == 2
    text_sessions._sessions[(project, "n.txt")].recent.clear()
    # Catching up across forgotten history: the whole text, never a gap.
    owner.send_text(json.dumps({"type": "pull", "version": 0}))
    assert _until(owner, "reset") == {"type": "reset", "version": 2, "text": "xxone\ntwo\n", "line_break": "lf"}


def test_a_file_changed_while_nobody_had_it_open_is_taken_as_a_change(live, auth, monkeypatch):
  monkeypatch.setattr(text_sessions, "UNLOAD_IDLE_S", 0.2)
  client = live
  project, _member, mo_token = _shared(client, auth)
  with client.websocket_connect(f"/api/projects/{project}/document") as owner:
    _open(owner, _token(auth))
    _push(owner, 0, [[0, "A"], 8], "owner-1")
    assert _accepted(owner)["ok"] is True
  _eventually(lambda: (project, "n.txt") not in text_sessions._sessions)
  response = client.put(f"/api/projects/{project}/file?path=n.txt", headers={"Authorization": f"Bearer {mo_token}"},
                        json={"content": "Aone\nTWO\n", "expected_revision": _rev("Aone\ntwo\n"),
                              "opened_revision": _rev("Aone\ntwo\n")})
  assert response.status_code == 200
  with client.websocket_connect(f"/api/projects/{project}/document") as owner:
    doc = _open(owner, _token(auth))
    assert (doc["text"], doc["version"]) == ("Aone\nTWO\n", 2)
    # An editor that had version 1 catches up through the change, not a stale text.
    owner.send_text(json.dumps({"type": "pull", "version": 1}))
    caught_up = _until(owner, "updates")
  assert apply_changes("Aone\ntwo\n", caught_up["updates"][0]["changes"]) == "Aone\nTWO\n"


def test_purging_a_project_forgets_its_sessions(live, auth, db):
  from app import project_retention
  client = live
  project, _member, _mo = _shared(client, auth)
  with client.websocket_connect(f"/api/projects/{project}/document") as owner:
    _open(owner, _token(auth))
    _push(owner, 0, [[0, "A"], 8], "owner-1")
    assert _accepted(owner)["ok"] is True
  _eventually(lambda: db.query(models.TextSessionCheckpoint).filter_by(project_id=project).count() == 1)
  row = db.get(models.Project, project)
  row.deleted_at = row.created_at - __import__("datetime").timedelta(days=60)
  db.commit()
  assert project in project_retention.purge_expired_project_tombstones(db)
  assert db.query(models.TextSessionUpdate).filter_by(project_id=project).count() == 0
  assert db.query(models.TextSessionCheckpoint).filter_by(project_id=project).count() == 0


def test_an_agent_edit_on_an_older_version_never_overwrites_typing(live, auth):
  """A write made on the version before the session's typing (an agent that
  read the file earlier) is combined with the typing, not laid over it."""
  import base64
  client = live
  project, _member, _mo = _shared(client, auth, "one\nmiddle\nlast\n")
  with client.websocket_connect(f"/api/projects/{project}/document") as owner:
    _open(owner, _token(auth))
    _push(owner, 0, [[3, "ONE"], 13], "owner-1")
    assert _accepted(owner)["ok"] is True
    _eventually(lambda: _file(client, auth, project) == "ONE\nmiddle\nlast\n")
    stale = client.post(f"/api/projects/{project}/changeset", headers=auth, json={
      "txn_id": "agent-step-0001", "changes": [{
        "path": "n.txt", "content": base64.b64encode(b"one\nmiddle\nLAST\n").decode(),
        "base_revision": _rev("one\nmiddle\nlast\n"),
      }],
    })
    assert stale.status_code == 200, stale.text
    seen = _until(owner, "updates")
    assert apply_changes("ONE\nmiddle\nlast\n", seen["updates"][0]["changes"]) == "ONE\nmiddle\nLAST\n"
  assert _file(client, auth, project) == "ONE\nmiddle\nLAST\n"


def test_a_windows_file_keeps_its_line_breaks(live, auth):
  client = live
  project, _member, _mo = _shared(client, auth, "one\r\ntwo\r\n")
  with client.websocket_connect(f"/api/projects/{project}/document") as owner:
    doc = _open(owner, _token(auth))
    assert (doc["text"], doc["line_break"]) == ("one\ntwo\n", "crlf")
    _push(owner, 0, [4, [0, "1.5", ""], 4], "owner-1")  # a new line between the two
    assert _accepted(owner)["ok"] is True
    _eventually(lambda: _file(client, auth, project) == "one\r\n1.5\r\ntwo\r\n")
    # A "\r" from an editor would mix the file's line breaks: refused.
    _push(owner, 1, [[0, "x\r"], 12], "owner-1")
    with pytest.raises(WebSocketDisconnect) as closed:
      while True:
        owner.receive_text()
  assert closed.value.code == 4400


def test_a_renamed_file_takes_its_session_along(live, auth, monkeypatch):
  monkeypatch.setattr(text_sessions, "CHECKPOINT_QUIET_S", 60)
  client = live
  project, _member, _mo = _shared(client, auth)
  with client.websocket_connect(f"/api/projects/{project}/document") as owner:
    _open(owner, _token(auth))
    _push(owner, 0, [[0, "A"], 8], "owner-1")
    assert _accepted(owner)["ok"] is True
    moved = client.post(f"/api/projects/{project}/move", headers=auth, json={"from_path": "n.txt", "to_path": "m.txt"})
    assert moved.status_code == 200, moved.text
    _eventually(lambda: (project, "m.txt") in text_sessions._sessions)
    _push(owner, 1, [9, [0, "B"]], "owner-1")
    assert _accepted(owner)["ok"] is True
    client.portal.call(_checkpoint_now, text_sessions._sessions[(project, "m.txt")])
  assert client.get(f"/api/projects/{project}/file?path=m.txt", headers=auth).json()["content"] == "Aone\ntwo\nB"
  assert client.get(f"/api/projects/{project}/file?path=n.txt", headers=auth).status_code == 404


def test_deleting_the_file_ends_its_session_and_forgets_its_state(live, auth, db):
  client = live
  project, _member, _mo = _shared(client, auth)
  with client.websocket_connect(f"/api/projects/{project}/document") as owner:
    _open(owner, _token(auth))
    _push(owner, 0, [[0, "A"], 8], "owner-1")
    assert _accepted(owner)["ok"] is True
    client.portal.call(_checkpoint_now, text_sessions._sessions[(project, "n.txt")])
    assert client.delete(f"/api/projects/{project}/file?path=n.txt", headers=auth).status_code in (200, 204)
    with pytest.raises(WebSocketDisconnect) as closed:
      while True:
        owner.receive_text()
  assert closed.value.code == 4410
  # Its stored state went with it: nothing to replay into a later file there.
  db.expire_all()
  for model in (models.TextSessionCheckpoint, models.TextSessionUpdate):
    assert db.query(model).filter_by(project_id=project, path="n.txt").count() == 0


# -- presence ----------------------------------------------------------------------------

# Every position's mapping as ``ChangeSet.fromJSON(changes).mapPos`` gives it
# (@codemirror/state 6.7.6): text typed at a position goes after it; a
# position inside replaced or deleted text goes to its start, and only one at
# its end goes after the replacement.
@pytest.mark.parametrize("changes,mapped", [
  ([2, [4, "Z"], 4], [0, 1, 2, 2, 2, 2, 3, 4, 5, 6, 7]),
  ([2, [0, "ab"], 4], [0, 1, 2, 5, 6, 7, 8]),
  ([[3, "xy"], 3], [0, 0, 0, 2, 3, 4, 5]),
  ([2, [2], 2], [0, 1, 2, 2, 2, 3, 4]),
  ([1, [2, "Q"], 1, [1, "R", "S"], 1], [0, 1, 1, 2, 3, 6, 7]),
  ([[0, "a😀"], 3], [0, 4, 5, 6]),
])
def test_positions_follow_a_change_as_codemirror_maps_them(changes, mapped):
  assert [map_position(position, changes) for position in range(len(mapped))] == mapped


def test_everyone_sees_who_is_in_the_file_and_where_their_cursor_is(live, auth):
  client = live
  project, _member, mo_token = _shared(client, auth)
  with client.websocket_connect(f"/api/projects/{project}/document") as owner, \
      client.websocket_connect(f"/api/projects/{project}/document") as mo:
    doc = _open(owner, _token(auth))
    me = doc["you"]
    assert _open(mo, mo_token)["actor"] != doc["actor"]  # each editor learns its own person
    peers = _until(owner, "peers")
    while len(peers["peers"]) < 2:
      peers = _until(owner, "peers")
    assert [peer["name"] for peer in peers["peers"]] == ["test", "Mo"]
    assert (peers["peers"][0]["id"], peers["peers"][0]["actor"]) == (me, doc["actor"])

    owner.send_text(json.dumps({"type": "cursor", "version": 0, "anchor": 4, "head": 7}))
    seen = _until(mo, "peers")
    while not any("head" in peer for peer in seen["peers"]):
      seen = _until(mo, "peers")
    assert [(p["name"], p.get("anchor"), p.get("head")) for p in seen["peers"]] == [("test", 4, 7), ("Mo", None, None)]

    # Mo types before the owner's selection: it moves with the text.
    _push(mo, 0, [[0, "AB"], 8], "mo-1")
    assert _accepted(mo)["ok"] is True
    mo.send_text(json.dumps({"type": "cursor", "version": 1, "anchor": 2, "head": 2}))
    seen = _until(owner, "peers")
    while seen["peers"][1].get("head") != 2:
      seen = _until(owner, "peers")
    assert (seen["version"], seen["peers"][0]["anchor"], seen["peers"][0]["head"]) == (1, 6, 9)

    # A cursor from an older version is carried forward to the current one.
    owner.send_text(json.dumps({"type": "cursor", "version": 0, "anchor": 0, "head": 0}))
    seen = _until(mo, "peers")
    while seen["peers"][0].get("head") != 0:
      seen = _until(mo, "peers")
    assert seen["version"] == 1

  # Leaving is announced to whoever stays.
  with client.websocket_connect(f"/api/projects/{project}/document") as owner, \
      client.websocket_connect(f"/api/projects/{project}/document") as mo:
    _open(owner, _token(auth))
    _open(mo, mo_token)
    mo.close()
    peers = _until(owner, "peers")
    while len(peers["peers"]) != 1:
      peers = _until(owner, "peers")
    assert peers["peers"][0]["name"] == "test"
