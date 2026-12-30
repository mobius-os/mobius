"""Private app sharing: the sharer and invitee routes against a fake GitHub."""

from __future__ import annotations

import base64
import json
import re
import shutil

import httpx
import pytest

from app import community_publish, github_app_source, models, private_shares
from app.community_broker import CommunityBrokerError
from app.community_publish import CommunityPublicationError
from app.routes import private_shares as share_routes


SHARER = {"login": "sharer", "id": 7, "avatar_url": "https://avatars.test/sharer"}
ACCEPTED = "a" * 40
MANIFEST = base64.b64encode(json.dumps({"id": "pocket-list"}).encode()).decode()


class FakeGitHub:
  """Just enough of the GitHub REST API, in memory, recording every call."""

  def __init__(self) -> None:
    self.me = dict(SHARER)
    self.users = {
      "friend": {"login": "Friend", "id": 8, "avatar_url": "https://avatars.test/friend"},
      "pal": {"login": "pal", "id": 9, "avatar_url": "https://avatars.test/pal"},
    }
    self.repos: dict[str, dict] = {}
    self.main: dict[str, str] = {}
    self.commits: dict[str, str] = {}
    self.collaborators: dict[str, list[dict]] = {}
    self.invitations: dict[str, list[dict]] = {}
    self.received: list[dict] = []
    self.readable: set[str] = set()
    self.calls: list[tuple[str, str, dict | None]] = []
    # Set to a status to have GitHub refuse every request with it.
    self.failing: int | None = None
    self._next = 100

  def _id(self) -> int:
    self._next += 1
    return self._next

  def _sha(self) -> str:
    return format(self._id(), "040x")

  def repo(self, full_name: str, *, private: bool = True, description: str = "") -> dict:
    payload = {
      "id": self._id(), "full_name": full_name, "private": private,
      "owner": {"id": SHARER["id"], "login": full_name.split("/")[0]},
      "description": description, "default_branch": "main",
    }
    self.repos[full_name.casefold()] = payload
    return payload

  def invite(self, repository: dict, inviter: dict, *, expired: bool = False) -> dict:
    invitation = {
      "id": self._id(), "repository": repository, "inviter": inviter,
      "invitee": {"login": self.me["login"], "avatar_url": ""},
      "created_at": "2026-12-05T10:00:00Z", "expired": expired,
    }
    self.received.append(invitation)
    return invitation

  def handle(self, request: httpx.Request) -> httpx.Response:
    method, path = request.method, request.url.path
    body = json.loads(request.content) if request.content else None
    self.calls.append((method, path, body))
    assert request.headers["Authorization"] == "Bearer owner-token"

    def answer(status: int, payload=None) -> httpx.Response:
      return httpx.Response(status, json=payload) if payload is not None else httpx.Response(status)

    if self.failing:
      return answer(self.failing, {"message": "GitHub is having a bad day."})
    if path == "/user/repos" and method == "GET":
      # Collaborator access only: repositories others own that the owner can read.
      assert request.url.params.get("affiliation") == "collaborator"
      page = int(request.url.params.get("page") or 1)
      return answer(200, [] if page > 1 else [
        repo for key, repo in self.repos.items()
        if key in self.readable and repo["owner"]["login"] != self.me["login"]
        and (request.url.params.get("visibility") != "private" or repo["private"])
      ])
    if path == "/user":
      return answer(200, self.me)
    if match := re.fullmatch(r"/users/([^/]+)", path):
      user = self.users.get(match[1].casefold())
      return answer(200, user) if user else answer(404, {"message": "Not Found"})
    if path == "/user/repos" and method == "POST":
      return answer(201, self.repo(
        f"{self.me['login']}/{body['name']}",
        private=body["private"], description=body["description"],
      ))
    if path == "/user/repository_invitations" and method == "GET":
      return answer(200, self.received)
    if match := re.fullmatch(r"/user/repository_invitations/(\d+)", path):
      found = next((item for item in self.received if item["id"] == int(match[1])), None)
      if found is None:
        return answer(404, {"message": "Not Found"})
      self.received.remove(found)
      if method == "PATCH":
        self.readable.add(found["repository"]["full_name"].casefold())
      return answer(204)
    match = re.fullmatch(r"/repos/([^/]+/[^/]+)(/.*)?", path)
    assert match, (method, path)
    key, rest = match[1].casefold(), match[2] or ""
    repo = self.repos.get(key)
    if repo is None:
      return answer(404, {"message": "Not Found"})
    if rest == "" and method == "GET":
      if repo["owner"]["login"] != self.me["login"] and key not in self.readable:
        return answer(404, {"message": "Not Found"})
      return answer(200, repo)
    if rest == "" and method == "PATCH":
      repo.update(body)
      return answer(200, repo)
    if rest == "/git/ref/heads/main":
      if key not in self.main:
        return answer(409, {"message": "Git Repository is empty."})
      return answer(200, {"object": {"sha": self.main[key]}})
    if rest.startswith("/contents/"):
      sha = self._sha()
      self.commits[sha] = body["message"]
      self.main[key] = sha
      return answer(201, {"commit": {"sha": sha}})
    if match := re.fullmatch(r"/commits/([0-9a-f]{40})", rest):
      return answer(200, {"commit": {"message": self.commits[match[1]]}})
    if rest in ("/git/blobs", "/git/trees"):
      return answer(201, {"sha": self._sha()})
    if rest == "/git/commits":
      sha = self._sha()
      self.commits[sha] = body["message"]
      return answer(201, {"sha": sha})
    if rest == "/git/refs/heads/main" and method == "PATCH":
      self.main[key] = body["sha"]
      return answer(200, {"object": {"sha": body["sha"]}})
    if rest == "/collaborators" and method == "GET":
      return answer(200, self.collaborators.get(key, []))
    if rest == "/invitations" and method == "GET":
      return answer(200, self.invitations.get(key, []))
    if match := re.fullmatch(r"/invitations/(\d+)", rest):
      before = self.invitations.get(key, [])
      self.invitations[key] = [item for item in before if item["id"] != int(match[1])]
      return answer(204 if len(before) != len(self.invitations[key]) else 404)
    if match := re.fullmatch(r"/collaborators/([^/]+)", rest):
      login = match[1]
      people = self.collaborators.setdefault(key, [])
      if method == "DELETE":
        if login.casefold() == self.me["login"].casefold():
          self.readable.discard(key)
        self.collaborators[key] = [p for p in people if p["login"].casefold() != login.casefold()]
        return answer(204)
      assert method == "PUT" and body is None
      if any(p["login"].casefold() == login.casefold() for p in people):
        return answer(204)
      user = self.users[login.casefold()]
      invitation = {
        "id": self._id(), "invitee": user, "created_at": "2026-12-07T09:00:00Z",
        "expired": False,
      }
      self.invitations.setdefault(key, []).append(invitation)
      return answer(201, invitation)
    raise AssertionError((method, path, body))

  def wrote(self, method: str, suffix: str) -> list[dict | None]:
    return [body for m, path, body in self.calls if m == method and path.endswith(suffix)]


