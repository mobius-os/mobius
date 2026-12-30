"""Identity app authorization and local-account behavior."""

from datetime import datetime
import httpx
import pytest
from fastapi import HTTPException

from urllib.parse import parse_qs, urlparse

from app import models
from app.auth import create_app_token
from app.database import SessionLocal
from test_app_fixtures import create_local_app


@pytest.mark.asyncio
async def test_managed_railway_inventory_forwards_region_opt_in_only_when_requested(monkeypatch):
  from app.routes import identity

  paths = []

  async def managed_response(method, path, **_kwargs):
    assert method == "GET"
    paths.append(path)
    return httpx.Response(200, json={"connection": None, "instances": []})

  monkeypatch.setattr(identity, "_managed_response", managed_response)
  await identity._managed_railway_remote()
  await identity._managed_railway_remote(include_region_options=True)
  assert paths == [
    "/api/instance/v1/railway",
    "/api/instance/v1/railway?region_options=1",
  ]


@pytest.mark.asyncio
async def test_managed_railway_inventory_forwards_each_opt_in_only_when_requested(monkeypatch):
  from app.routes import identity

  paths = []

  async def managed_response(method, path, **_kwargs):
    paths.append(path)
    return httpx.Response(200, json={"connection": None, "instances": []})

  monkeypatch.setattr(identity, "_managed_response", managed_response)
  await identity._managed_railway_remote(include_workspace_ids=True)
  await identity._managed_railway_remote(
    include_region_options=True, include_workspace_ids=True,
  )
  assert paths == [
    "/api/instance/v1/railway?workspace_ids=1",
    "/api/instance/v1/railway?region_options=1&workspace_ids=1",
  ]


def test_linked_railway_inventory_forwards_the_workspace_opt_in(
  client, auth, monkeypatch,
):
  granted, calls = _linked_railway_bridge(
    client, auth, monkeypatch,
    lambda *_: _Upstream(200, {"connection": None, "instances": []}),
  )
  plain = client.get("/api/identity/railway", headers=granted)
  asked = client.get(
    "/api/identity/railway?region_options=1&workspace_ids=1", headers=granted,
  )

  assert (plain.status_code, asked.status_code) == (200, 200)
  base = "https://www.mobius.you/api/account/v1/railway"
  assert [call[1] for call in calls] == [base, base + "?region_options=1&workspace_ids=1"]


@pytest.mark.asyncio
async def test_linked_instance_resolves_another_accounts_handle(db, monkeypatch):
  from app.routes import identity

  owner = models.Owner(username="owner", hashed_password="test")
  db.add(owner)
  db.flush()
  db.add(models.IdentityAccountLink(
    owner_id=owner.id,
    access_token_encrypted=identity._seal("linked-account-token-" + "x" * 32),
    scopes_json=["identity:read"],
  ))
  db.commit()
  request_seen = {}

  class Client:
    async def __aenter__(self):
      return self

    async def __aexit__(self, *_args):
      return None

    async def get(self, url, *, headers):
      request_seen.update(url=url, headers=headers)
      request = httpx.Request("GET", url)
      return httpx.Response(
        200,
        json={"handle": "collaborator", "hosts": ["collaborator.example"]},
        request=request,
      )

  monkeypatch.setattr(identity.httpx, "AsyncClient", lambda **_kwargs: Client())

  hosts = await identity.resolve_handle_hosts(db, owner.id, "@Collaborator")

  assert hosts == ["collaborator.example"]
  assert request_seen["url"].endswith("/api/account/v1/identity/handles/collaborator")
  assert request_seen["headers"]["Authorization"].startswith("Bearer ")


@pytest.mark.asyncio
async def test_handle_resolution_falls_back_until_account_route_is_deployed(db, monkeypatch):
  from app.routes import identity

  owner = models.Owner(username="owner", hashed_password="test")
  db.add(owner)
  db.flush()
  db.add(models.IdentityAccountLink(
    owner_id=owner.id,
    access_token_encrypted=identity._seal("linked-account-token-" + "x" * 32),
    scopes_json=["identity:read"],
  ))
  db.commit()

  class Client:
    async def __aenter__(self):
      return self

    async def __aexit__(self, *_args):
      return None

    async def get(self, url, *, headers):
      return httpx.Response(
        404,
        text="<!doctype html><title>Not Found</title>",
        request=httpx.Request("GET", url),
      )

  monkeypatch.setattr(identity.httpx, "AsyncClient", lambda **_kwargs: Client())

  assert await identity.resolve_handle_hosts(db, owner.id, "collaborator") is None


@pytest.mark.asyncio
async def test_handle_resolution_preserves_explicit_missing_handle(db, monkeypatch):
  from app.routes import identity

  owner = models.Owner(username="owner", hashed_password="test")
  db.add(owner)
  db.flush()
  db.add(models.IdentityAccountLink(
    owner_id=owner.id,
    access_token_encrypted=identity._seal("linked-account-token-" + "x" * 32),
    scopes_json=["identity:read"],
  ))
  db.commit()

  class Client:
    async def __aenter__(self):
      return self

    async def __aexit__(self, *_args):
      return None

    async def get(self, url, *, headers):
      return httpx.Response(
        404,
        json={"detail": "No one has claimed that mobius.you handle."},
        request=httpx.Request("GET", url),
      )

  monkeypatch.setattr(identity.httpx, "AsyncClient", lambda **_kwargs: Client())

  with pytest.raises(identity.HTTPException) as exc:
    await identity.resolve_handle_hosts(db, owner.id, "collaborator")
  assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_handle_resolution_rejects_invalid_success_payload(db, monkeypatch):
  from app.routes import identity

  owner = models.Owner(username="owner", hashed_password="test")
  db.add(owner)
  db.flush()
  db.add(models.IdentityAccountLink(
    owner_id=owner.id,
    access_token_encrypted=identity._seal("linked-account-token-" + "x" * 32),
    scopes_json=["identity:read"],
  ))
  db.commit()

  class Client:
    async def __aenter__(self):
      return self

    async def __aexit__(self, *_args):
      return None

    async def get(self, url, *, headers):
      return httpx.Response(
        200, json=["not", "a", "handle", "result"],
        request=httpx.Request("GET", url),
      )

  monkeypatch.setattr(identity.httpx, "AsyncClient", lambda **_kwargs: Client())

  with pytest.raises(identity.HTTPException) as exc:
    await identity.resolve_handle_hosts(db, owner.id, "collaborator")
  assert exc.value.status_code == 502


def _app_auth(client, auth, *, granted: bool, railway_granted: bool = False):
  app_id = create_local_app(client, auth, name="identity-test", description="t")["id"]
  with SessionLocal() as session:
    app = session.query(models.App).filter(models.App.id == app_id).one()
    app.capability_contract = {
      "schema": 1,
      "data": {
        "identity_manage": granted,
        "railway_manage": railway_granted,
      },
    }
    session.commit()
  minted = client.post("/api/auth/app-token", json={"app_id": app_id}, headers=auth)
  assert minted.status_code == 200, minted.text
  return {"Authorization": f"Bearer {minted.json()['token']}"}


@pytest.fixture
def account_service(monkeypatch):
  """Stub the account-service HTTP client behind the identity bridge.

  ``account_service(handler)`` routes every ``client.request`` to
  ``handler(method, url, **kwargs) -> (status_code, json_payload)``.
  """
  def install(handler):
    class Response:
      def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload

      def json(self):
        return self._payload

    class Client:
      def __init__(self, *args, **kwargs):
        pass

      async def __aenter__(self):
        return self

      async def __aexit__(self, *args):
        return None

      async def request(self, method, url, **kwargs):
        return Response(*handler(method, url, **kwargs))

    monkeypatch.setattr("app.routes.identity.httpx.AsyncClient", Client)

  return install


def _link_account(client, auth):
  from app.routes.identity import _seal

  granted = _app_auth(client, auth, granted=True)
  with SessionLocal() as session:
    owner = session.query(models.Owner).one()
    session.add(models.IdentityAccountLink(
      owner_id=owner.id,
      access_token_encrypted=_seal("linked-token-" + "x" * 40),
      scopes_json=["identity:read", "identity:write", "deployments:read"],
    ))
    session.commit()
  return granted


def test_identity_app_requires_reviewed_capability(client, auth):
  denied = _app_auth(client, auth, granted=False)
  assert client.get("/api/identity", headers=denied).status_code == 403

  granted = _app_auth(client, auth, granted=True)
  response = client.get("/api/identity", headers=granted)
  assert response.status_code == 200, response.text
  body = response.json()
  assert body["account_mode"] == "signed_out"
  assert body["account_unavailable"] is False
  assert body["profile"] is None
  assert "test" not in response.text
  assert body["deployments"][0]["current"] is True
  with SessionLocal() as session:
    owner = session.query(models.Owner).one()
    assert body["member_since"] == owner.created_at.date().isoformat()


