"""An opted-in app adds and removes models of its accepted provider at runtime."""

import asyncio
import json
import shutil
import threading
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import update

from app import app_consent, auth as token_auth, models, providers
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


@pytest.mark.parametrize("bad", [None, {"label": "Missing id"}, _row(["not", "an", "id"])])
def test_mixed_patch_rejects_bad_rows_without_changing_models(client, auth, db, lab, bad):
  app = lab(stored=[_row("ft-old")])
  refused = client.patch(URL.format(app.id), headers=auth, json={
    "remove": ["ft-old"], "upsert": [_row("ft-first"), bad, _row("ft-last")],
  })
  assert refused.status_code == 422, refused.text
  db.refresh(app)
  assert app.runtime_models == [_row("ft-old")]


def test_patch_keeps_replacements_in_place_and_appends_new_ids(client, auth, lab):
  app = lab(stored=[_row("ft-a"), _row("ft-b"), _row("ft-c")])
  result = client.patch(URL.format(app.id), headers=auth, json={
    "remove": ["ft-b"],
    "upsert": [_row("ft-new"), _row("ft-a", "Renamed"), _row("ft-new", "Final")],
  })
  assert result.status_code == 200, result.text
  assert result.json()["models"] == [_row("ft-a", "Renamed"), _row("ft-c"), _row("ft-new", "Final")]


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
    "an app token the owner's agent minted": _app_headers(db, app, via_agent_chat=chat.id),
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


def test_a_null_optional_field_is_stored_as_left_out_and_the_registry_still_loads(
  client, auth, db, lab,
):
  app = lab()
  provider_id = f"app-{app.id}"
  saved = client.put(URL.format(app.id), headers=auth, json={"models": [
    _row("ft-null", effort_levels=None, context_window=None, input_modalities=None),
  ]})
  assert saved.status_code == 200, saved.text
  assert saved.json()["models"] == [_row("ft-null")]
  db.refresh(app)
  assert app.runtime_models == [_row("ft-null")]
  providers.sync_app_model_providers("", force=True)
  adapter = providers.PROVIDERS[provider_id]
  assert providers.known_model_ids(provider_id) == ["ft-base", "ft-null"]
  # No declared levels: the provider's own scale applies, not a null list.
  assert adapter.resolve_selection("ft-null", "high") == ("ft-null", "high")


def test_a_declared_null_effort_list_is_left_out_but_claudes_empty_list_is_kept():
  declaration = _manifest(protocol="anthropic_messages")["model_provider"]
  declaration["models"] = [
    _row("m-null", effort_levels=None), _row("m-none", effort_levels=[]),
  ]
  declaration["default_model"] = "m-null"
  adapter = providers.AppModelProvider(424242, declaration)
  assert adapter.declaration["models"] == [_row("m-null"), _row("m-none", effort_levels=[])]
  # The accepted declaration the relay and consent bind to stays verbatim.
  assert adapter.accepted_declaration is declaration
  assert adapter.resolve_selection("m-none", "high") == ("m-none", None)


def _mobius_catalogue(model_id):
  return {"contract_version": 1, "default_model": model_id, "data": [{
    "id": model_id, "name": "Flow", "owned_by": "mobius", "context_window": 1000,
    "effort_levels": ["low"], "input_modalities": ["text"], "default_effort": "low",
  }]}


def test_a_runtime_row_yields_to_the_moebius_catalogue_instead_of_rejecting_it(
  db, lab, monkeypatch,
):
  app = lab(stored=[_row("flow-shared"), _row("ft-own")])
  provider_id = f"app-{app.id}"
  assert providers.provider_of_model("flow-shared") == provider_id
  mobius = providers.PROVIDERS["mobius"]
  for name in ("declaration", "switch_efforts"):
    monkeypatch.setattr(mobius, name, getattr(mobius, name))
  monkeypatch.setitem(providers.DEFAULT_MODELS, "mobius", providers.DEFAULT_MODELS["mobius"])
  monkeypatch.setitem(
    providers.DEFAULT_BACKGROUND_MODELS, "mobius", providers.DEFAULT_BACKGROUND_MODELS["mobius"],
  )

  # The added row is not a declaration: the broker's snapshot is accepted...
  declaration = providers.MobiusProvider._validate_catalogue(_mobius_catalogue("flow-shared"))
  mobius._publish_catalogue(declaration)
  # ...and the next registry read, not a timer, reprojects the app's rows.
  providers.sync_app_model_providers("")
  assert providers.known_model_ids(provider_id) == ["ft-base", "ft-own"]
  assert providers.provider_of_model("flow-shared") == "mobius"