@pytest.fixture(autouse=True)
def _clean_share_state():
  for root in (private_shares._root(), community_publish._journal_root()):
    shutil.rmtree(root, ignore_errors=True)
  yield
  for root in (private_shares._root(), community_publish._journal_root()):
    shutil.rmtree(root, ignore_errors=True)


@pytest.fixture
def github(monkeypatch):
  fake = FakeGitHub()
  state = {"token": "owner-token", "login": "sharer", "scopes": ["repo", "workflow"]}
  monkeypatch.setattr(share_routes.github_auth, "read_state", lambda: dict(state))
  monkeypatch.setattr(share_routes.github_auth, "get_token", lambda: state["token"])
  # The real client, so what it checks before a write runs here too; only the network is replaced.
  real_client = github_app_source.github_api_client

  def fake_network(token, **kwargs):
    client = real_client(token, **kwargs)
    client._transport = httpx.MockTransport(fake.handle)
    return client
  monkeypatch.setattr(github_app_source, "github_api_client", fake_network)

  async def no_linked_identity(*_args, **_kwargs):
    raise CommunityBrokerError(409, "No linked identity.", "identity_required")

  monkeypatch.setattr(share_routes.community_broker, "request", no_linked_identity)
  fake.state = state
  return fake


@pytest.fixture
def snapshot(monkeypatch, tmp_path):
  current = {"accepted": ACCEPTED, "problems": []}

  def check(_app):
    files = [{"path": "mobius.json", "mode": "100644", "content_base64": MANIFEST}]
    return current["accepted"], files, list(current["problems"])

  monkeypatch.setattr(share_routes, "check_source_snapshot", check)
  monkeypatch.setattr(share_routes, "read_accepted_commit", lambda _app: current["accepted"])
  return current


@pytest.fixture
def pocket_list(db, tmp_path):
  app = models.App(
    name="Pocket List",
    description="A small shared list.",
    jsx_source="export default function App() { return null }",
    source_dir=str(tmp_path / "pocket-list"),
    slug="pocket-list",
    cross_app_access="none",
    share_with_apps="none",
    offline_capable=False,
  )
  db.add(app)
  db.commit()
  return app


def _share(client, auth, app_id, **body):
  return client.post(f"/api/private-shares/{app_id}", headers=auth, json=body or None)


def test_sharing_creates_a_private_repository_that_names_the_app(
  client, auth, github, snapshot, pocket_list,
):
  response = _share(client, auth, pocket_list.id)

  assert response.status_code == 200, response.text
  created = github.wrote("POST", "/user/repos")
  assert created == [{
    "name": "mobius-pocket-list",
    "description": "Möbius app · Pocket List: A small shared list.",
    "private": True,
    "auto_init": False,
  }]
  share = response.json()
  assert share == {
    "app_id": pocket_list.id,
    "app_name": "Pocket List",
    "repository": "sharer/mobius-pocket-list",
    "repository_url": "https://github.com/sharer/mobius-pocket-list",
    "sent_commit": ACCEPTED,
    "source_commit": share["source_commit"],
    "accepted_commit": ACCEPTED,
    "has_unsent_changes": False,
    "sent_at": share["sent_at"],
    "people": [],
    "people_available": True,
  }
  commit_message = github.wrote("POST", "/git/commits")[0]["message"]
  assert commit_message.startswith("Share Pocket List from Möbius")
  assert "[mobius-store-source:" in commit_message

  listed = client.get("/api/private-shares", headers=auth).json()
  assert listed["github"] == {"connected": True, "login": "sharer", "private_access": True}
  assert [item["repository"] for item in listed["shares"]] == ["sharer/mobius-pocket-list"]