def test_mobius_model_switch_defaults_on_and_can_be_changed_without_account(
  client, auth,
):
  from app.config import get_settings
  from app import providers

  # The owner (Settings) and an app holding the identity grant (installed
  # Möbius · You copies) share the switch; other apps may not touch it.
  granted = _app_auth(client, auth, granted=True)
  denied = _app_auth(client, auth, granted=False)
  assert client.get("/api/auth/providers/mobius/enabled", headers=auth).json() == {
    "enabled": True,
  }
  assert client.get("/api/auth/providers/mobius/enabled", headers=denied).status_code == 403
  assert client.patch(
    "/api/auth/providers/mobius/enabled", headers=denied, json={"enabled": False},
  ).status_code == 403
  assert client.get("/api/auth/providers/mobius/enabled", headers=granted).json() == {
    "enabled": True,
  }
  changed = client.patch(
    "/api/auth/providers/mobius/enabled",
    headers=granted,
    json={"enabled": False},
  )
  assert changed.status_code == 200, changed.text
  assert changed.json() == {"enabled": False}
  assert not providers.provider_enabled(get_settings().data_dir, "mobius")
  assert client.get("/api/auth/providers/mobius/enabled", headers=granted).json() == {
    "enabled": False,
  }
  restored = client.patch(
    "/api/auth/providers/mobius/enabled",
    headers=granted,
    json={"enabled": True},
  )
  assert restored.status_code == 200, restored.text
  assert restored.json() == {"enabled": True}


def test_identity_member_since_preserves_the_owners_original_calendar_date(
  client, auth,
):
  granted = _app_auth(client, auth, granted=True)
  with SessionLocal() as session:
    owner = session.query(models.Owner).one()
    owner.created_at = datetime(2022, 3, 4, 23, 59, 58)
    session.commit()

  response = client.get("/api/identity", headers=granted)

  assert response.status_code == 200, response.text
  assert response.json()["member_since"] == "2022-03-04"


def test_linked_agent_access_and_trial_activation_are_proxied_without_credentials(
  client, auth, account_service, monkeypatch,
):
  granted = _link_account(client, auth)
  seen = []
  remote = {
    "models": [{
      "id": "evolve",
      "name": "Evolve",
      "pricing": {"input": 0.3, "cached_input": 0.01, "output": 1.2},
    }],
    "balance": {"available_units": 2_000_000, "available_usd": "2.000000"},
    "trial": {"state": "active"},
    "retention": {
      "policy": "local-testing-v1",
      "notice": "Test conversations are stored privately for testing.",
    },
  }

  def handler(method, url, **kwargs):
    seen.append((method, url, kwargs["headers"]))
    return 200, remote

  account_service(handler)
  from app.routes import identity as identity_routes
  forgotten = []
  monkeypatch.setattr(identity_routes, "mobius_account_changed", lambda: forgotten.append(True))
  reread = []
  monkeypatch.setattr(
    identity_routes, "provider_allowance_changed", lambda provider, _dir: reread.append(provider))

  async def no_broker(*_args, **_kwargs):
    raise httpx.ConnectError("no broker")

  monkeypatch.setattr(identity_routes, "runtime_identity_broker_request", no_broker)
  status = client.get("/api/identity/agent", headers=granted)
  assert forgotten == []
  activation = client.post("/api/identity/agent/trial", headers=granted)
  # Activated credit must not hide behind a held zero balance.
  assert forgotten == [True]
  assert reread == ["mobius"]

  assert status.status_code == activation.status_code == 200
  # Models and prices still show while the credit balance cannot be read.
  # Those answers went to an app without the credits grant, which gets none.
  answer = {"agent_access": "available", **remote, "credits": None}
  assert status.json() == activation.json() == answer
  assert client.get("/api/identity/agent", headers=auth).json() == {
    **answer, "credits": {"unreadable": True},
  }
  assert seen[0][0:2] == (
    "GET", "https://www.mobius.you/api/account/v1/agent",
  )
  assert seen[1][0:2] == (
    "POST", "https://www.mobius.you/api/account/v1/agent/trial",
  )
  assert seen[0][2]["Authorization"].startswith("Bearer linked-token-")


def test_model_access_shows_the_credit_balance_only_with_the_credits_grant(
  client, auth, account_service, monkeypatch,
):
  from app import app_consent
  from app.routes import identity as identity_routes

  identity_only = _link_account(client, auth)
  account_service(lambda *_args, **_kwargs: (200, {
    "models": [{
      "id": "evolve", "name": "Evolve",
      "pricing": {"input": 0.3, "cached_input": 0.01, "output": 1.2},
    }],
    "balance": {"available_units": 0, "available_usd": "0.000000"},
    "trial": {"state": "active"},
    "retention": {"policy": "local-testing-v1", "notice": "Test conversations are stored privately for testing."},
  }))
  asked = []

  async def broker(_method, path, **_kwargs):
    asked.append(path)
    return {"credits": {
      "usd_per_credit": "0.5", "model_only_micro": 0, "model_only_expires_at": None,
      "bought_micro": 5_000_000, "owed_micro": 0,
    }}

  monkeypatch.setattr(identity_routes, "runtime_identity_broker_request", broker)

  def shown(headers):
    answers = [
      client.get("/api/identity/agent", headers=headers),
      client.post("/api/identity/agent/trial", headers=headers),
    ]
    assert [answer.status_code for answer in answers] == [200, 200], [a.text for a in answers]
    credits = [answer.json()["credits"] for answer in answers]
    assert credits[0] == credits[1]
    return credits[0]

  assert shown(identity_only) is None
  assert asked == []
  assert shown(auth)["bought_micro"] == 5_000_000

  # The credits grant counts only once a Store app's owner accepted it.
  with SessionLocal() as session:
    app = session.query(models.App).filter(models.App.name == "identity-test").one()
    app.capability_contract = {
      "schema": 1, "data": {"identity_manage": True, "credits_manage": True}}
    session.commit()
  assert shown(identity_only) is None
  with SessionLocal() as session:
    app = session.query(models.App).filter(models.App.name == "identity-test").one()
    app.manifest_url = "https://store.example/identity-test/mobius.json"
    assert app_consent.accept(app, app_consent.request_digest(app_consent.current_rows(app)))
    session.commit()
    owner = session.query(models.Owner).one()
    token = create_app_token(app.id, owner.username, owner.token_epoch, app.token_nonce,
                             consent=app_consent.session_id(app))
  assert shown({"Authorization": f"Bearer {token}"})["bought_micro"] == 5_000_000


def test_agent_credits_keeps_only_a_readable_balance():
  from app.routes.identity import _agent_credits

  credits = {
    "usd_per_credit": "0.5", "model_only_micro": 2_400_000,
    "model_only_expires_at": "2027-01-12T09:00:00+00:00",
    "bought_micro": 5_000_000, "owed_micro": 0,
  }
  assert _agent_credits({"credits": {**credits, "route": "hidden"}}) == {
    **credits, "usd_per_credit": 0.5, "bought_unusable": False, "on_hold": False,
  }
  # Only the free credit pays for models: a payment is disputed.
  held = {"available_units": 1_200_000, "debt_units": 0, "spendable_units": 1_200_000}
  assert _agent_credits({"credits": credits, "balance": held})["bought_unusable"] is True
  # A dispute that holds everything bought leaves none to count, and says why.
  disputed = _agent_credits({
    "credits": {**credits, "bought_micro": 0, "restriction": "a card payment is disputed"},
    "balance": {"available_units": 0, "debt_units": 0, "spendable_units": 0},
  })
  assert disputed["on_hold"] is True and disputed["bought_unusable"] is False
  # The credits service was unreachable: the rest still stands.
  assert _agent_credits({"credits": {**credits, "bought_micro": None}})["bought_micro"] is None
  # This gateway does not count in credits.
  assert _agent_credits({"balance": {}}) is _agent_credits({"credits": None}) is None
  for unreadable in (
    None, [], {"credits": "5"},
    {"credits": {**credits, "usd_per_credit": "0"}},
    {"credits": {**credits, "usd_per_credit": "nan"}},
    {"credits": {**credits, "model_only_micro": -1}},
    {"credits": {**credits, "owed_micro": "3"}},
  ):
    assert _agent_credits(unreadable) == {"unreadable": True}


@pytest.mark.asyncio
async def test_managed_agent_access_uses_the_root_broker(monkeypatch, db):
  from app.config import get_settings
  from app.routes import identity

  settings = get_settings()
  monkeypatch.setattr(settings, "mobius_sso_issuer", "https://www.mobius.you")
  monkeypatch.setattr(settings, "mobius_sso_instance_id", "mob_managed")
  calls = []
  public = {
    "models": [{
      "id": "evolve",
      "name": "Evolve",
      "pricing": {"input": 0.3, "cached_input": 0.01, "output": 1.2},
    }],
    "balance": {"available_units": 2_000_000},
    "trial": {"state": "ready"},
    "retention": {
      "policy": "local-testing-v1",
      "notice": "Test conversations are stored privately for testing.",
    },
  }

  class Response:
    status_code = 200

    @staticmethod
    def json():
      return public

  async def managed_response(method, path, **_kwargs):
    calls.append((method, path))
    return Response()

  monkeypatch.setattr(identity, "_managed_response", managed_response)

  assert await identity._agent_remote(db, 1, "GET") == public
  assert await identity._agent_remote(db, 1, "POST") == public
  assert calls == [
    ("GET", "/api/instance/v1/agent"),
    ("POST", "/api/instance/v1/agent/trial"),
  ]


