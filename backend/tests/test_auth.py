"""Tests for authentication flow."""

import base64
import hashlib
import json
import time
import urllib.parse
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import bcrypt
import httpx
from app import setup_code
from test_app_fixtures import create_local_app


def configure_managed_sso(monkeypatch):
  from app.config import get_settings

  settings = get_settings()
  monkeypatch.setattr(settings, "mobius_sso_issuer", "http://launcher.test")
  monkeypatch.setattr(settings, "mobius_sso_instance_id", "mob_testinstance")
  monkeypatch.setattr(settings, "frontend_origin", "http://testserver")
  return settings


def configure_runtime_identity(monkeypatch, identity):
  from app.routes import auth as auth_routes

  class Response:
    def raise_for_status(self):
      return None

    def json(self):
      return identity

  class Client:
    def __enter__(self):
      return self

    def __exit__(self, *_args):
      return None

    def get(self, path):
      assert path == "/identity"
      return Response()

  monkeypatch.setattr(
    auth_routes.runtime_identity,
    "broker_client",
    lambda *, timeout: Client(),
  )


def _mobius_login_handoff(db, *, epoch=0, username="mobius-owner"):
  from app import auth as auth_service, models
  from app.timeutil import now_naive_utc

  owner = models.Owner(
    username=username,
    hashed_password="unused",
    auth_mode="mobius",
    sso_subject="mobius-subject",
    token_epoch=epoch,
  )
  db.add(owner)
  db.flush()
  jti = "test-mobius-login-handoff"
  db.add(models.MobiusLoginHandoffGrant(
    token_hash=hashlib.sha256(jti.encode()).hexdigest(),
    owner_id=owner.id,
    owner_epoch=epoch,
    expires_at=now_naive_utc() + timedelta(seconds=60),
  ))
  db.commit()
  token = auth_service.create_access_token({
    "scope": "mobius_login_handoff",
    "sub": owner.username,
    "jti": jti,
  }, expires_delta=timedelta(seconds=60))
  return owner, token


def test_mobius_subject_fingerprint_is_stable_and_non_disclosing():
  from app.routes.auth import _mobius_subject_fingerprint

  subject = "user_private-account-id"
  fingerprint = _mobius_subject_fingerprint(subject)

  assert fingerprint == hashlib.sha256(subject.encode()).hexdigest()[:16]
  assert subject not in fingerprint
  assert len(fingerprint) == 16


def test_mobius_pkce_account_selection_is_explicit_and_loop_bounded(monkeypatch):
  import asyncio
  from app.routes import auth as auth_routes

  saved = {}

  async def broker_request(method, route, payload=None):
    assert (method, route) == ("POST", "/identity/oauth/start")
    saved.update(payload)
    return {"saved": True}

  monkeypatch.setattr(auth_routes, "_mobius_broker_request", broker_request)
  url, _ = asyncio.run(auth_routes._begin_mobius_pkce(
    {
      "instance_id": "mob_self_testinstance",
      "public_key_jwk": {"kty": "OKP"},
      "key_thumbprint": "a" * 64,
    },
    "owner",
    select_account=True,
  ))

  params = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
  assert params["prompt"] == ["select_account"]
  assert saved["select_account"] is True
  assert auth_routes._mobius_account_selection_redirect().headers["location"] == (
    "/api/auth/mobius/login/start?select_account=true"
  )
  assert auth_routes._mobius_account_mismatch_redirect().headers["location"] == (
    "/shell/?mobius_login_account_mismatch=1"
  )


def test_mobius_web_login_mismatch_retries_once_then_stops(monkeypatch, db):
  import asyncio
  from app.routes import auth as auth_routes

  _mobius_login_handoff(db)

  async def exchange(_pending, _code):
    return "receipt", {"sub": "a-different-mobius-account"}

  monkeypatch.setattr(auth_routes, "_exchange_mobius_receipt", exchange)
  pending = {"select_account": False}
  first = asyncio.run(
    auth_routes._complete_mobius_web_login(db, pending, "authorization-code")
  )
  pending["select_account"] = True
  second = asyncio.run(
    auth_routes._complete_mobius_web_login(db, pending, "authorization-code")
  )

  assert first.headers["location"] == (
    "/api/auth/mobius/login/start?select_account=true"
  )
  assert second.headers["location"] == "/shell/?mobius_login_account_mismatch=1"


def test_managed_web_login_enrolls_the_local_model_identity(monkeypatch, db):
  import asyncio
  from app.routes import auth as auth_routes

  _mobius_login_handoff(db)
  calls = []

  async def exchange(_pending, _code):
    return "header.payload.signature", {"sub": "mobius-subject"}

  async def broker_request(method, route, payload=None):
    calls.append((method, route, payload))
    if (method, route) == ("GET", "/identity"):
      return {"linked": False}
    assert (method, route) == ("POST", "/identity/enroll")
    return {"linked": True, "subject": "mobius-subject"}

  monkeypatch.setattr(auth_routes, "_exchange_mobius_receipt", exchange)
  monkeypatch.setattr(auth_routes, "_mobius_broker_request", broker_request)
  monkeypatch.setattr(
    auth_routes, "mobius_account_changed", lambda: calls.append("forget held account reads"),
  )

  response = asyncio.run(auth_routes._complete_mobius_web_login(
    db, {}, "authorization-code",
  ))

  assert response.headers["location"] == "/shell/?mobius_login=1"
  # The new link must not be hidden behind a held "not linked" identity read.
  assert calls == [
    ("GET", "/identity", None),
    ("POST", "/identity/enroll", {"receipt": "header.payload.signature"}),
    "forget held account reads",
  ]


def test_managed_web_login_accepts_the_matching_local_model_identity(monkeypatch, db):
  import asyncio
  from app.routes import auth as auth_routes

  _mobius_login_handoff(db)
  calls = []

  async def exchange(_pending, _code):
    return "header.payload.signature", {"sub": "mobius-subject"}

  async def broker_request(method, route, payload=None):
    calls.append((method, route, payload))
    assert (method, route) == ("GET", "/identity")
    return {"linked": True, "subject": "mobius-subject"}

  monkeypatch.setattr(auth_routes, "_exchange_mobius_receipt", exchange)
  monkeypatch.setattr(auth_routes, "_mobius_broker_request", broker_request)

  response = asyncio.run(auth_routes._complete_mobius_web_login(
    db, {}, "authorization-code",
  ))

  assert response.headers["location"] == "/shell/?mobius_login=1"
  assert calls == [("GET", "/identity", None)]