def test_two_apps_cannot_add_one_id_while_the_registry_is_stale(client, auth, db, lab):
  first = lab()
  second = lab(_manifest(slug="second-lab", default="second-base"))
  # The first app's write is committed but the registry has not reloaded it.
  first.runtime_models = [_row("ft-shared")]
  db.commit()
  assert providers.provider_of_model("ft-shared") is None
  refused = client.put(URL.format(second.id), headers=auth, json={"models": [_row("ft-shared")]})
  assert refused.status_code == 409, refused.text
  db.refresh(second)
  assert second.runtime_models is None


def test_a_saved_row_another_provider_later_claimed_does_not_block_other_edits(
  client, auth, db, lab,
):
  first = lab(stored=[_row("later-base"), _row("ft-own")])
  lab(_manifest(slug="later-lab", default="later-base"))
  assert providers.known_model_ids(f"app-{first.id}") == ["ft-base", "ft-own"]
  changed = client.patch(URL.format(first.id), headers=auth, json={"upsert": [_row("ft-new")]})
  assert changed.status_code == 200, changed.text
  # GET and the response report what is stored; the registry serves the rest.
  assert [row["id"] for row in changed.json()["models"]] == ["later-base", "ft-own", "ft-new"]
  assert client.get(URL.format(first.id), headers=auth).json() == changed.json()
  assert providers.known_model_ids(f"app-{first.id}") == ["ft-base", "ft-own", "ft-new"]
  # Re-adding it after removal is a new claim, and refused.
  client.patch(URL.format(first.id), headers=auth, json={"remove": ["later-base"]})
  readded = client.patch(URL.format(first.id), headers=auth, json={"upsert": [_row("later-base")]})
  assert readded.status_code == 409, readded.text


@pytest.mark.parametrize("change", [
  {"token_nonce": "reset"}, {"install_id": "reinstalled"},
  {"accepted_consent": {"id": "a-later-acceptance"}},
])
def test_an_app_token_admitted_before_a_reset_or_new_acceptance_cannot_write(
  client, db, lab, monkeypatch, change,
):
  app = lab()
  headers = _app_headers(db, app)
  real_locked_app = app_consent.locked_app

  def change_between_admission_and_write(session, app_id):
    session.execute(update(models.App).where(models.App.id == app_id).values(**change))
    session.commit()
    return real_locked_app(session, app_id)

  monkeypatch.setattr(app_consent, "locked_app", change_between_admission_and_write)
  refused = client.put(URL.format(app.id), headers=headers, json={"models": [_row("ft-1")]})
  assert refused.status_code == 401, refused.text
  db.refresh(app)
  assert app.runtime_models is None


def test_patch_keeps_a_stored_row_the_current_protocol_does_not_serve(client, auth, db, lab):
  app = lab(stored=[_row("ft-ultra", effort_levels=["ultra"]), _row("ft-plain")])
  provider_id = f"app-{app.id}"
  responses = app.capability_contract
  app.capability_contract = contract_from_manifest(_manifest(protocol="anthropic_messages"))
  db.commit()
  changed = client.patch(URL.format(app.id), headers=auth, json={"upsert": [_row("ft-new")]})
  assert changed.status_code == 200, changed.text
  assert [row["id"] for row in changed.json()["models"]] == ["ft-ultra", "ft-plain", "ft-new"]
  assert providers.known_model_ids(provider_id) == ["ft-base", "ft-plain", "ft-new"]
  # Switching back serves the row the other protocol hid.
  app.capability_contract = responses
  db.commit()
  providers.sync_app_model_providers("", force=True)
  assert providers.known_model_ids(provider_id) == ["ft-base", "ft-ultra", "ft-plain", "ft-new"]
  # A changed row is checked against the current declaration.
  app.capability_contract = contract_from_manifest(_manifest(protocol="anthropic_messages"))
  db.commit()
  refused = client.patch(URL.format(app.id), headers=auth, json={
    "upsert": [_row("ft-ultra", "Renamed", effort_levels=["ultra"])],
  })
  assert refused.status_code == 422, refused.text


