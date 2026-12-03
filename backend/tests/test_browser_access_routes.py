"""Shared browser identity stays revocable across request and token boundaries."""
from pathlib import Path

import pytest
from app import auth as tokens, models
from app.config import get_settings
from app.database import SessionLocal
from tests.browser_access_fixtures import link_grant

ROOT = "/api/connect/browser-access"
ACCOUNT_OWNER_ONLY = "Only the installation owner can use this account."


@pytest.fixture
def https(client, monkeypatch):
  from app.routes.browser_access import _limiter
  _limiter.reset()
  monkeypatch.setattr(get_settings(), "frontend_origin", "https://shared.example")
  client.base_url = "https://shared.example"
  client.headers["Origin"] = "https://shared.example"
  return client


def invite(client, label="Alice"):
  """Redeem a link issued before link invitations were retired."""
  with SessionLocal() as db:
    grant, secret = link_grant(db, db.query(models.Owner).one(), label)
    grant_id = grant.id
  response = client.post(ROOT + "/session/redeem", json={"invite": secret})
  assert response.status_code == 200, response.text
  # Only signing in writes the refresh cookie; its lifetime is fixed and long.
  cookie = response.headers["set-cookie"].lower()
  assert "httponly" in cookie and "secure" in cookie and "samesite=strict" in cookie
  assert "max-age=34560000" in cookie
  assert response.json()["grant"]["id"] == grant_id
  return grant_id, response.json()["access_token"], secret


def test_invite_session_and_descendant_app_credentials_revoke_together(https, auth, db, monkeypatch):
  grant_id, token, invitation = invite(https)
  guest = {"Authorization": "Bearer " + token}
  assert https.get("/api/chats", headers=guest).status_code == 200
  renewed = https.post(ROOT + "/session")
  assert renewed.status_code == 200
  assert renewed.headers["cache-control"] == "no-store"
  # A late renewal response can never overwrite a newer sign-in's cookie.
  assert "set-cookie" not in renewed.headers
  app = models.App(name="Example", slug="example", source_dir=str(__import__("pathlib").Path(get_settings().data_dir) / "example"))
  db.add(app); db.commit()
  child = https.post("/api/auth/app-token", json={"app_id": app.id}, headers=guest)
  assert child.status_code == 200, child.text
  claims = tokens.decode_access_token(child.json()["token"])
  assert claims["browser_grant"] == grant_id
  # Pure route integration; running-process cancellation has its own tests.
  import app.chat
  async def stopped(*args, **kwargs): return None
  monkeypatch.setattr(app.chat, "stop_browser_grant_runs", stopped, raising=False)
  assert https.delete(ROOT + "/" + grant_id, headers=auth).status_code == 204
  assert https.get("/api/chats", headers=guest).status_code == 401
  assert https.get("/api/apps/", headers={"Authorization": "Bearer " + child.json()["token"]}).status_code == 401
  assert https.post(ROOT + "/session").status_code == 401
  assert https.get("/api/chats", headers=auth).status_code == 200


def test_guest_can_never_read_use_or_change_keys(https, auth, db):
  _, token, _ = invite(https)
  guest = {"Authorization": "Bearer " + token}
  assert https.get("/api/keys/key/value", headers=guest).status_code == 403
  assert https.get("/api/keys/use/key/api.example.com/v1", headers=guest).status_code == 403
  assert https.put("/api/keys/key", headers=guest, json={"value": "guest-value"}).status_code in (401, 403)
  assert https.post("/api/keys/requests/x/approve", headers=guest, json={}).status_code in (401, 403)
  assert https.post("/api/auth/shell-install-pass", headers=guest).status_code == 403


def test_guest_cannot_create_grants_or_launder_install_or_job_credentials(https, auth):
  _, token, _ = invite(https)
  guest = {"Authorization": "Bearer " + token}
  assert https.post(ROOT + "/accounts", json={"recipient_handle": "another-person"}, headers=guest).status_code == 403
  assert https.get(ROOT + "/shared", headers=guest).status_code == 403
  assert https.post(ROOT + "/shared/respond", headers=guest, json={
    "origin": "https://other.example", "grant_id": "g" * 32, "action": "accept",
  }).status_code == 403
  assert https.post("/api/auth/install-pass", json={"slug": "example"}, headers=guest).status_code == 403
  assert https.post("/api/auth/app-job-token", json={"app_id": 1}, headers=guest).status_code == 403
  assert https.post("/api/admin/sign-out-everywhere", headers=guest).status_code == 403


