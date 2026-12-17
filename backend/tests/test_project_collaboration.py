"""Project invitations enforce revocable, role-scoped human access."""

from datetime import timedelta

from urllib.parse import urlsplit

from app import auth as auth_tokens
from app import models
from app.timeutil import now_naive_utc


def _project(client, auth, name="Shared workspace"):
  response = client.post(
    "/api/projects", headers=auth,
    json={"name": name, "template_id": "blank"},
  )
  assert response.status_code == 200, response.text
  return response.json()


def _invite(client, auth, project_id, name="A collaborator"):
  response = client.post(
    f"/api/projects/{project_id}/invites", headers=auth,
    json={"invitee_name": name},
  )
  assert response.status_code == 200, response.text
  payload = response.json()
  return payload, urlsplit(payload["join_url"]).fragment


def _redeem(client, secret, display_name="Sam"):
  response = client.post(
    "/api/projects/invites/redeem",
    json={"invite": secret, "display_name": display_name},
  )
  assert response.status_code == 200, response.text
  payload = response.json()
  return payload, {"Authorization": f"Bearer {payload['access_token']}"}


def test_an_invite_is_one_use_and_confined_to_one_project(
  client, auth, db,
):
  project = _project(client, auth)
  other = _project(client, auth, "Not shared")
  invite, secret = _invite(client, auth, project["id"])

  stored = db.get(models.ProjectInvite, invite["id"])
  assert stored.token_hash != secret
  assert secret not in stored.token_hash

  session, guest = _redeem(client, secret)
  assert session["role"] == "maintainer"
  assert client.post(
    "/api/projects/invites/redeem",
    json={"invite": secret, "display_name": "Replay"},
  ).status_code == 410

  detail = client.get(f"/api/projects/{project['id']}", headers=guest)
  assert detail.status_code == 200
  assert detail.json()["chats"] == []
  assert client.get("/api/projects", headers=guest).status_code == 403
  assert client.get(
    f"/api/projects/{other['id']}", headers=guest,
  ).status_code == 404

  write = client.put(
    f"/api/projects/{project['id']}/file?path=notes.txt", headers=guest,
    json={"content": "working together\n", "expected_revision": None},
  )
  assert write.status_code == 200, write.text
  missing_precondition = client.put(
    f"/api/projects/{project['id']}/file?path=notes.txt", headers=guest,
    json={"content": "unsafe overwrite\n"},
  )
  assert missing_precondition.status_code == 428
  assert client.get(
    f"/api/projects/{project['id']}/file?path=notes.txt", headers=guest,
  ).json()["content"] == "working together\n"


def test_every_member_is_a_full_collaborator_and_revocation_ends_the_session(
  client, auth,
):
  project = _project(client, auth)
  _invite_row, secret = _invite(client, auth, project["id"])
  session, guest = _redeem(client, secret)
  member_id = session["member_id"]

  # One kind of member: they edit and save versions, and have no role to change.
  assert session["role"] == "maintainer"
  assert client.put(
    f"/api/projects/{project['id']}/file?path=ok.txt", headers=guest,
    json={"content": "yes", "expected_revision": None},
  ).status_code == 200
  assert client.post(
    f"/api/projects/{project['id']}/git/init", headers=guest,
  ).status_code == 200
  assert client.patch(
    f"/api/projects/{project['id']}/members/{member_id}", headers=auth,
    json={"role": "viewer"},
  ).status_code in (404, 405)

  revoke = client.delete(
    f"/api/projects/{project['id']}/members/{member_id}", headers=auth,
  )
  assert revoke.status_code == 204
  denied = client.get(f"/api/projects/{project['id']}", headers=guest)
  assert denied.status_code == 401
  assert "revoked" in denied.json()["detail"].lower()


def test_project_file_download_requires_live_project_access(client, auth):
  project = _project(client, auth)
  other = _project(client, auth, "Another workspace")
  saved = client.put(
    f"/api/projects/{project['id']}/file?path=report.txt", headers=auth,
    json={"content": "private report", "expected_revision": None},
  )
  assert saved.status_code == 200
  _, secret = _invite(client, auth, project["id"])
  session, guest = _redeem(client, secret)
  url = f"/api/projects/{project['id']}/file?path=report.txt&download=true"

  assert client.get(url).status_code == 401
  allowed = client.get(url, headers=guest)
  assert allowed.status_code == 200
  assert allowed.content == b"private report"
  assert client.get(
    f"/api/projects/{other['id']}/file?path=report.txt&download=true",
    headers=guest,
  ).status_code == 404

  assert client.delete(
    f"/api/projects/{project['id']}/members/{session['member_id']}",
    headers=auth,
  ).status_code == 204
  assert client.get(url, headers=guest).status_code == 401


