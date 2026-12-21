"""Access given by link: what recovering a deleted project does with it
(``routes/projects.recover_project``)."""

from __future__ import annotations

from urllib.parse import urlsplit

from app import models


def _project(client, auth, name="Shared"):
  return client.post("/api/projects", headers=auth, json={"name": name, "template_id": "blank"}).json()["id"]


def _invite(client, auth, project):
  invite = client.post(f"/api/projects/{project}/invites", headers=auth, json={"invitee_name": "Guest"})
  assert invite.status_code in (200, 201), invite.text
  return urlsplit(invite.json()["join_url"]).fragment


def _join(client, secret, name):
  return client.post("/api/projects/invites/redeem", json={"invite": secret, "display_name": name})


def _member(client, auth, project, name):
  body = _join(client, _invite(client, auth, project), name)
  assert body.status_code == 200, body.text
  body = body.json()
  return body["member_id"], {"Authorization": f"Bearer {body['access_token']}"}


def test_recovering_a_project_people_joined_by_link_asks_first(client, auth, db):
  project = _project(client, auth)
  _member(client, auth, project, "Sam")
  assert client.delete(f"/api/projects/{project}", headers=auth).status_code == 204

  asked = client.post(f"/api/projects/{project}/recover", headers=auth)
  assert asked.status_code == 409, asked.text
  assert asked.json()["detail"]["code"] == "link_access_choice"
  assert asked.json()["detail"]["link_members"] == 1
  db.expire_all()
  # Asking changed nothing: the project is still deleted.
  assert db.get(models.Project, project).deleted_at is not None


def test_a_project_shared_with_nobody_recovers_without_a_question(client, auth):
  project = _project(client, auth)
  assert client.delete(f"/api/projects/{project}", headers=auth).status_code == 204
  assert client.post(f"/api/projects/{project}/recover", headers=auth).status_code == 200


def test_recovering_without_them_ends_link_access_but_keeps_handle_members(client, auth, db):
  project = _project(client, auth)
  sam_id, sam = _member(client, auth, project, "Sam")
  bob_id, bob = _member(client, auth, project, "Bob")
  # Bob joined by his @handle.
  db.get(models.ProjectMember, bob_id).handle = "bob"
  db.commit()
  unused = _invite(client, auth, project)
  assert client.delete(f"/api/projects/{project}", headers=auth).status_code == 204

  asked = client.post(f"/api/projects/{project}/recover", headers=auth)
  assert asked.json()["detail"] == {
    "code": "link_access_choice", "message": asked.json()["detail"]["message"],
    "link_members": 1, "open_links": 1,
  }
  recovered = client.post(f"/api/projects/{project}/recover?link_access=end", headers=auth)
  assert recovered.status_code == 200, recovered.text

  assert client.get(f"/api/projects/{project}/collaboration", headers=sam).status_code == 401
  assert client.get(f"/api/projects/{project}/collaboration", headers=bob).status_code == 200
  assert _join(client, unused, "Kim").status_code == 410
  db.expire_all()
  assert db.get(models.ProjectMember, sam_id).revoked_at is not None


def test_recovering_with_them_keeps_link_access(client, auth):
  project = _project(client, auth)
  _sam_id, sam = _member(client, auth, project, "Sam")
  unused = _invite(client, auth, project)
  assert client.delete(f"/api/projects/{project}", headers=auth).status_code == 204
  assert client.post(f"/api/projects/{project}/recover?link_access=keep", headers=auth).status_code == 200
  assert client.get(f"/api/projects/{project}/collaboration", headers=sam).status_code == 200
  assert _join(client, unused, "Kim").status_code == 200

