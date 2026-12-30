"""Access given by link: what recovering a deleted project does with it
(``routes/projects.recover_project``)."""

from __future__ import annotations

from datetime import datetime
from urllib.parse import urlsplit

import pytest

from app import models
from app.chat_writer import create_chat
from app.routes.projects import _issue_project_invite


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
    "link_members": 1, "open_links": 1, "unclear_invites": 0,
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



def _chat(client, db, project, headers, *, shared=False):
  chat = client.post(f"/api/projects/{project}/guest-chats", headers=headers)
  assert chat.status_code == 201, chat.text
  chat_id = chat.json()
  chat_id = chat_id if isinstance(chat_id, str) else chat_id["id"]
  db.get(models.Chat, chat_id).has_messages = True
  db.commit()
  if shared:
    answer = client.patch(f"/api/projects/{project}/guest-chats/{chat_id}", headers=headers, json={"shared": True})
    assert answer.status_code == 200, answer.text
  return chat_id


def _delete(client, auth, project):
  """Delete the project; returns what its Undo sends to recover it."""
  deleted = client.delete(f"/api/projects/{project}", headers=auth)
  assert deleted.status_code == 204
  return {"notification_id": deleted.headers["X-Recovery-Notification-Id"]}


def test_recovering_without_them_leaves_their_private_chats_deleted(client, auth, db):
  project = _project(client, auth)
  sam_id, sam = _member(client, auth, project, "Sam")
  private, shared = _chat(client, db, project, sam), _chat(client, db, project, sam, shared=True)
  undo = _delete(client, auth, project)

  # Asked twice: the second is the retry of an answer that was lost.
  for _ in range(2):
    recovered = client.post(f"/api/projects/{project}/recover?link_access=end", headers=auth, json=undo)
    assert recovered.status_code == 200, recovered.text
    db.expire_all()
    assert db.get(models.Chat, private).deleted_at is not None
    assert db.get(models.Chat, shared).deleted_at is None
    assert db.get(models.ProjectMember, sam_id).revoked_at is not None


@pytest.mark.parametrize("someone_stays", [False, True])
def test_recovering_without_them_ends_the_owners_shares_with_the_last_person(client, auth, db, someone_stays):
  """Whoever is invited later is not shown a chat shared with those who left."""
  project = _project(client, auth)
  _member(client, auth, project, "Sam")
  if someone_stays:
    bob_id, _bob = _member(client, auth, project, "Bob")
    db.get(models.ProjectMember, bob_id).handle = "bob"
  db.add(create_chat(id="owner-plan", title="Plan", messages=[], project_id=project))
  db.flush()
  db.add(models.ProjectSharedChat(chat_id="owner-plan"))
  db.commit()
  undo = _delete(client, auth, project)
  recovered = client.post(f"/api/projects/{project}/recover?link_access=end", headers=auth, json=undo)
  assert recovered.status_code == 200, recovered.text

  _mo_id, mo = _member(client, auth, project, "Mo")
  seen = [row["id"] for row in client.get(f"/api/projects/{project}/guest-chats", headers=mo).json()]
  assert seen == (["owner-plan"] if someone_stays else [])


def test_an_invitation_sent_to_a_handle_is_not_link_access(client, auth, db):
  project = _project(client, auth)
  row = db.get(models.Project, project)
  sent = _issue_project_invite(db, row, "@ana", kind="handle")["id"]
  _delete(client, auth, project)
  # Nothing came by link, so there is nothing to ask.
  assert client.post(f"/api/projects/{project}/recover", headers=auth).status_code == 200

  # A link stays a link, whatever its label says.
  link = client.post(f"/api/projects/{project}/invites", headers=auth, json={"invitee_name": "@kim"}).json()["id"]
  db.get(models.ProjectInvite, link).invitee_name = "@kim"
  db.commit()
  _delete(client, auth, project)
  asked = client.post(f"/api/projects/{project}/recover", headers=auth)
  assert asked.status_code == 409
  assert (asked.json()["detail"]["link_members"], asked.json()["detail"]["open_links"]) == (0, 1)
  assert client.post(f"/api/projects/{project}/recover?link_access=end", headers=auth).status_code == 200
  db.expire_all()
  assert [db.get(models.ProjectInvite, each).revoked_at is None for each in (sent, link)] == [True, False]


def test_an_older_invitation_that_may_be_a_link_is_asked_about(client, auth, db):
  """Before invitations kept their kind, a link could be labelled "@bob" just
  like one sent to him."""
  project = _project(client, auth)
  unclear = _issue_project_invite(db, db.get(models.Project, project), "@bob", kind="link")
  db.get(models.ProjectInvite, unclear["id"]).kind = None
  db.commit()

  _delete(client, auth, project)
  asked = client.post(f"/api/projects/{project}/recover", headers=auth)
  assert asked.status_code == 409, asked.text
  detail = asked.json()["detail"]
  assert (detail["link_members"], detail["open_links"], detail["unclear_invites"]) == (0, 0, 1)
  assert client.post(f"/api/projects/{project}/recover?link_access=keep", headers=auth).status_code == 200
  db.expire_all()
  assert db.get(models.ProjectInvite, unclear["id"]).revoked_at is None

  # Beside a link that asks the question, the answer covers it too.
  _invite(client, auth, project)
  _delete(client, auth, project)
  detail = client.post(f"/api/projects/{project}/recover", headers=auth).json()["detail"]
  assert (detail["open_links"], detail["unclear_invites"]) == (1, 1)
  assert client.post(f"/api/projects/{project}/recover?link_access=end", headers=auth).status_code == 200
  assert _join(client, urlsplit(unclear["join_url"]).fragment, "Kim").status_code == 410


def test_a_second_tab_answering_otherwise_is_told_what_was_applied(client, auth, db):
  project = _project(client, auth)
  _sam_id, sam = _member(client, auth, project, "Sam")
  undo = _delete(client, auth, project)
  kept = client.post(f"/api/projects/{project}/recover?link_access=keep", headers=auth, json=undo)
  assert kept.status_code == 200, kept.text

  other = client.post(f"/api/projects/{project}/recover?link_access=end", headers=auth, json=undo)
  assert other.status_code == 409, other.text
  assert other.json()["detail"] == {
    "code": "link_access_settled", "link_access": "keep",
    "message": "Already restored, with the people who joined by link.",
  }
  assert client.get(f"/api/projects/{project}/collaboration", headers=sam).status_code == 200
  # The same answer again is a retry, and gets the same receipt.
  again = client.post(f"/api/projects/{project}/recover?link_access=keep", headers=auth, json=undo)
  assert again.status_code == 200
  assert datetime.fromisoformat(again.json()["completed_at"]) == datetime.fromisoformat(kept.json()["completed_at"])