def test_guest_and_apps_working_for_them_cannot_use_the_owners_mobius_account(https, auth, db):
  _, token, _ = invite(https)
  guest = {"Authorization": "Bearer " + token}
  account_app = models.App(
    name="Account", slug="account",
    source_dir=str(Path(get_settings().data_dir) / "account"),
    capability_contract={"schema": 1, "data": {"identity_manage": True, "railway_manage": True}},
  )
  db.add(account_app); db.commit()

  def app_bearer(headers):
    minted = https.post("/api/auth/app-token", json={"app_id": account_app.id}, headers=headers)
    assert minted.status_code == 200, minted.text
    return {"Authorization": "Bearer " + minted.json()["token"]}

  reads = ("/api/identity", "/api/identity/agent", "/api/identity/railway")
  for headers in (guest, app_bearer(guest)):
    for path in (*reads, "/api/identity/avatar"):
      response = https.get(path, headers=headers)
      assert response.status_code == 403, path
      assert response.json()["detail"] == ACCOUNT_OWNER_ONLY, path
    assert https.patch("/api/identity/profile", json={"handle": "guest_handle"},
                       headers=headers).status_code == 403
    assert https.post("/api/identity/railway/disconnect", headers=headers).status_code == 403
  # The owner and the owner's reviewed app keep the signed-out account.
  for headers in (auth, app_bearer(auth)):
    for path in reads:
      assert https.get(path, headers=headers).status_code == 200, path
    no_picture = https.get("/api/identity/avatar", headers=headers)
    assert no_picture.status_code == 404, no_picture.text

  # The Möbius credit meter is the account's too; other providers' usage and
  # the public handle directory answer a guest exactly as they answer the owner.
  usage = "/api/settings/provider-usage/mobius"
  assert https.get(usage, headers=guest).status_code == 403
  assert https.get(usage, headers=auth).status_code == 200
  for path in ("/api/settings/provider-usage/claude", "/api/identity/handles/someone"):
    owner_answer = https.get(path, headers=auth)
    guest_answer = https.get(path, headers=guest)
    assert guest_answer.status_code == owner_answer.status_code != 403, path
    assert guest_answer.json() == owner_answer.json(), path
  # A guest's app with the identity grant resolves handles like the owner's app.
  handle = "/api/identity/handles/someone"
  owner_app_answer = https.get(handle, headers=app_bearer(auth))
  guest_app_answer = https.get(handle, headers=app_bearer(guest))
  assert guest_app_answer.status_code == owner_app_answer.status_code != 403
  assert guest_app_answer.json() == owner_app_answer.json()


def test_guest_cannot_read_or_change_the_owners_github_connection(https, auth, db):
  _, token, _ = invite(https)
  guest = {"Authorization": "Bearer " + token}
  github_app = models.App(
    name="GitHub", slug="github-app", github_connect=True,
    source_dir=str(Path(get_settings().data_dir) / "github-app"),
  )
  db.add(github_app); db.commit()
  minted = https.post("/api/auth/app-token", json={"app_id": github_app.id}, headers=guest)
  assert minted.status_code == 200, minted.text
  guest_app = {"Authorization": "Bearer " + minted.json()["token"]}
  for headers in (guest, guest_app):
    for method, path in (
      ("get", "/api/github/status"), ("post", "/api/github/connect/start"),
      ("post", "/api/github/connect/poll"), ("post", "/api/github/connect/cancel"),
      ("delete", "/api/github/connect"),
    ):
      response = getattr(https, method)(path, headers=headers)
      assert response.status_code == 403, (path, response.text)
      assert response.json()["detail"] == ACCOUNT_OWNER_ONLY, path
  assert https.get("/api/github/status", headers=auth).status_code == 200


def test_guest_cannot_use_the_owners_store_identity_or_record_installs_under_it(https, auth):
  _, token, _ = invite(https)
  guest = {"Authorization": "Bearer " + token}
  app_path = "/api/community/apps/app_guest_probe"
  # An install receipt makes the owner's Store account eligible to review the
  # app, so it is the owner's identity too, like the publications list.
  for method, path in (
    ("get", "/api/community/identity"), ("get", "/api/community/github-status"),
    ("get", "/api/community/publications"),
    ("get", "/api/community/publications/github/preview?app_id=1"),
    ("put", f"{app_path}/review"), ("post", f"{app_path}/withdraw"),
    ("post", "/api/community/publications/github"),
    ("post", f"{app_path}/revisions/rev_guest_probe/installs"),
  ):
    response = getattr(https, method)(path, headers=guest)
    assert response.status_code == 403, (path, response.text)
    assert response.json()["detail"] == ACCOUNT_OWNER_ONLY, path
  assert https.get("/api/community/github-status", headers=auth).status_code == 200


def test_guest_cannot_act_on_github_as_the_owner_whatever_access_they_hold(
  https, auth, db, monkeypatch,
):
  from app import deps
  _, token, _ = invite(https)
  guest = {"Authorization": "Bearer " + token}
  contribute = models.App(
    name="Contribute", slug="contribute", github_access=True,
    source_dir=str(Path(get_settings().data_dir) / "contribute"),
  )
  db.add(contribute); db.commit()
  minted = https.post("/api/auth/app-token", json={"app_id": contribute.id}, headers=guest)
  assert minted.status_code == 200, minted.text
  guest_app = {"Authorization": "Bearer " + minted.json()["token"]}
  # Per-person access may lift installation controls for a guest; it never
  # lends them the owner's GitHub identity.
  monkeypatch.setattr(
    deps, "require_installation_owner_control", deps.require_nondelegated_owner_control,
  )
  base = f"/api/github/contributions/{contribute.id}"
  relay = f"/api/contribution-relay/{contribute.id}"
  pull = {"repo": "mobius-os/mobius", "number": 1}
  writes = [f"{base}/assign-review", f"{base}/update-stack", f"{base}/submit-stack",
            f"{base}/land-stack", f"{base}/review-runs", "/api/github/review-runs",
            f"/api/github/reviewer/{contribute.id}/comment",
            f"{relay}/rec_probe/submit", f"{relay}/rec_probe/withdraw",
            "/api/projects/project_probe/git/push"]
  writes += [f"{base}/rec_probe/{action}" for action in (
    "submit", "ready", "update-existing", "respond", "reply", "autopilot", "update",
  )]
  for headers in (guest, guest_app):
    for path in writes:
      response = https.post(path, json=pull, headers=headers)
      assert response.status_code == 403, (path, response.text)
      assert response.json()["detail"] == ACCOUNT_OWNER_ONLY, path
  # The owner passes authorization and reaches the missing connection.
  owner_assign = https.post(f"{base}/assign-review", json=pull, headers=auth)
  assert owner_assign.status_code == 409, owner_assign.text
  # Reading GitHub through the owner's connection stays shared with guests.
  for headers in (auth, guest, guest_app):
    read = https.get(f"{base}/assignees", params={"repo": "mobius-os/mobius"}, headers=headers)
    assert read.status_code == 409 and read.json()["detail"] == "Connect GitHub first."


