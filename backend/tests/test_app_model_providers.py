"""Accepted app model providers join the same pickers and agent registry."""

from datetime import UTC, datetime
from pathlib import Path
import json

import pytest

from app import background_agents, models, providers
from app.app_capabilities import contract_from_manifest
from app.config import get_settings
from app.manifest_contract import ManifestContractError, validate_manifest_contract


def _manifest():
  return {
    "id": "deepseek-connect", "name": "DeepSeek Connect", "version": "1.0.0",
    "description": "Connect DeepSeek models", "entry": "index.jsx",
    "model_provider": {
      "name": "DeepSeek", "base_url": "https://api.deepseek.com",
      "secret_name": "api_key", "default_model": "deepseek-flash",
      "models": [
        {"id": "deepseek-flash", "label": "DeepSeek Flash",
         "effort_levels": ["low", "medium", "high", "max"],
         "context_window": 128000},
        {"id": "deepseek-v4-pro", "label": "DeepSeek V4 Pro",
         "effort_levels": ["low", "high", "max"]},
      ],
    },
  }


def test_manifest_freezes_reviewed_model_connection():
  manifest = _manifest()
  validate_manifest_contract(manifest)
  accepted = contract_from_manifest(manifest)
  assert accepted["model_provider"] == manifest["model_provider"]
  manifest["model_provider"]["base_url"] = "https://changed.example"
  assert accepted["model_provider"]["base_url"] == "https://api.deepseek.com"


def test_broker_transport_requires_the_identity_app_grant():
  manifest = _manifest()
  manifest["model_provider"].pop("secret_name")
  manifest["model_provider"].update({
    "transport": "identity_broker", "base_url": "http://127.0.0.1:8765/v1",
  })
  with pytest.raises(ManifestContractError):
    validate_manifest_contract(manifest)
  manifest["id"] = "identity"
  manifest["permissions"] = {"identity_manage": True}
  validate_manifest_contract(manifest)
  manifest["model_provider"]["base_url"] = "http://127.0.0.1:9999/v1"
  with pytest.raises(ManifestContractError):
    validate_manifest_contract(manifest)


def _catalogue_ids():
  return [model["id"] for model in providers.PROVIDERS["mobius"].declaration["models"]]


@pytest.mark.asyncio
async def test_mobius_models_need_no_installed_app(db):
  """The platform owns the Möbius catalogue; uninstalling an app cannot drop it."""
  data_dir = get_settings().data_dir
  assert db.query(models.App).filter(models.App.deleted_at.is_(None)).count() == 0
  try:
    providers.sync_app_model_providers(data_dir, force=True)
    default = providers.PROVIDERS["mobius"].declaration["default_model"]
    assert providers.DEFAULT_MODELS["mobius"] == default
    assert providers.DEFAULT_BACKGROUND_MODELS["mobius"] == default
    assert providers.provider_of_model(default) == "mobius"
    assert providers.provider_selectable(data_dir, "mobius")
    listed = await providers.list_models(data_dir)
    assert [row["id"] for row in listed["mobius"]] == _catalogue_ids()
    assert any(row["provider"] == "mobius" for row in providers.background_agent_settings(data_dir)["providers"])

    assert providers.update_agent_settings(data_dir, lambda current: {
      **current, "model_providers_enabled": {"mobius": False},
    })
    assert not providers.provider_selectable(data_dir, "mobius")
    assert "mobius" not in await providers.list_models(data_dir)
    assert all(row["provider"] != "mobius" for row in providers.background_agent_settings(data_dir)["providers"])
    assert providers.update_agent_settings(data_dir, lambda current: {
      **current, "model_providers_enabled": {"mobius": True},
      "provider": "mobius", "model": default,
    })
    assert providers.owner_default_provider(data_dir, "mobius") == "mobius"
  finally:
    providers.update_agent_settings(data_dir, lambda current: {
      key: value for key, value in current.items()
      if key not in {"model_providers_enabled", "provider", "model"}
    })
    providers.invalidate_model_cache()