def test_managed_web_login_rejects_a_different_local_model_identity(monkeypatch, db):
  import asyncio
  from app.routes import auth as auth_routes

  _mobius_login_handoff(db)
  calls = []

  async def exchange(_pending, _code):
    return "header.payload.signature", {"sub": "mobius-subject"}

  async def broker_request(method, route, payload=None):
    calls.append((method, route, payload))
    assert (method, route) == ("GET", "/identity")
    return {"linked": True, "subject": "different-subject"}

  monkeypatch.setattr(auth_routes, "_exchange_mobius_receipt", exchange)
  monkeypatch.setattr(auth_routes, "_mobius_broker_request", broker_request)

  response = asyncio.run(auth_routes._complete_mobius_web_login(
    db, {}, "authorization-code",
  ))

  assert response.headers["location"] == "/shell/?mobius_login_error=1"
  assert calls == [("GET", "/identity", None)]



def test_setup_creates_owner(client):
  r = client.post("/api/auth/setup", json={"setup_code": setup_code.current(),
    "username": "admin",
    "password": "securepassword123",
  })
  assert r.status_code == 200
  assert "access_token" in r.json()


def test_managed_sso_handoff_cannot_cross_into_shell_install_protocol(client):
  from app import auth as auth_service

  handoff = auth_service.create_access_token({"scope": "mobius_sso_handoff"})
  client.cookies.set(
    "mobius_shell_install",
    handoff,
    path="/api/auth/shell-install-pass/redeem",
  )

  assert client.post("/api/auth/shell-install-pass/redeem").status_code == 401


def test_self_hosted_setup_status_stays_local(client):
  status = client.get("/api/auth/setup/status")

  assert status.status_code == 200
  assert status.json() == {"configured": False, "auth_mode": "local"}


def test_managed_mode_closes_local_first_owner_setup(client, monkeypatch):
  configure_managed_sso(monkeypatch)

  status = client.get("/api/auth/setup/status")
  setup = client.post("/api/auth/setup", json={"setup_code": setup_code.current(),
    "username": "attacker",
    "password": "not-the-owner",
  })

  assert status.json() == {"configured": False, "auth_mode": "mobius"}
  assert setup.status_code == 403
  assert "Managed sign-in" in setup.json()["detail"]


def test_managed_bootstrap_creates_the_bound_owner(client, db, monkeypatch):
  from app import models
  from app.routes import auth as auth_routes

  settings = configure_managed_sso(monkeypatch)
  configure_runtime_identity(monkeypatch, {
    "linked": True,
    "issuer": settings.mobius_sso_issuer,
    "subject": "user_managed-owner",
    "instance_id": settings.mobius_sso_instance_id,
  })

  first = client.get("/api/auth/setup/status")
  second = client.get("/api/auth/setup/status")

  async def broker_request(method, route, payload=None):
    assert (method, route, payload) == ("GET", "/identity", None)
    return {"instance_id": settings.mobius_sso_instance_id}

  async def begin_pkce(identity, owner, *, select_account=False):
    assert identity == {"instance_id": settings.mobius_sso_instance_id}
    assert owner == "owner"
    assert select_account is False
    return "http://launcher.test/identity/authorize", "s" * 43

  monkeypatch.setattr(auth_routes, "_mobius_broker_request", broker_request)
  monkeypatch.setattr(auth_routes, "_begin_mobius_pkce", begin_pkce)
  login = client.get(
    "/api/auth/mobius/login/start", follow_redirects=False,
  )

  assert first.json() == {"configured": True, "auth_mode": "mobius"}
  assert second.json() == first.json()
  db.expire_all()
  owners = db.query(models.Owner).all()
  assert len(owners) == 1
  assert owners[0].username == "owner"
  assert owners[0].auth_mode == "mobius"
  assert owners[0].sso_subject == "user_managed-owner"
  assert Path(settings.data_dir, "service-token.txt").is_file()
  assert login.status_code == 303
  assert login.headers["location"] == "http://launcher.test/identity/authorize"


def test_login_start_failure_lands_on_the_retryable_error_screen(
  client, db, monkeypatch,
):
  from app.routes import auth as auth_routes

  settings = configure_managed_sso(monkeypatch)
  configure_runtime_identity(monkeypatch, {
    "linked": True,
    "issuer": settings.mobius_sso_issuer,
    "subject": "user_managed-owner",
    "instance_id": settings.mobius_sso_instance_id,
  })
  # Bootstrap the managed owner, then make the broker unreachable.
  assert client.get("/api/auth/setup/status").json()["auth_mode"] == "mobius"

  async def broker_down(method, route, payload=None):
    raise RuntimeError("broker unreachable")

  monkeypatch.setattr(auth_routes, "_mobius_broker_request", broker_down)
  login = client.get("/api/auth/mobius/login/start", follow_redirects=False)

  assert login.status_code == 303
  assert login.headers["location"] == "/shell/?mobius_login_error=1"
  assert login.headers["cache-control"] == "no-store"


def test_managed_bootstrap_repairs_an_accidental_local_owner(
  client, db, monkeypatch,
):
  from app import auth as auth_service, models

  setup = client.post("/api/auth/setup", json={"setup_code": setup_code.current(),
    "username": "accidental-local-owner",
    "password": "securepassword123",
  })
  assert setup.status_code == 200
  owner = db.query(models.Owner).one()
  original_password = owner.hashed_password
  original_epoch = owner.token_epoch

  settings = configure_managed_sso(monkeypatch)
  configure_runtime_identity(monkeypatch, {
    "linked": True,
    "issuer": settings.mobius_sso_issuer,
    "subject": "user_managed-owner",
    "instance_id": settings.mobius_sso_instance_id,
  })

  status = client.get("/api/auth/setup/status")

  assert status.json() == {"configured": True, "auth_mode": "mobius"}
  db.expire_all()
  owner = db.query(models.Owner).one()
  assert owner.username == "accidental-local-owner"
  assert owner.auth_mode == "mobius"
  assert owner.sso_subject == "user_managed-owner"
  assert owner.token_epoch == original_epoch + 1
  assert owner.hashed_password != original_password
  assert not auth_service.verify_password(
    "securepassword123", owner.hashed_password,
  )
  assert Path(settings.data_dir, "service-token.txt").is_file()