def test_presence_and_invite_revocation_are_visible_to_the_owner(client, auth):
  project = _project(client, auth)
  pending, _pending_secret = _invite(
    client, auth, project["id"], name="Taylor",
  )
  accepted, accepted_secret = _invite(
    client, auth, project["id"], name="Morgan",
  )
  session, guest = _redeem(client, accepted_secret, "Morgan")

  assert client.post(
    f"/api/projects/{project['id']}/presence", headers=auth,
  ).status_code == 204
  assert client.post(
    f"/api/projects/{project['id']}/presence", headers=guest,
  ).status_code == 204
  collaboration = client.get(
    f"/api/projects/{project['id']}/collaboration", headers=auth,
  ).json()
  assert collaboration["role"] == "owner"
  assert {member["id"] for member in collaboration["members"]} == {
    "owner", session["member_id"],
  }
  assert all(member["online"] for member in collaboration["members"])
  assert [invite["id"] for invite in collaboration["invites"]] == [pending["id"]]

  assert client.delete(
    f"/api/projects/{project['id']}/invites/{pending['id']}", headers=auth,
  ).status_code == 204
  collaboration = client.get(
    f"/api/projects/{project['id']}/collaboration", headers=auth,
  ).json()
  assert collaboration["invites"] == []
  assert accepted["id"] != pending["id"]


def test_human_and_agent_work_claims_are_project_scoped(client, auth):
  project = _project(client, auth)
  _invite_row, secret = _invite(client, auth, project["id"])
  session, guest = _redeem(client, secret, "Morgan")

  human = client.put(
    f"/api/projects/{project['id']}/work-claim", headers=guest,
    json={"path": "notes.md", "summary": "Editing notes.md"},
  )
  assert human.status_code == 200, human.text
  assert human.json()["actor_key"] == f"member:{session['member_id']}"

  chat = client.post(
    f"/api/projects/{project['id']}/chats", headers=auth,
    json={"title": "Builder", "recovery_request_id": "claim-builder"},
  ).json()
  agent = client.put(
    f"/api/projects/{project['id']}/work-claim", headers=auth,
    json={
      "chat_id": chat["id"], "path": "index.html",
      "summary": "Refreshing the homepage",
    },
  )
  assert agent.status_code == 200, agent.text
  assert agent.json()["actor_kind"] == "agent"

  visible = client.get(
    f"/api/projects/{project['id']}/work-claims", headers=guest,
  ).json()["claims"]
  assert {(row["actor_kind"], row["path"]) for row in visible} == {
    ("human", "notes.md"), ("agent", "index.html"),
  }

  outside = _project(client, auth, "Other project")
  assert client.get(
    f"/api/projects/{outside['id']}/work-claims", headers=guest,
  ).status_code == 404
  assert client.put(
    f"/api/projects/{project['id']}/work-claim", headers=guest,
    json={
      "chat_id": chat["id"], "summary": "Impersonate an agent",
    },
  ).status_code == 403


def test_expired_work_claim_can_be_refreshed(client, auth, db):
  project = _project(client, auth)
  created = client.put(
    f"/api/projects/{project['id']}/work-claim", headers=auth,
    json={"path": "notes.md", "summary": "Editing notes.md"},
  )
  assert created.status_code == 200, created.text

  claim = db.get(models.ProjectWorkClaim, created.json()["id"])
  claim.expires_at = now_naive_utc() - timedelta(seconds=1)
  db.commit()

  refreshed = client.put(
    f"/api/projects/{project['id']}/work-claim", headers=auth,
    json={"path": "done.md", "summary": "Editing done.md"},
  )
  assert refreshed.status_code == 200, refreshed.text
  assert refreshed.json()["id"] == created.json()["id"]
  assert refreshed.json()["path"] == "done.md"


def test_people_name_the_owner_by_their_handle_not_the_local_username(client, auth, monkeypatch):
  from app.routes import identity, projects

  async def handle(_db, _owner):
    return "ana"

  project = _project(client, auth)
  monkeypatch.setattr(projects, "_owner_labels", {})
  monkeypatch.setattr(identity, "owner_handle", handle)
  owner = client.get(f"/api/projects/{project['id']}/collaboration", headers=auth).json()["members"][0]
  assert owner["id"] == "owner" and owner["display_name"] == "@ana"

  async def unreachable(_db, _owner):
    raise RuntimeError("account service down")

  monkeypatch.setattr(projects, "_owner_labels", {})
  monkeypatch.setattr(identity, "owner_handle", unreachable)
  owner = client.get(f"/api/projects/{project['id']}/collaboration", headers=auth).json()["members"][0]
  assert owner["display_name"] and not owner["display_name"].startswith("@")


# -- a link guest's session, kept across tab closes ------------------------------------

def _renew(client, project_id, headers):
  return client.post(f"/api/projects/{project_id}/member-access/renew", headers=headers)


def _leave(client, project_id, headers):
  return client.post(f"/api/projects/{project_id}/member-access/leave", headers=headers)


