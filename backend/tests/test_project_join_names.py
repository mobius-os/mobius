"""Joining a project by link: the names people may use, and the invitations
the link route may spend (``routes/projects.redeem_project_invite``)."""

from __future__ import annotations

from urllib.parse import urlsplit

from app import models


def _project(client, auth, name="Shared"):
  return client.post("/api/projects", headers=auth, json={"name": name, "template_id": "blank"}).json()["id"]


def _invite(client, auth, project, invitee_name="Guest"):
  invite = client.post(f"/api/projects/{project}/invites", headers=auth, json={"invitee_name": invitee_name})
  assert invite.status_code in (200, 201), invite.text
  return invite.json()


def _secret(invite):
  return urlsplit(invite["join_url"]).fragment


def _join(client, secret, name):
  return client.post("/api/projects/invites/redeem", json={"invite": secret, "display_name": name})


def _member(client, auth, project, name):
  body = _join(client, _secret(_invite(client, auth, project)), name)
  assert body.status_code == 200, body.text
  return body.json()["member_id"]


def test_names_that_pose_as_someone_else_are_refused_and_the_link_still_works(client, auth, db):
  project = _project(client, auth)
  _member(client, auth, project, "Sam")
  handle_member = _member(client, auth, project, "Placeholder")
  # What accepting by @handle makes a member.
  row = db.get(models.ProjectMember, handle_member)
  row.display_name, row.handle = "@ana", "ana"
  db.commit()
  owner = db.query(models.Owner).first()
  secret = _secret(_invite(client, auth, project))
  for name in ["@ana", "ana", "Sam (owner)", "OWNER", "Möbius", "Project agent", "sam", " S\u200bam ", owner.username]:
    refused = _join(client, secret, name)
    assert refused.status_code == 422, (name, refused.text)
    assert isinstance(refused.json()["detail"], str)
  # None of those spent the invitation.
  joined = _join(client, secret, "Samira")
  assert joined.status_code == 200, joined.text


def test_invisible_characters_are_taken_out_of_a_name(client, auth, db):
  project = _project(client, auth)
  member_id = _member(client, auth, project, "Ka\u200bt\u202e  Lee")
  db.expire_all()
  assert db.get(models.ProjectMember, member_id).display_name == "Kat Lee"


def test_an_invitation_addressed_to_a_handle_is_not_spent_by_link(client, auth, db):
  from app.routes.projects import _issue_project_invite

  project = _project(client, auth)
  invite = _issue_project_invite(db, db.get(models.Project, project), "@ana")
  refused = _join(client, _secret(invite), "Ana")
  assert refused.status_code == 410
  db.expire_all()
  assert db.get(models.ProjectInvite, invite["id"]).consumed_at is None


def test_a_link_invitation_label_never_reads_as_a_handle(client, auth):
  project = _project(client, auth)
  invite = _invite(client, auth, project, invitee_name="@sam")
  assert invite["invitee_name"] == "sam"
  assert _join(client, _secret(invite), "Sam").status_code == 200
