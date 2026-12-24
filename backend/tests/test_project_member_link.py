"""A new link for someone already in the project by link
(``routes/projects.create_member_link``): the same person, not a new one."""

from __future__ import annotations

from datetime import timedelta
from urllib.parse import urlsplit

from app import models


def _project(client, auth):
  return client.post("/api/projects", headers=auth, json={"name": "Garden", "template_id": "blank"}).json()["id"]


def _redeem(client, invite, **body):
  return client.post("/api/projects/invites/redeem", json={"invite": urlsplit(invite["join_url"]).fragment, **body})


def _check(client, invite):
  return client.post("/api/projects/invites/check", json={"invite": urlsplit(invite["join_url"]).fragment})


def _join(client, auth, project, name):
  invite = client.post(f"/api/projects/{project}/invites", headers=auth, json={"invitee_name": None}).json()
  assert _check(client, invite).json() == {"member_name": None}
  body = _redeem(client, invite, display_name=name).json()
  return body["member_id"], {"Authorization": f"Bearer {body['access_token']}"}


def _new_link(client, auth, project, member):
  response = client.post(f"/api/projects/{project}/members/{member}/link", headers=auth)
  assert response.status_code == 200, response.text
  return response.json()


def _collaboration(client, headers, project):
  return client.get(f"/api/projects/{project}/collaboration", headers=headers).json()


def test_a_new_link_brings_a_guest_back_as_themselves_with_their_private_chats(client, auth, db):
  project = _project(client, auth)
  member, first = _join(client, auth, project, "Kim")
  chat = client.post(f"/api/projects/{project}/guest-chats", headers=first, json={}).json()["id"]
  link = _new_link(client, auth, project, member)
  assert _check(client, link).json() == {"member_name": "Kim"}
  back = _redeem(client, link)
  assert back.status_code == 200, back.text
  assert back.json()["member_id"] == member
  again = {"Authorization": f"Bearer {back.json()['access_token']}"}
  assert chat in [row["id"] for row in client.get(f"/api/projects/{project}/guest-chats", headers=again).json()]
  seen = _collaboration(client, again, project)
  assert [m["display_name"] for m in seen["members"] if m["you"]] == ["Kim"]
  assert len(seen["members"]) == 2  # nobody new
  # A browser where they are still signed in stays so.
  assert client.get(f"/api/projects/{project}/collaboration", headers=first).status_code == 200
  assert _redeem(client, link).status_code == 410  # used
  titles = [row.title for row in db.query(models.Notification).order_by(models.Notification.sent_at)]
  assert titles == ["Someone joined “Garden” by link as “Kim”", "“Kim” opened “Garden” with their new link"]


def test_an_unused_new_link_is_shown_as_that_persons_and_only_the_newest_works(client, auth):
  project = _project(client, auth)
  member, _kim = _join(client, auth, project, "Kim")
  old, new = _new_link(client, auth, project, member), _new_link(client, auth, project, member)
  [pending] = _collaboration(client, auth, project)["invites"]
  assert (pending["id"], pending["member_id"], pending["invitee_name"]) == (new["id"], member, "Kim")
  assert _redeem(client, old).status_code == 410
  assert client.delete(f"/api/projects/{project}/invites/{new['id']}", headers=auth).status_code == 204
  assert _check(client, new).status_code == 410 and _redeem(client, new).status_code == 410


def test_a_new_link_never_lets_a_removed_person_back_in(client, auth):
  project = _project(client, auth)
  member, _kim = _join(client, auth, project, "Kim")
  link = _new_link(client, auth, project, member)
  assert client.delete(f"/api/projects/{project}/members/{member}", headers=auth).status_code == 204
  assert _redeem(client, link, display_name="Kim").status_code == 410
  assert _collaboration(client, auth, project)["invites"] == []
  assert client.post(f"/api/projects/{project}/members/{member}/link", headers=auth).status_code == 404


def test_a_new_link_expires_like_any_other(client, auth, db):
  project = _project(client, auth)
  member, _kim = _join(client, auth, project, "Kim")
  link = _new_link(client, auth, project, member)
  row = db.get(models.ProjectInvite, link["id"])
  row.expires_at -= timedelta(days=8)
  db.commit()
  assert _check(client, link).status_code == 410 and _redeem(client, link).status_code == 410


def test_only_the_owner_makes_new_links_and_only_for_people_who_joined_by_link(client, auth, db):
  project = _project(client, auth)
  member, kim = _join(client, auth, project, "Kim")
  assert client.post(f"/api/projects/{project}/members/{member}/link", headers=kim).status_code in (401, 403)
  other = _project(client, auth)
  assert client.post(f"/api/projects/{other}/members/{member}/link", headers=auth).status_code == 404
  row = db.get(models.ProjectMember, member)
  row.handle, row.display_name = "kim", "@kim"
  db.commit()
  refused = client.post(f"/api/projects/{project}/members/{member}/link", headers=auth)
  assert refused.status_code == 409 and "own Möbius" in refused.json()["detail"]
  assert [m.get("by_link") for m in _collaboration(client, auth, project)["members"]] == [None, False]


def test_someone_new_still_needs_a_name_and_a_taken_one_says_how_to_come_back(client, auth):
  project = _project(client, auth)
  _join(client, auth, project, "Kim")
  invite = client.post(f"/api/projects/{project}/invites", headers=auth, json={"invitee_name": None}).json()
  assert _redeem(client, invite).status_code == 422
  taken = _redeem(client, invite, display_name="kim")
  assert taken.status_code == 422 and "a new link of your own" in taken.json()["detail"]
  assert _redeem(client, invite, display_name="Kim B").status_code == 200  # a refusal spends nothing


def test_a_link_says_when_its_project_was_deleted(client, auth):
  project = _project(client, auth)
  member, _kim = _join(client, auth, project, "Kim")
  link = _new_link(client, auth, project, member)
  assert client.delete(f"/api/projects/{project}", headers=auth).status_code in (200, 204)
  assert _check(client, link).status_code == 404 and _redeem(client, link).status_code == 404


def test_an_at_handle_invitation_is_never_taken_for_a_new_link(client, auth, db):
  """One can name a membership before it is used too."""
  project = _project(client, auth)
  member, kim = _join(client, auth, project, "Kim")
  link = _new_link(client, auth, project, member)
  row = db.get(models.ProjectInvite, link["id"])
  row.kind, row.invitee_name = "handle", "@kim"
  db.commit()
  [pending] = _collaboration(client, auth, project)["invites"]
  assert pending["member_id"] is None
  assert client.post(f"/api/projects/{project}/member-access/leave", headers=kim).status_code == 204
  assert [invite["id"] for invite in _collaboration(client, auth, project)["invites"]] == [link["id"]]