def test_an_older_registry_read_never_replaces_the_refresh_after_a_write(
  client, auth, lab, monkeypatch,
):
  app = lab(stored=[_row("ft-gone")])
  provider_id = f"app-{app.id}"
  real_read = providers._read_app_model_declarations
  captured, release = threading.Event(), threading.Event()
  held = []

  def read(*args):
    if held:
      return real_read(*args)
    held.append(real_read(*args))
    captured.set()
    release.wait(10)
    return held[0]

  monkeypatch.setattr(providers, "_read_app_model_declarations", read)
  older = threading.Thread(
    target=asyncio.run, args=(providers.refresh_app_model_providers("", force=True),),
  )
  older.start()
  assert captured.wait(10)
  removed = client.patch(URL.format(app.id), headers=auth, json={"remove": ["ft-gone"]})
  assert removed.status_code == 200, removed.text
  assert providers.known_model_ids(provider_id) == ["ft-base"]
  release.set()
  older.join(10)
  assert providers.known_model_ids(provider_id) == ["ft-base"]
  assert providers._app_providers_fresh()


@pytest.mark.parametrize("source", ["app", "codex"])
def test_saved_chat_cannot_follow_a_reused_id(client, auth, db, chat, lab, source):
  original = "codex"
  if source == "app":
    app = lab(stored=[_row("ft-moved")])
    original = f"app-{app.id}"
  chat.provider = original
  chat.agent_settings_json = {"model": "ft-moved"}
  db.commit()
  if source == "app":
    removed = client.patch(URL.format(app.id), headers=auth, json={"remove": ["ft-moved"]})
    assert removed.status_code == 200
  other = lab(_manifest(slug="other", default="other-base"), stored=[_row("ft-moved")])
  assert providers.provider_of_model("ft-moved") == f"app-{other.id}"

  detail = client.get(f"/api/chats/{chat.id}", headers=auth).json()
  assert detail["provider"] == original
  assert detail["effective_agent_settings"]["model"] is None
  sent = client.post(f"/api/chats/{chat.id}/messages", headers=auth, json={"content": "stay here"})
  assert sent.status_code == 409, sent.text
  assert sent.json()["detail"]["code"] == "model_selection_required"
  db.refresh(chat)
  assert (chat.provider, chat.agent_settings_json) == (original, {"model": "ft-moved"})
  assert not db.query(models.ChatRun).filter_by(chat_id=chat.id).count()


@pytest.mark.parametrize("change", [
  "removed", "reused", "uninstalled", "disabled", "native-id-reused",
])
def test_new_chat_keeps_an_unavailable_picker_pair_until_an_explicit_pick(
  client, auth, db, chat, lab, change,
):
  app = lab(stored=[_row("ft-last")]) if change != "native-id-reused" else None
  original = f"app-{app.id}" if app else "codex"
  chat.provider = original
  db.commit()
  picked = client.patch(f"/api/chats/{chat.id}", headers=auth, json={
    "provider": original, "agent_settings_json": {"model": "ft-last", "effort": "high"},
  })
  assert picked.status_code == 200, picked.text
  assert picked.json()["effective"]["model"] == "ft-last"

  if change == "uninstalled":
    app.deleted_at = datetime.now(UTC)
    db.commit()
    providers.sync_app_model_providers("", force=True)
  elif change == "disabled":
    disabled = client.patch(
      f"/api/auth/providers/{original}/enabled", headers=auth, json={"enabled": False},
    )
    assert disabled.status_code == 200, disabled.text
  elif app:
    removed = client.patch(URL.format(app.id), headers=auth, json={"remove": ["ft-last"]})
    assert removed.status_code == 200, removed.text
  if change in {"reused", "native-id-reused"}:
    other = lab(_manifest(slug="other", default="other-base"))
    added = client.put(URL.format(other.id), headers=auth, json={"models": [_row("ft-last")]})
    assert added.status_code == 200, added.text
    assert providers.provider_of_model("ft-last") == f"app-{other.id}"

  created = client.post("/api/chats", headers=auth, json={"title": "New"})
  assert created.status_code == 200, created.text
  detail = created.json()["detail"]
  assert detail["provider"] == original
  assert detail["agent_settings_json"]["model"] == "ft-last"
  assert detail["effective_agent_settings"]["model"] is None
  assert client.get("/api/owner/model-prefs", headers=auth).json()["selected_agent"] is None

  # A later pick in another chat cannot silently make this chat sendable.
  assert providers.update_agent_settings(get_settings().data_dir, lambda current: {
    **current, "provider": "claude", "model": providers.KNOWN_MODELS["claude"][0],
  })
  chat_id = created.json()["id"]
  sent = client.post(f"/api/chats/{chat_id}/messages", headers=auth, json={"content": "hello"})
  assert sent.status_code == 409, sent.text
  assert sent.json()["detail"]["code"] == "model_selection_required"
  assert not db.query(models.ChatRun).filter_by(chat_id=chat_id).count()

  if change == "reused":
    repicked = client.patch(f"/api/chats/{chat_id}", headers=auth, json={
      "provider": original, "agent_settings_json": {"model": "ft-base"},
    })
    assert repicked.status_code == 200, repicked.text
    assert repicked.json()["effective"]["model"] == "ft-base"