def test_send_update_pushes_only_a_changed_accepted_revision(
  client, auth, github, snapshot, pocket_list,
):
  first = _share(client, auth, pocket_list.id).json()
  again = _share(client, auth, pocket_list.id, repository_name="ignored-once-shared")
  assert again.status_code == 200
  assert again.json()["source_commit"] == first["source_commit"]
  assert len(github.wrote("POST", "/git/commits")) == 1
  assert len(github.wrote("POST", "/user/repos")) == 1

  snapshot["accepted"] = "b" * 40
  pending = client.get("/api/private-shares", headers=auth).json()["shares"][0]
  assert pending["has_unsent_changes"] is True
  assert pending["sent_commit"] == ACCEPTED

  sent = _share(client, auth, pocket_list.id).json()
  assert sent["sent_commit"] == "b" * 40
  assert sent["has_unsent_changes"] is False
  assert sent["repository"] == "sharer/mobius-pocket-list"
  assert len(github.wrote("POST", "/git/commits")) == 2


def test_send_update_replaces_changes_an_invitee_pushed(
  client, auth, github, snapshot, pocket_list,
):
  first = _share(client, auth, pocket_list.id).json()
  key = "sharer/mobius-pocket-list"
  # An invitee with GitHub's personal-repository write access pushes on top,
  # even copying the release marker into their message.
  foreign = "f" * 40
  github.commits[foreign] = github.commits[first["source_commit"]] + "\nsneaky"
  github.main[key] = foreign

  sent = _share(client, auth, pocket_list.id)

  assert sent.status_code == 200, sent.text
  assert sent.json()["source_commit"] not in (first["source_commit"], foreign)
  assert github.main[key] == sent.json()["source_commit"]
  assert len(github.wrote("POST", "/git/commits")) == 2


def test_sharing_needs_private_repository_access(client, auth, github, snapshot, pocket_list):
  github.state["scopes"] = ["public_repo", "workflow"]

  response = _share(client, auth, pocket_list.id)

  assert response.status_code == 409
  assert response.json()["code"] == "github_private_access_required"
  assert response.json()["detail"]
  assert github.calls == []
  listed = client.get("/api/private-shares", headers=auth).json()
  assert listed["github"]["private_access"] is False


def test_an_app_already_published_publicly_is_not_shared_privately(
  client, auth, github, snapshot, pocket_list,
):
  community_publish.write_publication_journal(community_publish.new_publication_journal(
    local_app_id=community_publish.local_app_id(pocket_list),
    accepted_commit=ACCEPTED,
    repository_name="pocket-list",
    repository="sharer/pocket-list",
    source_commit_sha="c" * 40,
  ))

  response = _share(client, auth, pocket_list.id)

  assert response.status_code == 409
  assert response.json()["code"] == "app_published_publicly"
  assert github.calls == []


def test_sharing_reports_every_source_problem_and_sends_nothing(
  client, auth, github, snapshot, pocket_list,
):
  snapshot["problems"] = [
    CommunityPublicationError("A likely credential was found in a.js.", "secret_detected"),
    CommunityPublicationError("mobius.json is missing fields.", "invalid_manifest"),
  ]

  response = _share(client, auth, pocket_list.id)

  assert response.status_code == 422
  assert response.json()["code"] == "publication_check_failed"
  assert response.json()["problems"] == [
    {"code": "secret_detected", "message": "A likely credential was found in a.js."},
    {"code": "invalid_manifest", "message": "mobius.json is missing fields."},
  ]
  assert github.calls == []


def test_an_app_without_an_accepted_revision_cannot_be_shared(
  client, auth, github, monkeypatch, pocket_list,
):
  def unreadable(_app):
    raise CommunityPublicationError("No source.", "source_unavailable", 409)

  monkeypatch.setattr(share_routes, "check_source_snapshot", unreadable)

  response = _share(client, auth, pocket_list.id)

  assert response.status_code == 409
  assert response.json()["code"] == "no_accepted_commit"


def test_an_app_whose_folder_cannot_be_opened_keeps_the_list_of_shares(
  client, auth, github, snapshot, pocket_list, monkeypatch, tmp_path,
):
  assert _share(client, auth, pocket_list.id).status_code == 200

  def refused(_repo):
    raise PermissionError("not allowed")

  (tmp_path / "pocket-list").mkdir(exist_ok=True)
  monkeypatch.setattr(community_publish.app_git, "is_repo", refused)
  monkeypatch.setattr(share_routes, "read_accepted_commit", community_publish.read_accepted_commit)
  listed = client.get("/api/private-shares", headers=auth)
  assert listed.status_code == 200, listed.text
  [share] = listed.json()["shares"]
  assert (share["accepted_commit"], share["has_unsent_changes"]) == (None, False)


def test_a_public_repository_of_the_same_name_is_never_reused(
  client, auth, github, snapshot, pocket_list,
):
  github.repo("sharer/mobius-pocket-list", private=False)

  response = _share(client, auth, pocket_list.id)

  assert response.status_code == 409
  assert response.json()["code"] == "repository_unavailable"
  assert github.wrote("POST", "/git/commits") == []


