"""The owner's sheet for Store publishing and private sharing: an app's change needs one tap, spent once."""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app import auth as auth_mod, community_publish, models, private_shares, store_owner_grants
from app.database import SessionLocal
from app.deps import Principal
from app.routes import community
from tests.test_private_shares import (  # noqa: F401  (fixtures)
  ACCEPTED, SHARER, _clean_share_state, _share, github, pocket_list, snapshot,
)

UPDATE_STORE = "Update or reopen App Store to confirm it there."


@pytest.fixture
def store(client, auth, db, github, snapshot, monkeypatch, tmp_path):
  """The App Store installed with its two permissions, its own token, and GitHub connected as @sharer."""
  github.state["user_id"] = SHARER["id"]
  monkeypatch.setattr(store_owner_grants, "read_accepted_commit", lambda _app: snapshot["accepted"])
  app = models.App(name="App Store", slug="store", source_dir=str(tmp_path / "store"), jsx_source="export default () => null", manage_apps=True,
                   github_access=True, cross_app_access="none", share_with_apps="none", offline_capable=False)
  db.add(app)
  db.commit()
  owner = db.query(models.Owner).first()
  token = auth_mod.create_app_token(app.id, owner.username, owner.token_epoch, app_nonce=app.token_nonce)
  chat = client.post("/api/chats", json={"title": "Agent"}, headers=auth).json()["id"]
  db.add(models.ChatRun(id="store-run", root_run_id="store-run", chat_id=chat, status="running", provider="codex"))
  db.commit()
  agent = auth_mod.create_agent_token(chat, owner.username, owner.token_epoch, run_id="store-run")

  def preview(body):
    return client.post("/api/owner-grants/preview", headers=auth,
                       json={"app_id": app.id, "action": "store", "scope": {}, "body": body})

  def confirm(body):
    sheet = preview(body)
    assert sheet.status_code == 200, sheet.text
    minted = client.post("/api/owner-grants", headers=auth, json={
      "app_id": app.id, "action": "store", "scope": {}, "body": body, "digest": sheet.json()["digest"]})
    assert minted.status_code == 200, minted.text
    return sheet.json()

  return SimpleNamespace(id=app.id, owner=owner, nonce=app.token_nonce, preview=preview, confirm=confirm,
                         app={"Authorization": f"Bearer {token}"}, agent={"Authorization": f"Bearer {agent}"})


def _refused(response):
  assert response.status_code == 403, response.text
  assert response.json()["detail"]["code"] == "owner_grant_required"
  assert UPDATE_STORE in response.json()["detail"]["message"]


def _writes(github):
  return [call for call in github.calls if call[0] != "GET"]


def test_an_app_without_the_sheet_sends_nothing_and_says_to_update_app_store(client, github, store, pocket_list):
  # Looking at the sheet and closing it mints nothing.
  assert store.preview({"operation": "share", "app_id": pocket_list.id}).status_code == 200
  _refused(_share(client, store.app, pocket_list.id))
  assert github.calls == []


def test_one_tap_shares_and_invites_once_with_plain_words(client, github, store, pocket_list):
  sheet = store.confirm({"operation": "share", "app_id": pocket_list.id, "login": "friend"})
  assert sheet["headline"] == "Share Pocket List privately with @friend"
  assert [fact["label"] for fact in sheet["facts"]] == ["Creates", "Gets access", "Who can see it"]
  assert "sharer/mobius-pocket-list" in sheet["facts"][0]["value"] and ACCEPTED[:7] not in str(sheet)
  assert sheet["facts"][2]["value"] == "Only you and the people you invite. It is not public."
  assert "A small shared list" not in str(sheet)  # the app's description is never written out
  shared = _share(client, store.app, pocket_list.id, invite="friend")
  assert shared.status_code == 200, shared.text
  assert [(p["login"], p["status"]) for p in shared.json()["people"]] == [("Friend", "invited")]
  _refused(_share(client, store.app, pocket_list.id, invite="friend"))
  assert len(github.wrote("POST", "/user/repos")) == 1