def test_guest_cannot_link_the_owners_mobius_account_whatever_access_they_hold(
  https, auth, monkeypatch,
):
  from app import deps
  _, token, _ = invite(https)
  monkeypatch.setattr(
    deps, "require_installation_owner_control", deps.require_nondelegated_owner_control,
  )
  response = https.post(
    "/api/auth/provider/mobius/login", headers={"Authorization": "Bearer " + token},
  )
  assert response.status_code == 403, response.text
  assert response.json()["detail"] == ACCOUNT_OWNER_ONLY


def test_delegated_helper_cannot_assign_a_review_as_the_owner(https, auth, db):
  contribute = models.App(
    name="Contribute", slug="contribute", github_access=True,
    source_dir=str(Path(get_settings().data_dir) / "contribute"),
  )
  db.add(contribute); db.commit()
  owner = db.query(models.Owner).one()
  helper = tokens.create_agent_token(
    "helper-chat", owner.username, owner.token_epoch,
    delegation_id="helper-delegation", delegation_chat="helper-chat",
  )
  response = https.post(
    f"/api/github/contributions/{contribute.id}/assign-review",
    json={"repo": "mobius-os/mobius", "number": 1},
    headers={"Authorization": "Bearer " + helper},
  )
  assert response.status_code == 403, response.text
  assert response.json()["detail"] == "Delegated agents cannot perform owner-confirmed controls."


def test_only_an_owner_turn_in_a_review_conversation_drives_its_github_actions(auth, db):
  from fastapi import HTTPException
  from app.browser_access import BrowserLineage
  from app.chat_writer import create_chat
  from app.deps import Principal
  from app.routes.contribution_reviews import _parent
  owner = db.query(models.Owner).one()
  grant, _ = link_grant(db, owner, "Guest")
  db.add(create_chat(id="review-chat", title="Review"))
  db.add(models.ChatRun(id="review-turn", chat_id="review-chat", status="running"))
  db.flush()
  row = models.ContributionReviewRun(
    id="review-run", app_id=None, owner_id=owner.id, request_id="review-request",
    mode="review_fix_merge", targets_json=[], outcomes_json={}, options_json={},
    chat_id="review-chat", github_actor_id="42",
  )
  db.add(row); db.commit()

  def turn(browser):
    return Principal(owner=owner, app_id=None, chat_id="review-chat",
                     run_id="review-turn", browser=browser)

  _parent(db, row, turn(None))
  # Guests share the conversation, so a turn they start runs there too; it
  # still cannot post, repair, merge or mark ready as the owner.
  with pytest.raises(HTTPException) as refused:
    _parent(db, row, turn(BrowserLineage(grant.id)))
  assert refused.value.status_code == 403
  assert refused.value.detail == ACCOUNT_OWNER_ONLY


def test_guest_never_sees_the_owners_claude_sign_in_expiry(https, auth, monkeypatch):
  from app import providers
  from app.providers import ClaudeProvider
  monkeypatch.setattr(ClaudeProvider, "check_auth", lambda self, data_dir: None)
  monkeypatch.setattr(providers, "claude_login_expires_at", lambda data_dir: "2026-11-06T17:25:33Z")
  _, token, _ = invite(https)
  guest = https.get("/api/auth/providers/status", headers={"Authorization": "Bearer " + token})
  assert guest.status_code == 200, guest.text
  assert guest.json()["claude"]["configured"] is True
  assert "login_expires_at" not in guest.json()["claude"]
  owner = https.get("/api/auth/providers/status", headers=auth).json()
  assert owner["claude"]["login_expires_at"] == "2026-11-06T17:25:33Z"


def test_logout_ends_only_that_browser_not_other_recipient_or_owner(https, auth):
  grant_a, token_a, _ = invite(https, "Alice")
  assert https.post(ROOT + "/session/logout", json={"grant_id": grant_a}).status_code == 204
  assert https.get("/api/chats", headers={"Authorization": "Bearer " + token_a}).status_code == 401
  grant_b, token_b, _ = invite(https, "Bob")
  assert grant_a != grant_b
  assert https.get("/api/chats", headers={"Authorization": "Bearer " + token_b}).status_code == 200
  assert https.get("/api/chats", headers=auth).status_code == 200


def test_session_cookie_cannot_be_used_from_sibling_origin(https, auth):
  invite(https)
  for origin in ["https://evil.example", "https://sub.shared.example", "null"]:
    assert https.post(ROOT + "/session", headers={"Origin": origin}).status_code == 403


def test_invite_replay_fails_and_plain_http_cannot_share(https, auth, monkeypatch):
  _, _, secret = invite(https)
  assert https.post(ROOT + "/session/redeem", json={"invite": secret}).status_code == 401
  monkeypatch.setattr(get_settings(), "frontend_origin", "http://shared.example")
  refused = https.post(ROOT + "/accounts", json={"recipient_handle": "sam-person"}, headers=auth)
  assert refused.status_code == 409 and "HTTPS" in refused.json()["detail"]


def test_claim_pair_must_be_valid_and_cannot_omit_grant(https, auth, db):
  owner = db.query(models.Owner).one()
  for claims in [{"browser_grant_epoch": 0}, {"browser_grant": "missing"}, {"browser_session": "missing"}]:
    token = tokens.create_access_token({"sub": owner.username, **claims}, token_epoch=owner.token_epoch)
    assert https.get("/api/chats", headers={"Authorization": "Bearer " + token}).status_code == 401


