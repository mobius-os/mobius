"""An opted-in app adds and removes models of its accepted provider at runtime."""

from datetime import UTC, datetime

import pytest

from app import auth as token_auth, models, providers
from app.app_capabilities import contract_from_manifest
from app.config import get_settings
from app.manifest_contract import ManifestContractError, validate_manifest_contract

URL = "/api/auth/providers/app-{}/runtime-models"


def _manifest(*, runtime_models=True, protocol=None, default="ft-base", slug="tuning-lab"):
  provider = {
    "name": "Tuning Lab", "base_url": "https://api.tuning.example/v1",
    "secret_name": "tuning", "default_model": default,
    "models": [{"id": default, "label": "Base", "effort_levels": ["low", "high"]}],
  }
  if runtime_models is not None:
    provider["runtime_models"] = runtime_models
  if protocol:
    provider["protocol"] = protocol
  return {
    "id": slug, "name": "Tuning Lab", "version": "1.0.0",
    "description": "Fine-tunes", "entry": "index.jsx", "model_provider": provider,
  }


def _row(model_id, label="Tuned", **extra):
  return {"id": model_id, "label": label, **extra}


@pytest.fixture
def lab(db, tmp_path, auth):
  """An installed provider app that opted in, and a cleanup that removes it."""
  made = []

  def install(manifest=None, *, stored=None):
    manifest = manifest or _manifest()
    validate_manifest_contract(manifest)
    app = models.App(
      name=manifest["name"], slug=manifest["id"], description="",
      source_dir=str(tmp_path / manifest["id"]),
      capability_contract=contract_from_manifest(manifest), runtime_models=stored,
    )
    db.add(app)
    db.commit()
    made.append(app)
    providers.sync_app_model_providers("", force=True)
    return app

  yield install
  for app in made:
    app.deleted_at = datetime.now(UTC)
  db.commit()
  providers.sync_app_model_providers("", force=True)
  providers.invalidate_model_cache()


def _app_headers(db, app, **claims):
  owner = db.query(models.Owner).one()
  token = token_auth.create_app_token(
    app.id, owner.username, owner.token_epoch, app_nonce=app.token_nonce, **claims,
  )
  return {"Authorization": f"Bearer {token}"}


def _owner_bearer(db, **claims):
  owner = db.query(models.Owner).one()
  token = token_auth.create_access_token(
    {"sub": owner.username, **claims}, token_epoch=owner.token_epoch,
  )
  return {"Authorization": f"Bearer {token}"}


@pytest.mark.parametrize("bad", [
  _row("bad id with spaces"),
  _row("ft-x", effort_levels=["turbo"]),
  _row("ft-x", context_window=10),
  {"id": "ft-x", "label": "X", "price": 1},
  _row("ft-base"),  # the declared model's id
])
def test_added_rows_pass_the_same_row_rules_as_declared_models(client, auth, db, lab, bad):
  app = lab()
  # The same row refused in a manifest is refused at runtime, and vice versa.
  manifest = _manifest()
  manifest["model_provider"]["models"].append(bad)
  with pytest.raises(ManifestContractError):
    validate_manifest_contract(manifest)
  refused = client.put(URL.format(app.id), headers=auth, json={"models": [bad]})
  assert refused.status_code == 422, refused.text
  db.refresh(app)
  assert app.runtime_models is None


def test_manifest_runtime_models_field_is_an_opt_in_flag_for_key_providers_only():
  for value in ("yes", 1, None):
    manifest = _manifest(runtime_models=None)
    manifest["model_provider"]["runtime_models"] = value
    with pytest.raises(ManifestContractError):
      validate_manifest_contract(manifest)
  validate_manifest_contract(_manifest(runtime_models=False))
  broker = _manifest()
  broker["id"] = "identity"
  broker["permissions"] = {"identity_manage": True}
  broker["model_provider"].pop("secret_name")
  broker["model_provider"].update({
    "transport": "identity_broker", "base_url": "http://127.0.0.1:8765/v1",
  })
  with pytest.raises(ManifestContractError):
    validate_manifest_contract(broker)


@pytest.mark.asyncio
async def test_added_models_join_the_picker_after_declared_ones_without_changing_access(
  client, auth, db, lab,
):
  app = lab()
  provider_id = f"app-{app.id}"
  data_dir = get_settings().data_dir
  before = providers.PROVIDERS[provider_id]
  token_before = before.relay_token()
  updated_at = app.updated_at

  added = client.put(URL.format(app.id), headers=auth, json={"models": [
    _row("accounts/me/models/ft-1", "Fine-tune 1", context_window=32768),
  ]})
  assert added.status_code == 200, added.text
  assert added.json() == {
    "provider": provider_id, "limit": 64,
    "models": [_row("accounts/me/models/ft-1", "Fine-tune 1", context_window=32768)],
  }
  listed = await providers.list_models(data_dir)
  assert [row["id"] for row in listed[provider_id]] == ["ft-base", "accounts/me/models/ft-1"]
  adapter = providers.PROVIDERS[provider_id]
  assert providers.provider_of_model("accounts/me/models/ft-1") == provider_id
  assert adapter.resolve_selection("accounts/me/models/ft-1", "high") == ("accounts/me/models/ft-1", "high")
  # Access is the accepted declaration's: same default, endpoint and relay token.
  assert providers.DEFAULT_MODELS[provider_id] == "ft-base"
  assert adapter.accepted_declaration == app.capability_contract["model_provider"]
  assert adapter.relay_token() == token_before
  # Not an app change: the bundle version (updated_at) stays.
  db.refresh(app)
  assert app.updated_at == updated_at

  patched = client.patch(URL.format(app.id), headers=auth, json={
    "upsert": [_row("accounts/me/models/ft-1", "Renamed"), _row("accounts/me/models/ft-2")],
  })
  assert [row["label"] for row in patched.json()["models"]] == ["Renamed", "Tuned"]
  assert client.get(URL.format(app.id), headers=auth).json()["models"] == patched.json()["models"]


