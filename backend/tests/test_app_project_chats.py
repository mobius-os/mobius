"""Working on an app never moves a chat into the app's Project; only the owner
files a chat there, and only she takes it back out."""
import json
from pathlib import Path
from urllib.parse import urlsplit

from app import models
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


def _chat(db, chat_id, project_id=None, **settings):
  chat = create_chat(id=chat_id, title=chat_id, agent_settings_json=settings or None)
  chat.project_id = project_id
  db.add(chat)
  db.commit()


def _file(client, auth, project_id, chat_id):
  response = client.put(f"/api/projects/{project_id}/chats/{chat_id}/link", headers=auth)
  assert response.status_code == 200, response.text


def _take_out(client, auth, project_id, chat_id):
  return client.delete(f"/api/projects/{project_id}/chats/{chat_id}/link", headers=auth)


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


def test_updating_an_app_or_making_its_project_never_moves_a_chat(client, auth, db):
  source = _source("garden-app")
  for chat_id in ("built-it", "tuned-it"):
    _chat(db, chat_id)
  app_id = _apply(client, auth, source, "built-it", "one")

  project = _import(client, auth, app_id)
  _apply(client, auth, source, "tuned-it", "two")

  assert _project_of(db, "built-it") is None
  assert _project_of(db, "tuned-it") is None
  assert project["chats"] == []
  assert client.get(f"/api/projects/{project['id']}/chats", headers=auth).json() == []


def test_updating_an_app_a_builder_made_leaves_the_chat_where_it_is(client, auth, db):
  """A builder (Game Studio publishing a game) names its Project in the app's
  mobius.json as ``source_project``. Importing the app opens that Project, and
  the chat that published it stays an ordinary chat."""
  project = client.post("/api/projects", headers=auth, json={"name": "Studio", "template_id": "blank"}).json()
  source = _source("built-by-studio")
  manifest = json.loads((source / "mobius.json").read_text())
  manifest["source_project"] = project["id"]
  (source / "mobius.json").write_text(json.dumps(manifest))
  _chat(db, "publisher")

  app_id = _apply(client, auth, source, "publisher", "one")

  assert _import(client, auth, app_id)["id"] == project["id"]
  assert _project_of(db, "publisher") is None


def test_a_chat_taken_out_is_kept_when_the_project_is_deleted(client, auth, db):
  source = _source("rescued-app")
  _chat(db, "long-lived")
  project = _import(client, auth, _apply(client, auth, source, "long-lived", "one"))
  _file(client, auth, project["id"], "long-lived")
  assert _project_of(db, "long-lived") == project["id"]

  assert _take_out(client, auth, project["id"], "long-lived").status_code == 204
  listed = client.get(f"/api/projects/{project['id']}/chats", headers=auth).json()
  assert "long-lived" not in {chat["id"] for chat in listed}
  assert client.delete(f"/api/projects/{project['id']}", headers=auth).status_code in (200, 204)

  db.expire_all()
  chat = db.get(models.Chat, "long-lived")
  assert chat.deleted_at is None and chat.project_id is None


def test_taking_a_chat_out_refuses_other_chats_and_a_working_chat(client, auth, db, monkeypatch):
  source = _source("guarded-app")
  _chat(db, "filed")
  project = _import(client, auth, _apply(client, auth, source, "filed", "one"))
  _file(client, auth, project["id"], "filed")
  _chat(db, "elsewhere")

  assert _take_out(client, auth, project["id"], "elsewhere").status_code == 404
  assert _take_out(client, auth, project["id"], "missing").status_code == 404
  assert client.delete(
    f"/api/projects/{project['id']}/chats/filed/link",
  ).status_code in (401, 403)

  from app.routes import projects as project_routes
  monkeypatch.setattr(project_routes, "is_chat_running", lambda chat_id: chat_id == "filed")
  assert _take_out(client, auth, project["id"], "filed").status_code == 409
  assert _project_of(db, "filed") == project["id"]


def test_a_shared_projects_chats_stay_in_its_room(client, auth, db):
  source = _source("roomed-app")
  _chat(db, "owner-chat")
  project = _import(client, auth, _apply(client, auth, source, "owner-chat", "one"))
  _file(client, auth, project["id"], "owner-chat")
  invite = client.post(f"/api/projects/{project['id']}/invites", headers=auth,
                       json={"invitee_name": "Sam"}).json()
  assert client.post("/api/projects/invites/redeem", json={
    "invite": urlsplit(invite["join_url"]).fragment, "display_name": "Sam",
  }).status_code == 200

  # Its history holds what members wrote, so it never leaves with full access.
  response = _take_out(client, auth, project["id"], "owner-chat")
  assert response.status_code == 409
  assert "shared" in response.json()["detail"]
  assert _project_of(db, "owner-chat") == project["id"]


def test_a_members_own_chat_cannot_be_taken_out_by_the_owner(client, auth, db):
  source = _source("shared-app")
  _chat(db, "first")
  project = _import(client, auth, _apply(client, auth, source, "first", "one"))
  _chat(db, "member-chat", project_id=project["id"])
  member = models.ProjectMember(
    id="member-1", project_id=project["id"], display_name="Sam", role="editor",
  )
  db.add(member)
  db.add(models.ProjectGuestChat(chat_id="member-chat", member_id=member.id))
  db.commit()

  assert _take_out(client, auth, project["id"], "member-chat").status_code == 404
  assert _project_of(db, "member-chat") == project["id"]