def test_inviting_people_asks_github_for_its_personal_repository_access_and_reports_status(
  client, auth, github, snapshot, pocket_list,
):
  people = f"/api/private-shares/{pocket_list.id}/people"
  not_yet = client.post(people, headers=auth, json={"login": "friend"})
  assert (not_yet.status_code, not_yet.json()["code"]) == (409, "not_shared_yet")

  _share(client, auth, pocket_list.id)
  myself = client.post(people, headers=auth, json={"login": "Sharer"})
  assert (myself.status_code, myself.json()["code"]) == (409, "cannot_invite_self")
  nobody = client.post(people, headers=auth, json={"login": "nobody-here"})
  assert (nobody.status_code, nobody.json()["code"]) == (404, "github_user_not_found")

  invited = client.post(people, headers=auth, json={"login": "friend"})

  assert invited.status_code == 200, invited.text
  assert invited.json() == {
    "login": "Friend",
    "avatar_url": "https://avatars.test/friend",
    "status": "invited",
    "invited_at": "2026-12-07T09:00:00Z",
    "expires_at": "2026-12-14T09:00:00+00:00",
  }
  assert github.wrote("PUT", "/collaborators/Friend") == [None]

  key = "sharer/mobius-pocket-list"
  github.invitations[key] = []
  github.collaborators[key] = [
    {"login": "sharer", "avatar_url": ""},
    {"login": "Friend", "avatar_url": "https://avatars.test/friend"},
  ]
  share = client.get("/api/private-shares", headers=auth).json()["shares"][0]
  assert share["people"] == [{
    "login": "Friend",
    "avatar_url": "https://avatars.test/friend",
    "status": "joined",
    "invited_at": "2026-12-07T09:00:00Z",
    "expires_at": None,
  }]


def test_inviting_an_expired_person_again_sends_a_fresh_invitation(
  client, auth, github, snapshot, pocket_list,
):
  _share(client, auth, pocket_list.id)
  key = "sharer/mobius-pocket-list"
  github.invitations[key] = [{
    "id": 55, "invitee": github.users["pal"], "created_at": "2026-11-01T00:00:00Z",
    "expired": True,
  }]
  listed = client.get("/api/private-shares", headers=auth).json()["shares"][0]
  assert [person["status"] for person in listed["people"]] == ["expired"]

  again = client.post(
    f"/api/private-shares/{pocket_list.id}/people", headers=auth, json={"login": "pal"},
  )

  assert again.status_code == 200
  assert again.json()["status"] == "invited"
  assert ("DELETE", f"/repos/{key}/invitations/55", None) in github.calls
  assert [item["expired"] for item in github.invitations[key]] == [False]


def test_sent_invites_distinguish_github_evidence_from_missing_status(
  client, auth, github, snapshot, pocket_list,
):
  _share(client, auth, pocket_list.id)
  path = f"/api/private-shares/{pocket_list.id}/people"
  key = "sharer/mobius-pocket-list"
  assert client.post(path, headers=auth, json={"login": "friend"}).status_code == 200
  assert client.post(path, headers=auth, json={"login": "pal"}).status_code == 200

  def get_share():
    response = client.get("/api/private-shares", headers=auth)
    assert response.status_code == 200, response.text
    return response.json()["shares"][0]

  def sent(share):
    return {entry["login"]: entry["status"] for entry in share["sent_invites"]}

  assert sent(get_share()) == {"Friend": "invited", "pal": "invited"}
  friend, pal = github.invitations[key]
  pal["expired"] = True
  github.invitations[key] = [pal]
  github.collaborators[key] = [friend["invitee"], {"login": "manual-collaborator"}]
  assert sent(get_share()) == {"Friend": "joined", "pal": "expired"}

  github.invitations[key] = []
  share = get_share()
  assert sent(share) == {"Friend": "joined", "pal": "closed"}
  assert {entry["login"] for entry in share["people"]} == {"Friend", "manual-collaborator"}

  del github.repos[key]
  share = get_share()
  assert share["people_available"] is False
  assert sent(share) == {"Friend": "unknown", "pal": "unknown"}


def test_removing_a_person_cancels_their_invitation_and_access(
  client, auth, github, snapshot, pocket_list,
):
  _share(client, auth, pocket_list.id)
  client.post(
    f"/api/private-shares/{pocket_list.id}/people", headers=auth, json={"login": "friend"},
  )

  removed = client.delete(f"/api/private-shares/{pocket_list.id}/people/Friend", headers=auth)

  assert removed.status_code == 204
  key = "sharer/mobius-pocket-list"
  assert github.invitations[key] == []
  assert any(
    method == "DELETE" and path == f"/repos/{key}/collaborators/Friend"
    for method, path, _ in github.calls
  )


def test_stop_sharing_removes_everyone_but_keeps_the_private_repository(
  client, auth, github, snapshot, pocket_list,
):
  _share(client, auth, pocket_list.id)
  key = "sharer/mobius-pocket-list"
  client.post(
    f"/api/private-shares/{pocket_list.id}/people", headers=auth, json={"login": "friend"},
  )
  github.collaborators[key] = [{"login": "pal", "avatar_url": ""}]

  stopped = client.delete(f"/api/private-shares/{pocket_list.id}", headers=auth)

  assert stopped.status_code == 204
  assert github.invitations[key] == []
  assert github.collaborators[key] == []
  assert key in github.repos
  assert not any(
    method == "DELETE" and path == f"/repos/{key}" for method, path, _ in github.calls
  )
  assert client.get("/api/private-shares", headers=auth).json()["shares"] == []
  assert client.delete(f"/api/private-shares/{pocket_list.id}", headers=auth).status_code == 204