@pytest.mark.asyncio
async def test_removed_model_leaves_saved_chats_asking_for_a_current_model(client, auth, db, lab):
  app = lab(stored=[_row("ft-gone"), _row("ft-kept")])
  provider_id = f"app-{app.id}"
  data_dir = get_settings().data_dir
  assert providers.provider_of_model("ft-gone") == provider_id

  removed = client.patch(URL.format(app.id), headers=auth, json={"remove": ["ft-gone", "ft-base"]})
  assert removed.status_code == 200, removed.text
  # Only added rows are removable; the declared model stays.
  assert [row["id"] for row in removed.json()["models"]] == ["ft-kept"]
  assert [row["id"] for row in (await providers.list_models(data_dir))[provider_id]] == [
    "ft-base", "ft-kept",
  ]
  adapter = providers.PROVIDERS[provider_id]
  assert providers.provider_of_model("ft-gone") is None
  assert adapter.resolve_selection("ft-gone", "low") == (None, None)
  assert providers.effective_agent_settings(
    data_dir, {"model": "ft-gone"}, provider=provider_id,
  )["model"] is None

  cleared = client.put(URL.format(app.id), headers=auth, json={"models": []})
  assert cleared.json()["models"] == []
  db.refresh(app)
  assert app.runtime_models is None
  assert [row["id"] for row in (await providers.list_models(data_dir))[provider_id]] == ["ft-base"]


def test_only_the_declaring_app_or_the_owner_session_may_change_its_models(
  client, auth, db, lab, chat,
):
  app = lab()
  other = lab(_manifest(slug="other-lab", default="other-base"))
  body = {"models": [_row("ft-1")]}
  url = URL.format(app.id)
  assert client.put(url, headers=_app_headers(db, app), json=body).status_code == 200
  assert client.put(url, headers=_app_headers(db, app, service="private"), json=body).status_code == 200
  assert client.put(url, headers=auth, json=body).status_code == 200

  refused = {
    "another app": _app_headers(db, other),
    "the owner's agent": _owner_bearer(db, agent_chat=chat.id),
    "a helper acting as the app": _app_headers(db, app, delegation_id="helper-1", delegation_chat=chat.id),
  }
  for who, headers in refused.items():
    assert client.put(url, headers=headers, json={"models": []}).status_code == 403, who
    assert client.patch(url, headers=headers, json={"remove": ["ft-1"]}).status_code == 403, who
    assert client.get(url, headers=headers).status_code == 403, who
  assert client.get(url, headers=auth).json()["models"] == [_row("ft-1")]


def test_an_app_that_did_not_opt_in_cannot_add_models(client, auth, db, lab):
  app = lab(_manifest(runtime_models=None), stored=[_row("ft-ignored")])
  # Stored rows are not served without the opt-in, and none can be written.
  assert providers.provider_of_model("ft-ignored") is None
  refused = client.put(URL.format(app.id), headers=auth, json={"models": [_row("ft-1")]})
  assert refused.status_code == 409, refused.text
  assert client.put("/api/auth/providers/app-999999/runtime-models", headers=auth,
                    json={"models": []}).status_code == 404
  assert client.put("/api/auth/providers/claude/runtime-models", headers=auth,
                    json={"models": []}).status_code == 404


def test_added_ids_never_take_another_providers_model(client, auth, db, lab):
  first = lab()
  second = lab(_manifest(slug="second-lab", default="second-base"))
  codex = providers.KNOWN_MODELS["codex"][0]
  for taken in ("second-base", codex):
    refused = client.put(URL.format(first.id), headers=auth, json={"models": [_row(taken)]})
    assert refused.status_code == 409, refused.text

  # A row stored before the other provider declared the id (or written by an
  # older release) is skipped alone; both providers stay and keep their own.
  first.runtime_models = [_row("second-base"), _row("ft-own")]
  db.commit()
  providers.sync_app_model_providers("", force=True)
  assert providers.provider_of_model("second-base") == f"app-{second.id}"
  assert providers.known_model_ids(f"app-{first.id}") == ["ft-base", "ft-own"]

  # One app's added row never evicts a later app's declared model.
  first.runtime_models = [_row("third-base")]
  db.commit()
  third = lab(_manifest(slug="third-lab", default="third-base"))
  assert providers.provider_of_model("third-base") == f"app-{third.id}"
  assert providers.known_model_ids(f"app-{first.id}") == ["ft-base"]


def test_added_models_are_bounded(client, auth, lab):
  app = lab()
  too_many = [_row(f"ft-{index}") for index in range(65)]
  refused = client.put(URL.format(app.id), headers=auth, json={"models": too_many})
  assert refused.status_code == 422, refused.text
  assert client.put(URL.format(app.id), headers=auth, json={"models": too_many[:64]}).status_code == 200


def test_rows_a_protocol_change_invalidates_are_skipped_not_fatal(db, lab):
  app = lab(stored=[_row("ft-ultra", effort_levels=["ultra"]), _row("ft-plain")])
  provider_id = f"app-{app.id}"
  assert providers.known_model_ids(provider_id) == ["ft-base", "ft-ultra", "ft-plain"]
  app.capability_contract = contract_from_manifest(_manifest(protocol="anthropic_messages"))
  db.commit()
  providers.sync_app_model_providers("", force=True)
  assert providers.known_model_ids(provider_id) == ["ft-base", "ft-plain"]