def test_logout_revokes_minted_frame_and_media_tokens(https, auth, db):
  _, token, _ = invite(https)
  principal = __import__('app.deps', fromlist=['get_principal']).get_principal(token, db)
  app = models.App(name="Example", slug="example", source_dir=get_settings().data_dir + "/example")
  db.add(app); db.commit()
  frame = https.post("/api/auth/app-token", json={"app_id": app.id}, headers={"Authorization": "Bearer " + token}).json()["token"]
  media = tokens.create_media_token("demo", principal.owner.username, principal.owner.token_epoch,
    browser=principal.browser)
  assert tokens.decode_access_token(frame)["browser_session"] == principal.browser.session_id
  assert https.post(ROOT + "/session/logout", json={"grant_id": principal.browser_grant_id}).status_code == 204
  from app.deps import _resolve_owner
  from fastapi import HTTPException
  for child in [frame, media]:
    with pytest.raises(HTTPException) as error:
      _resolve_owner(child, db)
    assert error.value.status_code == 401


@pytest.mark.asyncio
async def test_open_browser_event_stream_stops_before_next_revoked_event(db):
  from app.browser_access import BrowserLineage, redeem_invitation, revoke_grant
  from app.deps import Principal, revocable_browser_stream
  owner = models.Owner(username="stream-owner", hashed_password="unused")
  db.add(owner); db.commit()
  grant, secret = link_grant(db, owner, "Guest")
  _, session, _, _ = redeem_invitation(db, secret)
  # The request's ORM session commits and closes before the stream runs.
  request_db = SessionLocal()
  request_owner = request_db.get(models.Owner, owner.id)
  principal = Principal(owner=request_owner, app_id=None,
    browser=BrowserLineage(grant.id, session.id))
  closed = []
  async def events():
    try:
      yield "before"
      revoke_grant(db, grant.id, owner.id)
      yield "must not escape"
    finally:
      closed.append(True)
  stream = revocable_browser_stream(events(), principal)
  request_db.commit()
  request_db.close()
  chunks = [chunk async for chunk in stream]
  assert chunks == ["before"]
  assert closed == [True]


def _guest_stream_fixture(db, name):
  from app.browser_access import BrowserLineage, redeem_invitation
  from app.deps import Principal
  owner = models.Owner(username=name, hashed_password="unused")
  db.add(owner); db.commit()
  grant, invitation = link_grant(db, owner, "Guest")
  secret, session, _, _ = redeem_invitation(db, invitation)
  principal = Principal(owner=owner, app_id=None, browser=BrowserLineage(grant.id, session.id))
  return owner, grant, secret, principal


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["logout", "revoke"])
async def test_idle_guest_stream_closes_promptly_when_access_ends(db, ending):
  import asyncio
  from app.browser_access import logout_session, revoke_grant
  from app.deps import revocable_browser_stream
  owner, grant, secret, principal = _guest_stream_fixture(db, "idle-" + ending)
  closed = []
  async def events():
    try:
      yield "first"
      await asyncio.Event().wait()  # nothing more to send for a long time
    finally:
      closed.append(True)
  stream = revocable_browser_stream(events(), principal)
  assert await anext(stream) == "first"
  waiting = asyncio.create_task(anext(stream))
  await asyncio.sleep(0.05)
  assert not waiting.done()
  if ending == "logout":
    logout_session(db, secret)
  else:
    revoke_grant(db, grant.id, owner.id)
  with pytest.raises(StopAsyncIteration):
    await asyncio.wait_for(waiting, timeout=2)
  assert closed == [True]


@pytest.mark.asyncio
async def test_busy_guest_stream_does_not_query_per_event(db, monkeypatch):
  import threading
  from app import browser_access
  from app.deps import revocable_browser_stream
  _, _, _, principal = _guest_stream_fixture(db, "busy-owner")
  checks = []
  real = browser_access.is_live
  def counted(*args, **kwargs):
    checks.append(threading.current_thread() is threading.main_thread())
    return real(*args, **kwargs)
  monkeypatch.setattr(browser_access, "is_live", counted)
  async def events():
    for index in range(200):
      yield index
  chunks = [chunk async for chunk in revocable_browser_stream(events(), principal)]
  assert chunks == list(range(200))
  # One check when the stream opens, off the event loop; none per event.
  assert checks == [False]


def test_private_service_bearer_retains_browser_attribution(https, auth, db):
  from app.app_services import service_environment
  from app.deps import _resolve_owner
  from app.browser_access import BrowserLineage, revoke_grant
  from fastapi import HTTPException
  grant, token, _ = invite(https)
  claims = tokens.decode_access_token(token)
  assert "browser_grant_epoch" not in claims
  owner = db.query(models.Owner).one()
  app = models.App(id=42, name="Example", slug="example", token_nonce="nonce", source_dir=get_settings().data_dir)
  environment = service_environment(app, owner, {"access": "self"}, public=False,
    browser=BrowserLineage(grant, claims["browser_session"]))
  issued = tokens.decode_access_token(environment["APP_TOKEN"])
  assert issued["browser_grant"] == grant
  assert issued["browser_session"] == claims["browser_session"]
  revoke_grant(db, grant, owner.id)
  with pytest.raises(HTTPException) as error:
    _resolve_owner(environment["APP_TOKEN"], db)
  assert error.value.status_code == 401


def test_switching_person_retires_only_previous_cookie_session(https, auth):
  grant_a, token_a, _ = invite(https, "Alice")
  grant_b, token_b, _ = invite(https, "Bob")
  assert https.get("/api/chats", headers={"Authorization": "Bearer " + token_a}).status_code == 401
  assert https.get("/api/chats", headers={"Authorization": "Bearer " + token_b}).status_code == 200
  # An old tab must not sign the new recipient out or delete their cookie.
  refused = https.post(ROOT + "/session/logout", json={"grant_id": grant_a})
  assert refused.status_code == 409
  assert "set-cookie" not in refused.headers
  assert https.post(ROOT + "/session").json()["grant"]["id"] == grant_b
  assert https.get("/api/chats", headers=auth).status_code == 200