def test_agent_contract_rejects_nested_routing_fields_and_projects_public_data():
  from app.routes.identity import _agent_contract

  public = {
    "models": [{
      "id": "evolve",
      "name": "Evolve",
      "pricing": {"input": 0.3, "cached_input": 0.01, "output": 1.2},
      "context_window": 1_000_000,
    }],
    "balance": {"available_units": 2_000_000, "available_usd": "2.000000"},
    "trial": {"state": "active"},
    "retention": {
      "policy": "local-testing-v1",
      "notice": "Test conversations are stored privately for testing.",
    },
  }
  assert _agent_contract(public) == public

  leaked_payloads = [
    {**public, "provider": "hidden"},
    {**public, "models": [{**public["models"][0], "provider": "hidden"}]},
    {**public, "models": [{
      **public["models"][0],
      "pricing": {**public["models"][0]["pricing"], "route": "hidden"},
    }]},
    {**public, "balance": {**public["balance"], "provider_account": "hidden"}},
    {**public, "trial": {**public["trial"], "campaign": "hidden"}},
    {**public, "retention": {**public["retention"], "training_bucket": "hidden"}},
  ]
  for payload in leaked_payloads:
    with pytest.raises(HTTPException) as error:
      _agent_contract(payload)
    assert error.value.status_code == 502


def test_agent_contract_rejects_oversized_integer_prices():
  from app.routes.identity import _agent_contract

  payload = {
    "models": [{
      "id": "evolve",
      "name": "Evolve",
      "pricing": {"input": 10**400, "cached_input": 0.01, "output": 1.2},
    }],
    "balance": {"available_units": 2_000_000},
    "trial": {"state": "ready"},
    "retention": {
      "policy": "local-testing-v1",
      "notice": "Test conversations are stored privately for testing.",
    },
  }

  with pytest.raises(HTTPException) as error:
    _agent_contract(payload)
  assert error.value.status_code == 502


def test_trial_fund_exhaustion_keeps_the_actionable_gateway_error(
  client, auth, account_service,
):
  granted = _link_account(client, auth)
  account_service(lambda *_args, **_kwargs: (
    409,
    {"error": {
      "code": "trial_fund_exhausted",
      "message": (
        "The shared trial fund is currently empty. Your account is ready, "
        "and the owner can add more trial capacity."
      ),
    }},
  ))

  response = client.post("/api/identity/agent/trial", headers=granted)

  assert response.status_code == 409
  assert response.json()["detail"]["code"] == "trial_fund_exhausted"
  assert "owner can add more trial capacity" in response.json()["detail"]["message"]


def test_identity_permission_is_part_of_review_contract():
  from app.app_capabilities import contract_from_app_state, contract_from_manifest

  contract = contract_from_manifest({
    "permissions": {"identity_manage": True},
  })
  assert contract["data"]["identity_manage"] is True
  local = contract_from_app_state(
    models.App(name="Identity", slug="identity", source_dir="/tmp/identity"),
    contract_permissions={"identity_manage": True},
  )
  assert local["data"]["identity_manage"] is True


def test_railway_permission_is_separate_from_identity_management(client, auth):
  identity_only = _app_auth(client, auth, granted=True)
  assert client.get("/api/identity/railway", headers=identity_only).status_code == 403

  railway = _app_auth(
    client, auth, granted=True, railway_granted=True,
  )
  response = client.get("/api/identity/railway", headers=railway)
  assert response.status_code == 200, response.text
  assert response.json() == {
    "railway_access": "signed_out",
    "connection": None,
    "instances": [],
  }


def test_linked_railway_inventory_requires_reconsent_for_legacy_grants(
  client, auth,
):
  from app.routes.identity import _seal

  granted = _app_auth(
    client, auth, granted=True, railway_granted=True,
  )
  with SessionLocal() as session:
    owner = session.query(models.Owner).one()
    session.add(models.IdentityAccountLink(
      owner_id=owner.id,
      access_token_encrypted=_seal("legacy-token-" + "x" * 40),
      scopes_json=["identity:read", "identity:write", "deployments:read"],
    ))
    session.commit()

  response = client.get("/api/identity/railway", headers=granted)

  assert response.status_code == 200
  assert response.json() == {
    "railway_access": "reconnect",
    "connection": None,
    "instances": [],
  }


def test_linked_railway_inventory_is_proxied_without_credentials(
  client, auth, monkeypatch,
):
  from app.routes.identity import _seal

  granted = _app_auth(
    client, auth, granted=True, railway_granted=True,
  )
  with SessionLocal() as session:
    owner = session.query(models.Owner).one()
    session.add(models.IdentityAccountLink(
      owner_id=owner.id,
      access_token_encrypted=_seal("railway-token-" + "x" * 40),
      scopes_json=[
        "deployments:delete", "deployments:read", "identity:read",
        "identity:write", "railway:read", "railway:write",
      ],
    ))
    session.commit()

  class Response:
    status_code = 200

    @staticmethod
    def json():
      return {
        "connection": {
          "connected": True,
          "account": "owner@example.com",
          "workspace": "Personal",
          "plan": "hobby",
          "deploy_blocked": "",
        },
        "instances": [{"id": "mob_one"}],
      }

  class Client:
    def __init__(self, *args, **kwargs):
      assert kwargs.get("follow_redirects") is False

    async def __aenter__(self):
      return self

    async def __aexit__(self, *args):
      return None

    async def get(self, url, **kwargs):
      assert url in {
        "https://www.mobius.you/api/account/v1/railway",
        "https://www.mobius.you/api/account/v1/railway?region_options=1",
      }
      requested_urls.append(url)
      assert kwargs["headers"]["Authorization"].startswith("Bearer railway-token-")
      return Response()

  requested_urls = []
  monkeypatch.setattr("app.routes.identity.httpx.AsyncClient", Client)
  response = client.get("/api/identity/railway", headers=granted)
  opted_in = client.get("/api/identity/railway?region_options=1", headers=granted)

  assert response.status_code == 200
  assert opted_in.status_code == 200
  assert requested_urls == [
    "https://www.mobius.you/api/account/v1/railway",
    "https://www.mobius.you/api/account/v1/railway?region_options=1",
  ]
  assert response.json()["railway_access"] == "available"
  assert response.json()["instances"] == [{"id": "mob_one"}]
  assert "token" not in response.text


def test_linked_railway_mutations_use_the_scoped_server_bridge(
  client, auth, monkeypatch,
):
  from app.routes.identity import _seal

  granted = _app_auth(
    client, auth, granted=True, railway_granted=True,
  )
  with SessionLocal() as session:
    owner = session.query(models.Owner).one()
    session.add(models.IdentityAccountLink(
      owner_id=owner.id,
      access_token_encrypted=_seal("railway-token-" + "x" * 40),
      scopes_json=[
        "deployments:delete", "deployments:read", "identity:read",
        "identity:write", "railway:read", "railway:write",
      ],
    ))
    session.commit()

  calls = []

  class Response:
    status_code = 202

    @staticmethod
    def json():
      return {"instance": {"id": "mob_example", "status": "queued"}}

  class ConnectResponse:
    status_code = 200

    @staticmethod
    def json():
      return {
        "authorization_url": (
          "https://www.mobius.you/railway/connect?popup=1&account_request=signed"
        ),
      }

  class Client:
    def __init__(self, *args, **kwargs):
      assert kwargs.get("follow_redirects") is False

    async def __aenter__(self):
      return self

    async def __aexit__(self, *args):
      return None

    async def request(self, method, url, **kwargs):
      calls.append((method, url, kwargs.get("json")))
      assert kwargs["headers"]["Authorization"].startswith("Bearer railway-token-")
      return Response()

    async def post(self, url, **kwargs):
      assert url == "https://www.mobius.you/api/account/v1/railway/connect/start"
      assert kwargs["headers"]["Authorization"].startswith("Bearer railway-token-")
      return ConnectResponse()

  monkeypatch.setattr("app.routes.identity.httpx.AsyncClient", Client)
  connect = client.post("/api/identity/railway/connect/start", headers=granted)
  renamed = client.patch(
    "/api/identity/railway/deployments/mob_example",
    json={"name": "Writing room"},
    headers=granted,
  )
  updates = client.patch(
    "/api/identity/railway/deployments/mob_example/updates",
    json={"update_policy": "manual"},
    headers=granted,
  )
  assert connect.status_code == 200
  assert connect.json()["authorization_url"].startswith("https://www.mobius.you/")
  assert renamed.status_code == 200
  assert updates.status_code == 202
  assert calls == [
    (
      "PATCH",
      "https://www.mobius.you/api/account/v1/railway/instances/mob_example",
      {"name": "Writing room"},
    ),
    (
      "PATCH",
      "https://www.mobius.you/api/account/v1/railway/instances/mob_example/updates",
      {"update_policy": "manual"},
    ),
  ]