def test_a_grant_covers_only_its_own_action_and_person(client, auth, github, store, pocket_list):
  assert _share(client, auth, pocket_list.id).status_code == 200  # the owner's own session needs no sheet
  sheet = store.confirm({"operation": "invite", "app_id": pocket_list.id, "login": "friend"})
  assert sheet["headline"] == "Invite @friend to Pocket List" and sheet["verb"] == "Invite"
  people = f"/api/private-shares/{pocket_list.id}/people"
  _refused(client.post(people, headers=store.app, json={"login": "pal"}))
  _refused(client.delete(f"{people}/friend", headers=store.app))
  _refused(client.delete(f"/api/private-shares/{pocket_list.id}", headers=store.app))
  assert _writes(github) and not github.wrote("PUT", "/collaborators/Friend")
  assert client.post(people, headers=store.app, json={"login": "friend"}).status_code == 200
  assert github.wrote("PUT", "/collaborators/Friend") == [None]


def test_another_repository_with_the_shares_name_is_another_approval(client, auth, github, store, pocket_list):
  assert _share(client, auth, pocket_list.id).status_code == 200
  store.confirm({"operation": "stop", "app_id": pocket_list.id})
  record = store_owner_grants.private_shares.read_share(pocket_list.id, pocket_list.slug)
  record.repository_id += 1
  store_owner_grants.private_shares.write_share(record)
  _refused(client.delete(f"/api/private-shares/{pocket_list.id}", headers=store.app))


def test_a_changed_version_or_account_refuses_the_tap(client, auth, github, snapshot, store, pocket_list):
  assert _share(client, auth, pocket_list.id).status_code == 200
  store.confirm({"operation": "share", "app_id": pocket_list.id})
  snapshot["accepted"] = "b" * 40
  _refused(_share(client, store.app, pocket_list.id))
  store.confirm({"operation": "share", "app_id": pocket_list.id})
  github.state["user_id"] = 99
  _refused(_share(client, store.app, pocket_list.id))
  assert len(github.wrote("POST", "/git/commits")) == 1


def test_an_account_switched_after_the_tap_stops_before_the_first_write(client, github, store, pocket_list):
  store.confirm({"operation": "share", "app_id": pocket_list.id})
  answer = github.handle

  def switch_on_user_read(request):
    if request.url.path == "/user":
      github.state["user_id"] = 99
    return answer(request)
  github.handle = switch_on_user_read
  refused = _share(client, store.app, pocket_list.id)
  assert refused.status_code == 409 and refused.json()["detail"]["code"] == "github_account_changed"
  assert _writes(github) == []


@pytest.mark.parametrize("operation", ["share", "stop"])
def test_an_account_switched_during_the_writes_stops_the_rest(client, auth, github, store, pocket_list, operation):
  """A first share pushes and then invites; stopping removes one person after another."""
  if operation == "stop":
    assert _share(client, auth, pocket_list.id).status_code == 200
    for login in ("friend", "other"):
      github.users.setdefault(login, {"login": login, "id": 50 + len(login), "avatar_url": ""})
      assert client.post(f"/api/private-shares/{pocket_list.id}/people", json={"login": login}, headers=auth).status_code == 200
    github.calls.clear()
  store.confirm({"operation": operation, "app_id": pocket_list.id, **({"login": "friend"} if operation == "share" else {})})
  answer = github.handle

  def switch_on_the_first_write(request):
    if request.method != "GET":
      github.state["user_id"] = 99
    return answer(request)
  github.handle = switch_on_the_first_write
  refused = (_share(client, store.app, pocket_list.id, invite="friend") if operation == "share"
             else client.delete(f"/api/private-shares/{pocket_list.id}", headers=store.app))
  assert refused.status_code == 409 and refused.json()["detail"]["code"] == "github_account_changed"
  assert "Nothing more was sent" in refused.json()["detail"]["message"]
  assert len(_writes(github)) == 1


def test_an_agent_is_refused_in_plain_words(client, github, store, pocket_list):
  refused = _share(client, store.agent, pocket_list.id)
  assert refused.status_code == 403
  assert refused.json()["detail"] == store_owner_grants.APPS_ONLY
  assert github.calls == []


def test_invitee_changes_need_their_own_tap(client, github, store):
  first = github.invite(github.repo("friend/mobius-notes", description="Möbius app · Notes: Shared notes."),
                        {"login": "friend", "avatar_url": ""})
  other = github.invite(github.repo("pal/mobius-todo", description="Möbius app · Todo: A list."),
                        {"login": "pal", "avatar_url": ""})
  sheet = store.confirm({"operation": "decline", "invite_id": first["id"]})
  assert sheet["headline"] == "Decline @friend's invitation to Notes"
  _refused(client.post(f"/api/private-invites/{other['id']}/decline", headers=store.app))
  assert client.post(f"/api/private-invites/{first['id']}/decline", headers=store.app).status_code == 204
  assert [item["id"] for item in github.received] == [other["id"]]