def test_managed_configuration_blocks_local_login_before_broker_recovery(
  client, monkeypatch,
):
  setup = client.post("/api/auth/setup", json={"setup_code": setup_code.current(),
    "username": "accidental-local-owner",
    "password": "securepassword123",
  })
  assert setup.status_code == 200
  configure_managed_sso(monkeypatch)

  login = client.post(
    "/api/auth/token",
    data={
      "username": "accidental-local-owner",
      "password": "securepassword123",
    },
  )

  assert login.status_code == 403
  assert "mobius.you" in login.json()["detail"]


def test_managed_bootstrap_never_rebinds_a_local_owner(
  client, db, monkeypatch,
):
  from app import models

  client.post("/api/auth/setup", json={"setup_code": setup_code.current(),
    "username": "owner",
    "password": "securepassword123",
  })
  owner = db.query(models.Owner).one()
  owner.sso_subject = "user_existing-binding"
  db.commit()
  settings = configure_managed_sso(monkeypatch)
  configure_runtime_identity(monkeypatch, {
    "linked": True,
    "issuer": settings.mobius_sso_issuer,
    "subject": "user_different-binding",
    "instance_id": settings.mobius_sso_instance_id,
  })

  status = client.get("/api/auth/setup/status")

  assert status.json() == {"configured": True, "auth_mode": "local"}
  db.expire_all()
  owner = db.query(models.Owner).one()
  assert owner.auth_mode == "local"
  assert owner.sso_subject == "user_existing-binding"


def test_managed_bootstrap_tolerates_the_broker_starting_late(
  client, db, monkeypatch,
):
  from app import models
  from app.routes import auth as auth_routes

  configure_managed_sso(monkeypatch)

  def unavailable_broker(*, timeout):
    assert timeout == 2.0
    raise httpx.ConnectError("identity broker is still starting")

  monkeypatch.setattr(
    auth_routes.runtime_identity, "broker_client", unavailable_broker,
  )

  status = client.get("/api/auth/setup/status")

  assert status.status_code == 200
  assert status.json() == {"configured": False, "auth_mode": "mobius"}
  assert db.query(models.Owner).count() == 0


def test_managed_bootstrap_rejects_a_mismatched_broker_identity(
  client, db, monkeypatch,
):
  from app import models

  settings = configure_managed_sso(monkeypatch)
  configure_runtime_identity(monkeypatch, {
    "linked": True,
    "issuer": settings.mobius_sso_issuer,
    "subject": "user_wrong-instance",
    "instance_id": "mob_anotherinstance",
  })

  status = client.get("/api/auth/setup/status")

  assert status.json() == {"configured": False, "auth_mode": "mobius"}
  assert db.query(models.Owner).count() == 0


def test_setup_rejects_duplicate(client):
  client.post("/api/auth/setup", json={"setup_code": setup_code.current(),
    "username": "admin",
    "password": "securepassword123",
  })
  # Owner already exists, so a second setup is rejected.
  r = client.post("/api/auth/setup", json={"setup_code": setup_code.current(),
    "username": "admin2",
    "password": "anotherpassword",
  })
  assert r.status_code == 400


def test_mobius_login_handoff_is_durably_one_use(client, db):
  from app import models

  _owner, handoff = _mobius_login_handoff(db)
  client.cookies.set(
    "mobius_login_handoff",
    handoff,
    path="/api/auth/mobius/login/session",
  )

  first = client.post("/api/auth/mobius/login/session")
  assert first.status_code == 200
  assert "access_token" in first.json()

  # Restore the captured cookie: the browser deletes its copy after success,
  # but a replay must still fail from durable server-side state.
  client.cookies.set(
    "mobius_login_handoff",
    handoff,
    path="/api/auth/mobius/login/session",
  )
  replay = client.post("/api/auth/mobius/login/session")
  assert replay.status_code == 401
  db.expire_all()
  grant = db.query(models.MobiusLoginHandoffGrant).one()
  assert grant.consumed_at is not None


def test_mobius_login_handoff_accepts_a_non_ascii_username(client, db):
  _owner, handoff = _mobius_login_handoff(db, username="José")
  client.cookies.set(
    "mobius_login_handoff",
    handoff,
    path="/api/auth/mobius/login/session",
  )

  response = client.post("/api/auth/mobius/login/session")

  assert response.status_code == 200
  assert "access_token" in response.json()


def test_mobius_callback_fails_closed_on_a_non_ascii_state(client, monkeypatch):
  from app.routes import auth as auth_routes

  async def broker_request(method, route, payload=None):
    assert route == "/identity/oauth/consume"
    return {"pending": None}

  monkeypatch.setattr(auth_routes, "_mobius_broker_request", broker_request)
  client.cookies.set(
    "mobius_login_state",
    "browser-binding",
    path="/api/auth/provider/mobius/callback",
  )

  response = client.get(
    "/api/auth/provider/mobius/callback",
    params={"code": "code", "state": "é"},
    follow_redirects=False,
  )

  assert response.status_code == 303
  assert response.headers["location"] == (
    "/settings?section=ai-providers&mobius_enroll_error=1"
  )


def test_mobius_login_handoff_honors_owner_epoch_revocation(client, db):
  owner, handoff = _mobius_login_handoff(db)
  owner.token_epoch += 1
  db.commit()
  client.cookies.set(
    "mobius_login_handoff",
    handoff,
    path="/api/auth/mobius/login/session",
  )

  response = client.post("/api/auth/mobius/login/session")

  assert response.status_code == 401


def test_mobius_login_secret_cannot_cross_into_shell_install_protocol(client, db):
  from app import auth as auth_service

  _owner, handoff = _mobius_login_handoff(db)
  jti = auth_service.decode_access_token(handoff)["jti"]
  client.cookies.set(
    "mobius_shell_install",
    jti,
    path="/api/auth/shell-install-pass/redeem",
  )

  assert client.post("/api/auth/shell-install-pass/redeem").status_code == 401


def test_login_success(client):
  client.post("/api/auth/setup", json={"setup_code": setup_code.current(),
    "username": "admin",
    "password": "securepassword123",
  })
  r = client.post("/api/auth/token", data={
    "username": "admin",
    "password": "securepassword123",
  })
  assert r.status_code == 200
  assert "access_token" in r.json()