def _linked_railway_bridge(client, auth, monkeypatch, respond):
  """Grant Railway access with a linked account; return the bridge call log."""
  from app.routes.identity import _seal

  granted = _app_auth(client, auth, granted=True, railway_granted=True)
  with SessionLocal() as session:
    owner = session.query(models.Owner).one()
    session.add(models.IdentityAccountLink(
      owner_id=owner.id,
      access_token_encrypted=_seal("railway-token-" + "x" * 40),
      scopes_json=[
        "deployments:delete", "deployments:read", "identity:read",
        "identity:write", "railway:read", "railway:write",
      ],
    ))
    session.commit()
  calls = []

  class Client:
    def __init__(self, *args, **kwargs):
      pass

    async def __aenter__(self):
      return self

    async def __aexit__(self, *args):
      return None

    async def request(self, method, url, **kwargs):
      calls.append((method, url, kwargs.get("json")))
      return respond(method, url)

    async def get(self, url, **kwargs):
      return await self.request("GET", url, **kwargs)

  monkeypatch.setattr("app.routes.identity.httpx.AsyncClient", Client)
  return granted, calls


class _Upstream:
  def __init__(self, status_code, payload):
    self.status_code = status_code
    self._payload = payload

  def json(self):
    return self._payload


@pytest.mark.parametrize(("method", "path"), [
  ("POST", "/api/identity/railway/deployments"),
  ("POST", "/api/identity/railway/deployments/mob_example/retry"),
  ("DELETE", "/api/identity/railway/deployments/mob_example"),
  ("PATCH", "/api/identity/railway/deployments/mob_example/compute"),
  ("PATCH", "/api/identity/railway/deployments/mob_example/storage"),
  ("POST", "/api/identity/railway/deployments/mob_example/recovery"),
  ("POST", "/api/identity/railway/deployments/mob_example/confirm-absent"),
  ("POST", "/api/identity/railway/disconnect"),
])
def test_owner_only_deployment_actions_are_sent_to_the_account_website(
  client, auth, monkeypatch, method, path,
):
  # Anything inside Möbius can call these routes (the agent, an app, root), and
  # they reach every deployment the owner has, so Möbius never performs them.
  granted, calls = _linked_railway_bridge(
    client, auth, monkeypatch,
    lambda *_: _Upstream(202, {"instance": {"id": "mob_example"}}),
  )
  response = client.request(
    method, path, headers=granted,
    json={"name": "Team box", "workspace_id": "ws_team", "volume_mb": 2048,
          "confirmed_absent": True},
  )

  assert response.status_code == 409
  detail = response.json()["detail"]
  assert detail["code"] == "confirm_on_account"
  assert detail["confirm_url"] == "https://www.mobius.you/dashboard"
  assert "mobius.you" in detail["message"]
  assert calls == []


@pytest.mark.parametrize("status, access", [
  (200, "available"), (401, "signed_out"), (403, "reconnect"),
  (503, "unavailable"),
])
def test_linked_railway_dashboard_is_opt_in_in_every_access_state(
  client, auth, monkeypatch, status, access,
):
  granted, calls = _linked_railway_bridge(
    client, auth, monkeypatch,
    lambda *_: _Upstream(status, {"connection": None, "instances": []}),
  )
  expected = {"railway_access": access, "connection": None, "instances": []}
  for query in ("", "?dashboard=0", "?dashboard=true", "?dashboard=1"):
    response = client.get("/api/identity/railway" + query, headers=granted)
    assert response.status_code == 200
    assert response.json() == {
      **expected,
      **({"dashboard_url": "https://www.mobius.you/dashboard"}
         if query == "?dashboard=1" else {}),
    }
  assert all(call[:2] == (
    "GET", "https://www.mobius.you/api/account/v1/railway",
  ) for call in calls)


def test_signed_out_railway_dashboard_uses_configured_account_not_request_origin(
  client, auth, monkeypatch,
):
  from app.config import get_settings

  monkeypatch.setattr(get_settings(), "mobius_account_origin", "https://account.example")
  granted = _app_auth(client, auth, granted=True, railway_granted=True)
  response = client.get(
    "/api/identity/railway?dashboard=1&dashboard_url=https://untrusted.example",
    headers={**granted, "Host": "untrusted.example"},
  )
  assert response.status_code == 200
  assert response.json() == {
    "railway_access": "signed_out", "connection": None, "instances": [],
    "dashboard_url": "https://account.example/dashboard",
  }


def _launched_from(monkeypatch, auth, issuer):
  """Make this instance one a launcher deployed; the owner signs in again.

  A session belongs to the launcher it was issued under, so the test owner's
  local-sign-in session would no longer be accepted.
  """
  from app.auth import create_access_token
  from app.config import get_settings

  settings = get_settings()
  monkeypatch.setattr(settings, "mobius_sso_issuer", issuer)
  monkeypatch.setattr(settings, "mobius_sso_instance_id", "mob_managed")
  auth["Authorization"] = "Bearer " + create_access_token(
    {"sub": "test"}, token_epoch=0,
  )


@pytest.mark.parametrize("status, access", [(200, "available"), (503, "unavailable")])
def test_managed_railway_dashboard_uses_issuer_even_when_inventory_unavailable(
  client, auth, monkeypatch, status, access,
):
  from app.routes import identity

  _launched_from(monkeypatch, auth, "https://issuer.example")
  granted = _app_auth(client, auth, granted=True, railway_granted=True)
  calls = []

  async def managed_response(method, path, **_kwargs):
    calls.append((method, path))
    return _Upstream(status, {"connection": None, "instances": []})

  monkeypatch.setattr(identity, "_managed_response", managed_response)
  expected = {"railway_access": access, "connection": None, "instances": []}
  assert client.get("/api/identity/railway", headers=granted).json() == expected
  response = client.get("/api/identity/railway?dashboard=1", headers=granted)
  assert response.status_code == 200
  assert response.json() == {**expected, "dashboard_url": "https://issuer.example/dashboard"}
  assert calls == [("GET", "/api/instance/v1/railway")] * 2


@pytest.mark.parametrize("field", ["mobius_account_origin", "mobius_sso_issuer"])
@pytest.mark.parametrize("origin", [
  "https://user:password@account.example", "https://account.example/path",
  "https://account.example?next=other", "https://account.example#other",
  "javascript:alert(1)", "//account.example", "http://account.example",
  "https://account.example:invalid",
])
def test_dashboard_account_settings_reject_unsafe_origins(field, origin):
  from app.config import Settings

  values = {"mobius_sso_instance_id": "mob_managed",
            "mobius_sso_issuer": "https://issuer.example", field: origin}
  with pytest.raises(ValueError):
    Settings(**values)


def test_railway_read_opt_ins_do_not_grant_railway_permission(client, auth):
  identity_only = _app_auth(client, auth, granted=True)
  for path in (
    "/api/identity/railway?dashboard=1",
    "/api/identity/railway/deployments/mob_example/metrics?cost=1",
  ):
    assert client.get(path, headers=identity_only).status_code == 403


def _railway_metrics():
  return {
    "runtime": {"status_label": "Active", "region_label": "Europe",
                "latest_deployment_at": "2026-01-01", "data_status": "available"},
    "cpu": {"label": "0.1 vCPU", "limit_label": "2 vCPU", "percent": "5"},
    "memory": {"label": "256 MB", "limit_label": "4096 MB", "percent": "6"},
    "volume": {"used_label": "1 GB", "allocated_label": "5 GB", "percent": "20"},
    "network": {"rx_label": "1 MB", "tx_label": "2 MB", "percent": "1"},
  }


def _railway_cost(**changes):
  return {"heading": "$3 estimated this month", "note": "Estimate, not an invoice.",
          "percent": "60", **changes}


@pytest.mark.parametrize("managed", [False, True])
@pytest.mark.parametrize("with_cost", [False, True])
def test_railway_metrics_cost_opt_in_forwards_and_preserves_older_services(
  client, auth, monkeypatch, managed, with_cost,
):
  from app.routes import identity

  public = _railway_metrics()

  def respond(_method, url):
    return _Upstream(200, {
      **public,
      **({"cost": _railway_cost(raw_cost={"usd": 3}, future="private")}
         if url.endswith("?cost=1") and with_cost else {}),
    })

  if managed:
    _launched_from(monkeypatch, auth, "https://issuer.example")
    granted = _app_auth(client, auth, granted=True, railway_granted=True)
    calls = []

    async def managed_response(method, path, **kwargs):
      calls.append((method, path, kwargs.get("json")))
      return respond(method, path)

    monkeypatch.setattr(identity, "_managed_response", managed_response)
    upstream = "/api/instance/v1/railway/instances/mob_example/metrics"
  else:
    granted, calls = _linked_railway_bridge(client, auth, monkeypatch, respond)
    upstream = "https://www.mobius.you/api/account/v1/railway/instances/mob_example/metrics"

  path = "/api/identity/railway/deployments/mob_example/metrics"
  for query in ("", "?cost=0", "?cost=true", "?cost=1"):
    response = client.get(path + query, headers=granted)
    assert response.status_code == 200
    assert response.json() == {
      **public, **({"cost": _railway_cost()} if query == "?cost=1" and with_cost else {}),
    }
  assert calls == [
    ("GET", upstream, None), ("GET", upstream, None),
    ("GET", upstream, None), ("GET", upstream + "?cost=1", None),
  ]