@pytest.mark.asyncio
async def test_installed_identity_broker_declaration_is_inert(db, tmp_path):
  """Installed Möbius · You copies still declare the broker; it adds nothing."""
  manifest = _manifest()
  manifest["id"] = "identity"
  manifest["permissions"] = {"identity_manage": True}
  manifest["model_provider"].pop("secret_name")
  manifest["model_provider"].update({
    "transport": "identity_broker", "base_url": "http://127.0.0.1:8765/v1",
  })
  app = models.App(
    name="Möbius · You", slug="identity", description="",
    source_dir=str(tmp_path), capability_contract=contract_from_manifest(manifest),
  )
  db.add(app)
  db.commit()
  data_dir = get_settings().data_dir
  catalogue = providers.PROVIDERS["mobius"].declaration
  try:
    providers.sync_app_model_providers(data_dir, force=True)
    assert f"app-{app.id}" not in providers.PROVIDERS
    assert providers.PROVIDERS["mobius"].declaration is catalogue
    assert providers.provider_of_model("deepseek-flash") is None
    listed = await providers.list_models(data_dir)
    assert [row["id"] for row in listed["mobius"]] == _catalogue_ids()

    app.deleted_at = datetime.now(UTC)
    db.commit()
    providers.sync_app_model_providers(data_dir, force=True)
    assert providers.PROVIDERS["mobius"].declaration is catalogue
    assert providers.provider_selectable(data_dir, "mobius")
  finally:
    providers.invalidate_model_cache()


@pytest.mark.parametrize("change", [
  {"base_url": "http://api.deepseek.com"},
  {"base_url": "https://someone:password@api.deepseek.com"},
  {"default_model": "not-declared"},
  {"models": [{"id": "spark", "label": "Collision"},
              {"id": "spark", "label": "Duplicate"}]},
])
def test_bad_app_model_declarations_fail_before_acceptance(change):
  manifest = _manifest()
  manifest["model_provider"].update(change)
  with pytest.raises(ManifestContractError):
    validate_manifest_contract(manifest)