def test_a_link_guest_renews_into_a_fresh_session_for_the_same_project_and_member(client, auth):
  project = _project(client, auth)
  other = _project(client, auth, "Not shared")
  _row, secret = _invite(client, auth, project["id"])
  session, guest = _redeem(client, secret)

  renewed = _renew(client, project["id"], guest)
  assert renewed.status_code == 200, renewed.text
  assert renewed.headers["cache-control"] == "no-store"
  claims = auth_tokens.decode_access_token(renewed.json()["access_token"])
  original = auth_tokens.decode_access_token(session["access_token"])
  assert claims["scope"] == "project_collaborator"
  assert (claims["project_id"], claims["project_member"], claims["member_epoch"]) == (
    project["id"], session["member_id"], original["member_epoch"],
  )
  assert claims["exp"] >= original["exp"]
  fresh = {"Authorization": f"Bearer {renewed.json()['access_token']}"}
  assert client.get(f"/api/projects/{project['id']}", headers=fresh).status_code == 200
  # Still confined to this one project.
  assert client.get("/api/projects", headers=fresh).status_code == 403
  assert client.get(f"/api/projects/{other['id']}", headers=fresh).status_code == 404
  assert _renew(client, other["id"], fresh).status_code == 404


def test_an_expired_guest_session_cannot_be_renewed(client, auth, db):
  project = _project(client, auth)
  _row, secret = _invite(client, auth, project["id"])
  session, _guest = _redeem(client, secret)
  owner = db.query(models.Owner).first()
  expired = auth_tokens.create_project_collaborator_token(
    owner_username=owner.username, owner_epoch=owner.token_epoch,
    project_id=project["id"], member_id=session["member_id"], member_epoch=0,
    expires_delta=timedelta(seconds=-5),
  )
  assert _renew(client, project["id"], {"Authorization": f"Bearer {expired}"}).status_code == 401


def test_removing_a_guest_voids_every_session_they_renewed(client, auth):
  project = _project(client, auth)
  _row, secret = _invite(client, auth, project["id"])
  session, guest = _redeem(client, secret)
  renewed = {"Authorization": f"Bearer {_renew(client, project['id'], guest).json()['access_token']}"}

  assert client.delete(
    f"/api/projects/{project['id']}/members/{session['member_id']}", headers=auth,
  ).status_code == 204
  for headers in (guest, renewed):
    assert client.get(f"/api/projects/{project['id']}", headers=headers).status_code == 401
    assert _renew(client, project["id"], headers).status_code == 401


def test_the_owner_has_no_member_session_to_renew_or_leave(client, auth):
  project = _project(client, auth)
  assert _renew(client, project["id"], auth).status_code == 403
  assert _leave(client, project["id"], auth).status_code == 403


def test_leaving_ends_the_guests_membership_on_the_server(client, auth):
  project = _project(client, auth)
  _row, sam_secret = _invite(client, auth, project["id"], name="Sam")
  _row, kim_secret = _invite(client, auth, project["id"], name="Kim")
  sam_session, sam = _redeem(client, sam_secret, "Sam")
  _kim_session, kim = _redeem(client, kim_secret, "Kim")
  renewed = {"Authorization": f"Bearer {_renew(client, project['id'], sam).json()['access_token']}"}

  assert _leave(client, project["id"], sam).status_code == 204
  # Every copy of their session ends at once, on every device.
  for headers in (sam, renewed):
    assert client.get(f"/api/projects/{project['id']}", headers=headers).status_code == 401
    assert _renew(client, project["id"], headers).status_code == 401
    assert _leave(client, project["id"], headers).status_code == 401
  # The owner sees them gone; the other guest keeps working.
  members = client.get(f"/api/projects/{project['id']}/collaboration", headers=auth).json()["members"]
  assert sam_session["member_id"] not in {member["id"] for member in members}
  assert client.get(f"/api/projects/{project['id']}", headers=kim).status_code == 200
  assert _renew(client, project["id"], kim).status_code == 200


def test_a_guest_leaves_only_their_own_project(client, auth):
  project = _project(client, auth)
  other = _project(client, auth, "Not shared")
  _row, secret = _invite(client, auth, project["id"])
  _session, guest = _redeem(client, secret)

  assert _leave(client, other["id"], guest).status_code == 404
  assert client.get(f"/api/projects/{project['id']}", headers=guest).status_code == 200


def test_leaving_refuses_a_cross_site_request(client, auth):
  project = _project(client, auth)
  _row, secret = _invite(client, auth, project["id"])
  _session, guest = _redeem(client, secret)

  refused = _leave(client, project["id"], {**guest, "Sec-Fetch-Site": "cross-site", "Origin": "https://evil.example"})
  assert refused.status_code == 403
  assert client.get(f"/api/projects/{project['id']}", headers=guest).status_code == 200


def test_a_deleted_project_renews_no_session_but_its_guest_can_still_leave(client, auth, db):
  project = _project(client, auth)
  _row, secret = _invite(client, auth, project["id"])
  session, guest = _redeem(client, secret)
  db.get(models.Project, project["id"]).deleted_at = now_naive_utc()
  db.commit()

  # No fresh session for a deleted project, so a kept one runs out.
  assert _renew(client, project["id"], guest).status_code == 404
  assert _leave(client, project["id"], guest).status_code == 204
  # Recovering the project does not bring back someone who left.
  db.get(models.Project, project["id"]).deleted_at = None
  db.commit()
  db.expire_all()
  assert db.get(models.ProjectMember, session["member_id"]).revoked_at is not None
  assert client.get(f"/api/projects/{project['id']}", headers=guest).status_code == 401