def test_one_tap_cannot_be_spent_twice_at_the_same_moment(store, pocket_list):
  store.confirm({"operation": "share", "app_id": pocket_list.id})
  with SessionLocal() as db:
    owner = db.get(models.Owner, store.owner.id)
    principal = Principal(owner=owner, app_id=store.id, scope="app")
    owner.username  # load before the threads share the row
  wins, start = [], threading.Barrier(6)

  def spend():
    with SessionLocal() as db:
      start.wait()
      try:
        asyncio.run(store_owner_grants.spend(
          db, principal, store_owner_grants.StoreAsk(operation="share", app_id=pocket_list.id)))
        wins.append(True)
      except HTTPException:
        wins.append(False)
  threads = [threading.Thread(target=spend) for _ in range(6)]
  for thread in threads:
    thread.start()
  for thread in threads:
    thread.join()
  assert sorted(wins) == [False] * 5 + [True]


def test_publishing_in_the_store_needs_its_own_tap(client, store, pocket_list, monkeypatch):
  reached = []

  async def publisher(_db, app_id):
    reached.append(app_id)
    raise HTTPException(418, "stop here")
  monkeypatch.setattr(community, "_local_publisher", publisher)
  publish = {"app_id": pocket_list.id, "repository_name": "pocket-list", "confirm_source_public": True}
  post = lambda: client.post("/api/community/publications/github", headers={**store.app, "Idempotency-Key": "k" * 16},
                             json=publish)
  _refused(post())
  sheet = store.confirm({"operation": "publish", "app_id": pocket_list.id, "repository_name": "pocket-list"})
  assert sheet["headline"] == "Publish Pocket List in the App Store" and sheet["tone"] == "caution"
  assert sheet["facts"] == [
    {"label": "Public now", "value": "Its source code, on GitHub in sharer/pocket-list"},
    {"label": "Public after review", "value": "Pocket List in the App Store, for anyone to install"}]
  assert post().status_code == 418 and reached == [pocket_list.id]
  _refused(post())
  listing = {"repository": "sharer/pocket-list", "commit_sha": "c" * 40, "public_identity": "github"}
  sheet = store.confirm({"operation": "list", "revision": listing})
  assert sheet["headline"] == "List sharer/pocket-list in the App Store"
  assert {"label": "Shown as", "value": "@sharer"} in sheet["facts"]


def test_taking_a_listing_down_needs_its_own_tap_and_names_the_app(client, auth, github, store, monkeypatch):
  listing, sent = "app_" + "a" * 64, []

  async def broker(method, path, **_kwargs):
    sent.append((method, path))
    return {"id": listing, "manifest": {"name": "Pocket List"}}, 200, {}
  monkeypatch.setattr(community.community_broker, "request", broker)
  github.state["login"] = ""  # taking a listing down needs no GitHub account
  take_down = lambda headers, app=listing: client.post(
    f"/api/community/apps/{app}/withdraw", headers={**headers, "Idempotency-Key": "k" * 16})
  _refused(take_down(store.app))
  assert take_down(store.agent).json()["detail"] == store_owner_grants.APPS_ONLY
  assert sent == []
  sheet = store.confirm({"operation": "withdraw", "listing_id": listing})
  assert sheet["headline"] == "Take Pocket List off the App Store" and sheet["tone"] == "caution"
  sent.clear()
  _refused(take_down(store.app, "app_" + "b" * 64))
  assert sent == [], "one tap covers one listing"
  assert take_down(store.app).status_code == 200
  _refused(take_down(store.app))
  assert take_down(auth).status_code == 200, "the owner's own session needs no sheet"
  assert sent == [("POST", f"/v1/community/apps/{listing}/withdraw")] * 2


def test_a_request_must_name_exactly_what_its_route_takes(store, pocket_list):
  assert store.preview({"operation": "invite", "app_id": pocket_list.id}).status_code == 422
  assert store.preview({"operation": "stop", "app_id": pocket_list.id, "login": "friend"}).status_code == 422