def test_login_wrong_password(client):
  client.post("/api/auth/setup", json={"setup_code": setup_code.current(),
    "username": "admin",
    "password": "securepassword123",
  })
  r = client.post("/api/auth/token", data={
    "username": "admin",
    "password": "wrongpassword",
  })
  assert r.status_code == 401


def test_login_upgrades_legacy_hash(client, db):
  """A successful legacy login migrates the authoritative owner credential."""
  from app import auth, models

  password = "a" * 100
  legacy_hash = bcrypt.hashpw(
    password.encode()[:72], bcrypt.gensalt(rounds=4)
  ).decode()
  db.add(models.Owner(username="legacy", hashed_password=legacy_hash))
  db.commit()

  response = client.post("/api/auth/token", data={
    "username": "legacy",
    "password": password,
  })

  assert response.status_code == 200
  db.expire_all()
  stored = db.query(models.Owner).filter_by(username="legacy").one()
  assert stored.hashed_password.startswith(auth.PASSWORD_HASH_PREFIX)
  assert auth.verify_password(password, stored.hashed_password) is True


def test_provider_login_rejects_cross_site_request(client, auth):
  cross = client.post(
    "/api/auth/provider/login",
    headers={**auth, "Sec-Fetch-Site": "cross-site"},
  )
  assert cross.status_code == 403


def test_provider_code_rejects_cross_site_request(client, auth):
  cross = client.post(
    "/api/auth/provider/code",
    json={"code": "abc123"},
    headers={**auth, "Sec-Fetch-Site": "cross-site"},
  )
  assert cross.status_code == 403


def test_codex_provider_login_rejects_cross_site_request(client, auth):
  cross = client.post(
    "/api/auth/provider/codex/login",
    headers={**auth, "Sec-Fetch-Site": "cross-site"},
  )
  assert cross.status_code == 403


def test_protected_route_requires_token(client):
  r = client.get("/api/apps/")
  assert r.status_code in (401, 403)


def test_protected_route_with_valid_token(client, owner_token):
  r = client.get("/api/apps/", headers={
    "Authorization": f"Bearer {owner_token}",
  })
  assert r.status_code == 200


def test_providers_models_requires_auth(client):
  """The mini-app model endpoint still rejects anonymous callers."""
  r = client.get("/api/auth/providers/models")
  assert r.status_code in (401, 403)


def test_providers_models_accepts_app_token(client, auth):
  """App-scoped JWTs (minted for the news Settings tab and the future
  Reflection Settings tab) must read the full
  model list — otherwise the picker silently falls back to one model
  per provider. The endpoint is read-only and the same list is
  already visible to every running mini-app via the CLI runtime,
  so loosening the auth here doesn't widen the surface."""
  # Need a real App row for the app-scoped JWT to resolve.
  app_id = create_local_app(
    client, auth, name="Picker host", description="x",
  )["id"]

  from app.auth import create_access_token
  from app.providers import DEFAULT_HIDDEN_MODELS, KNOWN_MODELS, invalidate_model_cache
  invalidate_model_cache()
  app_token = create_access_token({
    "sub": "test", "scope": "app", "app_id": app_id,
  })
  r = client.get(
    "/api/auth/providers/models",
    headers={"Authorization": f"Bearer {app_token}"},
  )
  assert r.status_code == 200, r.text
  body = r.json()
  # The same curated defaults the owner sees, not a one-model fallback stub.
  for provider_id in ("claude", "codex"):
    assert {m["id"] for m in body[provider_id]} == (
      set(KNOWN_MODELS[provider_id]) - DEFAULT_HIDDEN_MODELS[provider_id]
    )
  assert len(body["claude"]) > 1 and len(body["codex"]) > 1


def test_providers_status_accepts_app_token(client, auth):
  """Mini-app setup screens need provider connection status with the same
  app-scoped token they use for the model registry."""
  app_id = create_local_app(
    client, auth, name="Status host", description="x",
  )["id"]

  from app.auth import create_access_token
  app_token = create_access_token({
    "sub": "test", "scope": "app", "app_id": app_id,
  })
  r = client.get(
    "/api/auth/providers/status",
    headers={"Authorization": f"Bearer {app_token}"},
  )
  assert r.status_code == 200, r.text
  body = r.json()
  assert "claude" in body
  assert "codex" in body
  assert "configured" in body["claude"]
  assert body["claude"]["authenticated"] == body["claude"]["configured"]
  # No broker link in tests: the platform provider is listed, not signed in.
  assert body["mobius"]["available"] is True
  assert body["mobius"]["configured"] is False
  assert body["mobius"]["error"] == (
    "Sign in to your Möbius account in Settings to use Möbius models."
  )


def test_mobius_provider_is_available_without_identity_app_and_owner_switches_it(
  client, auth,
):
  """The Möbius provider is platform-owned; the owner turns it off in Settings."""
  installed = client.get("/api/auth/providers/status", headers=auth).json()
  assert installed["mobius"]["available"] is True
  assert client.get(
    "/api/auth/providers/mobius/enabled", headers=auth,
  ).json() == {"enabled": True}

  disabled = client.patch(
    "/api/auth/providers/mobius/enabled",
    headers=auth,
    json={"enabled": False},
  )
  assert disabled.status_code == 200, disabled.text
  hidden = client.get("/api/auth/providers/status", headers=auth).json()
  assert hidden["mobius"]["available"] is False
  assert hidden["mobius"]["configured"] is False
  assert hidden["mobius"]["authenticated"] is False
  assert hidden["mobius"]["error"] == "Möbius models are turned off in Settings."
  assert hidden["claude"] == installed["claude"]
  assert hidden["codex"] == installed["codex"]
  assert client.patch(
    "/api/auth/providers/mobius/enabled",
    headers=auth,
    json={"enabled": True},
  ).status_code == 200