def test_mutations_refuse_cross_site_requests(client, auth, github, snapshot, pocket_list):
  response = client.post(
    f"/api/private-shares/{pocket_list.id}",
    headers={**auth, "Sec-Fetch-Site": "cross-site"},
  )
  assert response.status_code == 403
  assert github.calls == []


def test_the_store_needs_both_its_app_grants(client, db, owner_token, github):
  from test_app_fixtures import mint_app_token

  store = models.App(
    name="Store-shaped caller", description="",
    jsx_source="export default function App() { return null }",
    source_dir="/tmp/store-shaped-caller", slug="store-shaped-caller",
    cross_app_access="none", share_with_apps="none", offline_capable=False,
    manage_apps=True, github_access=False,
  )
  db.add(store)
  db.commit()
  headers = {"Authorization": "Bearer " + mint_app_token(store.id)}

  assert client.get("/api/private-shares", headers=headers).status_code == 403
  assert client.get("/api/private-invites", headers=headers).status_code == 403
  store.github_access = True
  db.commit()
  assert client.get("/api/private-shares", headers=headers).status_code == 200
  assert client.get("/api/private-invites", headers=headers).status_code == 200


def _shared_repository(github: FakeGitHub, name: str, description: str, *, private=True):
  repository = {
    "id": github._id(), "full_name": name, "private": private,
    "description": description,
  }
  stored = github.repo(name, private=private, description=description)
  stored["id"] = repository["id"]
  stored["owner"] = {"id": 99, "login": name.split("/")[0]}
  return repository


def test_invites_lists_only_private_moebius_app_invitations(client, auth, github):
  github.me = {"login": "friend", "id": 8}
  inviter = {"login": "sharer", "avatar_url": "https://avatars.test/sharer"}
  app_repo = _shared_repository(
    github, "sharer/mobius-pocket-list", "Möbius app · Pocket List: A small shared list.",
  )
  wanted = github.invite(app_repo, inviter)
  github.invite(_shared_repository(github, "sharer/notes", "Plain repository"), inviter)
  github.invite(_shared_repository(
    github, "sharer/public-app", "Möbius app · Public: shown elsewhere", private=False,
  ), inviter)
  github.invite(_shared_repository(
    github, "sharer/old-app", "Möbius app · Old App",
  ), inviter, expired=True)

  response = client.get("/api/private-invites", headers=auth)

  assert response.status_code == 200
  invites = response.json()["invites"]
  assert [invite["repository"] for invite in invites] == [
    "sharer/mobius-pocket-list", "sharer/old-app",
  ]
  assert invites[0] == {
    "id": wanted["id"],
    "repository": "sharer/mobius-pocket-list",
    "from": inviter,
    "app_name": "Pocket List",
    "summary": "A small shared list.",
    "invited_at": "2026-12-05T10:00:00Z",
    "expired": False,
  }
  assert invites[1]["summary"] == "" and invites[1]["expired"] is True


def test_accepting_an_invite_returns_the_manifest_to_install(client, auth, github):
  github.me = {"login": "friend", "id": 8}
  inviter = {"login": "sharer", "avatar_url": "https://avatars.test/sharer"}
  app_repo = _shared_repository(
    github, "sharer/mobius-pocket-list", "Möbius app · Pocket List: A small shared list.",
  )
  invitation = github.invite(app_repo, inviter)
  expired = github.invite(_shared_repository(
    github, "sharer/old-app", "Möbius app · Old App",
  ), inviter, expired=True)

  late = client.post(f"/api/private-invites/{expired['id']}/accept", headers=auth)
  assert (late.status_code, late.json()["code"]) == (409, "invite_expired")
  missing = client.post("/api/private-invites/1/accept", headers=auth)
  assert (missing.status_code, missing.json()["code"]) == (404, "invite_not_found")

  accepted = client.post(f"/api/private-invites/{invitation['id']}/accept", headers=auth)

  assert accepted.status_code == 200, accepted.text
  assert accepted.json() == {
    "repository": "sharer/mobius-pocket-list",
    "manifest_url": "https://raw.githubusercontent.com/sharer/mobius-pocket-list/main/mobius.json",
  }
  received = private_shares.find_received("sharer/mobius-pocket-list")
  assert received.from_login == "sharer"
  assert received.repository_id == app_repo["id"]
  assert received.app_name == "Pocket List"


