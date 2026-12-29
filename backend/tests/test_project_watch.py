"""An agent's direct edits reach everyone on the project while it works."""

from __future__ import annotations

import pytest

from app import models, project_watch
from app.routes.projects import _project_root


def test_a_direct_edit_between_two_looks_is_recorded_once(client, auth, db):
  project_watch.reset_for_tests()
  project_id = client.post("/api/projects", headers=auth, json={"name": "Live", "template_id": "blank"}).json()["id"]
  chat_id = client.post("/api/chats", headers=auth, json={}).json()["id"]
  client.patch(f"/api/chats/{chat_id}", headers=auth, json={"title": "Selling the shop"})
  root = _project_root(db.get(models.Project, project_id))

  # Every look follows a tool step: with nothing to compare, the first one
  # cannot know the files are unedited, so it announces them.
  assert project_watch.look(project_id, chat_id) is True
  assert project_watch.look(project_id, chat_id) is False  # nothing new since
  (root / "notes.md").write_text("an agent wrote this\n")
  assert project_watch.look(project_id, chat_id) is True
  assert project_watch.look(project_id, chat_id) is False

  db.expire_all()
  rows = db.query(models.ProjectChange).filter_by(project_id=project_id, kind="agent_edited").all()
  assert len(rows) == 2 and rows[0].path is None and rows[0].actor_key == f"agent:{chat_id}"
  assert {row.display_name for row in rows} == {"Project agent"}  # never the chat's title
  project_watch.reset_for_tests()


@pytest.mark.parametrize("failure", ["append", "commit"])
def test_a_failed_record_does_not_consume_the_edit(client, auth, db, monkeypatch, failure):
  from app import project_activity
  project_id = client.post("/api/projects", headers=auth, json={"name": "Retry", "template_id": "blank"}).json()["id"]
  chat_id = client.post("/api/chats", headers=auth, json={}).json()["id"]
  root = _project_root(db.get(models.Project, project_id))
  assert project_watch.look(project_id, chat_id)
  (root / "second.md").write_text("changed\n")

  def fail(*args, **kwargs):
    raise OSError("write failed")

  with monkeypatch.context() as patch:
    if failure == "append":
      patch.setattr(project_activity, "append_project_change", fail)
    else:
      patch.setattr(type(db), "commit", fail)
    with pytest.raises(OSError, match="write failed"):
      project_watch.look(project_id, chat_id)
  assert project_watch.look(project_id, chat_id)
  assert not project_watch.look(project_id, chat_id)
  db.expire_all()
  assert db.query(models.ProjectChange).filter_by(project_id=project_id, kind="agent_edited").count() == 2


def test_mid_turn_edits_refresh_screens_but_rebuild_only_at_the_turn_end(client, auth, db, monkeypatch):
  from app import project_feed
  from app.project_activity import append_project_change
  rebuilt, woken = [], []
  monkeypatch.setattr(project_feed, "_source_changed", rebuilt.append)
  monkeypatch.setattr(project_feed, "wake", woken.append)
  monkeypatch.setattr(project_feed, "_deliver", lambda callback, *args: callback(*args))
  project_watch.reset_for_tests()
  project_id = client.post("/api/projects", headers=auth, json={"name": "Turn", "template_id": "blank"}).json()["id"]
  chat_id = client.post("/api/chats", headers=auth, json={}).json()["id"]
  root = _project_root(db.get(models.Project, project_id))
  project_watch.look(project_id, chat_id)
  woken.clear()
  (root / "notes.md").write_text("half done\n")
  assert project_watch.look(project_id, chat_id) is True
  assert woken == [project_id] and rebuilt == []
  append_project_change(db, project_id=project_id, kind="agent_run_completed", path=None,
                        actor_key=f"agent:{chat_id}", display_name="A")
  db.commit()
  assert woken == [project_id, project_id]
  assert rebuilt == [project_id]
  project_watch.reset_for_tests()