def test_providers_status_hides_mobius_trial_from_app_principals(
  client, auth, monkeypatch,
):
  """The owner's Möbius trial balance is owner-only. App/embed principals share
  the endpoint for model-picker availability, so they must see the same
  provider fields without the owner's credit units and grant expiries."""
  from app.providers import MobiusProvider

  app = create_local_app(client, auth, name="Picker host", description="x")

  # Fake a linked subscription carrying a real trial balance.
  balance = {
    "spendable_units": 500,
    "grants": [{"amount": 500, "expires_at": "2026-12-31"}],
  }
  # Patch the class: restoring an inherited method on the shared instance
  # leaves a bound attribute that shadows later class-level auth tests.
  monkeypatch.setattr(MobiusProvider, "check_auth", lambda self, data_dir: None)
  monkeypatch.setattr(MobiusProvider, "trial_status", lambda self: balance)

  # The owner sees the trial balance.
  owner_body = client.get("/api/auth/providers/status", headers=auth).json()
  assert owner_body["mobius"]["available"] is True
  assert owner_body["mobius"].get("trial") == balance, owner_body["mobius"]

  # An app-scoped principal gets availability but never the balance.
  from app.auth import create_access_token
  app_token = create_access_token(
    {"sub": "test", "scope": "app", "app_id": app["id"]},
  )
  app_body = client.get(
    "/api/auth/providers/status",
    headers={"Authorization": f"Bearer {app_token}"},
  ).json()
  assert app_body["mobius"]["available"] is True
  assert app_body["mobius"]["configured"] is True
  assert "trial" not in app_body["mobius"]

  # A shared-browser guest uses the same models, but not the owner's credit.
  from app import models
  from app.browser_access import BrowserLineage, redeem_invitation
  from app.database import SessionLocal
  from tests.browser_access_fixtures import link_grant
  with SessionLocal() as session:
    owner = session.query(models.Owner).one()
    grant, invitation = link_grant(session, owner, "Guest")
    _, browser_session, _, _ = redeem_invitation(session, invitation)
    guest_token = create_access_token(
      {"sub": owner.username}, token_epoch=owner.token_epoch,
      browser=BrowserLineage(grant.id, browser_session.id),
    )
  guest_body = client.get(
    "/api/auth/providers/status",
    headers={"Authorization": f"Bearer {guest_token}"},
  ).json()
  assert guest_body["mobius"]["configured"] is True
  assert "trial" not in guest_body["mobius"]


def test_providers_status_rejects_empty_claude_oauth_record(
  client, auth, tmp_path, monkeypatch,
):
  """A leftover credential shell is not a connected Claude session.

  Recovery can preserve the scopes/email metadata while clearing unusable
  tokens. File-presence checks used to report that state as connected even
  though the next turn deterministically failed authentication.
  """
  from app.config import get_settings

  data_dir = tmp_path / "data"
  creds = data_dir / "cli-auth" / "claude" / ".credentials.json"
  creds.parent.mkdir(parents=True)
  creds.write_text(json.dumps({
    "claudeAiOauth": {
      "expiresAt": 0,
      "scopes": ["user:inference"],
    },
  }))
  monkeypatch.setattr(get_settings(), "data_dir", str(data_dir))

  r = client.get("/api/auth/providers/status", headers=auth)

  assert r.status_code == 200, r.text
  status = r.json()["claude"]
  assert status["configured"] is False
  assert status["authenticated"] is False
  assert "reconnect" in status["error"].lower()


def test_claude_auth_accepts_current_access_or_refreshable_session(tmp_path):
  from app.providers import ClaudeProvider

  creds = tmp_path / "cli-auth" / "claude" / ".credentials.json"
  creds.parent.mkdir(parents=True)

  creds.write_text(json.dumps({
    "claudeAiOauth": {
      "accessToken": "current-token",
      "expiresAt": int(time.time() * 1000) + 120_000,
    },
  }))
  assert ClaudeProvider().check_auth(str(tmp_path)) is None

  # Older Claude credential documents omit refreshTokenExpiresAt.
  creds.write_text(json.dumps({
    "claudeAiOauth": {
      "accessToken": "expired-token",
      "refreshToken": "refresh-token",
      "expiresAt": 0,
    },
  }))
  assert ClaudeProvider().check_auth(str(tmp_path)) is None

  creds.write_text(json.dumps({
    "claudeAiOauth": {
      "accessToken": "expired-token",
      "refreshToken": "refresh-token",
      "expiresAt": 0,
      "refreshTokenExpiresAt": int(time.time() * 1000) + 120_000,
    },
  }))
  assert ClaudeProvider().check_auth(str(tmp_path)) is None

  # A stored end outside the range the CLI accepts (here before 2025) is no
  # end under the CLI's storage rule, which Möbius follows: the refresh then
  # decides, and drops the bad end. (The CLI's own usability check would
  # count it as ended.)
  creds.write_text(json.dumps({
    "claudeAiOauth": {
      "accessToken": "expired-token",
      "refreshToken": "refresh-token",
      "expiresAt": 0,
      "refreshTokenExpiresAt": 0,
    },
  }))
  assert ClaudeProvider().check_auth(str(tmp_path)) is None


def test_claude_auth_rejects_expired_unrefreshable_session(tmp_path):
  from app.providers import ClaudeProvider

  creds = tmp_path / "cli-auth" / "claude" / ".credentials.json"
  creds.parent.mkdir(parents=True)
  creds.write_text(json.dumps({
    "claudeAiOauth": {
      "accessToken": "expired-token",
      "expiresAt": 0,
    },
  }))

  error = ClaudeProvider().check_auth(str(tmp_path))

  assert error is not None
  assert "reconnect" in error.lower()

  creds.write_text(json.dumps({
    "claudeAiOauth": {
      "accessToken": "expired-token",
      "refreshToken": "expired-refresh-token",
      "expiresAt": 0,
      "refreshTokenExpiresAt": int(time.time() * 1000) - 120_000,
    },
  }))

  error = ClaudeProvider().check_auth(str(tmp_path))

  assert error is not None
  assert "reconnect" in error.lower()


def test_claude_auth_rejects_malformed_credentials(tmp_path):
  from app.providers import ClaudeProvider

  creds = tmp_path / "cli-auth" / "claude" / ".credentials.json"
  creds.parent.mkdir(parents=True)
  creds.write_text("{not-json")

  error = ClaudeProvider().check_auth(str(tmp_path))

  assert error is not None
  assert "reconnect" in error.lower()