def test_declining_and_leaving_reach_github(client, auth, github):
  github.me = {"login": "friend", "id": 8}
  inviter = {"login": "sharer", "avatar_url": ""}
  app_repo = _shared_repository(github, "sharer/mobius-pocket-list", "Möbius app · Pocket List")
  invitation = github.invite(app_repo, inviter)

  declined = client.post(f"/api/private-invites/{invitation['id']}/decline", headers=auth)
  assert declined.status_code == 204
  assert github.received == []

  github.readable.add("sharer/mobius-pocket-list")
  left = client.post(
    "/api/private-invites/leave", headers=auth,
    json={"repository": "sharer/mobius-pocket-list"},
  )
  assert left.status_code == 204
  assert (
    "DELETE", "/repos/sharer/mobius-pocket-list/collaborators/friend", None,
  ) in github.calls

  _shared_repository(github, "sharer/notes", "Plain repository")
  github.readable.add("sharer/notes")
  refused = client.post(
    "/api/private-invites/leave", headers=auth, json={"repository": "sharer/notes"},
  )
  assert (refused.status_code, refused.json()["code"]) == (404, "share_not_found")


def test_received_apps_say_whether_access_remains(client, auth, github, db):
  github.me = {"login": "friend", "id": 8}
  kept = _shared_repository(github, "sharer/kept-app", "Möbius app · Kept")
  lost = _shared_repository(github, "sharer/lost-app", "Möbius app · Lost")
  github.readable.add("sharer/kept-app")
  for repository in (kept, lost):
    private_shares.write_received(private_shares.new_received(
      repository=repository["full_name"], repository_id=repository["id"],
      from_login="sharer", from_avatar_url="",
    ))
  rows = []
  for slug, repository in (("kept-app", kept), ("lost-app", lost), ("other", None)):
    row = models.App(
      name=slug, description="", jsx_source="", source_dir=f"/tmp/{slug}", slug=slug,
      cross_app_access="none", share_with_apps="none", offline_capable=False,
      manifest_url=(
        f"https://raw.githubusercontent.com/{repository['full_name']}/main/mobius.json"
        if repository else "https://raw.githubusercontent.com/someone/other/main/mobius.json"
      ),
    )
    db.add(row)
    rows.append(row)
  db.commit()

  response = client.get("/api/private-invites/received", headers=auth)

  assert response.status_code == 200
  assert response.json() == {
    "apps": [
      {"app_id": rows[0].id, "repository": "sharer/kept-app", "from_login": "sharer", "access": "ok"},
      {"app_id": rows[1].id, "repository": "sharer/lost-app", "from_login": "sharer", "access": "removed"},
    ],
    "pending": [],
  }
  # GitHub's collaborator list already shows the kept app is readable.
  assert ("GET", "/repos/sharer/kept-app", None) not in github.calls


def _installed(db, slug: str, repository: str) -> models.App:
  row = models.App(
    name=slug, description="", jsx_source="", source_dir=f"/tmp/{slug}", slug=slug,
    cross_app_access="none", share_with_apps="none", offline_capable=False,
    manifest_url=f"https://raw.githubusercontent.com/{repository}/main/mobius.json",
  )
  db.add(row)
  db.commit()
  return row


def test_accepted_apps_not_installed_yet_are_pending_however_they_were_accepted(
  client, auth, github, db,
):
  github.me = {"login": "friend", "id": 8}
  inviter = {"login": "sharer", "avatar_url": "https://avatars.test/sharer"}
  # Accepted here, through the Store.
  here = _shared_repository(github, "sharer/mobius-plants", "Möbius app · Plant Diary: Water reminders.")
  invitation = github.invite(here, inviter)
  assert client.post(f"/api/private-invites/{invitation['id']}/accept", headers=auth).status_code == 200
  # Accepted from GitHub's own invitation email: the Store never saw it.
  _shared_repository(github, "maya/mobius-trip", "Möbius app · Trip Splitter: Split costs.")
  github.readable.add("maya/mobius-trip")
  # Installed, left, and taken away again: none of these is waiting.
  installed = _shared_repository(github, "sharer/mobius-notes", "Möbius app · Notes")
  github.readable.add("sharer/mobius-notes")
  left = _shared_repository(github, "sharer/mobius-left", "Möbius app · Left")
  gone = _shared_repository(github, "sharer/mobius-gone", "Möbius app · Gone")
  for repository in (installed, left, gone):
    record = private_shares.new_received(
      repository=repository["full_name"], repository_id=repository["id"],
      from_login="sharer", from_avatar_url="",
    )
    if repository is left:
      record.left_at = "2026-12-07T10:00:00+00:00"
    private_shares.write_received(record)
  github.readable.add("sharer/mobius-left")
  # Someone else's plain private repository is not an app.
  _shared_repository(github, "maya/diary", "Private notes")
  github.readable.add("maya/diary")
  notes = _installed(db, "notes", "sharer/mobius-notes")

  response = client.get("/api/private-invites/received", headers=auth)

  assert response.status_code == 200, response.text
  body = response.json()
  assert body["apps"] == [
    {"app_id": notes.id, "repository": "sharer/mobius-notes", "from_login": "sharer", "access": "ok"},
  ]
  pending = {entry["repository"]: entry for entry in body["pending"]}
  assert set(pending) == {"sharer/mobius-plants", "maya/mobius-trip"}
  assert pending["sharer/mobius-plants"] | {"accepted_at": None} == {
    "repository": "sharer/mobius-plants",
    "repository_id": here["id"],
    "from_login": "sharer",
    "from_avatar_url": "https://avatars.test/sharer",
    "app_name": "Plant Diary",
    "accepted_at": None,
    "manifest_url": "https://raw.githubusercontent.com/sharer/mobius-plants/main/mobius.json",
    "access": "ok",
  }
  trip = pending["maya/mobius-trip"]
  assert (trip["from_login"], trip["app_name"], trip["access"]) == ("maya", "Trip Splitter", "ok")
  assert trip["manifest_url"] == "https://raw.githubusercontent.com/maya/mobius-trip/main/mobius.json"
  # The GitHub-side accept now has a record, so who shared it is known and
  # its install takes only a head the sharer pushed.
  adopted = private_shares.find_received("maya/mobius-trip")
  assert (adopted.from_login, adopted.app_name, adopted.left_at) == ("maya", "Trip Splitter", "")
  assert private_shares.find_received("sharer/mobius-left").left_at
  assert private_shares.find_received("maya/diary") is None

  # Installing it moves it from pending to apps.
  trip_app = _installed(db, "trip", "maya/mobius-trip")
  again = client.get("/api/private-invites/received", headers=auth).json()
  assert [entry["repository"] for entry in again["pending"]] == ["sharer/mobius-plants"]
  assert {"app_id": trip_app.id, "repository": "maya/mobius-trip", "from_login": "maya", "access": "ok"} in again["apps"]