def test_a_turns_first_edit_is_announced_however_its_timing_falls(client, auth, db, monkeypatch):
  """No look is taken while a tool runs, so none can take the tool's own edit
  as its baseline: the first look after the step announces it."""
  import asyncio
  project_watch.reset_for_tests()
  monkeypatch.setattr(project_watch, "QUIET_S", 0.05)
  project_id = client.post("/api/projects", headers=auth, json={"name": "Fast", "template_id": "blank"}).json()["id"]
  from app.chat_writer import create_chat
  chat_id = f"fast-{project_id[:8]}"
  db.add(create_chat(id=chat_id, title="Agent", project_id=project_id, messages=[]))
  db.commit()
  root = _project_root(db.get(models.Project, project_id))

  async def turn():
    (root / "notes.md").write_text("the tool's first edit\n")
    await asyncio.sleep(0.1)  # however long the tool runs after writing
    project_watch.tool_finished(chat_id)
    await asyncio.sleep(0.5)

  try:
    asyncio.run(turn())
    db.expire_all()
    rows = db.query(models.ProjectChange).filter_by(project_id=project_id, kind="agent_edited").all()
    assert len(rows) == 1 and rows[0].actor_key == f"agent:{chat_id}"
    assert project_watch.look(project_id, chat_id) is False  # now there is a baseline
  finally:
    project_watch.reset_for_tests()


def test_an_incomplete_look_refreshes_screens_and_keeps_the_last_baseline(client, auth, db, monkeypatch):
  from app import project_builders
  project_watch.reset_for_tests()
  project_id = client.post("/api/projects", headers=auth, json={"name": "Partial", "template_id": "blank"}).json()["id"]
  chat_id = client.post("/api/chats", headers=auth, json={}).json()["id"]
  root = _project_root(db.get(models.Project, project_id))
  assert project_watch.look(project_id, chat_id) is True
  assert project_watch.look(project_id, chat_id) is False

  # A folder the scan cannot read hides nothing: an edit may be in the files.
  (root / "notes.md").write_text("edited while a folder was unreadable\n")
  scan = project_builders.source_fingerprint
  with monkeypatch.context() as patch:
    patch.setattr(project_builders, "source_fingerprint", lambda _root: None)
    assert project_watch.look(project_id, chat_id) is True
    assert project_watch.look(project_id, chat_id) is True
  # The next complete look compares with the last complete one, not with
  # nothing: the edit it sees is recorded, and then nothing new.
  assert scan(root) is not None
  assert project_watch.look(project_id, chat_id) is True
  assert project_watch.look(project_id, chat_id) is False

  db.expire_all()
  rows = db.query(models.ProjectChange).filter_by(project_id=project_id, kind="agent_edited").all()
  assert len(rows) == 4
  project_watch.reset_for_tests()


def test_a_complete_look_after_an_incomplete_one_tells_screens_once(client, auth, db, monkeypatch):
  # Results read while the tree could not be scanned say their freshness is
  # unknown; a scan that works again, with no file edited, must still reach
  # those screens once, and a recovery that failed to record stays owed.
  from app import project_builders
  project_watch.reset_for_tests()
  project_id = client.post("/api/projects", headers=auth, json={"name": "Recover", "template_id": "blank"}).json()["id"]
  chat_id = client.post("/api/chats", headers=auth, json={}).json()["id"]
  assert project_watch.look(project_id, chat_id) is True
  assert project_watch.look(project_id, chat_id) is False

  with monkeypatch.context() as patch:
    patch.setattr(project_builders, "source_fingerprint", lambda _root: None)
    assert project_watch.look(project_id, chat_id) is True

  def fail(*args, **kwargs):
    raise OSError("write failed")

  with monkeypatch.context() as patch:
    patch.setattr(type(db), "commit", fail)
    with pytest.raises(OSError, match="write failed"):
      project_watch.look(project_id, chat_id)
  assert project_watch.look(project_id, chat_id) is True  # the files match the baseline
  assert project_watch.look(project_id, chat_id) is False

  db.expire_all()
  rows = db.query(models.ProjectChange).filter_by(project_id=project_id, kind="agent_edited").all()
  assert len(rows) == 3
  project_watch.reset_for_tests()