def test_providers_status_rejects_non_utf8_claude_credentials(
  client, auth, tmp_path, monkeypatch,
):
  from app.config import get_settings

  data_dir = tmp_path / "data"
  creds = data_dir / "cli-auth" / "claude" / ".credentials.json"
  creds.parent.mkdir(parents=True)
  creds.write_bytes(b"\xff\xfe")
  monkeypatch.setattr(get_settings(), "data_dir", str(data_dir))

  r = client.get("/api/auth/providers/status", headers=auth)

  assert r.status_code == 200, r.text
  status = r.json()["claude"]
  assert status["configured"] is False
  assert status["authenticated"] is False
  assert "reconnect" in status["error"].lower()


def test_providers_models_returns_known_models_on_missing_creds(
  client, auth,
):
  """Without real Anthropic / Codex credentials the underlying
  `list_models` falls back to KNOWN_MODELS — exercise that path and
  pin the response shape mini-apps depend on (id + name, plus a
  tier on Claude rows)."""
  from app.providers import DEFAULT_HIDDEN_MODELS, KNOWN_MODELS, invalidate_model_cache, sync_app_model_providers
  from app.config import get_settings
  sync_app_model_providers(get_settings().data_dir, force=True)
  invalidate_model_cache()
  r = client.get("/api/auth/providers/models", headers=auth)
  assert r.status_code == 200
  body = r.json()
  # The platform-owned Möbius and Gemini catalogues are listed with no app installed.
  assert set(body) == {"claude", "codex", "mobius", "gemini"}
  from app.providers import known_model_ids
  assert [m["id"] for m in body["mobius"]] == known_model_ids("mobius")
  claude_ids = [m["id"] for m in body["claude"]]
  assert claude_ids == [
    "claude-fable-5-1",
    "claude-fable-5", "claude-opus-5-5", "claude-opus-5", "claude-sonnet-5",
    "claude-opus-4-8", "claude-sonnet-4-6",
  ]
  codex_ids = [m["id"] for m in body["codex"]]
  assert codex_ids == [
    "gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna", "gpt-5.5",
  ]
  assert set(claude_ids) == set(KNOWN_MODELS["claude"]) - DEFAULT_HIDDEN_MODELS["claude"]
  assert set(codex_ids) == set(KNOWN_MODELS["codex"]) - DEFAULT_HIDDEN_MODELS["codex"]
  # Claude rows carry a tier derived from the id.
  by_id = {m["id"]: m for m in body["claude"]}
  assert by_id["claude-opus-4-8"]["name"] == "claude-opus-4-8"
  assert by_id["claude-opus-4-8"]["tier"] == "opus"
  assert by_id["claude-sonnet-4-6"]["tier"] == "sonnet"
  # Codex rows intentionally omit `tier` — the field doesn't apply.
  for row in body["codex"]:
    assert "tier" not in row
    assert "id" in row and "name" in row
  # `available` / `provider` from the shell-facing /api/models response
  # are NOT leaked through; mini-apps see only id + name (+ tier).
  for rows in body.values():
    for row in rows:
      assert set(row).issubset({"id", "name", "tier"})


def _mobius_receipt(issuer, instance_id):
  from app.routes import auth as auth_routes

  payload = base64.urlsafe_b64encode(json.dumps({
    "sub": "mobius-test-account",
    "instance_id": instance_id,
    "iss": issuer,
    "aud": auth_routes._MOBIUS_RECEIPT_AUDIENCE,
    "exp": time.time() + 300,
  }).encode()).decode().rstrip("=")
  return f"header.{payload}.signature"


def test_self_hosted_link_stays_pinned_to_the_canonical_issuer(monkeypatch):
  from app.routes import auth as auth_routes

  redirected = "https://redirected.example"
  monkeypatch.setenv("MOBIUS_IDENTITY_ISSUER", redirected)
  pending = {"instance_id": "mob_self_testinstance"}

  assert auth_routes._mobius_pinned_issuer() == auth_routes._MOBIUS_IDENTITY_ISSUER
  auth_routes._validate_mobius_receipt_claims(
    _mobius_receipt(auth_routes._MOBIUS_IDENTITY_ISSUER, pending["instance_id"]),
    pending,
  )
  try:
    auth_routes._validate_mobius_receipt_claims(
      _mobius_receipt(redirected, pending["instance_id"]), pending,
    )
  except ValueError:
    pass
  else:
    raise AssertionError("a receipt from an environment override was accepted")


def test_launcher_deployed_instance_keeps_the_canonical_issuer_by_default(
  monkeypatch,
):
  from app.routes import auth as auth_routes

  configure_managed_sso(monkeypatch)
  monkeypatch.delenv("MOBIUS_IDENTITY_ISSUER", raising=False)
  assert auth_routes._mobius_pinned_issuer() == auth_routes._MOBIUS_IDENTITY_ISSUER

  # Pointing identity anywhere but the deploying launcher changes nothing.
  monkeypatch.setenv("MOBIUS_IDENTITY_ISSUER", "https://redirected.example")
  assert auth_routes._mobius_pinned_issuer() == auth_routes._MOBIUS_IDENTITY_ISSUER


def test_issuer_pin_accepts_case_only_for_the_deploying_launcher(monkeypatch):
  from app.routes import auth as auth_routes

  settings = configure_managed_sso(monkeypatch)
  monkeypatch.setattr(settings, "mobius_sso_issuer", "https://launcher.example")
  monkeypatch.setenv("MOBIUS_IDENTITY_ISSUER", settings.mobius_sso_issuer.upper() + "/")
  assert auth_routes._mobius_pinned_issuer() == settings.mobius_sso_issuer
  monkeypatch.setenv("MOBIUS_IDENTITY_ISSUER", settings.mobius_sso_issuer + "/unexpected")
  assert auth_routes._mobius_pinned_issuer() == auth_routes._MOBIUS_IDENTITY_ISSUER