def test_only_the_chosen_installation_can_resume_a_saved_app_choice(client, auth, db, chat, lab):
  app = lab(stored=[_row("ft-last")])
  pid = f"app-{app.id}"
  chat.provider = pid
  db.commit()
  pick = {"provider": pid, "agent_settings_json": {"model": "ft-last"}}
  picked = client.patch(f"/api/chats/{chat.id}", headers=auth, json=pick)
  assert picked.status_code == 200 and picked.json()["effective"]["model"] == "ft-last"

  def new_chat():
    created = client.post("/api/chats", headers=auth, json={"title": "New"})
    assert created.status_code == 200, created.text
    return created.json()["id"]

  def selected(chat_id):
    detail = client.get(f"/api/chats/{chat_id}", headers=auth).json()
    assert detail["provider"] == pid
    assert detail["agent_settings_json"]["model"] == "ft-last"
    return detail["effective_agent_settings"]["model"]

  before = new_chat()
  assert selected(before) == "ft-last"
  app.deleted_at = datetime.now(UTC)
  db.commit()
  providers.sync_app_model_providers("", force=True)
  during = new_chat()
  assert selected(during) is None
  app.deleted_at = None
  db.commit()
  providers.sync_app_model_providers("", force=True)
  assert selected(during) == "ft-last"

  # Purge and reinstall the same catalogue. Only the installation has changed.
  old_id, old_install = app.id, app.install_id
  db.delete(app)
  db.commit()
  replacement = lab(stored=[_row("ft-last")])
  assert replacement.id == old_id and replacement.install_id != old_install
  assert client.get("/api/owner/model-prefs", headers=auth).json()["selected_agent"] is None
  after = new_chat()
  for chat_id in (chat.id, before, during, after):
    assert selected(chat_id) is None
    sent = client.post(f"/api/chats/{chat_id}/messages", headers=auth, json={"content": "hello"})
    assert sent.status_code == 409, sent.text
    assert sent.json()["detail"]["code"] == "model_selection_required"
    assert not db.query(models.ChatRun).filter_by(chat_id=chat_id).count()

  # An effort edit does not pick a provider. Re-picking does, only for this
  # chat and its future descendants, not another chat with the same model.
  edited = client.patch(f"/api/chats/{during}", headers=auth, json={
    "agent_settings_json": {"effort": "high"},
  })
  assert edited.status_code == 200 and edited.json()["effective"]["model"] is None
  assert selected(new_chat()) is None
  assert client.patch(f"/api/chats/{during}", headers=auth, json=pick).status_code == 200
  assert selected(during) == selected(new_chat()) == "ft-last"
  assert selected(before) is None
  reset = client.patch(f"/api/chats/{before}", headers=auth, json={"clear_agent_settings": True})
  assert reset.status_code == 409 and selected(before) is None