def test_local_metrics_reports_the_container_without_the_account_service(
  client, auth, monkeypatch,
):
  from app.routes import identity

  # The current self-hosted card has no Railway instance; its meters read the
  # local container through this endpoint, shaped like the managed metrics but
  # with no cost row (cost is managed-only and the contract rejects it here).
  payload = _railway_metrics()
  monkeypatch.setattr(identity, "collect_local_metrics", lambda: payload)

  granted = _app_auth(client, auth, granted=True)
  response = client.get("/api/identity/local/metrics", headers=granted)
  assert response.status_code == 200, response.text
  assert response.json() == payload

  # The reader grant gates it, like the rest of the account bridge.
  denied = _app_auth(client, auth, granted=False)
  assert client.get("/api/identity/local/metrics", headers=denied).status_code == 403


def test_local_metrics_collector_returns_the_meter_contract_shape():
  from app.local_metrics import collect_local_metrics
  from app.routes.identity import _railway_metrics_contract

  # Whatever this container exposes, the collector must stay contract-valid so
  # the endpoint never 502s on its own live reading.
  metrics = collect_local_metrics()
  assert _railway_metrics_contract(metrics) == metrics


@pytest.mark.parametrize("cost", [
  None, [], "raw", 0, {}, {"heading": "missing fields"},
  _railway_cost(heading=4), _railway_cost(note=False), _railway_cost(percent=None),
  _railway_cost(heading="h" * 201), _railway_cost(note="n" * 361),
  _railway_cost(percent="p" * 41),
])
def test_railway_metrics_rejects_malformed_or_oversized_cost(cost):
  from app.routes.identity import _railway_metrics_contract

  with pytest.raises(HTTPException) as exc:
    _railway_metrics_contract({**_railway_metrics(), "cost": cost}, include_cost=True)
  assert exc.value.status_code == 502


def test_railway_metrics_projects_only_bounded_display_cost():
  from app.routes.identity import _railway_metrics_contract

  cost = _railway_cost(heading="😀" * 200, note="n" * 360, percent="p" * 40)
  payload = {**_railway_metrics(), "cost": {**cost, "raw_cost": {"usd": 99}}}
  assert _railway_metrics_contract(payload, include_cost=True) == {
    **_railway_metrics(), "cost": cost,
  }
  assert "raw_cost" in payload["cost"]


@pytest.mark.parametrize("include_cost", [False, True])
@pytest.mark.parametrize("section", ["runtime", "cpu", "memory", "volume", "network"])
def test_railway_metrics_cost_does_not_relax_runtime_contract(include_cost, section):
  from app.routes.identity import _railway_metrics_contract

  payload = _railway_metrics()
  payload[section]["extra"] = "private"
  with pytest.raises(HTTPException):
    _railway_metrics_contract(payload, include_cost=include_cost)


def test_railway_metrics_without_opt_in_keeps_exact_old_contract():
  from app.routes.identity import _railway_metrics_contract

  assert _railway_metrics_contract(_railway_metrics()) == _railway_metrics()
  for extra in ({"cost": _railway_cost()}, {"raw_cost": {"usd": 3}}):
    with pytest.raises(HTTPException):
      _railway_metrics_contract({**_railway_metrics(), **extra})
    if "raw_cost" in extra:
      with pytest.raises(HTTPException):
        _railway_metrics_contract({**_railway_metrics(), **extra}, include_cost=True)


def _workspace_plans(**changes):
  limits = {
    "cpu_choices": [1, 2, 4], "max_cpu": 8, "default_cpu": 2,
    "memory_options_mb": [1024, 4096], "max_memory_mb": 8192,
    "default_memory_mb": 4096, "volume_options_mb": [5000, 10000],
    "default_volume_mb": 5000, "included_usd": 5.0,
  }
  workspace = {
    "id": "ws_personal", "name": "Personal", "plan": "hobby",
    "deploy_blocked": "", "plan_limits": limits,
  }
  workspace.update(changes)
  return {"workspaces": [workspace]}


def test_railway_workspace_plans_are_proxied_after_the_contract_check(
  client, auth, monkeypatch,
):
  granted, calls = _linked_railway_bridge(
    client, auth, monkeypatch, lambda *_: _Upstream(200, _workspace_plans()),
  )
  response = client.get("/api/identity/railway/workspace-plans", headers=granted)

  assert response.status_code == 200
  assert response.json() == _workspace_plans()
  assert calls == [(
    "GET", "https://www.mobius.you/api/account/v1/railway/workspace-plans", None,
  )]


def test_older_account_service_without_workspace_plans_is_reported_as_missing(
  client, auth, monkeypatch,
):
  granted, _ = _linked_railway_bridge(
    client, auth, monkeypatch,
    lambda *_: _Upstream(404, {"detail": "Not Found"}),
  )
  response = client.get("/api/identity/railway/workspace-plans", headers=granted)

  assert response.status_code == 404


def _bad_limits(**changes):
  limits = dict(_workspace_plans()["workspaces"][0]["plan_limits"])
  limits.update(changes)
  return {"plan_limits": limits}


@pytest.mark.parametrize("payload", [
  {"current": "ws_personal"},
  {**_workspace_plans(), "workspaces": _workspace_plans()["workspaces"] * 2},
  {**_workspace_plans(), "workspaces": "nope"},
  {**_workspace_plans(), "workspaces": _workspace_plans()["workspaces"] * 101},
  _workspace_plans(id=""),
  _workspace_plans(id="w" * 129),
  _workspace_plans(name=3),
  _workspace_plans(name=""),
  _workspace_plans(plan="platinum"),
  _workspace_plans(plan=["hobby"]),
  _workspace_plans(plan={"name": "hobby"}),
  _workspace_plans(plan=None),
  _workspace_plans(deploy_blocked="x" * 1001),
  _workspace_plans(deploy_blocked=None),
  _workspace_plans(plan_limits=None),
  _workspace_plans(**_bad_limits(max_cpu=True)),
  _workspace_plans(**_bad_limits(max_cpu=-1)),
  _workspace_plans(**_bad_limits(default_volume_mb=0)),
  _workspace_plans(**_bad_limits(included_usd="5")),
  _workspace_plans(**_bad_limits(included_usd=True)),
  _workspace_plans(**_bad_limits(memory_options_mb=["1024"])),
  _workspace_plans(**_bad_limits(cpu_choices=list(range(51)))),
])
def test_railway_workspace_plans_contract_rejects_unbounded_or_malformed_state(payload):
  from app.routes.identity import _railway_workspace_plans_contract

  with pytest.raises(HTTPException) as refused:
    _railway_workspace_plans_contract(payload)
  assert refused.value.status_code == 502


def test_railway_workspace_plans_contract_drops_fields_a_newer_account_service_adds():
  from app.routes.identity import _railway_workspace_plans_contract

  payload = _workspace_plans(extra="x", **_bad_limits(future_limit=5))
  payload["extra_top"] = 1
  payload["workspaces"][0]["plan_limits"]["future_limit"] = 5

  assert _railway_workspace_plans_contract(payload) == _workspace_plans()


@pytest.mark.parametrize("current", ["ws_personal", None, "", 7])
def test_railway_workspace_plans_contract_ignores_a_legacy_current_key(current):
  from app.routes.identity import _railway_workspace_plans_contract

  payload = {**_workspace_plans(), "current": current}

  assert _railway_workspace_plans_contract(payload) == _workspace_plans()


def test_railway_workspace_plans_contract_counts_characters_not_bytes():
  from app.routes.identity import _railway_workspace_plans_contract

  assert _railway_workspace_plans_contract(
    _workspace_plans(name="\N{GRINNING FACE}" * 128)
  )["workspaces"][0]["name"] == "\N{GRINNING FACE}" * 128


def test_railway_workspace_plans_contract_accepts_unknown_credit_and_no_workspaces():
  from app.routes.identity import _railway_workspace_plans_contract

  unknown = _workspace_plans(plan="unknown", **_bad_limits(included_usd=None))
  enterprise = _workspace_plans(plan="enterprise", **_bad_limits(included_usd=None))
  empty = {"workspaces": []}

  assert _railway_workspace_plans_contract(unknown) == unknown
  assert _railway_workspace_plans_contract(enterprise) == enterprise
  assert _railway_workspace_plans_contract(empty) == empty