def test_instance_pointed_at_its_deploying_launcher_links_only_with_it(monkeypatch):
  import asyncio

  from app.routes import auth as auth_routes

  settings = configure_managed_sso(monkeypatch)
  launcher = settings.mobius_sso_issuer
  monkeypatch.setenv("MOBIUS_IDENTITY_ISSUER", launcher + "/")
  pending = {
    "instance_id": settings.mobius_sso_instance_id,
    "verifier": "v" * 64,
    "redirect_uri": "http://testserver/callback",
    "public_key_jwk": {"kty": "OKP"},
  }
  posted = []

  class ExchangeResponse:
    def raise_for_status(self):
      return None

    def json(self):
      return {"enrollment_receipt": _mobius_receipt(launcher, pending["instance_id"])}

  class ExchangeClient:
    def __init__(self, *args, **kwargs):
      pass

    async def __aenter__(self):
      return self

    async def __aexit__(self, *_args):
      return None

    async def post(self, url, **_kwargs):
      posted.append(url)
      return ExchangeResponse()

  monkeypatch.setattr(auth_routes.httpx, "AsyncClient", ExchangeClient)

  assert auth_routes._mobius_authorization_issuer() == launcher
  _receipt, claims = asyncio.run(
    auth_routes._exchange_mobius_receipt(pending, "launcher-code")
  )
  assert posted == [launcher + "/identity/token"]
  assert claims["iss"] == launcher
  try:
    auth_routes._validate_mobius_receipt_claims(
      _mobius_receipt(auth_routes._MOBIUS_IDENTITY_ISSUER, pending["instance_id"]),
      pending,
    )
  except ValueError:
    pass
  else:
    raise AssertionError("a receipt from another launcher was accepted")


def test_self_host_mobius_callback_uses_single_use_broker_state_without_auth_header(
  client, auth, monkeypatch,
):
  from app.routes import auth as auth_routes

  saved = {}
  broker_calls = []
  instance_id = "mob_self_testinstance"

  async def broker_request(method, route, payload=None):
    broker_calls.append((method, route, payload))
    if route == "/identity":
      return {
        "linked": False,
        "instance_id": instance_id,
        "public_key_jwk": {"kty": "OKP", "crv": "Ed25519", "x": "x" * 43},
        "key_thumbprint": "a" * 64,
      }
    if route == "/identity/oauth/start":
      saved.update(payload)
      return {"saved": True}
    if route == "/identity/oauth/consume":
      if payload["state"] != saved.get("state"):
        return {"pending": None}
      value = dict(saved)
      saved.clear()
      return {"pending": value}
    if route == "/identity/enroll":
      return {"linked": True}
    raise AssertionError(route)

  receipt_payload = base64.urlsafe_b64encode(json.dumps({
    "sub": "mobius-test-account",
    "instance_id": instance_id,
    "iss": auth_routes._MOBIUS_IDENTITY_ISSUER,
    "aud": auth_routes._MOBIUS_RECEIPT_AUDIENCE,
    "exp": time.time() + 300,
  }).encode()).decode().rstrip("=")

  class ExchangeResponse:
    def raise_for_status(self):
      return None

    def json(self):
      return {"enrollment_receipt": f"header.{receipt_payload}.signature"}

  class ExchangeClient:
    def __init__(self, *args, **kwargs):
      pass

    async def __aenter__(self):
      return self

    async def __aexit__(self, *_args):
      return None

    async def post(self, *_args, **_kwargs):
      return ExchangeResponse()

  monkeypatch.setattr(auth_routes, "_mobius_broker_request", broker_request)
  start = client.post("/api/auth/provider/mobius/login", headers=auth)
  assert start.status_code == 200
  authorization_url = urllib.parse.urlparse(start.json()["authorization_url"])
  state = urllib.parse.parse_qs(authorization_url.query)["state"][0]
  monkeypatch.setattr(auth_routes.httpx, "AsyncClient", ExchangeClient)

  # A top-level browser redirect has no localStorage bearer header. State is
  # the one-use callback credential and is consumed by the root broker.
  callback = client.get(
    "/api/auth/provider/mobius/callback",
    params={"code": "central-code", "state": state},
    follow_redirects=False,
  )
  assert callback.status_code == 303
  assert callback.headers["location"] == (
    "/settings?section=ai-providers&mobius_enroll_return=1"
  )
  replay = client.get(
    "/api/auth/provider/mobius/callback",
    params={"code": "central-code", "state": state},
    follow_redirects=False,
  )
  assert replay.status_code == 303
  assert replay.headers["location"] == (
    "/settings?section=ai-providers&mobius_enroll_error=1"
  )
  assert sum(route == "/identity/enroll" for _, route, _ in broker_calls) == 1


def test_providers_models_respects_hidden_model_prefs(client, auth):
  """Mini-app pickers use the same visible model list the chat picker
  does, so hiding a model globally should remove it from this endpoint
  too."""
  from app.providers import invalidate_model_cache
  invalidate_model_cache()
  r0 = client.patch(
    "/api/owner/model-prefs",
    headers=auth,
    json={"hidden": {"claude-opus-4-8": True, "gpt-5.5": True}},
  )
  assert r0.status_code == 200, r0.text

  r = client.get("/api/auth/providers/models", headers=auth)
  assert r.status_code == 200, r.text
  body = r.json()
  assert "claude-opus-4-8" not in [m["id"] for m in body["claude"]]
  assert "gpt-5.5" not in [m["id"] for m in body["codex"]]
  assert body["claude"]
  assert body["codex"]


# ---------------------------------------------------------------------------
# CSRF hardening (Task 1): setup endpoint now protected
# ---------------------------------------------------------------------------

def test_setup_rejects_cross_site_request(client):
  """POST /api/auth/setup must reject cross-site requests (Sec-Fetch-Site:
  cross-site). First-boot setup via curl is unaffected because curl does not
  send Sec-Fetch-Site at all, so the guard passes the request through."""
  r = client.post(
    "/api/auth/setup",
    json={"setup_code": setup_code.current(), "username": "admin", "password": "securepassword123"},
    headers={"Sec-Fetch-Site": "cross-site"},
  )
  assert r.status_code == 403


def test_setup_rejects_opaque_cross_site_request_without_bearer(client):
  """Origin null alone is not the authenticated app-sandbox exception."""
  r = client.post(
    "/api/auth/setup",
    json={"setup_code": setup_code.current(), "username": "admin", "password": "securepassword123"},
    headers={"Origin": "null", "Sec-Fetch-Site": "cross-site"},
  )
  assert r.status_code == 403


def test_setup_allows_curl_style_request(client):
  """Setup with no Sec-Fetch-Site header (e.g. curl) must still work."""
  r = client.post(
    "/api/auth/setup",
    json={"setup_code": setup_code.current(),
      "username": "admin",
      "password": "securepassword123",
    },
  )
  assert r.status_code == 200
  assert "access_token" in r.json()


# ---------------------------------------------------------------------------
# Login tracking cap (Task 7): dict eviction on overflow
# ---------------------------------------------------------------------------