def test_picker_copy_and_switch_reject_a_recycled_installation(
  client, auth, db, chat, lab, offline_picker, monkeypatch,
):
  app = lab()
  pid = f"app-{app.id}"
  monkeypatch.setattr("app.agent_relay.sign_in_error", lambda *_: None)

  def installation():
    listing = client.get("/api/models", headers=auth).json()["providers"]
    return listing[pid][0]["model_installation"]

  original = installation()
  assert original and original != app.install_id
  choice = {
    "provider": pid, "agent_settings_json": {"model": "ft-base", "effort": "high"},
    "expected_model_installation": original,
  }
  path = f"/api/chats/{chat.id}"
  history = client.put(path, headers=auth, json={"messages": [
    {"role": "user", "content": "Start"}, {"role": "assistant", "content": "Ready"},
  ]})
  assert history.status_code == 200
  switch = {**choice, "switch_id": "first"}
  saved = client.post(path + "/provider-switch", headers=auth, json=switch)
  assert saved.status_code == 200, saved.text
  assert saved.json()["agent_settings_json"]["model_installation"] == original
  # The same declaration and runtime rows must not mask a replacement.
  app.install_id = "another-installation"
  db.commit()
  # Reset can refresh an out-of-date registry while resolving the default.
  monkeypatch.setattr(providers, "_app_provider_sync_at", 0.0)
  reset = client.patch(path, headers=auth, json={"clear_agent_settings": True})
  assert reset.status_code == 409
  replacement = installation()
  assert replacement != original
  replay = client.post(path + "/provider-switch", headers=auth, json=switch)
  assert replay.status_code == 200 and replay.json()["effective"]["model"] is None
  changed = {**switch, "expected_model_installation": replacement}
  assert client.post(path + "/provider-switch", headers=auth, json=changed).status_code == 409
  assert client.get("/api/owner/model-prefs", headers=auth).json()["selected_agent"] is None
  for expected in (original, None):
    stale = {**choice, "expected_model_installation": expected}
    assert client.patch(path, headers=auth, json=stale).status_code == 409
  current = {**choice, "expected_model_installation": replacement}
  picked = client.patch(path, headers=auth, json=current)
  assert picked.status_code == 200 and picked.json()["effective"]["model"] == "ft-base"


def test_unbound_legacy_app_choice_requires_a_new_pick(client, auth, db, chat, lab):
  app = lab()
  chat.provider = f"app-{app.id}"
  chat.agent_settings_json = {"model": "ft-base"}
  db.commit()
  assert providers.update_agent_settings(get_settings().data_dir, lambda current: {
    **current, "provider": chat.provider, "model": "ft-base",
  })
  detail = client.get(f"/api/chats/{chat.id}", headers=auth).json()
  assert detail["effective_agent_settings"]["model"] is None
  created = client.post("/api/chats", headers=auth, json={"title": "New"})
  assert created.json()["detail"]["effective_agent_settings"]["model"] is None


def test_embed_can_reselect_an_unbound_app_model_before_resending(
  client, owner_token, db, lab, offline_picker, monkeypatch,
):
  from app.routes import chats_stream
  from tests.test_chat_embed_capability import _embed_headers, _session

  async def no_paid_turn(*args, **kwargs):
    pass

  monkeypatch.setattr(chats_stream, "run_chat", no_paid_turn)
  app = lab(_manifest(runtime_models=None))
  _, _, chat_id, _, session = _session(client, owner_token)
  headers = _embed_headers(session)
  assert {"chat:settings", "models:read", "chat:send"} <= set(session["operations"])
  chat = db.get(models.Chat, chat_id)
  provider = f"app-{app.id}"
  chat.provider = provider
  chat.agent_settings_json = {"model": "ft-base"}
  db.commit()

  path = f"/api/chats/{chat_id}"
  message = {"content": "Continue"}
  refused = client.post(path + "/messages", headers=headers, json=message)
  assert refused.status_code == 409, refused.text
  assert refused.json()["detail"]["code"] == "model_selection_required"
  assert client.get("/api/owner/model-prefs", headers=headers).status_code == 200
  row = client.get("/api/models", headers=headers).json()["providers"][provider][0]
  picked = client.patch(path, headers=headers, json={
    "provider": provider, "agent_settings_json": {"model": row["id"]},
    "expected_model_installation": row["model_installation"],
  })
  assert picked.status_code == 200, picked.text
  assert picked.json()["effective"]["model"] == "ft-base"
  sent = client.post(path + "/messages", headers=headers, json=message)
  assert sent.status_code == 202, sent.text


