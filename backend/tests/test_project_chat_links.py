"""The owner files existing chats under a project; members never see them."""
import os
from urllib.parse import urlsplit

from app.chat_context import _build_app_context
from tests._member_roles import set_member_role


def _project(client, auth, name="Game"):
  response = client.post(
    "/api/projects", headers=auth, json={"name": name, "template_id": "blank"},
  )
  assert response.status_code in (200, 201), response.text
  return response.json()


def _chat(client, auth, title="Earlier chat about the game"):
  response = client.post("/api/chats", headers=auth, json={"title": title})
  assert response.status_code in (200, 201), response.text
  return response.json()


def _project_chat_ids(client, auth, project_id):
  response = client.get(f"/api/projects/{project_id}/chats", headers=auth)
  assert response.status_code == 200, response.text
  return [row["id"] for row in response.json()]


def _guest(client, auth, project_id, role="editor"):
  invite = client.post(
    f"/api/projects/{project_id}/invites", headers=auth,
    json={"invitee_name": "Friend"},
  )
  assert invite.status_code == 200, invite.text
  secret = urlsplit(invite.json()["join_url"]).fragment
  redeemed = client.post(
    "/api/projects/invites/redeem",
    json={"invite": secret, "display_name": "Friend"},
  )
  assert redeemed.status_code == 200, redeemed.text
  set_member_role(redeemed.json()["member_id"], role)
  return {"Authorization": f"Bearer {redeemed.json()['access_token']}"}


def test_linked_chat_becomes_a_project_chat_with_project_context(client, auth, db):
  project = _project(client, auth)
  chat = _chat(client, auth)

  linked = client.put(f"/api/projects/{project['id']}/chats/{chat['id']}/link", headers=auth)
  assert linked.status_code == 200, linked.text
  assert linked.json()["id"] == chat["id"]
  assert _project_chat_ids(client, auth, project["id"]) == [chat["id"]]
  # Linking again is a no-op, not a duplicate.
  again = client.put(f"/api/projects/{project['id']}/chats/{chat['id']}/link", headers=auth)
  assert again.status_code == 200
  assert _project_chat_ids(client, auth, project["id"]) == [chat["id"]]

  block, env = _build_app_context(db, chat["id"], os.environ["DATA_DIR"])
  assert "<project_context>" in block
  assert env["PROJECT_ID"] == project["id"]


def test_a_chat_filed_under_a_saved_copy_awaiting_review_starts_fresh(client, auth, db):
  """A saved copy's instructions are withheld until the owner reviews them,
  and a chat's provider history may hold them from before the hold."""
  from app import models
  from app.session_links import record_session_link, resume_retired

  project = _project(client, auth, "Saved")
  row = db.get(models.Project, project["id"])
  row.template_snapshot_json = {**(row.template_snapshot_json or {}), "source_copy": {"name": "Saved"}}
  chat_id = _chat(client, auth)["id"]
  chat = db.get(models.Chat, chat_id)
  chat.provider, chat.session_id = "claude", "earlier-session"
  db.commit()
  record_session_link(db, "claude", "earlier-session", chat_id)

  linked = client.put(f"/api/projects/{project['id']}/chats/{chat_id}/link", headers=auth)
  assert linked.status_code == 200, linked.text

  assert resume_retired(db, "earlier-session")


def test_linking_moves_a_chat_between_projects(client, auth):
  first, second = _project(client, auth, "First"), _project(client, auth, "Second")
  chat = _chat(client, auth)
  client.put(f"/api/projects/{first['id']}/chats/{chat['id']}/link", headers=auth)
  moved = client.put(f"/api/projects/{second['id']}/chats/{chat['id']}/link", headers=auth)
  assert moved.status_code == 200
  assert _project_chat_ids(client, auth, first["id"]) == []
  assert _project_chat_ids(client, auth, second["id"]) == [chat["id"]]


def test_missing_or_deleted_chats_and_projects_cannot_be_linked(client, auth):
  project = _project(client, auth)
  chat = _chat(client, auth)
  assert client.put(f"/api/projects/{project['id']}/chats/nope/link", headers=auth).status_code == 404
  assert client.put(f"/api/projects/missing/chats/{chat['id']}/link", headers=auth).status_code == 404
  assert client.delete(f"/api/chats/{chat['id']}", headers=auth).status_code == 204
  assert client.put(f"/api/projects/{project['id']}/chats/{chat['id']}/link", headers=auth).status_code == 404


def test_guests_can_neither_link_nor_see_the_owners_project_chats(client, auth):
  project = _project(client, auth)
  chat = _chat(client, auth, "Private plans for the game")
  client.put(f"/api/projects/{project['id']}/chats/{chat['id']}/link", headers=auth)
  guest = _guest(client, auth, project["id"])

  assert client.put(f"/api/projects/{project['id']}/chats/{chat['id']}/link", headers=guest).status_code in (401, 403)
  assert client.get(f"/api/projects/{project['id']}/chats", headers=guest).status_code in (401, 403)
  assert client.get(f"/api/chats/{chat['id']}", headers=guest).status_code in (401, 403)
  seen = client.get(f"/api/projects/{project['id']}", headers=guest)
  assert seen.status_code == 200, seen.text
  assert chat["id"] not in seen.text
  assert "Private plans" not in seen.text


def test_guests_see_the_owners_assistant_working_but_not_which_chat(client, auth, db):
  from app import models
