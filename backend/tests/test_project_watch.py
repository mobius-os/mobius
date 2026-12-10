"""An agent's direct edits reach everyone on the project while it works."""

from __future__ import annotations

from app import models, project_watch
from app.routes.projects import _project_root


def test_a_direct_edit_between_two_looks_is_recorded_once(client, auth, db):
  project_watch.reset_for_tests()
  project_id = client.post("/api/projects", headers=auth, json={"name": "Live", "template_id": "blank"}).json()["id"]
  chat_id = client.post("/api/chats", headers=auth, json={}).json()["id"]
  root = _project_root(db.get(models.Project, project_id))

  assert project_watch.look(project_id, chat_id) is False  # the first look only notes the files
  (root / "notes.md").write_text("an agent wrote this\n")
  assert project_watch.look(project_id, chat_id) is True
  assert project_watch.look(project_id, chat_id) is False  # nothing new since

  db.expire_all()
  rows = db.query(models.ProjectChange).filter_by(project_id=project_id, kind="agent_edited").all()
  assert len(rows) == 1 and rows[0].path is None and rows[0].actor_key == f"agent:{chat_id}"
  project_watch.reset_for_tests()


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
  (root / "notes.md").write_text("half done\n")
  assert project_watch.look(project_id, chat_id) is True
  assert woken == [project_id] and rebuilt == []
  append_project_change(db, project_id=project_id, kind="agent_run_completed", path=None,
                        actor_key=f"agent:{chat_id}", display_name="A")
  db.commit()
  assert woken == [project_id, project_id]
  assert rebuilt == [project_id]
  project_watch.reset_for_tests()