def test_retired_link_routes_refuse_cleanly_and_existing_link_grants_stay_listed(https, auth):
  grant, token, _ = invite(https)
  # An older Connect app may still call these; they answer, never crash.
  for path in [ROOT, ROOT + f"/{grant}/invitation"]:
    refused = https.post(path, json={"label": "Bob"}, headers=auth)
    assert refused.status_code == 404 and refused.headers["content-type"] == "application/json"
  listed = https.get(ROOT, headers=auth).json()["grants"]
  assert [(row["id"], row["kind"], row["status"]) for row in listed] == [(grant, "invitation", "active")]
  assert https.get("/api/chats", headers={"Authorization": "Bearer " + token}).status_code == 200


def test_guest_cannot_start_installation_setup_or_read_owner_screen(https, auth):
  _, token, _ = invite(https)
  guest = {"Authorization": "Bearer " + token}
  assert https.post("/api/setup/rerun", headers=guest).status_code == 403
  assert https.get("/api/screen-control/sessions/fake/events", headers=guest).status_code == 403


def test_embedded_chat_session_inherits_guest_revocation(https, auth, db):
  from test_app_fixtures import create_local_app
  from app.browser_access import revoke_grant
  app = create_local_app(https, auth, name="Guest embed", description="test")
  grant, token, _ = invite(https)
  child = https.post("/api/auth/app-token", json={"app_id": app["id"]},
                     headers={"Authorization": "Bearer " + token}).json()["token"]
  child_headers = {"Authorization": "Bearer " + child, "Origin": "null"}
  chat = https.post("/api/app-chats", json={"title": "Guest embed"}, headers=child_headers).json()["id"]
  frame = "shared-embed-instance-1"
  bootstrap = https.post(f"/api/app-chats/{chat}/embed-capability", json={"instance_id": frame}, headers=child_headers).json()["capability"]
  response = https.post("/api/app-chat-embeds/session", json={"instance_id": frame}, headers={"Authorization": "Bearer " + bootstrap, "Origin": "null"})
  assert response.status_code == 200, response.text
  session = response.json()
  assert tokens.decode_access_token(session["token"])["browser_grant"] == grant
  embed_headers = {"Authorization": "Bearer " + session["token"], "X-Mobius-Embed-Instance": frame, "Origin": "null"}
  assert https.get(f"/api/chats/{chat}", headers=embed_headers).status_code == 200
  owner = db.query(models.Owner).one()
  revoke_grant(db, grant, owner.id)
  assert https.get(f"/api/chats/{chat}", headers=embed_headers).status_code == 401


@pytest.mark.asyncio
async def test_revocation_cancels_only_attributed_service_queue(db, monkeypatch):
  import asyncio
  from types import SimpleNamespace
  from app import app_services
  from app.browser_access import revoke_grant
  owner = models.Owner(username="service-owner", hashed_password="unused")
  db.add(owner); db.commit()
  grant, _ = link_grant(db, owner, "Alice")
  queued = asyncio.Event()
  class Gate(asyncio.Semaphore):
    async def acquire(self):
      queued.set()
      return await super().acquire()
  monkeypatch.setattr(app_services, "_app_slots", {(1, "private"): Gate(0)})
  monkeypatch.setattr(app_services, "service_contract", lambda *a, **kw: {})
  released = []
  monkeypatch.setattr(app_services, "hold_runtime", lambda *_: SimpleNamespace(close=lambda: released.append(True)))
  task = asyncio.create_task(app_services.invoke_service(SimpleNamespace(id=1, slug="test"), owner,
    {"actor": {"browser_grant_id": grant.id}}))
  await asyncio.wait_for(queued.wait(), 1)
  revoke_grant(db, grant.id, owner.id)
  await app_services.cancel_browser_grant_calls(grant.id)
  assert task.cancelled()
  assert released == [True]
  assert grant.id not in app_services._browser_calls


def test_invalid_invitation_attempts_are_rate_limited(https):
  for _ in range(10):
    assert https.post(ROOT + "/session/redeem", json={"invite": "invalid-but-long-enough"}).status_code == 401
  assert https.post(ROOT + "/session/redeem", json={"invite": "invalid-but-long-enough"}).status_code == 429


def test_revoke_reports_unconfirmed_work_without_claiming_stop(https, auth, monkeypatch):
  import app.chat
  from app.routes import connect
  from fastapi import HTTPException
  grant, token, _ = invite(https)
  pending = [{"host_id": "demo", "request_id": "work", "remote_confirmed": False}]
  monkeypatch.setattr(connect, "cancel_browser_grant_commands", lambda value: pending if value == grant else [])
  async def incomplete(*args, **kwargs):
    raise HTTPException(503, {"code": "browser_grant_stop_incomplete", "chat_ids": ["still-stopping"]})
  monkeypatch.setattr(app.chat, "stop_browser_grant_runs", incomplete)
  response = https.delete(ROOT + "/" + grant, headers=auth)
  assert response.status_code == 202
  assert response.json() == {"revoked": True, "pending_commands": pending, "pending_chat_ids": ["still-stopping"], "stop_incomplete": False}
  assert https.get("/api/chats", headers={"Authorization": "Bearer " + token}).status_code == 401


def test_revoke_with_a_failed_stop_step_reports_revoked_not_failure(https, auth, monkeypatch):
  from app.routes import connect
  grant, token, _ = invite(https)
  def broken(_grant):
    raise OSError("runner unreachable")
  monkeypatch.setattr(connect, "cancel_browser_grant_commands", broken)
  response = https.delete(ROOT + "/" + grant, headers=auth)
  assert response.status_code == 202, response.text
  assert response.json()["revoked"] is True
  assert response.json()["stop_incomplete"] is True
  assert https.get("/api/chats", headers={"Authorization": "Bearer " + token}).status_code == 401