@pytest.mark.asyncio
async def test_installed_app_models_join_chat_and_background_then_revoke(db, tmp_path, monkeypatch):
  manifest = _manifest()
  app = models.App(
    name="DeepSeek Connect", slug="deepseek-connect", description="",
    source_dir=str(tmp_path), capability_contract=contract_from_manifest(manifest),
  )
  db.add(app)
  db.commit()
  app_id = app.id
  provider_id = f"app-{app_id}"
  data_dir = get_settings().data_dir
  providers.sync_app_model_providers(data_dir, force=True)
  assert providers.provider_of_model("deepseek-flash") == provider_id
  assert "deepseek-flash" not in providers.KNOWN_MODELS.get(provider_id, [])
  assert providers.PROVIDERS[provider_id].check_auth(data_dir) is not None
  listed = await providers.list_models(data_dir)
  assert [row["id"] for row in listed[provider_id]] == [
    "deepseek-flash", "deepseek-v4-pro",
  ]
  background = providers.background_agent_settings(data_dir)
  assert next(row for row in background["providers"] if row["provider"] == provider_id) == {
    "provider": provider_id, "model": "deepseek-flash",
    "effort": providers.DEFAULT_EFFORT, "enabled": False,
  }
  resolved = background_agents.resolve_background_agents(data_dir, {
    "primary": {"provider": provider_id, "model": "deepseek-flash", "effort": "high"},
  })
  assert resolved["primary"] == {
    "provider": provider_id, "model": "deepseek-flash", "effort": "high",
  }
  # The owner approves the app's request for its declared vault key.
  from app import key_vault
  granted = {(app_id, "api_key")}
  monkeypatch.setattr(
    key_vault, "model_provider_key_sync",
    lambda a, name, base_url, **_destination: name if (a, name) in granted else None,
  )
  monkeypatch.setattr(
    key_vault, "reveal_model_provider_key",
    lambda a, name, base_url, **_destination: "test-only-placeholder-key" if (a, name) in granted else None,
  )
  adapter = providers.PROVIDERS[provider_id]
  assert providers.provider_runtime_kind(provider_id) == "codex_sdk"
  assert adapter.check_auth(data_dir) is None
  assert providers.update_agent_settings(data_dir, lambda current: {
    **current, "model_providers_enabled": {provider_id: False},
  })
  assert adapter.check_auth(data_dir) == "DeepSeek is turned off in its app."
  assert provider_id not in await providers.list_models(data_dir)
  assert providers.update_agent_settings(data_dir, lambda current: {
    **current, "model_providers_enabled": {provider_id: True},
  })
  env = adapter.build_env({}, data_dir, "chat-test")
  # The engine holds only the relay token; the real key stays in the relay.
  assert env[f"MOBIUS_MODEL_RELAY_TOKEN_{app_id}"] == adapter.relay_token()
  assert "test-only-placeholder-key" not in "\n".join(env.values())
  assert "test-only-placeholder-key" not in "\n".join(adapter.codex_config_overrides())
  catalog = json.loads((Path(data_dir) / "cli-auth" / f"app-{app_id}" / "catalog.json").read_text())
  assert [row["slug"] for row in catalog["models"]] == [
    "deepseek-flash", "deepseek-v4-pro",
  ]
  assert catalog["models"][0]["context_window"] == 128000
  assert 'model_catalog_json=' in "\n".join(adapter.codex_config_overrides())

  updated = _manifest()
  updated["model_provider"]["models"] = [
    {"id": "deepseek-next", "label": "DeepSeek Next", "effort_levels": ["low"]},
  ]
  updated["model_provider"]["default_model"] = "deepseek-next"
  app.capability_contract = contract_from_manifest(updated)
  db.commit()
  providers.sync_app_model_providers(data_dir, force=True)
  assert providers.provider_of_model("deepseek-flash") is None
  assert providers.provider_of_model("deepseek-next") == provider_id
  assert [row["id"] for row in (await providers.list_models(data_dir))[provider_id]] == [
    "deepseek-next",
  ]
  assert providers.DEFAULT_BACKGROUND_MODELS[provider_id] == "deepseek-next"
  assert providers.PROVIDERS[provider_id].resolve_selection("deepseek-flash", "low") == (None, None)
  assert providers.effective_agent_settings(
    data_dir, {"model": "deepseek-flash"}, provider=provider_id,
  )["model"] is None
  assert providers.snapshot_chat_agent_settings(
    data_dir, provider_id, model="deepseek-flash", fallback_model="deepseek-next",
  ) is None
  assert providers.snapshot_chat_agent_settings(
    data_dir, provider_id, fallback_model="deepseek-next",
  )["model"] == "deepseek-next"
  assert "deepseek-next" not in [row["id"] for row in (await providers.list_models(data_dir))["mobius"]]
  from app.routes.chats import AppChatCreate, _add_app_chat
  from fastapi import HTTPException
  before = db.query(models.Chat).count()
  with pytest.raises(HTTPException, match="selected model is unavailable") as exc:
    _add_app_chat(AppChatCreate(provider=provider_id, model="deepseek-flash"), app_id, db)
  assert exc.value.status_code == 422
  assert db.query(models.Chat).count() == before
  default_chat = _add_app_chat(AppChatCreate(provider=provider_id), app_id, db)
  assert default_chat.agent_settings_json["model"] == "deepseek-next"
  db.rollback()
  monkeypatch.setattr(background_agents, "resolve_background_provider", lambda *a, **kw: {
    "provider": provider_id, "model": "deepseek-flash", "effort": "low",
  })
  with pytest.raises(RuntimeError, match="deepseek-flash is unavailable"):
    background_agents.resolve_background_chat_choice(data_dir, db)

  app.deleted_at = datetime.now(UTC)
  db.commit()
  providers.sync_app_model_providers(data_dir, force=True)
  assert provider_id not in providers.PROVIDERS
  assert providers.provider_of_model("deepseek-next") is None
  with pytest.raises(ValueError, match="not installed"):
    providers.get_provider(provider_id)


def test_app_provider_sync_reads_only_the_contract_not_app_source_or_icons(db):
  """The registry sync runs about once a second; loading full App rows pulled
  every app's source and icon (megabytes) just to read the contract."""
  from sqlalchemy import event
  from app.database import engine

  statements: list[str] = []

  def record(_conn, _cursor, statement, *_args):
    statements.append(statement)

  event.listen(engine, "before_cursor_execute", record)
  try:
    providers.sync_app_model_providers(get_settings().data_dir, force=True)
  finally:
    event.remove(engine, "before_cursor_execute", record)
  app_reads = [sql for sql in statements if "FROM apps" in sql]
  assert app_reads, statements
  for sql in app_reads:
    assert "jsx_source" not in sql and "icon_png" not in sql, sql
    # The contracts, or the ids other apps' added rows reserve.
    assert "capability_contract" in sql or "runtime_models" in sql, sql


# Usage (MODEL-PROVIDERS.md, Usage)

def _usage_manifest(**changes):
  manifest = _manifest()
  usage = {"path": "/v1/key", "limit": "/data/limit", "remaining": "/data/left",
           "resets": "/data/reset", "currency": "USD", **changes}
  manifest["model_provider"]["usage"] = {k: v for k, v in usage.items() if v is not None}
  return manifest