def test_railway_workspace_plans_contract_accepts_the_largest_listing_with_emoji_names():
  from app.routes.identity import _railway_workspace_plans_contract

  base = _workspace_plans()["workspaces"][0]
  largest = {"workspaces": [
    {**base, "id": f"ws_{index}", "name": "\N{GRINNING FACE}" * 128,
     "deploy_blocked": "x" * 1000}
    for index in range(100)
  ]}

  assert _railway_workspace_plans_contract(largest) == largest


@pytest.mark.parametrize("name", ["   ", "x" * 81])
def test_railway_rename_rejects_invalid_names_before_bridge_call(
  client, auth, monkeypatch, name,
):
  from app.routes.identity import _seal

  granted = _app_auth(
    client, auth, granted=True, railway_granted=True,
  )
  with SessionLocal() as session:
    owner = session.query(models.Owner).one()
    session.add(models.IdentityAccountLink(
      owner_id=owner.id,
      access_token_encrypted=_seal("railway-token-" + "x" * 40),
      scopes_json=[
        "deployments:delete", "deployments:read", "identity:read",
        "identity:write", "railway:read", "railway:write",
      ],
    ))
    session.commit()

  class Client:
    def __init__(self, *args, **kwargs):
      raise AssertionError("invalid names must not reach the Railway bridge")

  monkeypatch.setattr("app.routes.identity.httpx.AsyncClient", Client)
  response = client.patch(
    "/api/identity/railway/deployments/mob_example",
    json={"name": name},
    headers=granted,
  )

  assert response.status_code == 422
  assert response.json()["detail"] == (
    "Choose a deployment name between 1 and 80 characters."
  )


def test_linked_railway_deletion_recovery_requires_fresh_bounded_state(
  client, auth, monkeypatch,
):
  from app.routes.identity import _seal

  granted = _app_auth(
    client, auth, granted=True, railway_granted=True,
  )
  with SessionLocal() as session:
    owner = session.query(models.Owner).one()
    session.add(models.IdentityAccountLink(
      owner_id=owner.id,
      access_token_encrypted=_seal("railway-token-" + "x" * 40),
      scopes_json=[
        "deployments:delete", "deployments:read", "identity:read",
        "identity:write", "railway:read", "railway:write",
      ],
    ))
    session.commit()

  calls = []

  class Response:
    status_code = 200

    def __init__(self, payload):
      self.payload = payload

    def json(self):
      return self.payload

  class Client:
    def __init__(self, *args, **kwargs):
      assert kwargs.get("follow_redirects") is False

    async def __aenter__(self):
      return self

    async def __aexit__(self, *args):
      return None

    async def request(self, method, url, **kwargs):
      calls.append((method, url, kwargs.get("json")))
      assert kwargs["headers"]["Authorization"].startswith("Bearer railway-token-")
      if method == "GET":
        return Response({
          "state": "missing_unconfirmed",
          "message": "Railway says this project may already be gone.",
          "can_confirm_absent": True,
        })
      return Response({"instance": {"id": "mob_example", "status": "deleted"}})

  monkeypatch.setattr("app.routes.identity.httpx.AsyncClient", Client)
  diagnosis = client.get(
    "/api/identity/railway/deployments/mob_example/deletion", headers=granted,
  )
  confirmed = client.post(
    "/api/identity/railway/deployments/mob_example/confirm-absent",
    json={"confirmed_absent": True},
    headers=granted,
  )

  assert diagnosis.status_code == 200
  assert diagnosis.json()["state"] == "missing_unconfirmed"
  assert diagnosis.json()["can_confirm_absent"] is True
  # Diagnosis stays readable; confirming the project is gone (which forgets the
  # deployment) is finished on the account website.
  assert confirmed.status_code == 409
  assert confirmed.json()["detail"]["code"] == "confirm_on_account"
  assert calls == [
    (
      "GET",
      "https://www.mobius.you/api/account/v1/railway/instances/mob_example/deletion",
      None,
    ),
  ]


def test_railway_deletion_recovery_rejects_unbounded_upstream_state():
  from app.routes.identity import _railway_deletion_contract
  from fastapi import HTTPException

  invalid = {
    "state": "provider-invented-state",
    "message": "x",
    "can_confirm_absent": True,
  }
  try:
    _railway_deletion_contract(invalid)
  except HTTPException as exc:
    assert exc.status_code == 502
  else:
    raise AssertionError("invalid deletion state was accepted")


def test_link_start_keeps_pkce_verifier_server_side_and_supersedes(
  client, auth,
):
  granted = _app_auth(client, auth, granted=True)

  first = client.post(
    "/api/identity/link/start", json={"provider": "google"}, headers=granted,
  )
  assert first.status_code == 200, first.text
  first_body = first.json()
  query = parse_qs(urlparse(first_body["authorization_url"]).query)
  assert query["provider"] == ["google"]
  assert query["code_challenge_method"] == ["S256"]
  assert query["state"] == [first_body["state"]]
  assert query["client_origin"] == ["http://localhost:5173"]
  assert "code_verifier" not in first.text

  second = client.post(
    "/api/identity/link/start", json={"provider": "apple"}, headers=granted,
  )
  assert second.status_code == 200, second.text
  with SessionLocal() as session:
    rows = session.query(models.IdentityLinkAttempt).all()
    assert len(rows) == 1
    assert rows[0].attempt_id == second.json()["attempt"]
    assert first_body["state"] not in rows[0].state_digest
    assert "code_verifier" not in rows[0].verifier_encrypted


def test_link_start_does_not_create_a_throwaway_server_side_oauth_flow(
  client, auth, monkeypatch,
):
  class UnexpectedAuthorizationClient:
    def __init__(self, *args, **kwargs):
      raise AssertionError("link start must not call the authorization URL")

  monkeypatch.setattr(
    "app.routes.identity.httpx.AsyncClient", UnexpectedAuthorizationClient,
  )
  granted = _app_auth(client, auth, granted=True)
  response = client.post(
    "/api/identity/link/start", json={"provider": "google"}, headers=granted,
  )
  assert response.status_code == 200
  with SessionLocal() as session:
    assert session.query(models.IdentityLinkAttempt).count() == 1


def test_link_complete_consumes_attempt_and_stores_encrypted_grant(
  client, auth, monkeypatch,
):
  granted = _app_auth(client, auth, granted=True)
  plain_token = "account-token-" + "x" * 40
  broker_calls = []

  async def broker_request(method, route, payload=None, *, timeout=10.0):
    broker_calls.append((method, route, payload, timeout))
    if (method, route) == ("GET", "/identity"):
      return {
        "linked": False,
        "instance_id": "mob_self_test",
        "public_key_jwk": {"kty": "OKP", "crv": "Ed25519", "x": "key"},
        "key_thumbprint": "a" * 64,
      }
    assert (method, route) == ("POST", "/identity/enroll")
    assert payload == {"receipt": "header.payload.signature"}
    return {
      "linked": True,
      "subject": "usr_123",
      "instance_id": "mob_self_test",
    }

  monkeypatch.setattr(
    "app.routes.identity.runtime_identity_broker_request", broker_request,
  )

  class Response:
    def __init__(self, status_code, body=None):
      self.status_code = status_code
      self._body = body

    def json(self):
      return self._body

  class Client:
    def __init__(self, *args, **kwargs):
      pass

    async def __aenter__(self):
      return self

    async def __aexit__(self, *args):
      return None

    async def post(self, url, **kwargs):
      assert url.endswith("/api/account-links/token")
      assert len(kwargs["json"]["code_verifier"]) >= 43
      assert kwargs["json"]["runtime_identity"] == {
        "instance_id": "mob_self_test",
        "public_key_jwk": {"kty": "OKP", "crv": "Ed25519", "x": "key"},
        "key_thumbprint": "a" * 64,
      }
      return Response(200, {
        "access_token": plain_token,
        "token_type": "Bearer",
        "scope": (
          "deployments:delete deployments:read identity:read identity:write "
          "railway:read railway:write"
        ),
        "identity": {
          "profile": {
            "user_id": "usr_123",
            "email": "owner@example.com",
            "display_name": "Owner",
            "handle": "owner",
            "avatar_url": None,
          },
          "deployments": [{
            "id": "remote", "name": "Production", "status": "Active",
            "url": "https://example.com", "current": False,
          }],
        },
        "enrollment_receipt": "header.payload.signature",
      })

    async def get(self, url, **kwargs):
      assert url.startswith("https://www.mobius.you/connect/mobius?")
      return Response(200)

    async def request(self, method, url, **kwargs):
      raise AssertionError("completion must not need a second remote request")

  monkeypatch.setattr("app.routes.identity.httpx.AsyncClient", Client)
  started = client.post(
    "/api/identity/link/start", json={"provider": "google"}, headers=granted,
  ).json()
  completed = client.post("/api/identity/link/complete", json={
    "code": "one-use-code-" + "c" * 32,
    "state": started["state"],
    "attempt": started["attempt"],
  }, headers=granted)
  assert completed.status_code == 200, completed.text
  body = completed.json()
  assert body["account_mode"] == "linked"
  assert body["profile"]["user_id"] == "usr_123"
  assert [item["id"] for item in body["deployments"]] == ["remote", "local"]
  assert "linked_at" not in body
  assert isinstance(body["member_since"], str)
  assert [call[:2] for call in broker_calls] == [
    ("GET", "/identity"),
    ("POST", "/identity/enroll"),
  ]

  with SessionLocal() as session:
    assert session.query(models.IdentityLinkAttempt).count() == 0
    link = session.query(models.IdentityAccountLink).one()
    assert plain_token not in link.access_token_encrypted
    assert link.scopes_json == [
      "deployments:delete", "deployments:read", "identity:read",
      "identity:write", "railway:read", "railway:write",
    ]

  replacement = client.post(
    "/api/identity/link/start", json={"provider": "apple"}, headers=granted,
  )
  assert replacement.status_code == 409
  assert replacement.json()["detail"] == (
    "Disconnect the current account before linking another."
  )

  replay = client.post("/api/identity/link/complete", json={
    "code": "one-use-code-" + "c" * 32,
    "state": started["state"],
    "attempt": started["attempt"],
  }, headers=granted)
  assert replay.status_code == 400


