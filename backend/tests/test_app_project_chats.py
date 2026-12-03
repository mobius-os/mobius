"""Chats that work on an app are filed under the Project made from its source."""
import json
from pathlib import Path
from urllib.parse import urlsplit

from app import app_project_chats, models
from app.chat_writer import create_chat
from app.config import get_settings


def _source(slug: str) -> Path:
  root = Path(get_settings().data_dir) / "apps" / slug
  root.mkdir(parents=True)
  (root / "mobius.json").write_text(json.dumps({
    "id": slug, "name": slug, "version": "0.1.0", "description": "An app.",
    "entry": "index.jsx", "permissions": {}, "source_files": [],
  }))
  return root


def _chat(db, chat_id, project_id=None):
  chat = create_chat(id=chat_id, title=chat_id)
  chat.project_id = project_id
  db.add(chat)
  db.commit()


def _apply(client, auth, source: Path, chat_id: str, text: str) -> int:
  """One chat's update of the app (each update changes its source)."""
  (source / "index.jsx").write_text(f"export default function App() {{ return <div>{text}</div> }}\n")
  response = client.post("/api/apps/apply", headers=auth, json={"source_dir": str(source), "chat_id": chat_id})
  assert response.status_code == 200, response.text
  return response.json()["app"]["id"]


def _import(client, auth, app_id: int) -> dict:
  response = client.post("/api/projects/import", headers=auth, json={"kind": "app", "source_id": str(app_id)})
  assert response.status_code == 200, response.text
  return response.json()


def _project_of(db, chat_id):
  db.expire_all()
  return db.get(models.Chat, chat_id).project_id


def test_making_a_project_from_an_app_files_the_chats_that_updated_it(client, auth, db):
  source = _source("garden-app")
  for chat_id in ("built-it", "tuned-it", "unrelated"):
    _chat(db, chat_id)
  app_id = _apply(client, auth, source, "built-it", "one")
  _apply(client, auth, source, "tuned-it", "two")

  project = _import(client, auth, app_id)

  assert _project_of(db, "built-it") == project["id"]
  assert _project_of(db, "tuned-it") == project["id"]
  assert _project_of(db, "unrelated") is None
  assert {"built-it", "tuned-it"} <= {chat["id"] for chat in project["chats"]}


def test_a_chats_first_update_files_it_and_later_ones_leave_it_where_it_is(client, auth, db):
  source = _source("live-app")
  _chat(db, "first")
  project = _import(client, auth, _apply(client, auth, source, "first", "one"))
  _chat(db, "new-builder")

  _apply(client, auth, source, "new-builder", "two")
  assert _project_of(db, "new-builder") == project["id"]

  # The owner takes it out of the Project; its next update leaves it out.
  db.get(models.Chat, "new-builder").project_id = None
  db.commit()
  _apply(client, auth, source, "new-builder", "three")
  assert _project_of(db, "new-builder") is None


def test_a_chat_already_in_a_project_is_never_moved(client, auth, db):
  other = _import(client, auth, _apply(client, auth, _source("other-app"), "other-builder", "one"))
  source = _source("kept-apart-app")
  _chat(db, "busy-elsewhere", project_id=other["id"])
  app_id = _apply(client, auth, source, "busy-elsewhere", "one")

  _import(client, auth, app_id)
  assert _project_of(db, "busy-elsewhere") == other["id"]


def test_a_confined_project_files_nothing(client, auth, db):
  source = _source("team-app")
  _chat(db, "first")
  project = _import(client, auth, _apply(client, auth, source, "first", "one"))
  invite = client.post(f"/api/projects/{project['id']}/invites", headers=auth,
                       json={"invitee_name": "Sam", "role": "editor"}).json()
  assert client.post("/api/projects/invites/redeem", json={
    "invite": urlsplit(invite["join_url"]).fragment, "display_name": "Sam",
  }).status_code == 200
  _chat(db, "unconfined")

  # Its agents run in a room; a chat working on the app stays as it was.
  _apply(client, auth, source, "unconfined", "two")
  assert _project_of(db, "unconfined") is None


def test_an_app_claimed_by_two_projects_is_left_for_the_owner(client, auth, db):
  app_id = _apply(client, auth, _source("contested-app"), "first", "one")
  for project_id in ("p-one", "p-two"):
    db.add(models.Project(
      id=project_id, name=project_id, project_type="app", root_path=f"projects/{project_id}",
      template_snapshot_json={"imported_from": {"kind": "app", "id": str(app_id), "management": "linked"}},
    ))
  _chat(db, "unsure")

  assert app_project_chats.file_chat(db, "unsure", db.get(models.App, app_id)) is None