def test_a_missing_app_cannot_supply_a_saved_model(client, auth, db, chat, lab):
  app = lab(stored=[_row("ft-gone")])
  chat.provider = f"app-{app.id}"
  chat.agent_settings_json = {"model": "ft-gone"}
  app.deleted_at = datetime.now(UTC)
  db.commit()
  providers.sync_app_model_providers("", force=True)
  detail = client.get(f"/api/chats/{chat.id}", headers=auth).json()
  assert detail["provider"] == chat.provider
  assert detail["effective_agent_settings"]["model"] is None


@pytest.mark.parametrize("hidden_by", ["protocol", "opt-out", "uninstall"])
def test_hidden_runtime_id_is_reserved_until_removed(client, auth, db, lab, hidden_by):
  first = lab(stored=[_row("ft-held", effort_levels=["ultra"])])
  original = first.capability_contract
  if hidden_by == "protocol":
    first.capability_contract = contract_from_manifest(_manifest(protocol="anthropic_messages"))
  elif hidden_by == "opt-out":
    first.capability_contract = contract_from_manifest(_manifest(runtime_models=False))
  else:
    first.deleted_at = datetime.now(UTC)
  db.commit()
  second = lab(_manifest(slug="other", default="other-base"))
  assert providers.provider_of_model("ft-held") is None
  body = {"models": [_row("ft-held")]}
  url = URL.format(second.id)
  assert client.put(url, headers=auth, json=body).status_code == 409
  first.capability_contract = original
  first.deleted_at = None
  db.commit()
  providers.sync_app_model_providers("", force=True)
  assert providers.provider_of_model("ft-held") == f"app-{first.id}"
  removed = client.patch(URL.format(first.id), headers=auth, json={"remove": ["ft-held"]})
  assert removed.status_code == 200
  assert client.put(url, headers=auth, json=body).status_code == 200
  assert providers.provider_of_model("ft-held") == f"app-{second.id}"


def _choose(app, *ids):
  """Save the owner's pick for ``app``, as its storage write leaves it."""
  folder = Path(get_settings().data_dir) / "apps" / str(app.id)
  folder.mkdir(parents=True, exist_ok=True)
  (folder / "chosen.json").write_text(json.dumps({"models": [_row(i) for i in ids]}))
  providers.sync_app_model_providers("", force=True)


@pytest.fixture
def picking_and_adding(lab):
  """App ``picker`` offers its owner's chosen list; app ``adder`` adds rows."""
  manifest = _manifest(slug="picker", default="picker-base", runtime_models=None)
  manifest["model_provider"]["chosen_models"] = "chosen.json"
  picker, adder = lab(manifest), lab(_manifest(slug="adder", default="adder-base"))
  yield picker, adder
  shutil.rmtree(Path(get_settings().data_dir) / "apps" / str(picker.id), ignore_errors=True)


def test_a_pick_never_takes_a_model_another_app_already_added(client, auth, picking_and_adding):
  picker, adder = picking_and_adding
  added = client.put(URL.format(adder.id), headers=auth, json={"models": [_row("shared")]})
  assert added.status_code == 200, added.text

  _choose(picker, "shared", "picked")
  # The added row keeps serving the chats pinned to it; the pick is set aside.
  assert providers.provider_of_model("shared") == f"app-{adder.id}"
  adapter = providers.PROVIDERS[f"app-{adder.id}"]
  assert adapter.resolve_selection("shared", "high") == ("shared", "high")
  assert providers.known_model_ids(f"app-{picker.id}") == ["picker-base"]

  # Once that app removes it, the same pick applies.
  assert client.put(URL.format(adder.id), headers=auth, json={"models": []}).status_code == 200
  assert providers.known_model_ids(f"app-{picker.id}") == ["shared", "picked"]


def test_an_added_model_never_takes_one_an_owner_already_picked(client, auth, picking_and_adding):
  picker, adder = picking_and_adding
  _choose(picker, "shared", "picked")
  refused = client.put(URL.format(adder.id), headers=auth, json={"models": [_row("shared")]})
  assert refused.status_code == 409, refused.text
  assert providers.provider_of_model("shared") == f"app-{picker.id}"