@pytest.mark.parametrize("changes", [
  {}, {"resets": None, "currency": None}, {"remaining": None, "used": "/items/0/a~1b"},
])
def test_usage_is_part_of_the_frozen_declaration(changes):
  manifest = _usage_manifest(**changes)
  validate_manifest_contract(manifest)
  assert contract_from_manifest(manifest)["model_provider"]["usage"] == manifest["model_provider"]["usage"]


@pytest.mark.parametrize("changes", [
  {"path": None}, {"limit": None}, {"remaining": None}, {"used": "/data/used"}, {"extra": "/x"},
  {"path": "v1/key"}, {"path": "/v1/../admin"}, {"path": "/v1/key?all=1"}, {"path": "/v1//key"},
  {"path": "//evil.example/key"}, {"path": "/v1/%2e%2e/key"}, {"path": "/v1/key\n"},
  {"limit": "data.limit"}, {"limit": ""}, {"limit": "/a~2b"}, {"resets": 7}, {"currency": "$"},
])
def test_usage_rejects_what_it_cannot_read(changes):
  with pytest.raises(ManifestContractError, match="model_provider.usage"):
    validate_manifest_contract(_usage_manifest(**changes))


# Owner-chosen models (MODEL-PROVIDERS.md, Owner-chosen models)

def _write_chosen(data_dir: str, app_id: int, body) -> None:
  """Write like the storage route: a new file swapped in atomically."""
  import os
  folder = Path(data_dir) / "apps" / str(app_id)
  folder.mkdir(parents=True, exist_ok=True)
  temp = folder / ".chosen.tmp"
  temp.write_text(body if isinstance(body, str) else json.dumps(body))
  os.replace(temp, folder / "chosen-models.json")


def _chosen_manifest():
  manifest = _manifest()
  manifest["model_provider"]["chosen_models"] = "chosen-models.json"
  return manifest


@pytest.mark.parametrize("name", ["../escape.json", "nested/models.json", "models.txt", ".hidden.json", 7])
def test_chosen_models_must_name_a_top_level_json_file(name):
  manifest = _chosen_manifest()
  manifest["model_provider"]["chosen_models"] = name
  with pytest.raises(ManifestContractError, match="chosen_models"):
    validate_manifest_contract(manifest)


def test_chosen_models_is_part_of_the_frozen_declaration():
  manifest = _chosen_manifest()
  validate_manifest_contract(manifest)
  assert contract_from_manifest(manifest)["model_provider"]["chosen_models"] == "chosen-models.json"


def _install(db, tmp_path, manifest):
  app = models.App(
    name="DeepSeek Connect", slug="deepseek-connect", description="",
    source_dir=str(tmp_path), capability_contract=contract_from_manifest(manifest),
  )
  db.add(app)
  db.commit()
  return app


@pytest.mark.asyncio
async def test_owner_chosen_models_change_the_offer_but_never_the_access(db, tmp_path, monkeypatch):
  app = _install(db, tmp_path, _chosen_manifest())
  app_id, provider_id = app.id, f"app-{app.id}"
  data_dir = get_settings().data_dir
  from app import key_vault
  monkeypatch.setattr(
    key_vault, "model_provider_key_sync",
    lambda a, name, base_url, **_destination: name if (a, name, base_url) == (app_id, "api_key", "https://api.deepseek.com") else None,
  )
  try:
    _write_chosen(data_dir, app_id, {
      "models": [
        {"id": "deepseek-chat-9", "label": "DeepSeek Chat 9", "effort_levels": ["low", "high"],
         "context_window": 64000},
        {"id": "deepseek-flash", "label": "DeepSeek Flash"},
      ],
      "default_model": "deepseek-chat-9",
    })
    providers.sync_app_model_providers(data_dir, force=True)
    adapter = providers.PROVIDERS[provider_id]
    assert [row["id"] for row in (await providers.list_models(data_dir))[provider_id]] == [
      "deepseek-chat-9", "deepseek-flash",
    ]
    assert providers.DEFAULT_MODELS[provider_id] == "deepseek-chat-9"
    assert providers.provider_of_model("deepseek-chat-9") == provider_id
    assert providers.provider_of_model("deepseek-v4-pro") is None
    assert adapter.resolve_selection("deepseek-chat-9", "high") == ("deepseek-chat-9", "high")
    # Authorization still checks the reviewed contract, so a choice made in
    # app storage can neither unlock nor revoke the key.
    assert adapter.accepted_declaration == app.capability_contract["model_provider"]
    assert adapter.check_auth(data_dir) is None
    adapter.build_env({}, data_dir, "chat-test")
    catalog = json.loads((Path(data_dir) / "cli-auth" / provider_id / "catalog.json").read_text())
    assert [row["slug"] for row in catalog["models"]] == ["deepseek-chat-9", "deepseek-flash"]

    # A default the owner no longer chose falls to the reviewed default.
    _write_chosen(data_dir, app_id, {"models": [
      {"id": "deepseek-chat-9", "label": "DeepSeek Chat 9"},
      {"id": "deepseek-flash", "label": "DeepSeek Flash"},
    ], "default_model": "gone"})
    providers.sync_app_model_providers(data_dir, force=True)
    assert providers.DEFAULT_MODELS[provider_id] == "deepseek-flash"

    # An invalid or empty choice leaves the reviewed list in place.
    for broken in ("{not json", "[" * 60_000, {"models": []},
                   {"models": [{"id": "x", "label": "X", "effort_levels": ["ultracode"]}]}):
      _write_chosen(data_dir, app_id, broken)
      providers.sync_app_model_providers(data_dir, force=True)
      assert [row["id"] for row in (await providers.list_models(data_dir))[provider_id]] == [
        "deepseek-flash", "deepseek-v4-pro",
      ]
      assert providers.PROVIDERS[provider_id].check_auth(data_dir) is None
  finally:
    (Path(data_dir) / "apps" / str(app_id) / "chosen-models.json").unlink(missing_ok=True)
    providers.invalidate_model_cache()


