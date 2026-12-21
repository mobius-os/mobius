"""The owner hears when someone joins her project by link, or leaves it
(``routes/projects.notify_member_change``)."""

from __future__ import annotations

from urllib.parse import urlsplit

from app import models


def _project(client, auth, name="Garden"):
  return client.post("/api/projects", headers=auth, json={"name": name, "template_id": "blank"}).json()["id"]


def _join(client, auth, project, name):
  invite = client.post(f"/api/projects/{project}/invites", headers=auth, json={"invitee_name": "Guest"}).json()
  joined = client.post("/api/projects/invites/redeem", json={
    "invite": urlsplit(invite["join_url"]).fragment, "display_name": name,
  })
  assert joined.status_code == 200, joined.text
  body = joined.json()
  return body["member_id"], {"Authorization": f"Bearer {body['access_token']}"}


def _notices(db):
  db.expire_all()
  return [(row.title, row.target) for row in db.query(models.Notification).order_by(models.Notification.sent_at)]


def test_the_owner_hears_when_someone_joins_by_link_under_the_name_they_chose(client, auth, db):
  project = _project(client, auth)
  _join(client, auth, project, "Sam")
  assert _notices(db) == [("Someone joined “Garden” by link as “Sam”", f"/shell/?project={project}")]


def test_the_owner_hears_when_someone_leaves_but_not_when_she_removes_them(client, auth, db):
  project = _project(client, auth)
  _sam, sam = _join(client, auth, project, "Sam")
  kim_id, _kim = _join(client, auth, project, "Kim")
  assert client.post(f"/api/projects/{project}/member-access/leave", headers=sam).status_code == 204
  assert client.delete(f"/api/projects/{project}/members/{kim_id}", headers=auth).status_code == 204
  titles = [title for title, _target in _notices(db)]
  assert titles == [
    "Someone joined “Garden” by link as “Sam”",
    "Someone joined “Garden” by link as “Kim”",
    "“Sam” left “Garden”",
  ]


def test_a_long_name_is_shortened_in_the_notice(client, auth, db):
  project = _project(client, auth)
  _join(client, auth, project, "A" * 120)
  [(title, _target)] = _notices(db)
  assert len(title) < 160
  assert "…”" in title