def test_browser_guest_cannot_create_independent_shared_membership(https, auth):
  _, token, _ = invite(https)
  guest = {"Authorization": "Bearer " + token}
  base = "/api/shared-apps/missing"
  assert https.post(base + "/invites", json={"invitee_name": "Other", "role": "editor"}, headers=guest).status_code == 403
  assert https.patch(base + "/members/other", json={"role": "editor"}, headers=guest).status_code == 403
  assert https.delete(base + "/members/other", headers=guest).status_code == 403
  assert https.delete(base + "/invites/other", headers=guest).status_code == 403
  # Removing the app ends every member's access, so it is sharing too.
  assert https.delete(base, headers=guest).status_code == 403


def test_browser_guest_cannot_create_public_links_that_outlive_the_grant(https, auth):
  _, token, _ = invite(https)
  guest = {"Authorization": "Bearer " + token}
  copies = "/api/project-copies/projects/missing"
  share = {"paths": ["index.html"], "digest": "0" * 64}
  assert https.get(copies + "/preview", headers=guest).status_code == 403
  assert https.get(copies + "/shares", headers=guest).status_code == 403
  assert https.post(copies + "/shares", json=share, headers=guest).status_code == 403
  assert https.delete("/api/project-copies/shares/missing", headers=guest).status_code == 403
  assert https.post("/api/apps/999/publish", json={}, headers=guest).status_code == 403
  assert https.delete("/api/apps/999/publish", headers=guest).status_code == 403


def test_browser_guest_app_token_cannot_publish_a_site_that_outlives_the_grant(https, auth, db):
  # The app frame a guest opens carries the guest's lineage; publishing through
  # it must be refused like the guest's own bearer, not treated as the app's.
  _, token, _ = invite(https)
  app = models.App(name="Example", slug="example", source_dir=get_settings().data_dir + "/example")
  db.add(app); db.commit()
  site = Path(get_settings().data_dir) / "apps" / str(app.id) / "build" / "site"
  site.mkdir(parents=True)
  (site / "index.html").write_text("<h1>hi</h1>")
  minted = https.post("/api/auth/app-token", json={"app_id": app.id},
    headers={"Authorization": "Bearer " + token})
  assert minted.status_code == 200, minted.text
  frame = {"Authorization": "Bearer " + minted.json()["token"]}
  assert https.post(f"/api/apps/{app.id}/publish", json={}, headers=frame).status_code == 403
  assert https.delete(f"/api/apps/{app.id}/publish", headers=frame).status_code == 403
  assert not (site.parent / "publish-token.txt").exists()


def test_existing_shared_app_owner_keeps_resource_confined_administration(db):
  from app.deps import SharedAppPrincipal
  from app.routes.shared_apps import _require_membership_administration
  owner = models.Owner(username="install-owner", hashed_password="unused")
  # Distinct existing sharing feature, not a browser guest; do not erase it.
  _require_membership_administration(SharedAppPrincipal(owner=owner, role="owner", member_id="member", instance_id="one-app"))


@pytest.mark.asyncio
async def test_revoked_list_derives_pending_stop_after_reload_without_cancelling(https, auth, db):
  from app.browser_access import revoke_grant
  from app.routes import connect
  grant_id, _, _ = invite(https)
  owner = db.query(models.Owner).one()
  host_id = connect._new_id()
  connect._save_host({"id": host_id, "name": "Fixture", "active_commands": []})
  command = connect._ActiveCommand("a" * 16, 60, cmd="true", browser_grant_id=grant_id)
  command.state = "canceling"
  connect._host_commands(host_id)[command.request_id] = command
  connect._persist_commands(host_id)
  revoke_grant(db, grant_id, owner.id)
  connect._commands.clear()  # A server restart discards the process-local map.
  channel = connect._Channel()
  connect._channels[host_id] = channel
  try:
    grants = https.get(ROOT, headers=auth).json()["grants"]
    assert grants[0]["status"] == "revoked"
    assert grants[0]["stop_pending"] is True
    assert channel.queue.empty()  # A read must not initiate another remote action.
    connect._host_commands(host_id).clear()
    connect._persist_commands(host_id)
    assert https.get(ROOT, headers=auth).json()["grants"][0]["stop_pending"] is False
  finally:
    connect._channels.pop(host_id, None)
    connect._commands.pop(host_id, None)


@pytest.mark.parametrize("route, body", [
  ("/api/apps/999/conflict-resolver-chat", {}),
  ("/api/apps/conflict-resolver-batch", {"app_ids": [999]}),
])
def test_guest_cannot_launch_clean_owner_conflict_resolver(https, auth, route, body):
  _, token, _ = invite(https)
  response = https.post(route, json=body,
                        headers={"Authorization": "Bearer " + token})
  assert response.status_code == 403
  assert "installation owner" in response.json()["detail"]


def account_guest(handle, **claims):
  """An account grant for ``handle`` signed in once; return (grant_id, bearer).

  Extra ``claims`` make a descendant bearer of that session, such as a helper."""
  import secrets
  from app import browser_access as access
  with SessionLocal() as db:
    owner = db.query(models.Owner).one()
    if db.query(models.IdentityAccountLink).filter_by(owner_id=owner.id).first() is None:
      db.add(models.IdentityAccountLink(owner_id=owner.id, access_token_encrypted="fixture", scopes_json=[]))
      db.commit()
    grant = access.BrowserAccessGrant(
      id=secrets.token_urlsafe(24), owner_id=owner.id, label="Shared", kind="account",
      issuer=access.issuer_origin(), subject="user_" + handle, recipient_handle=handle,
      origin=access.runtime_origin(), remote_status="active",
      grantor_binding=access.account_binding(db, owner.id),
    )
    db.add(grant)
    db.commit()
    _secret, session = access.open_session(db, grant, owner, None)
    db.commit()
    lineage = access.BrowserLineage(grant.id, session.id)
    return grant.id, tokens.create_access_token(
      {"sub": owner.username, **claims}, token_epoch=owner.token_epoch, browser=lineage)