@pytest.mark.parametrize("revision", [{}, {"repository": "sharer/pocket-list", "commit_sha": "short"}])
def test_a_listing_the_route_would_not_take_is_refused_before_it_is_asked(store, revision):
  refused = store.preview({"operation": "list", "revision": revision})
  assert refused.status_code == 422 and "commit_sha" in refused.text


@pytest.mark.parametrize("put_there_by, failed, shown", [
  ("sharer", False, "sharer/pocket-list-1"), ("earlier", False, None), ("earlier", True, "earlier/pocket-list-1")])
def test_an_unfinished_publish_names_where_its_source_already_is(store, pocket_list, snapshot, put_there_by, failed, shown):
  journal = community_publish.new_publication_journal(
    local_app_id=community_publish.local_app_id(pocket_list), accepted_commit=snapshot["accepted"],
    repository_name="pocket-list", repository=f"{put_there_by}/pocket-list-1", source_commit_sha="c" * 40)
  if failed:  # final: publishing again only repeats the Store's answer
    journal.state, journal.admission_retryable = "failed", False
  community_publish.write_publication_journal(journal)

  sheet = store.preview({"operation": "publish", "app_id": pocket_list.id, "repository_name": "Pocket-List"})

  if shown:
    assert sheet.json()["facts"][0]["value"] == f"Its source code, on GitHub in {shown}"
  else:
    assert sheet.status_code == 409 and "Connect @earlier to finish publishing it" in sheet.text


def test_a_damaged_saved_record_is_said_in_words(client, auth, store, pocket_list, snapshot):
  journal = community_publish.new_publication_journal(
    local_app_id=community_publish.local_app_id(pocket_list), accepted_commit=snapshot["accepted"],
    repository_name="pocket-list", repository="sharer/pocket-list", source_commit_sha="c" * 40)
  community_publish.write_publication_journal(journal)
  community_publish._journal_path(journal.local_app_id).write_text("{")
  publish = {"app_id": pocket_list.id, "repository_name": "pocket-list"}
  sheet = store.preview({"operation": "publish", **publish})
  assert sheet.status_code < 500 and sheet.json()["detail"]["message"]

  received = private_shares._directory("received")
  received.mkdir(parents=True, exist_ok=True)
  (received / "damaged.json").write_text("{")
  leave = store.preview({"operation": "leave", "repository": "friend/mobius-trip"})
  assert leave.status_code == 409 and leave.json()["detail"]


def test_a_version_that_moves_after_the_tap_is_not_sent(client, github, store, pocket_list, monkeypatch):
  monkeypatch.setattr(store_owner_grants, "read_accepted_commit", lambda _app: "b" * 40)
  store.confirm({"operation": "share", "app_id": pocket_list.id})
  refused = _share(client, store.app, pocket_list.id)  # the snapshot it would send is still ACCEPTED
  assert refused.status_code == 409 and refused.json()["code"] == "app_changed"
  assert _writes(github) == []


def test_an_app_token_an_agent_minted_gets_the_app_store_words(client, github, store, pocket_list):
  token = auth_mod.create_app_token(store.id, store.owner.username, store.owner.token_epoch,
                                    app_nonce=store.nonce, via_agent_chat="store-agent-chat")
  store.confirm({"operation": "share", "app_id": pocket_list.id})
  refused = _share(client, {"Authorization": f"Bearer {token}"}, pocket_list.id)
  assert refused.status_code == 403 and refused.json()["detail"] == store_owner_grants.APPS_ONLY
  assert github.calls == []


@pytest.mark.parametrize("login", ["nobody-here", "sharer"])
def test_a_first_share_checks_the_person_before_creating_anything(client, github, store, pocket_list, login):
  store.confirm({"operation": "share", "app_id": pocket_list.id, "login": login})
  refused = _share(client, store.app, pocket_list.id, invite=login)
  assert refused.json()["code"] in ("github_user_not_found", "cannot_invite_self")
  assert _writes(github) == []