def test_a_pick_the_registry_set_aside_holds_none_of_its_ids(client, auth, picking_and_adding):
  picker, adder = picking_and_adding
  _choose(picker, providers.KNOWN_MODELS["codex"][0], "free")
  assert providers.known_model_ids(f"app-{picker.id}") == ["picker-base"]
  added = client.put(URL.format(adder.id), headers=auth, json={"models": [_row("free")]})
  assert added.status_code == 200, added.text
  assert providers.provider_of_model("free") == f"app-{adder.id}"


def test_inert_broker_does_not_reserve_ids_but_live_catalogue_does(client, auth, lab):
  manifest = _manifest(slug="identity", default="legacy-only", runtime_models=None)
  manifest["permissions"] = {"identity_manage": True}
  manifest["model_provider"].pop("secret_name")
  manifest["model_provider"].update({
    "transport": "identity_broker", "base_url": "http://127.0.0.1:8765/v1",
  })
  lab(manifest)
  url = URL.format(lab().id)
  live = providers.DEFAULT_MODELS["mobius"]
  assert client.put(url, headers=auth, json={"models": [_row(live)]}).status_code == 409
  assert client.put(url, headers=auth, json={"models": [_row("legacy-only")]}).status_code == 200


@pytest.fixture
def offline_picker(monkeypatch):
  async def empty(_data_dir):
    return []

  for pid in ("claude", "codex", "mobius"):
    monkeypatch.setattr(providers.PROVIDERS[pid], "fetch_models", empty)
  providers.invalidate_model_cache()


@pytest.mark.parametrize("failures", [1, 2])
def test_picker_recovers_from_failed_post_commit_load(
  client, auth, lab, monkeypatch, offline_picker, failures,
):
  app = lab(stored=[_row("ft-gone")])
  real_read = providers._read_app_model_declarations

  def read():
    nonlocal failures
    if failures:
      failures -= 1
      return None
    return real_read()

  monkeypatch.setattr(providers, "_read_app_model_declarations", read)
  removed = client.patch(URL.format(app.id), headers=auth, json={"remove": ["ft-gone"]})
  assert removed.status_code == 200 and removed.json()["models"] == []
  if failures:
    # A failed picker load must trigger the shell's ordinary read retry.
    assert client.get("/api/models", headers=auth).status_code == 503
  listed = client.get("/api/models", headers=auth)
  assert listed.status_code == 200
  assert [row["id"] for row in listed.json()["providers"][f"app-{app.id}"]] == ["ft-base"]


def test_refresh_returns_new_broker_owner_without_shadowed_app_row(
  client, auth, lab, monkeypatch, offline_picker,
):
  app = lab(stored=[_row("flow-shared")])
  mobius = providers.PROVIDERS["mobius"]

  async def discover(_data_dir):
    mobius._publish_catalogue(mobius._validate_catalogue(_mobius_catalogue("flow-shared")))
    return mobius.declaration["models"]

  monkeypatch.setattr(mobius, "fetch_models", discover)
  listing = client.get("/api/models?refresh=true", headers=auth).json()["providers"]
  assert [row["id"] for row in listing["mobius"]] == ["flow-shared"]
  assert [row["id"] for row in listing[f"app-{app.id}"]] == ["ft-base"]


@pytest.mark.asyncio
async def test_in_flight_picker_read_cannot_cache_a_removed_model(
  client, auth, lab, monkeypatch, offline_picker,
):
  app = lab(stored=[_row("ft-gone")])
  provider_id = f"app-{app.id}"
  real_entries = providers._live_model_entries
  writes = []

  def remove_after_read(pid, rows):
    entries = real_entries(pid, rows)
    if pid == provider_id and not writes:
      writes.append(client.patch(URL.format(app.id), headers=auth, json={"remove": ["ft-gone"]}))
    return entries

  monkeypatch.setattr(providers, "_live_model_entries", remove_after_read)
  data_dir = get_settings().data_dir
  await providers.list_models(data_dir)
  assert writes[0].status_code == 200
  listed = await providers.list_models(data_dir)
  assert [row["id"] for row in listed[provider_id]] == ["ft-base"]