def test_unlink_removes_local_link_when_remote_grant_is_already_gone(
  client, auth, monkeypatch,
):
  from app.routes.identity import _seal

  granted = _app_auth(client, auth, granted=True)
  with SessionLocal() as session:
    owner = session.query(models.Owner).one()
    session.add(models.IdentityAccountLink(
      owner_id=owner.id,
      access_token_encrypted=_seal("expired-token-" + "x" * 40),
      scopes_json=["identity:read", "identity:write", "deployments:read"],
    ))
    session.commit()

  class Client:
    def __init__(self, *args, **kwargs):
      pass

    async def __aenter__(self):
      return self

    async def __aexit__(self, *args):
      return None

    async def post(self, url, **kwargs):
      assert url == "https://www.mobius.you/api/account-links/revoke"
      return type("Response", (), {"status_code": 401})()

  monkeypatch.setattr("app.routes.identity.httpx.AsyncClient", Client)
  response = client.delete("/api/identity/link", headers=granted)

  assert response.status_code == 204
  with SessionLocal() as session:
    assert session.query(models.IdentityAccountLink).count() == 0


def test_link_completion_keeps_retry_state_when_host_response_is_lost(
  client, auth, monkeypatch,
):
  granted = _app_auth(client, auth, granted=True)

  async def broker_request(method, route, payload=None, *, timeout=10.0):
    assert (method, route, payload, timeout) == (
      "GET", "/identity", None, 10.0,
    )
    return {
      "linked": False,
      "instance_id": "mob_self_test",
      "public_key_jwk": {"kty": "OKP", "crv": "Ed25519", "x": "key"},
      "key_thumbprint": "a" * 64,
    }

  monkeypatch.setattr(
    "app.routes.identity.runtime_identity_broker_request", broker_request,
  )

  class Client:
    def __init__(self, *args, **kwargs):
      pass

    async def __aenter__(self):
      return self

    async def __aexit__(self, *args):
      return None

    async def get(self, url, **kwargs):
      return type("Response", (), {"status_code": 200})()

    async def post(self, url, **kwargs):
      raise httpx.ConnectError("response lost")

  monkeypatch.setattr("app.routes.identity.httpx.AsyncClient", Client)
  started = client.post(
    "/api/identity/link/start", json={"provider": "google"}, headers=granted,
  ).json()
  response = client.post("/api/identity/link/complete", json={
    "code": "one-use-code-" + "c" * 32,
    "state": started["state"],
    "attempt": started["attempt"],
  }, headers=granted)

  assert response.status_code == 502
  with SessionLocal() as session:
    assert session.query(models.IdentityLinkAttempt).count() == 1
    assert session.query(models.IdentityAccountLink).count() == 0


def test_corrupt_local_grant_self_heals_to_signed_out(client, auth):
  granted = _app_auth(client, auth, granted=True)
  with SessionLocal() as session:
    owner = session.query(models.Owner).one()
    session.add(models.IdentityAccountLink(
      owner_id=owner.id,
      access_token_encrypted="not-a-fernet-token",
      scopes_json=["identity:read"],
    ))
    session.commit()

  response = client.get("/api/identity", headers=granted)

  assert response.status_code == 200
  assert response.json()["account_mode"] == "signed_out"
  with SessionLocal() as session:
    assert session.query(models.IdentityAccountLink).count() == 0


def test_linked_host_outage_preserves_local_deployment(client, auth, monkeypatch):
  from app.routes.identity import _seal

  granted = _app_auth(client, auth, granted=True)
  with SessionLocal() as session:
    owner = session.query(models.Owner).one()
    session.add(models.IdentityAccountLink(
      owner_id=owner.id,
      access_token_encrypted=_seal("linked-token-" + "x" * 40),
      scopes_json=["identity:read", "identity:write", "deployments:read"],
    ))
    session.commit()

  class Client:
    def __init__(self, *args, **kwargs):
      pass

    async def __aenter__(self):
      return self

    async def __aexit__(self, *args):
      return None

    async def request(self, method, url, **kwargs):
      raise httpx.ConnectError("account host unavailable")

  monkeypatch.setattr("app.routes.identity.httpx.AsyncClient", Client)
  response = client.get("/api/identity", headers=granted)

  assert response.status_code == 200
  body = response.json()
  assert body["account_mode"] == "linked"
  assert body["account_unavailable"] is True
  assert body["profile"] is None
  assert body["deployments"] == [{
    "id": "local",
    "name": "This Möbius",
    "status": "Active",
    "current": True,
    "url": "http://localhost:5173",
  }]


def test_linked_avatar_is_proxied_through_the_authenticated_bridge(
  client, auth, monkeypatch,
):
  from app.routes.identity import _seal

  granted = _app_auth(client, auth, granted=True)
  with SessionLocal() as session:
    owner = session.query(models.Owner).one()
    session.add(models.IdentityAccountLink(
      owner_id=owner.id,
      access_token_encrypted=_seal("linked-token-" + "x" * 40),
      scopes_json=["identity:read", "identity:write", "deployments:read"],
    ))
    session.commit()

  class IdentityResponse:
    status_code = 200

    @staticmethod
    def json():
      return {
        "profile": {
          "user_id": "usr_123",
          "email": "owner@example.com",
          "display_name": "Owner",
          "handle": "owner",
          "avatar_url": "https://www.mobius.you/api/account/v1/avatars/key/256.webp",
        },
        "deployments": [],
      }

  class AvatarResponse:
    status_code = 200
    headers = {"content-type": "image/png"}

    async def __aenter__(self):
      return self

    async def __aexit__(self, *args):
      return None

    async def aiter_bytes(self):
      yield b"safe-avatar-bytes"

  class Client:
    def __init__(self, *args, **kwargs):
      assert kwargs.get("follow_redirects") is False

    async def __aenter__(self):
      return self

    async def __aexit__(self, *args):
      return None

    async def request(self, method, url, **kwargs):
      assert method == "GET"
      assert url.endswith("/api/account/v1/identity")
      return IdentityResponse()

    def stream(self, method, url, **kwargs):
      assert method == "GET"
      assert url == "https://www.mobius.you/api/account/v1/avatars/key/256.webp"
      return AvatarResponse()

  monkeypatch.setattr("app.routes.identity.httpx.AsyncClient", Client)
  response = client.get("/api/identity/avatar", headers=granted)

  assert response.status_code == 200
  assert response.content == b"safe-avatar-bytes"
  assert response.headers["content-type"] == "image/png"
  assert response.headers["cache-control"] == "private, max-age=300"
  assert response.headers["x-content-type-options"] == "nosniff"


def test_avatar_proxy_rejects_unsafe_remote_urls():
  from app.routes.identity import _remote_avatar_url

  assert _remote_avatar_url({
    "profile": {"avatar_url": "https://www.mobius.you/avatar.webp"},
  }) == "https://www.mobius.you/avatar.webp"
  assert _remote_avatar_url({
    "profile": {"avatar_url": "https://lh3.googleusercontent.com/avatar"},
  }) == "https://lh3.googleusercontent.com/avatar"
  for value in (
    "http://images.example/avatar.webp",
    "https://user:pass@images.example/avatar.webp",
    "https://images.example:444/avatar.webp",
    "https://images.example/avatar.webp#fragment",
    "https://private.example/avatar.webp",
  ):
    assert _remote_avatar_url({"profile": {"avatar_url": value}}) is None


@pytest.mark.parametrize(
  ("remote_status", "remote_detail"),
  (
    (413, "Profile pictures must be 5 MB or smaller."),
    (415, "Choose a valid JPEG, PNG, or WebP image."),
    (422, "Send one avatar field."),
  ),
)
def test_linked_avatar_preserves_account_validation_errors(
  client, auth, account_service, remote_status, remote_detail,
):
  granted = _link_account(client, auth)

  def handler(method, url, **kwargs):
    assert method == "POST"
    assert url == "https://www.mobius.you/api/account/v1/identity/avatar"
    assert kwargs["files"]["avatar"][2] == "image/png"
    return remote_status, {"detail": remote_detail}

  account_service(handler)
  response = client.post(
    "/api/identity/avatar",
    files={"avatar": ("avatar.png", b"image-bytes", "image/png")},
    headers=granted,
  )

  assert response.status_code == remote_status
  assert response.json() == {"detail": remote_detail}


