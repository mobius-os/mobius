"""Chats that work on an app are filed under the Project made from its source."""
import hashlib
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


def _chat(db, chat_id, project_id=None, **settings):
  chat = create_chat(id=chat_id, title=chat_id, agent_settings_json=settings or None)
  chat.project_id = project_id
  db.add(chat)
  db.commit()


def _helper(db, parent_id, child_id):
  """A delegated helper chat, hidden from the owner's chat list as spawned."""
  _chat(db, child_id, drawer_hidden=True, owner_visible=False)
  db.add(models.Delegation(
    id=f"delegation-{child_id}", parent_chat_id=parent_id,
    parent_root_run_id=f"run-{parent_id}", task_key=child_id,
    child_chat_id=child_id, provider="claude", scope="write", cwd="/data",
    prompt_sha256=hashlib.sha256(child_id.encode()).hexdigest(),
  ))
  db.commit()


def _take_out(client, auth, project_id, chat_id):
  return client.delete(f"/api/projects/{project_id}/chats/{chat_id}/link", headers=auth)


def _apply(client, auth, source: Path, chat_id: str, text: str, *, shared: bool = False) -> int:
  """One chat's update of the app (each update changes its source). A shared
  project's source builds once the owner confirms what changed."""
  (source / "index.jsx").write_text(f"export default function App() {{ return <div>{text}</div> }}\n")
  payload = {"source_dir": str(source), "chat_id": chat_id}
  response = client.post("/api/apps/apply", headers=auth, json=payload)
  if shared:
    assert response.json()["detail"]["code"] == "source_review_required", response.text
    payload["reviewed_tree"] = response.json()["detail"]["tree"]
    response = client.post("/api/apps/apply", headers=auth, json=payload)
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
  assert _take_out(client, auth, project["id"], "new-builder").status_code == 204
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
                       json={"invitee_name": "Sam"}).json()
  assert client.post("/api/projects/invites/redeem", json={
    "invite": urlsplit(invite["join_url"]).fragment, "display_name": "Sam",
  }).status_code == 200
  _chat(db, "unconfined")

  # Its agents run in a room; a chat working on the app stays as it was.
  _apply(client, auth, source, "unconfined", "two", shared=True)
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


def test_a_chat_taken_out_is_kept_when_the_project_is_deleted(client, auth, db):
  source = _source("rescued-app")
  _chat(db, "long-lived")
  project = _import(client, auth, _apply(client, auth, source, "long-lived", "one"))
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


def test_a_helpers_update_files_the_chat_that_started_it(client, auth, db):
  source = _source("delegated-app")
  _chat(db, "first")
  project = _import(client, auth, _apply(client, auth, source, "first", "one"))
  _chat(db, "owner-chat")
  _helper(db, "owner-chat", "helper")
  _helper(db, "helper", "nested-helper")

  _apply(client, auth, source, "nested-helper", "two")

  assert _project_of(db, "owner-chat") == project["id"]
  assert _project_of(db, "helper") is None
  assert _project_of(db, "nested-helper") is None
  listed = client.get(f"/api/projects/{project['id']}/chats", headers=auth).json()
  assert {"helper", "nested-helper"}.isdisjoint({chat["id"] for chat in listed})

  # Taken out, it stays out when another of its helpers updates the app.
  assert _take_out(client, auth, project["id"], "owner-chat").status_code == 204
  _helper(db, "owner-chat", "later-helper")
  _apply(client, auth, source, "later-helper", "three")
  assert _project_of(db, "owner-chat") is None


def test_making_a_project_files_a_helpers_parent_and_skips_hidden_chats(client, auth, db):
  source = _source("panel-app")
  _chat(db, "owner-chat")
  _helper(db, "owner-chat", "builder-helper")
  _chat(db, "panel-chat", drawer_hidden=True)
  app_id = _apply(client, auth, source, "builder-helper", "one")
  _apply(client, auth, source, "panel-chat", "two")

  project = _import(client, auth, app_id)

  assert _project_of(db, "owner-chat") == project["id"]
  assert _project_of(db, "builder-helper") is None
  assert _project_of(db, "panel-chat") is None


def test_an_app_a_builder_names_as_its_source_files_its_chats_under_that_project(client, auth, db):
  """A builder (Game Studio publishing a game) names its Project in the app's
  mobius.json as ``source_project``; that Project owns the app, so a chat's
  first update files it there and the Project lists the app as built from it."""
  project = client.post("/api/projects", headers=auth, json={"name": "Studio", "template_id": "blank"}).json()
  source = _source("built-by-studio")
  manifest = json.loads((source / "mobius.json").read_text())
  manifest["source_project"] = project["id"]
  (source / "mobius.json").write_text(json.dumps(manifest))
  _chat(db, "publisher")
  app_id = _apply(client, auth, source, "publisher", "one")
  assert _project_of(db, "publisher") == project["id"]
  app = db.get(models.App, app_id)


def test_a_chat_filed_under_a_saved_copy_awaiting_review_does_not_resume_its_history(
  client, auth, db,
):
  """A saved copy's instructions are withheld until the owner reviews them,
  and a chat's provider history may hold them from before the hold, so a
  chat its app update files under such a copy starts fresh from its transcript."""
  from app.session_links import record_session_link, resume_retired

  project = client.post("/api/projects", headers=auth, json={"name": "Saved", "template_id": "blank"}).json()
  row = db.get(models.Project, project["id"])
  row.template_snapshot_json = {**(row.template_snapshot_json or {}), "source_copy": {"name": "Saved"}}
  db.commit()
  source = _source("from-a-saved-copy")
  manifest = json.loads((source / "mobius.json").read_text())
  manifest["source_project"] = project["id"]
  (source / "mobius.json").write_text(json.dumps(manifest))
  _chat(db, "earlier-copy-chat")
  chat = db.get(models.Chat, "earlier-copy-chat")
  chat.provider, chat.session_id = "claude", "earlier-copy-session"
  db.commit()
  record_session_link(db, "claude", "earlier-copy-session", "earlier-copy-chat")

  _apply(client, auth, source, "earlier-copy-chat", "one")

  assert _project_of(db, "earlier-copy-chat") == project["id"]
  assert resume_retired(db, "earlier-copy-session")