def full_access(https, auth, grant, enabled=True):
  response = https.patch(ROOT + "/" + grant, json={"full_access": enabled}, headers=auth)
  assert response.status_code == 200, response.text
  assert response.json()["grant"]["full_access"] is enabled


def test_full_access_lifts_only_its_own_gate_for_that_person_while_on(https, auth, monkeypatch):
  from app import account_browser_access as account
  async def unregistered(_db, _grant):
    return "revoked"
  monkeypatch.setattr(account, "unregister", unregistered)
  other, other_token = account_guest("bob")
  grant, token = account_guest("alice")
  guest = {"Authorization": "Bearer " + token}
  allowed = "/api/notifications/seen-all"
  assert https.post(allowed, headers=guest).status_code == 403
  full_access(https, auth, grant)
  # Applies at once to the bearer the guest already holds, for that person only.
  assert https.post(allowed, headers=guest).status_code == 200
  assert https.post(allowed, headers={"Authorization": "Bearer " + other_token}).status_code == 403
  # Everything else on the strict installation-owner gate stays the owner's:
  # sharing and invites of any kind, push subscriptions, owner decisions,
  # the owner's accounts, credit and provider, credential minting, work
  # under the owner's lineage, and the owner's own screen.
  refused = [
    ("get", ROOT, None),
    ("patch", ROOT + "/" + other, {"full_access": True}),
    ("delete", ROOT + "/" + other, None),
    ("post", ROOT + "/accounts", {"recipient_handle": "another-person"}),
    ("get", ROOT + "/shared", None),
    ("post", ROOT + "/shared/respond", {"origin": "https://other.example", "grant_id": "g" * 32, "action": "accept"}),
    ("post", "/api/push/subscribe", {"endpoint": "https://push.example/x", "keys": {"p256dh": "k", "auth": "a"}}),
    ("put", "/api/push/devices", {"token": "t", "platform": "ios"}),
    ("get", "/api/push/devices", None),
    ("post", "/api/projects/p1/invites", {}),
    ("post", "/api/shared-apps/s1/invites", {}),
    ("post", "/api/apps/1/runtime-capabilities/accept", {}),
    ("post", "/api/skills/install", {}),
    ("post", "/api/apps/1/run-job", None),
    ("post", "/api/settings", {"provider": "claude"}),
    ("post", "/api/platform/rebuild", {}),
    ("post", "/api/platform/unfinished-update/keep", None),
    ("post", "/api/admin/activity/emit", {}),
    ("post", "/api/apps/1/consent", {"digest": "x"}),
    ("delete", "/api/apps/1/consent", None),
    ("post", "/api/apps/1/credits-charges/p1", {"pay": True}),
    ("post", "/api/identity/credits/unpair", None),
    ("post", "/api/auth/install-pass", {}),
    ("post", "/api/auth/shell-install-pass", None),
    ("post", "/api/auth/app-job-token", {"app_id": 1}),
    ("post", "/api/admin/sign-out-everywhere", None),
    ("get", "/api/screen-control/sessions/fake/events", None),
  ]
  for method, route, body in refused:
    kwargs = {"headers": guest} if body is None else {"headers": guest, "json": body}
    response = getattr(https, method)(route, **kwargs)
    assert response.status_code == 403, (method, route, response.text)
  assert {g["id"]: g["full_access"] for g in https.get(ROOT, headers=auth).json()["grants"]} == {
    other: False, grant: True}
  full_access(https, auth, grant, False)
  assert https.post(allowed, headers=guest).status_code == 403
  full_access(https, auth, grant)
  assert https.delete(ROOT + "/" + grant, headers=auth).status_code in (202, 204)
  assert https.post(allowed, headers=guest).status_code == 401
  assert https.patch(ROOT + "/" + grant, json={"full_access": True}, headers=auth).status_code == 409


def test_only_direct_owner_can_send_railway_cancel(https, auth, db, monkeypatch):
  from app import deployment_control as dc, platform_update

  grant, token = account_guest("alice")
  full_access(https, auth, grant)
  guest = {"Authorization": "Bearer " + token}
  created = https.post("/api/chats", headers=auth, json={"title": "Check update"})
  assert created.is_success, created.text
  owner = db.query(models.Owner).one()
  agent_token = tokens.create_access_token({
    "sub": owner.username, "agent_chat": created.json()["id"],
  }, token_epoch=owner.token_epoch)
  agent = {"Authorization": "Bearer " + agent_token}
  episode = "b" * 64
  operation = {"controller": "railway", "id": "test-operation"}
  sent = []
  discarded = []
  binding = (None, None)
  disposition = "conditional_cancel"

  async def replacement_status():
    return "idle"

  async def selection(selected):
    assert selected == episode
    return binding

  async def current_disposition(selected):
    assert selected == operation
    return disposition

  def managed(method, resource, payload):
    assert (method, resource) == ("POST", "cancel")
    assert payload["operation_id"] == operation["id"]
    sent.append(True)
    return {"operation_id": operation["id"], "cancelled": True}

  monkeypatch.setattr(dc, "_replacement_state_for_source_write", replacement_status)
  monkeypatch.setattr(dc, "_cancel_binding_selection", selection)
  monkeypatch.setattr(dc, "_binding_disposition", current_disposition)
  monkeypatch.setattr(dc, "_managed_request", managed)
  monkeypatch.setattr(platform_update, "cancel_unfinished_update", lambda **kw: discarded.append(kw))
  route = f"/api/platform/unfinished-update?cancel_episode={episode}"

  for headers in (guest, agent):
    assert https.delete(route, headers=headers).status_code == 204
    assert discarded.pop() == {"cancel_episode": episode, "ended_operation": None}

  binding = (operation, "synthetic-handoff")
  for headers in (guest, agent):
    refused = https.delete(route, headers=headers)
    assert refused.status_code == 403
    assert refused.json()["detail"]["code"] == "railway_cancel_owner_required"
  assert sent == discarded == []

  assert https.delete(route, headers=auth).status_code == 204
  assert sent == [True]
  assert discarded.pop() == {"cancel_episode": episode, "ended_operation": operation}

  disposition = "ended"
  for headers in (guest, agent):
    assert https.delete(route, headers=headers).status_code == 204
    assert discarded.pop() == {"cancel_episode": episode, "ended_operation": operation}
  assert sent == [True]  # terminal proof only needs local discard