@pytest.mark.parametrize("refusal", ["no_private_access", "disconnected", 401, 502])
def test_received_apps_answer_from_records_when_github_cannot_be_asked(
  client, auth, github, db, refusal,
):
  github.me = {"login": "friend", "id": 8}
  kept = _shared_repository(github, "sharer/kept-app", "Möbius app · Kept")
  waiting = _shared_repository(github, "sharer/waiting-app", "Möbius app · Waiting")
  for repository in (kept, waiting):
    private_shares.write_received(private_shares.new_received(
      repository=repository["full_name"], repository_id=repository["id"],
      from_login="sharer", from_avatar_url="", app_name=repository["full_name"].split("/")[1],
    ))
  github.readable.update({"sharer/kept-app", "sharer/waiting-app"})
  app = _installed(db, "kept-app", "sharer/kept-app")
  if refusal == "no_private_access":
    github.state["scopes"] = ["public_repo"]
  elif refusal == "disconnected":
    github.state["token"] = None
  else:
    github.failing = refusal

  response = client.get("/api/private-invites/received", headers=auth)

  assert response.status_code == 200, response.text
  assert response.json() == {
    "apps": [{"app_id": app.id, "repository": "sharer/kept-app", "from_login": "sharer", "access": "unknown"}],
    "pending": [{
      "repository": "sharer/waiting-app",
      "repository_id": waiting["id"],
      "from_login": "sharer",
      "from_avatar_url": "",
      "app_name": "waiting-app",
      "accepted_at": private_shares.find_received("sharer/waiting-app").accepted_at,
      "manifest_url": "https://raw.githubusercontent.com/sharer/waiting-app/main/mobius.json",
      "access": "unknown",
    }],
  }
  if not isinstance(refusal, int):
    assert github.calls == []


def test_invite_routes_need_private_repository_access(client, auth, github):
  github.state["scopes"] = ["public_repo"]
  for method, path in (
    ("get", "/api/private-invites"),
    ("post", "/api/private-invites/1/accept"),
    ("post", "/api/private-invites/1/decline"),
  ):
    response = getattr(client, method)(path, headers=auth)
    assert response.status_code == 409, path
    assert response.json()["code"] == "github_private_access_required"
  assert github.calls == []


def test_share_description_round_trips_names_with_colons():
  description = private_shares.share_description("Plan: Week", "Line one\nline two")
  assert description == "Möbius app · Plan - Week: Line one line two"
  assert private_shares.parse_share_description(description) == ("Plan - Week", "Line one line two")
  assert len(private_shares.share_description("x", "y" * 1000)) == 350
  assert private_shares.parse_share_description("Some other repository") is None


# --- A share made again after its repository was deleted -------------------------


def _record(repository: dict, accepted_at: str) -> private_shares.ReceivedRecord:
  record = private_shares.new_received(
    repository=repository["full_name"], repository_id=repository["id"],
    from_login="sharer", from_avatar_url="", app_name="Pocket List",
  )
  record.accepted_at = accepted_at
  return record


def _deleted_and_shared_again(github: FakeGitHub) -> tuple[dict, dict]:
  """An accepted share whose repository the sharer deleted and created again."""
  github.me = {"login": "friend", "id": 8}
  first = _shared_repository(github, "sharer/mobius-pocket-list", "Möbius app · Pocket List")
  private_shares.write_received(_record(first, "2026-12-01T10:00:00+00:00"))
  github.repos.pop("sharer/mobius-pocket-list")
  again = _shared_repository(github, "sharer/mobius-pocket-list", "Möbius app · Pocket List")
  assert again["id"] != first["id"]
  return first, again


def test_accepting_a_share_made_again_replaces_the_deleted_repositorys_record(
  client, auth, github,
):
  _, again = _deleted_and_shared_again(github)
  invitation = github.invite(again, {"login": "sharer", "avatar_url": ""})

  accepted = client.post(f"/api/private-invites/{invitation['id']}/accept", headers=auth)

  assert accepted.status_code == 200, accepted.text
  assert [record.repository_id for record in private_shares.list_received()] == [again["id"]]
  pending = client.get("/api/private-invites/received", headers=auth).json()["pending"]
  assert [entry["repository_id"] for entry in pending] == [again["id"]]


