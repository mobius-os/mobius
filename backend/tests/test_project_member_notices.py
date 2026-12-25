"""The owner hears when someone joins her project by link, or leaves it
(``routes/projects.notify_member_change``)."""

from __future__ import annotations

import threading
from urllib.parse import urlsplit

import pytest

from app import models, push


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


def test_a_guest_never_waits_for_the_owners_push_to_be_delivered(client, auth, db, monkeypatch):
  owner = db.query(models.Owner).first()
  db.add(models.PushSubscription(id="slow", owner_id=owner.id, endpoint="https://push.example/x", p256dh="k", auth="a"))
  db.commit()
  release, sent = threading.Event(), []

  def stalled(_subscription, payload):
    assert release.wait(30)
    sent.append(payload["title"])
    return True

  submit, deliveries = push._LATER_SENDS.submit, []

  def submitted(*args):
    deliveries.append(submit(*args))
    return deliveries[-1]

  monkeypatch.setattr(push._LATER_SENDS, "submit", submitted)
  monkeypatch.setattr("app.push.send_push", stalled)
  project = _project(client, auth)
  try:
    # Both answer while nothing has been delivered.
    _id, sam = _join(client, auth, project, "Sam")
    assert client.post(f"/api/projects/{project}/member-access/leave", headers=sam).status_code == 204
    assert sent == [] and len(_notices(db)) == len(deliveries) == 2
  finally:
    release.set()
  for delivery in deliveries:
    delivery.result(timeout=30)
  assert sorted(sent) == ["Someone joined “Garden” by link as “Sam”", "“Sam” left “Garden”"]


@pytest.mark.parametrize("first", ["another tab", "the owner"])
def test_a_leave_that_lost_to_another_ending_says_nothing(client, auth, db, monkeypatch, first):
  """The request was let in while the membership was live; it ended before
  this one ended it. Only the ending that happened is told."""
  from app.database import SessionLocal
  from app.routes import project_member_access, projects
  project = _project(client, auth)
  sam_id, sam = _join(client, auth, project, "Sam")
  end = projects.end_project_membership

  def raced(session, project_id, member, *, left_at_epoch):
    monkeypatch.setattr(project_member_access, "end_project_membership", end)
    with SessionLocal() as other:
      if first == "another tab":
        there = other.get(models.ProjectMember, sam_id)
        assert end(other, project_id, there, left_at_epoch=left_at_epoch)
        projects.notify_member_change(
          other, other.query(models.Owner).first(), other.get(models.Project, project_id), there, change="left",
        )
      else:
        projects.revoke_project_member(project_id, sam_id, None, other)
    return end(session, project_id, member, left_at_epoch=left_at_epoch)

  monkeypatch.setattr(project_member_access, "end_project_membership", raced)
  assert client.post(f"/api/projects/{project}/member-access/leave", headers=sam).status_code == 204
  left = [title for title, _target in _notices(db) if "left" in title]
  assert left == (["“Sam” left “Garden”"] if first == "another tab" else [])
  assert db.get(models.ProjectMember, sam_id).token_epoch == 1