def test_full_access_never_reaches_a_guests_helpers_and_does_reach_their_apps(https, auth, db):
  grant, token = account_guest("alice")
  full_access(https, auth, grant)
  # A delegated helper of a Full-access guest stays behind the strict gate.
  helper_grant, helper = account_guest("carol", delegation_id="d1", delegation_chat="c1")
  full_access(https, auth, helper_grant)
  refused = https.post("/api/notifications/seen-all", headers={"Authorization": "Bearer " + helper})
  assert refused.status_code == 403
  assert "Delegated" in refused.json()["detail"]
  # An app working for the guest carries the grant's lineage, so it holds
  # exactly the guest's Full access, and loses it with them.
  app = models.App(name="Example", slug="example", source_dir=str(Path(get_settings().data_dir) / "example"))
  db.add(app); db.commit()
  minted = https.post("/api/auth/app-token", json={"app_id": app.id}, headers={"Authorization": "Bearer " + token})
  assert minted.status_code == 200, minted.text
  app_bearer = {"Authorization": "Bearer " + minted.json()["token"]}
  badge = "/api/apps/%d/badge" % app.id
  assert https.put(badge, json={"count": 1}, headers=app_bearer).status_code == 200
  full_access(https, auth, grant, False)
  assert https.put(badge, json={"count": 1}, headers=app_bearer).status_code == 403


def test_one_time_link_grants_never_hold_full_access(https, auth, db):
  grant, token, _ = invite(https)
  assert https.get(ROOT, headers=auth).json()["grants"][0]["full_access"] is None
  refused = https.patch(ROOT + "/" + grant, json={"full_access": True}, headers=auth)
  assert refused.status_code == 409
  # Even a row set directly is ignored: a bare cookie proves no identity.
  from app import browser_access as access
  row = db.get(access.BrowserAccessGrant, grant)
  row.full_access = True
  db.commit()
  assert https.post("/api/notifications/seen-all", headers={"Authorization": "Bearer " + token}).status_code == 403


def test_full_access_gate_sits_on_exactly_these_routes():
  """Opting a route into Full access is a deliberate change to this list."""
  import inspect
  from fastapi.routing import APIRoute
  from app import deps
  from app.main import app
  gates = {deps.require_owner_or_full_access_control, deps.get_current_owner_for_full_access_control}

  def uses(dependant):
    return any(dep.call in gates or uses(dep) for dep in dependant.dependencies)

  def api_routes():
    for route in app.routes:
      if isinstance(route, APIRoute):
        yield route
      # Included routers resolve to their effective routes.
      elif hasattr(route, "effective_route_contexts"):
        yield from route.effective_route_contexts()

  found = set()
  for route in api_routes():
    if not getattr(route, "methods", None):
      continue  # a WebSocket route: the gate guards HTTP methods only
    if uses(route.dependant) or "require_owner_or_full_access_control(" in inspect.getsource(route.endpoint):
      found |= {(method, route.path) for method in route.methods}
  assert found == {
    ("POST", "/api/admin/restart"),
    ("POST", "/api/apps/update-batches"),
    ("PUT", "/api/apps/{app_id}/badge"),
    ("DELETE", "/api/apps/{app_id}/permanent"),
    ("DELETE", "/api/chats/{chat_id}"),
    ("POST", "/api/chats/{chat_id}/recover"),
    ("GET", "/api/chats/{chat_id}/compact-progress"),
    ("POST", "/api/chats/{chat_id}/compact-stop"),
    ("POST", "/api/platform/apply"),
    ("DELETE", "/api/platform/unfinished-update"),
    ("POST", "/api/platform/restart"),
    ("DELETE", "/api/projects/{project_id}"),
    ("POST", "/api/projects/{project_id}/recover"),
    ("POST", "/api/notifications/seen-all"),
    ("POST", "/api/notifications/read-all"),
    ("POST", "/api/notifications/{notification_id}/read"),
    ("DELETE", "/api/notifications"),
    ("DELETE", "/api/notifications/{notification_id}"),
  }


def test_full_access_toggle_is_owner_managed_and_strict(https, auth):
  grant, token = account_guest("alice")
  guest = {"Authorization": "Bearer " + token}
  assert https.patch(ROOT + "/" + grant, json={"full_access": True}, headers=guest).status_code == 403
  assert https.patch(ROOT + "/missing-grant", json={"full_access": True}, headers=auth).status_code == 404
  assert https.patch(ROOT + "/" + grant, json={"full_access": True, "extra": 1}, headers=auth).status_code == 422
  assert https.get(ROOT, headers=auth).json()["grants"][0]["full_access"] is False