def test_login_failure_tracking_caps_at_10k(client):
  """_login_failures must not grow beyond _LOGIN_TRACK_CAP entries so a
  username-enumeration flood can't exhaust the process heap."""
  from app.routes.auth import (
    _LOGIN_TRACK_CAP, _login_failures, _record_login_failure,
  )
  # Snapshot the starting length (other tests may leave entries).
  import app.routes.auth as _auth_mod
  _auth_mod._login_failures = {}
  # Insert one more than the cap — the dict must stay at or below the cap.
  for i in range(_LOGIN_TRACK_CAP + 5):
    _record_login_failure(f"user_{i}")
  assert len(_auth_mod._login_failures) <= _LOGIN_TRACK_CAP


def test_login_cooldown_tracking_caps_at_10k(client):
  """_login_cooldown_until must also be capped to avoid unbounded growth."""
  import app.routes.auth as _auth_mod
  _auth_mod._login_failures = {}
  _auth_mod._login_cooldown_until = {}
  # 30+ failures triggers the longest cooldown and writes to _login_cooldown_until.
  from app.routes.auth import _LOGIN_TRACK_CAP, _record_login_failure
  for i in range(_LOGIN_TRACK_CAP + 5):
    # Directly set failures to 30 so each record_failure call creates a cooldown.
    _auth_mod._login_failures[f"user_{i}"] = 29
    _record_login_failure(f"user_{i}")
  assert len(_auth_mod._login_cooldown_until) <= _LOGIN_TRACK_CAP


def test_concurrent_first_setups_leave_exactly_one_owner(client, monkeypatch):
  """Two first-boot setups racing past the "no owner yet" check must not both
  succeed: a second, silent owner account would hold full owner authority."""
  import threading

  from sqlalchemy.orm import Session

  from app import models
  from app.database import SessionLocal

  # Hold both requests at the insert so each has already passed the emptiness
  # check — the window a real race needs, made deterministic.
  barrier = threading.Barrier(2)
  real_add = Session.add

  def add_after_both_checked(self, instance, *args, **kwargs):
    if isinstance(instance, models.Owner):
      try:
        barrier.wait(timeout=5)
      except threading.BrokenBarrierError:
        pass
    return real_add(self, instance, *args, **kwargs)

  monkeypatch.setattr(Session, "add", add_after_both_checked)
  statuses = {}
  code = setup_code.current()

  def setup(username):
    statuses[username] = client.post("/api/auth/setup", json={"setup_code": code,
      "username": username, "password": "testpassword123",
    }).status_code

  threads = [threading.Thread(target=setup, args=(name,)) for name in ("first", "second")]
  for thread in threads:
    thread.start()
  for thread in threads:
    thread.join()

  assert sorted(statuses.values()) == [200, 400]
  with SessionLocal() as db:
    owners = [row.username for row in db.query(models.Owner).all()]
  winner = next(name for name, status in statuses.items() if status == 200)
  assert owners == [winner]


def test_setup_requires_the_one_time_code_from_the_server(client):
  """Reaching the URL first is not enough to claim a self-hosted instance."""
  body = {"username": "admin", "password": "securepassword123"}
  assert client.post("/api/auth/setup", json=body).status_code == 403
  assert client.post(
    "/api/auth/setup", json={**body, "setup_code": "AAAA-AAAA-AAAA-AAAA"},
  ).status_code == 403
  assert client.get("/api/auth/setup/status").json()["configured"] is False


def test_setup_rejects_a_non_ascii_code_as_an_ordinary_wrong_code(client):
  """Unicode letters must fail like any wrong code, not crash the comparison."""
  code = setup_code.current()
  body = {"username": "admin", "password": "securepassword123"}
  for typed in ("é", "Ａ" * 16, code[:15] + "é", code + "é"):
    r = client.post("/api/auth/setup", json={**body, "setup_code": typed})
    assert r.status_code == 403, (typed, r.status_code, r.text)
  assert client.get("/api/auth/setup/status").json()["configured"] is False
  assert setup_code.code_path().exists()


def test_setup_code_is_forgiving_about_case_and_dashes_and_works_once(client):
  code = setup_code.current()
  assert len(code) == 16
  typed = " " + "-".join(code[i:i + 4] for i in range(0, 16, 4)).lower() + " "
  r = client.post("/api/auth/setup", json={
    "username": "admin", "password": "securepassword123", "setup_code": typed,
  })
  assert r.status_code == 200, r.text
  assert not setup_code.code_path().exists()
  assert client.post("/api/auth/setup", json={
    "username": "other", "password": "securepassword123", "setup_code": typed,
  }).status_code == 400


def test_setup_status_issues_a_stable_owner_only_code(client):
  setup_code.retire()
  client.get("/api/auth/setup/status")
  path = setup_code.code_path()
  assert path.exists()
  assert path.stat().st_mode & 0o777 == 0o600
  first = setup_code.current()
  client.get("/api/auth/setup/status")
  assert setup_code.current() == first


def test_setup_code_is_logged_for_the_operator(client, caplog):
  setup_code.retire()
  with caplog.at_level("WARNING", logger="moebius.auth"):
    code = setup_code.current()
  formatted = "-".join(code[i:i + 4] for i in range(0, 16, 4))
  assert formatted in caplog.text


def test_boot_announces_the_code_only_while_a_self_hosted_owner_is_missing(
  client, monkeypatch, caplog,
):
  import logging
  from app import startup

  ctx = SimpleNamespace(logger=logging.getLogger("test.startup"))
  setup_code.retire()
  with caplog.at_level("WARNING", logger="moebius.auth"):
    startup._announce_setup_code(ctx)
  assert setup_code.code_path().exists()
  assert "Möbius setup code" in caplog.text

  client.post("/api/auth/setup", json={
    "setup_code": setup_code.current(),
    "username": "admin", "password": "securepassword123",
  })
  setup_code.current()  # a stray code left behind must not survive a boot
  startup._announce_setup_code(ctx)
  assert not setup_code.code_path().exists()


def test_managed_boot_never_issues_a_setup_code(client, monkeypatch):
  from app import startup

  configure_managed_sso(monkeypatch)
  setup_code.retire()
  startup._announce_setup_code(SimpleNamespace(logger=None))
  assert not setup_code.code_path().exists()