@pytest.mark.asyncio
async def test_chosen_models_file_is_ignored_without_the_reviewed_opt_in(db, tmp_path):
  app = _install(db, tmp_path, _manifest())
  data_dir = get_settings().data_dir
  try:
    _write_chosen(data_dir, app.id, {"models": [{"id": "sneaky", "label": "Sneaky"}]})
    providers.sync_app_model_providers(data_dir, force=True)
    assert [row["id"] for row in (await providers.list_models(data_dir))[f"app-{app.id}"]] == [
      "deepseek-flash", "deepseek-v4-pro",
    ]
    assert providers.provider_of_model("sneaky") is None
  finally:
    (Path(data_dir) / "apps" / str(app.id) / "chosen-models.json").unlink(missing_ok=True)
    providers.invalidate_model_cache()


@pytest.mark.asyncio
async def test_a_chosen_model_claimed_elsewhere_falls_back_to_the_reviewed_list(db, tmp_path):
  app = _install(db, tmp_path, _chosen_manifest())
  data_dir = get_settings().data_dir
  taken = providers.KNOWN_MODELS["codex"][0]
  try:
    _write_chosen(data_dir, app.id, {"models": [{"id": taken, "label": "Taken"}]})
    providers.sync_app_model_providers(data_dir, force=True)
    assert [row["id"] for row in (await providers.list_models(data_dir))[f"app-{app.id}"]] == [
      "deepseek-flash", "deepseek-v4-pro",
    ]
    assert providers.provider_of_model(taken) != f"app-{app.id}"
  finally:
    (Path(data_dir) / "apps" / str(app.id) / "chosen-models.json").unlink(missing_ok=True)
    providers.invalidate_model_cache()


def test_chosen_models_and_runtime_rows_share_one_catalogue(monkeypatch):
  """The owner's chosen list replaces the declared models; rows the app added
  at runtime follow it, and one repeating a chosen id is skipped alone."""
  for name in ("PROVIDERS", "DEFAULT_MODELS", "DEFAULT_BACKGROUND_MODELS"):
    monkeypatch.setattr(providers, name, dict(getattr(providers, name)))
  monkeypatch.setattr(providers, "_app_provider_ids", set())
  manifest = _chosen_manifest()
  manifest["model_provider"]["runtime_models"] = True
  validate_manifest_contract(manifest)
  declaration = contract_from_manifest(manifest)["model_provider"]
  chosen = {"models": [{"id": "deepseek-chat-9", "label": "DeepSeek Chat 9"}],
            "default_model": "deepseek-chat-9"}
  added = [{"id": "my-finetune", "label": "My fine-tune"},
           {"id": "deepseek-chat-9", "label": "Shadow"}]
  providers._apply_app_model_declarations([
    providers.AppModelDeclaration(987321, "install", declaration, "", added, chosen),
  ])
  adapter = providers.PROVIDERS["app-987321"]
  assert [row["id"] for row in adapter.declaration["models"]] == ["deepseek-chat-9", "my-finetune"]
  assert adapter.declaration["models"][0]["label"] == "DeepSeek Chat 9"
  assert providers.DEFAULT_MODELS["app-987321"] == "deepseek-chat-9"
  # Access and collision ownership stay with the reviewed declaration.
  assert adapter.accepted_declaration == declaration
  assert providers.known_model_ids("app-987321", include_discovered=False) == [
    "deepseek-flash", "deepseek-v4-pro",
  ]