@pytest.mark.parametrize("detail", [None, "", "x" * 501, ["not", "text"]])
def test_remote_validation_error_uses_bounded_fallback(detail):
  from app.routes.identity import _raise_remote_request_error

  class Response:
    status_code = 415

    @staticmethod
    def json():
      return {"detail": detail}

  with pytest.raises(HTTPException) as exc:
    _raise_remote_request_error(Response())

  assert exc.value.status_code == 415
  assert exc.value.detail == "Choose a JPEG, PNG, or WebP image."


def test_remote_server_errors_collapse_to_bad_gateway():
  from app.routes.identity import _raise_remote_request_error

  class Response:
    status_code = 500

    @staticmethod
    def json():
      return {"detail": "Internal account-service stack trace."}

  with pytest.raises(HTTPException) as exc:
    _raise_remote_request_error(Response())

  assert exc.value.status_code == 502
  assert exc.value.detail == (
    "The Möbius account service could not complete that request."
  )


def test_linked_profile_mutation_surfaces_account_rejection(
  client, auth, account_service,
):
  granted = _link_account(client, auth)
  account_service(lambda method, url, **kwargs: (422, {"detail": "Handle is reserved."}))

  response = client.patch(
    "/api/identity/profile", json={"handle": "reserved"}, headers=granted,
  )

  assert response.status_code == 422
  assert response.json() == {"detail": "Handle is reserved."}


def test_linked_profile_mutation_uses_the_authoritative_response_once(
  client, auth, account_service,
):
  granted = _link_account(client, auth)
  calls = []

  def handler(method, url, **kwargs):
    calls.append((method, url, kwargs.get("json")))
    return 200, {
      "profile": {
        "user_id": "usr_123",
        "email": "owner@example.com",
        "display_name": "Owner",
        "handle": "new-handle",
        "avatar_url": None,
      },
      "deployments": [],
    }

  account_service(handler)
  response = client.patch(
    "/api/identity/profile",
    json={"handle": "New-Handle"},
    headers=granted,
  )

  assert response.status_code == 200, response.text
  assert response.json()["account_mode"] == "linked"
  assert response.json()["profile"]["handle"] == "new-handle"
  assert calls == [(
    "PATCH",
    "https://www.mobius.you/api/account/v1/identity/profile",
    {"handle": "new-handle"},
  )]


@pytest.mark.parametrize("handle", ["my_handle", "-abc", "abc-", "ab"])
def test_profile_change_refuses_a_handle_mobius_you_would_refuse(
  client, auth, account_service, handle,
):
  granted = _link_account(client, auth)
  calls = []
  account_service(lambda method, url, **kwargs: calls.append(url) or (200, {}))

  response = client.patch(
    "/api/identity/profile", json={"handle": handle}, headers=granted,
  )

  assert response.status_code == 422
  assert response.json() == {
    "detail": "Use 3–30 letters or numbers, with hyphens only between them.",
  }
  assert calls == []


def _linked_owner_with_directory(db, monkeypatch, reply_handle):
  """A linked owner whose account directory answers every lookup with 200."""
  from app.routes import identity

  owner = models.Owner(username="owner", hashed_password="test")
  db.add(owner)
  db.flush()
  db.add(models.IdentityAccountLink(
    owner_id=owner.id,
    access_token_encrypted=identity._seal("linked-account-token-" + "x" * 32),
    scopes_json=["identity:read"],
  ))
  db.commit()
  urls = []

  class Client:
    async def __aenter__(self):
      return self

    async def __aexit__(self, *_args):
      return None

    async def get(self, url, *, headers):
      urls.append(url)
      return httpx.Response(
        200,
        json={"handle": reply_handle, "hosts": ["someone.example"]},
        request=httpx.Request("GET", url),
      )

  monkeypatch.setattr(identity.httpx, "AsyncClient", lambda **_kwargs: Client())
  return owner, urls


@pytest.mark.asyncio
@pytest.mark.parametrize(
  ("typed", "sent"),
  [
    ("@Co-Worker", "co-worker"),
    ("old_name", "old_name"),
    ("_ab", "_ab"),
    ("ab_", "ab_"),
  ],
)
async def test_hyphenated_and_legacy_underscore_handles_are_forwarded_to_the_directory(
  db, monkeypatch, typed, sent,
):
  """Möbius forwards a handle of either rule and reads a successful reply.

  This proves only local validation and forwarding, with the directory stubbed
  to answer 200. mobius.you's directory currently refuses underscore handles
  with 400 before looking them up, so inviting or offering Connect to a legacy
  underscore handle still fails upstream; that is outside Möbius.
  """
  from app.routes import identity

  owner, urls = _linked_owner_with_directory(db, monkeypatch, sent)

  assert await identity.resolve_handle_hosts(db, owner.id, typed) == ["someone.example"]
  assert urls[0].endswith("/api/account/v1/identity/handles/" + sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("typed", ["-abc", "abc-", "-_-", "a_b-c"])
async def test_a_handle_neither_rule_could_issue_is_refused_before_lookup(
  db, monkeypatch, typed,
):
  from app.routes import identity

  owner, urls = _linked_owner_with_directory(db, monkeypatch, typed)

  with pytest.raises(identity.HTTPException) as refused:
    await identity.resolve_handle_hosts(db, owner.id, typed)
  assert refused.value.status_code == 400
  assert urls == []


@pytest.mark.parametrize(
  ("handle", "kept"),
  [
    ("co-worker", True), ("old_name", True), ("_ab", True), ("ab_", True),
    ("-abc", False), ("abc-", False), ("-_-", False), ("a_b-c", False),
  ],
)
def test_existing_handle_pattern_is_the_union_of_both_rules(handle, kept):
  from app.routes import identity

  assert bool(identity._HANDLE_RE.fullmatch(handle)) is kept


def test_unlinking_drops_held_mobius_account_reads(client, auth, monkeypatch):
  """Unlink can change the broker identity, so held account reads must not outlive it."""
  from app.routes import identity as identity_routes

  calls = []
  monkeypatch.setattr(identity_routes, "mobius_account_changed", lambda: calls.append(1))
  response = client.delete("/api/identity/link", headers=auth)
  assert response.status_code == 204
  assert calls == [1]


def test_a_new_link_asks_for_no_scope_of_its_own(client, auth):
  # The account service grants its fixed link scopes; email reset of the
  # vault password is for managed deployments only, so no link asks for more.
  granted = _app_auth(client, auth, granted=True)
  started = client.post("/api/identity/link/start", json={"provider": "google"}, headers=granted)
  assert started.status_code == 200, started.text
  query = parse_qs(urlparse(started.json()["authorization_url"]).query)
  assert set(query) == {"state", "code_challenge", "code_challenge_method", "provider", "client_origin"}


@pytest.mark.parametrize("scope", [
  "deployments:delete deployments:read identity:read identity:write railway:read railway:write vault:recovery",
  "deployments:delete deployments:read identity:read identity:write railway:read",
  "railway:write railway:read identity:write identity:read deployments:read deployments:delete",
])
def test_a_link_takes_only_todays_exact_grant(client, auth, monkeypatch, scope):
  granted = _app_auth(client, auth, granted=True)

  async def broker_request(method, route, payload=None, *, timeout=10.0):
    assert (method, route) == ("GET", "/identity"), "a refused grant never enrolls"
    return {"linked": False, "instance_id": "mob_self_test",
            "public_key_jwk": {"kty": "OKP", "crv": "Ed25519", "x": "key"}, "key_thumbprint": "a" * 64}

  monkeypatch.setattr("app.routes.identity.runtime_identity_broker_request", broker_request)

  class Response:
    status_code = 200

    def json(self):
      return {"access_token": "account-token-" + "x" * 40, "token_type": "Bearer", "scope": scope,
              "identity": {"profile": {"user_id": "usr_123"}, "deployments": []},
              "enrollment_receipt": "header.payload.signature"}

  class Client:
    def __init__(self, *args, **kwargs):
      pass

    async def __aenter__(self):
      return self

    async def __aexit__(self, *args):
      return None

    async def post(self, url, **kwargs):
      assert url.endswith("/api/account-links/token")
      return Response()

  started = client.post("/api/identity/link/start", json={"provider": "google"}, headers=granted).json()
  monkeypatch.setattr("app.routes.identity.httpx.AsyncClient", Client)
  completed = client.post("/api/identity/link/complete", json={
    "code": "one-use-code-" + "c" * 32, "state": started["state"], "attempt": started["attempt"],
  }, headers=granted)
  assert completed.status_code == 502 and "invalid account grant" in completed.text
  with SessionLocal() as session:
    assert session.query(models.IdentityAccountLink).count() == 0