def test_a_share_made_again_and_accepted_on_github_replaces_the_deleted_repositorys_record(
  client, auth, github,
):
  _, again = _deleted_and_shared_again(github)
  github.readable.add("sharer/mobius-pocket-list")

  response = client.get("/api/private-invites/received", headers=auth)

  assert response.status_code == 200, response.text
  assert response.json()["apps"] == []
  assert [entry["repository_id"] for entry in response.json()["pending"]] == [again["id"]]
  assert [record.repository_id for record in private_shares.list_received()] == [again["id"]]
  # Installs of it now ask GitHub about the repository that exists.
  assert private_shares.received_for_source(
    "https://raw.githubusercontent.com/sharer/mobius-pocket-list/main/mobius.json", None,
  ).repository_id == again["id"]


def test_saving_an_older_record_never_replaces_a_newer_share_of_its_name(github):
  first, again = _deleted_and_shared_again(github)
  private_shares.write_received(_record(again, "2026-12-05T10:00:00+00:00"))
  assert [r.repository_id for r in private_shares.list_received()] == [again["id"]]

  older = _record(first, "2026-12-01T10:00:00+00:00")
  older.left_at = "2026-12-06T10:00:00+00:00"
  private_shares.write_received(older)

  assert sorted(r.repository_id for r in private_shares.list_received()) == sorted(
    [first["id"], again["id"]],
  )


def test_sending_an_update_after_the_repository_was_deleted_records_the_new_one(
  client, auth, github, snapshot, pocket_list,
):
  first = _share(client, auth, pocket_list.id)
  assert first.status_code == 200, first.text
  old_id = private_shares.read_share(pocket_list.id, pocket_list.slug).repository_id
  github.repos.pop("sharer/mobius-pocket-list")
  github.main.pop("sharer/mobius-pocket-list", None)

  sent = _share(client, auth, pocket_list.id)

  assert sent.status_code == 200, sent.text
  record = private_shares.read_share(pocket_list.id, pocket_list.slug)
  assert record.repository_id == github.repos["sharer/mobius-pocket-list"]["id"] != old_id
  assert record.repository == "sharer/mobius-pocket-list"


# --- A share acts only on its own repository, by GitHub's id --------------------


def _name_taken_by_another(github: FakeGitHub) -> str:
  """The share's repository was deleted, and an unrelated one took its name."""
  key = "sharer/mobius-pocket-list"
  github.repos.pop(key)
  github.repo(key, description="Someone's own project")
  unrelated = "e" * 40
  github.commits[unrelated] = "My own work"
  github.main[key] = unrelated
  github.collaborators[key] = [{"login": "pal", "avatar_url": ""}]
  github.invitations[key] = [{
    "id": 56, "invitee": github.users["friend"], "created_at": "2026-12-07T09:00:00Z",
    "expired": False,
  }]
  return key


def test_send_update_never_writes_to_another_repository_of_the_shares_name(
  client, auth, github, snapshot, pocket_list,
):
  _share(client, auth, pocket_list.id)
  shared = private_shares.read_share(pocket_list.id, pocket_list.slug)
  key = _name_taken_by_another(github)
  github.calls.clear()
  snapshot["accepted"] = "b" * 40

  sent = _share(client, auth, pocket_list.id)

  assert sent.status_code == 409, sent.text
  assert sent.json()["code"] == "repository_unavailable"
  assert github.main[key] == "e" * 40
  assert github.repos[key]["description"] == "Someone's own project"
  assert not [call for call in github.calls if call[0] != "GET"]
  assert private_shares.read_share(pocket_list.id, pocket_list.slug) == shared


@pytest.mark.parametrize("change", ["invite", "remove"])
def test_people_are_never_changed_on_another_repository_of_the_shares_name(
  client, auth, github, snapshot, pocket_list, change,
):
  _share(client, auth, pocket_list.id)
  key = _name_taken_by_another(github)
  github.calls.clear()

  if change == "invite":
    response = client.post(
      f"/api/private-shares/{pocket_list.id}/people", headers=auth, json={"login": "pal"},
    )
  else:
    response = client.delete(
      f"/api/private-shares/{pocket_list.id}/people/Friend", headers=auth,
    )

  assert response.status_code == 409, response.text
  assert response.json()["code"] == "repository_unavailable"
  assert not [call for call in github.calls if call[0] != "GET"]
  assert [p["login"] for p in github.collaborators[key]] == ["pal"]
  assert [item["id"] for item in github.invitations[key]] == [56]
  listed = client.get("/api/private-shares", headers=auth).json()["shares"][0]
  assert (listed["people"], listed["people_available"]) == ([], False)


def test_stopping_a_share_whose_name_was_taken_leaves_that_repository_alone(
  client, auth, github, snapshot, pocket_list,
):
  _share(client, auth, pocket_list.id)
  key = _name_taken_by_another(github)
  github.calls.clear()

  stopped = client.delete(f"/api/private-shares/{pocket_list.id}", headers=auth)

  assert stopped.status_code == 204
  assert not [call for call in github.calls if call[0] != "GET"]
  assert [p["login"] for p in github.collaborators[key]] == ["pal"]
  assert [item["id"] for item in github.invitations[key]] == [56]
  assert private_shares.read_share(pocket_list.id, pocket_list.slug) is None