def _apply_choices(*entries):
  """Apply one registry load of ``(app id, declared ids, chosen ids)``."""
  loads = []
  for app_id, ids, chosen in entries:
    manifest = _chosen_manifest()
    manifest["model_provider"]["models"] = [{"id": i, "label": i} for i in ids]
    manifest["model_provider"]["default_model"] = ids[0]
    loads.append(providers.AppModelDeclaration(
      app_id, f"install-{app_id}", contract_from_manifest(manifest)["model_provider"], "", [],
      chosen and {"models": [{"id": i, "label": i} for i in chosen], "default_model": chosen[0]},
    ))
  providers._apply_app_model_declarations(loads)
  return {
    entry[0]: [row["id"] for row in providers.PROVIDERS[f"app-{entry[0]}"].declaration["models"]]
    for entry in entries if f"app-{entry[0]}" in providers.PROVIDERS
  }


@pytest.fixture
def isolated_registry(monkeypatch):
  for name in ("PROVIDERS", "DEFAULT_MODELS", "DEFAULT_BACKGROUND_MODELS"):
    monkeypatch.setattr(providers, name, dict(getattr(providers, name)))
  monkeypatch.setattr(providers, "_app_provider_ids", set())
  monkeypatch.setattr(providers, "_active_choices", {})
  monkeypatch.setattr(providers, "_saved_choices", {})


def test_a_chosen_model_never_evicts_another_apps_declared_provider(isolated_registry):
  offered = _apply_choices(
    (987001, ["first-a"], ["second-a", "picked"]),
    (987002, ["second-a", "second-b"], None),
  )
  assert offered == {987001: ["first-a"], 987002: ["second-a", "second-b"]}
  assert providers.DEFAULT_MODELS["app-987001"] == "first-a"


def test_a_new_choice_tells_open_pickers_once(monkeypatch, isolated_registry):
  from app import broadcast
  sent = []
  monkeypatch.setattr(broadcast.get_system_broadcast(), "publish", sent.append)
  _apply_choices((987001, ["first-a"], None))
  assert sent == []
  for _ in range(2):
    _apply_choices((987001, ["first-a"], ["picked"]))
  assert sent == [{"type": "model_providers_changed"}]


def test_an_unchanged_choice_is_checked_again_when_the_declaration_changes(tmp_path, monkeypatch):
  monkeypatch.setattr(get_settings(), "data_dir", str(tmp_path))
  monkeypatch.setattr(providers, "_chosen_models_seen", {})
  _write_chosen(str(tmp_path), 987001, {"models": [{"id": "x", "label": "X", "effort_levels": ["minimal"]}]})
  declaration = _chosen_manifest()["model_provider"]
  assert providers._read_chosen_models(987001, declaration)["default_model"] == "x"
  # `minimal` is a Responses effort; the Claude engine has no such level.
  assert providers._read_chosen_models(987001, {**declaration, "protocol": "anthropic_messages"}) is None


def test_chosen_models_come_from_the_file_that_was_checked(tmp_path, monkeypatch):
  """A replacement at the path after the checks can lend neither its bytes nor
  its size to the file that passed them."""
  import os
  monkeypatch.setattr(get_settings(), "data_dir", str(tmp_path))
  monkeypatch.setattr(providers, "_chosen_models_seen", {})
  declaration = _chosen_manifest()["model_provider"]
  oversized = json.dumps({"models": [{"id": "swapped", "label": "Swapped"}]}) + " " * 65_536
  _write_chosen(str(tmp_path), 987001, {"models": [{"id": "checked", "label": "Checked"}]})
  real_fstat = os.fstat

  def replaced_after_check(fd):
    info = real_fstat(fd)
    monkeypatch.setattr(os, "fstat", real_fstat)
    _write_chosen(str(tmp_path), 987001, oversized)
    return info

  monkeypatch.setattr(os, "fstat", replaced_after_check)
  assert providers._read_chosen_models(987001, declaration)["default_model"] == "checked"
  # The next load sees the replacement itself, and refuses it for its size.
  assert providers._read_chosen_models(987001, declaration) is None