def test_a_share_that_changed_after_the_tap_is_refused_inside_its_lock(client, auth, github, store, pocket_list,
                                                                        monkeypatch):
  assert _share(client, auth, pocket_list.id).status_code == 200
  store.confirm({"operation": "stop", "app_id": pocket_list.id})
  read, calls = store_owner_grants.private_shares.read_share, []

  def replaced_after_the_spend(app_id, slug):
    record = read(app_id, slug)
    calls.append(1)
    if len(calls) > 1:  # the route's own read, under the share's lock
      record.repository_id += 1
    return record
  monkeypatch.setattr(store_owner_grants.private_shares, "read_share", replaced_after_the_spend)
  github.calls.clear()
  refused = client.delete(f"/api/private-shares/{pocket_list.id}", headers=store.app)
  assert refused.status_code == 409 and refused.json()["detail"] == store_owner_grants.SHARE_CHANGED
  assert _writes(github) == []


@pytest.mark.parametrize("invite_id", [0, -1])
def test_an_impossible_invite_id_is_a_clean_refusal(client, auth, github, store, invite_id):
  assert client.post(f"/api/private-invites/{invite_id}/decline", headers=auth).status_code == 404
  _refused(client.post(f"/api/private-invites/{invite_id}/decline", headers=store.app))
  assert store.preview({"operation": "decline", "invite_id": invite_id}).status_code == 404


def test_no_sheet_names_an_empty_account(github, store, pocket_list):
  github.state["login"] = ""
  assert store.preview({"operation": "share", "app_id": pocket_list.id}).status_code == 409
  listing = {"repository": "sharer/pocket-list", "commit_sha": "c" * 40, "public_identity": "github"}
  assert store.preview({"operation": "list", "revision": listing}).status_code == 409


@pytest.mark.asyncio
@pytest.mark.parametrize("switched_before", [None, "/git/commits", "/git/refs", "the Store"])
async def test_a_listing_writes_only_as_the_approved_account(monkeypatch, switched_before):
  """Listing writes a release proof branch on GitHub, then the Store's entry; publishing reaches the same code."""
  import httpx
  from app import github_app_source
  connected, wrote, tokens = {"id": "7"}, [], []
  listed = {"full_name": "sharer/pocket-list", "private": False, "owner": {"id": 7}}

  def network(request):
    path = request.url.path
    tokens.append(request.headers["Authorization"])
    if request.method != "GET":
      wrote.append(path.removeprefix("/repos/sharer/pocket-list"))
      if (wrote[-1], switched_before) in {("/git/commits", "/git/refs"), ("/git/refs", "the Store")}:
        connected["id"] = "99"
      return httpx.Response(201, json={"sha": "c" * 40, "ref": "x"})
    if "/git/ref/heads/" in path:
      if switched_before == "/git/commits":
        connected["id"] = "99"
      return httpx.Response(404, json={})
    return httpx.Response(200, json={"/user": {"id": 7, "login": "sharer"}, "/repos/sharer/pocket-list": listed}.get(
      path, {"tree": {"sha": "b" * 40}}))

  async def store(method, path, **_kwargs):
    if method != "GET":
      wrote.append("the Store")
    if path == "/v1/community/publications":
      return {"items": [], "next_offset": None}, 200, {}
    return {"issuer": "https://www.mobius.you", "subject": "user_owner"}, 200, {}

  real_client = github_app_source.github_api_client

  def fake_network(token, **kwargs):
    client = real_client(token, **kwargs)
    client._transport = httpx.MockTransport(network)
    return client
  monkeypatch.setattr(github_app_source, "github_api_client", fake_network)
  monkeypatch.setattr(community.github_auth, "get_token", lambda: "whoever-is-connected-now")
  monkeypatch.setattr(community.github_auth, "connected_user_id", lambda: connected["id"])
  monkeypatch.setattr(community.community_broker, "request", store)
  body = community.ExistingGitHubRevisionIn(repository="sharer/pocket-list", commit_sha="a" * 40,
                                            public_identity="github")
  approval = store_owner_grants.StoreApproval(operation="list", revision=body.model_dump(mode="json"), account_id="7")
  publish = community._publish_existing_github_revision(
    body, "store:list:0000000000000001", approved=store_owner_grants.Approved(approval, "approved-token"))
  writes = ["/git/commits", "/git/refs", "the Store"]
  if switched_before is None:
    await publish
    assert wrote == writes
  else:
    with pytest.raises(HTTPException) as refused:
      await publish
    assert refused.value.detail["code"] == "github_account_changed"
    assert wrote == writes[:writes.index(switched_before)]
  assert set(tokens) == {"Bearer approved-token"}