def test_a_chosen_models_file_that_grows_while_read_is_still_capped(tmp_path, monkeypatch):
  import os
  monkeypatch.setattr(get_settings(), "data_dir", str(tmp_path))
  monkeypatch.setattr(providers, "_chosen_models_seen", {})
  path = tmp_path / "apps" / "987001" / "chosen-models.json"
  _write_chosen(str(tmp_path), 987001, {"models": [{"id": "small", "label": "Small"}]})
  real_fstat = os.fstat

  def grown_after_check(fd):
    info = real_fstat(fd)
    with path.open("a") as handle:
      handle.write(" " * 65_536)
    return info

  monkeypatch.setattr(os, "fstat", grown_after_check)
  assert providers._read_chosen_models(987001, _chosen_manifest()["model_provider"]) is None


@pytest.mark.parametrize("kind", ["link", "fifo", "folder"])
def test_a_chosen_models_name_that_is_not_a_plain_file_is_refused_once(
  tmp_path, monkeypatch, caplog, kind,
):
  import os
  monkeypatch.setattr(get_settings(), "data_dir", str(tmp_path))
  monkeypatch.setattr(providers, "_chosen_models_seen", {})
  path = tmp_path / "apps" / "987001" / "chosen-models.json"
  path.parent.mkdir(parents=True)
  if kind == "link":
    (tmp_path / "elsewhere.json").write_text(json.dumps({"models": [{"id": "x", "label": "X"}]}))
    path.symlink_to(tmp_path / "elsewhere.json")
  elif kind == "fifo":
    os.mkfifo(path)
  else:
    path.mkdir()
  declaration = _chosen_manifest()["model_provider"]
  for _ in range(2):
    assert providers._read_chosen_models(987001, declaration) is None
  assert len([r for r in caplog.records if "chosen models" in r.getMessage()]) == 1


@pytest.fixture
def picker_events(monkeypatch):
  from app import broadcast
  sent = []
  real = broadcast.get_system_broadcast().publish

  def record(event):
    if event.get("type") == "model_providers_changed":
      sent.append(event)
    return real(event)

  monkeypatch.setattr(broadcast.get_system_broadcast(), "publish", record)
  return sent


def test_every_committed_change_to_the_choice_tells_open_pickers_at_once(
  client, auth, db, tmp_path, picker_events,
):
  """The writer never reads the model list back, so the write itself must load
  the pick and announce it. No provider id: no account allowance changed."""
  app = _install(db, tmp_path, _chosen_manifest())
  provider_id, data_dir = f"app-{app.id}", get_settings().data_dir
  base = f"/api/storage/apps/{app.id}"
  pick = {"models": [{"id": "picked", "label": "Picked"}], "default_model": "picked"}
  declared = ["deepseek-flash", "deepseek-v4-pro"]
  announced = [{"type": "model_providers_changed"}]

  def offered():
    # The registry as it stands: reading it here must not be what loads it.
    return [row["id"] for row in providers.PROVIDERS[provider_id].declaration["models"]]

  def change(request):
    picker_events.clear()
    response = request()
    assert response.status_code == 204, response.text

  try:
    providers.sync_app_model_providers(data_dir, force=True)
    assert offered() == declared

    change(lambda: client.put(f"{base}/notes.json", headers=auth, json=pick))
    assert (offered(), picker_events) == (declared, [])

    change(lambda: client.put(f"{base}/chosen-models.json", headers=auth, json=pick))
    assert (offered(), picker_events) == (["picked"], announced)
    assert providers.DEFAULT_MODELS[provider_id] == "picked"

    change(lambda: client.put(f"{base}/chosen-models.json", headers=auth, json=pick))
    assert (offered(), picker_events) == (["picked"], [])

    change(lambda: client.delete(f"{base}/chosen-models.json", headers=auth))
    assert (offered(), picker_events) == (declared, announced)

    change(lambda: client.post(
      f"{base}/move", headers=auth, json={"from": "notes.json", "to": "chosen-models.json"},
    ))
    assert (offered(), picker_events) == (["picked"], announced)

    change(lambda: client.delete(f"/api/apps/{app.id}/data", headers=auth))
    assert (offered(), picker_events) == (declared, announced)
  finally:
    app.deleted_at = datetime.now(UTC)
    db.commit()
    providers.sync_app_model_providers(data_dir, force=True)
    providers.invalidate_model_cache()


def test_a_first_pick_saved_before_any_model_read_tells_open_pickers(
  client, auth, db, tmp_path, picker_events,
):
  """Installing refreshes the app list, not the picker, so the save can be the
  load that first registers the provider."""
  app = _install(db, tmp_path, _chosen_manifest())
  provider_id, data_dir = f"app-{app.id}", get_settings().data_dir
  try:
    assert provider_id not in providers.PROVIDERS
    saved = client.put(
      f"/api/storage/apps/{app.id}/chosen-models.json", headers=auth,
      json={"models": [{"id": "picked", "label": "Picked"}]},
    )
    assert saved.status_code == 204, saved.text
    assert providers.DEFAULT_MODELS[provider_id] == "picked"
    assert picker_events == [{"type": "model_providers_changed"}]
  finally:
    (Path(data_dir) / "apps" / str(app.id) / "chosen-models.json").unlink(missing_ok=True)
    app.deleted_at = datetime.now(UTC)
    db.commit()
    providers.sync_app_model_providers(data_dir, force=True)
    providers.invalidate_model_cache()


@pytest.mark.parametrize("first_saved", [0, 1])
def test_a_later_pick_never_displaces_one_in_use_even_after_a_restart(
  client, auth, db, tmp_path, monkeypatch, first_saved,
):
  data_dir = get_settings().data_dir
  apps = []
  for name in ("one", "two"):
    manifest = _chosen_manifest()
    manifest["model_provider"].update(
      models=[{"id": f"{name}-base", "label": name}], default_model=f"{name}-base",
    )
    app = models.App(
      name=name, slug=name, description="", source_dir=str(tmp_path / name),
      capability_contract=contract_from_manifest(manifest),
    )
    db.add(app)
    db.commit()
    apps.append(app)
  holder, later = apps[first_saved], apps[1 - first_saved]

  def save(app, *ids):
    response = client.put(
      f"/api/storage/apps/{app.id}/chosen-models.json", headers=auth,
      json={"models": [{"id": i, "label": i} for i in ids]},
    )
    assert response.status_code == 204, response.text

  def offered(app):
    return providers.known_model_ids(f"app-{app.id}")

  def restart():
    for app in apps:
      providers.PROVIDERS.pop(f"app-{app.id}", None)
    monkeypatch.setattr(providers, "_active_choices", None)
    monkeypatch.setattr(providers, "_saved_choices", None)
    providers.sync_app_model_providers(data_dir, force=True)

  try:
    save(holder, "shared", "holder-only")
    save(later, "later-only", "shared")
    for reload in (lambda: None, lambda: providers.sync_app_model_providers(data_dir, force=True), restart):
      reload()
      assert offered(holder) == ["shared", "holder-only"]
      assert providers.DEFAULT_MODELS[f"app-{holder.id}"] == "shared"
      assert offered(later) == [f"{later.name}-base"]

    # Editing the list in use keeps it; dropping the id frees it for the other.
    save(holder, "holder-new", "shared")
    assert offered(holder) == ["holder-new", "shared"]
    save(holder, "holder-new")
    assert offered(holder) == ["holder-new"]
    assert offered(later) == ["later-only", "shared"]
    restart()
    assert offered(later) == ["later-only", "shared"]
  finally:
    for app in apps:
      (Path(data_dir) / "apps" / str(app.id) / "chosen-models.json").unlink(missing_ok=True)
      app.deleted_at = datetime.now(UTC)
    db.commit()
    providers.sync_app_model_providers(data_dir, force=True)
    providers.invalidate_model_cache()


def test_an_unreadable_record_of_picks_in_use_does_not_stop_the_registry(
  monkeypatch, tmp_path, isolated_registry,
):
  monkeypatch.setattr(get_settings(), "data_dir", str(tmp_path))
  for broken in ("{not json", "[]", '{"install-1": 7}'):
    (tmp_path / ".active-model-choices.json").write_text(broken)
    monkeypatch.setattr(providers, "_active_choices", None)
    assert _apply_choices((987001, ["first-a"], ["picked"])) == {987001: ["picked"]}


def test_switching_a_connection_names_the_provider_whose_allowance_changes(
  client, auth, db, tmp_path, picker_events,
):
  app = _install(db, tmp_path, _manifest())
  provider_id, data_dir = f"app-{app.id}", get_settings().data_dir
  try:
    providers.sync_app_model_providers(data_dir, force=True)
    response = client.patch(
      f"/api/auth/providers/{provider_id}/enabled", headers=auth, json={"enabled": False},
    )
    assert response.status_code == 200, response.text
    assert picker_events == [{"type": "model_providers_changed", "provider": provider_id}]
  finally:
    app.deleted_at = datetime.now(UTC)
    db.commit()
    providers.sync_app_model_providers(data_dir, force=True)
