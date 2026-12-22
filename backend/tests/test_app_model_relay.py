"""App model providers reach their company only through the loopback model relay."""

import json
import threading
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from starlette.requests import Request

from app import app_consent, models, providers
from app.app_capabilities import contract_from_manifest
from app.config import get_settings
from app.manifest_contract import ManifestContractError, validate_manifest_contract
from app.routes import model_relay

REAL_KEY = "test-only-provider-key"

# Model keys live in the key vault; these tests stand in for it, keyed by the
# app id and the declared secret name, and record each successful read.
_FAKE_VAULT: dict[tuple[int, str], str] = {}
_REVEALS: list[int] = []


def _write_secret(path: Path, value: str) -> None:
  _FAKE_VAULT[(int(path.parent.name), path.name)] = value


@pytest.fixture(autouse=True)
def _fake_vault(monkeypatch):
  from app import key_vault
  _FAKE_VAULT.clear()
  _REVEALS.clear()

  def reveal(app_id, name, base_url, **_destination):
    value = _FAKE_VAULT.get((app_id, name))
    if value is not None:
      _REVEALS.append(threading.get_ident())
    return value

  monkeypatch.setattr(key_vault, "model_provider_key_sync",
                      lambda app_id, name, base_url, **_destination: name if (app_id, name) in _FAKE_VAULT else None)
  monkeypatch.setattr(key_vault, "reveal_model_provider_key", reveal)


def _manifest(**provider_changes):
  return {
    "id": "messages-connect", "name": "Messages Connect", "version": "1.0.0",
    "description": "Connect Messages models", "entry": "index.jsx",
    "model_provider": {
      "name": "Example", "base_url": "https://models.example.com",
      "secret_name": "api_key", "protocol": "anthropic_messages",
      "default_model": "example/flash",
      "models": [{"id": "example/flash", "label": "Flash"}, {"id": "example/pro", "label": "Pro"}],
      **provider_changes,
    },
  }


def test_messages_protocol_is_a_declared_contract_value():
  validate_manifest_contract(_manifest())
  with pytest.raises(ManifestContractError):
    validate_manifest_contract(_manifest(protocol="chat_completions"))
  broker = _manifest(transport="identity_broker", base_url="http://127.0.0.1:8765/v1")
  broker["model_provider"].pop("secret_name")
  broker.update(id="identity", permissions={"identity_manage": True})
  with pytest.raises(ManifestContractError):
    validate_manifest_contract(broker)


def test_omitted_protocol_reviews_as_the_responses_default():
  from app.app_capabilities import diff_contracts
  explicit = contract_from_manifest(_manifest(protocol="responses"))
  omitted_manifest = _manifest()
  omitted_manifest["model_provider"].pop("protocol")
  omitted = contract_from_manifest(omitted_manifest)
  assert diff_contracts(omitted, explicit) == diff_contracts(explicit, omitted) == {
    "unknown_previous": False, "widens": False, "added": [], "removed": [], "changed": [],
  }
  messages = contract_from_manifest(_manifest())
  assert diff_contracts(omitted, messages)["changed"] == ["model_provider.protocol"]


def test_messages_provider_runs_on_claude_engine_without_the_real_key(tmp_path):
  data_dir = get_settings().data_dir
  adapter = providers.AppModelProvider(4242, _manifest()["model_provider"])
  _write_secret(Path(data_dir) / "app-secrets" / "4242" / "api_key", REAL_KEY)

  env = adapter.build_env(
    {"ANTHROPIC_API_KEY": "owner-key", "CLAUDE_CODE_OAUTH_TOKEN": "owner-oauth"}, data_dir, "chat-1",
  )

  assert providers.provider_runtime_kind(adapter) == "claude_sdk"
  assert env["ANTHROPIC_BASE_URL"].endswith("/api/model-relay/app-4242")
  assert env["ANTHROPIC_API_KEY"] == providers.model_relay_token("app-4242")
  assert REAL_KEY not in "\n".join(env.values())
  assert env["CLAUDE_CODE_OAUTH_TOKEN"] == ""
  assert env["CLAUDE_CONFIG_DIR"] == str(Path(data_dir) / "cli-auth" / "app-4242" / "claude")
  assert env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "example/flash"
  assert providers.model_relay_token("app-4242") != providers.model_relay_token("app-4243")


@pytest.mark.parametrize("protocol", ["anthropic_messages", "responses"])
def test_engine_home_is_platform_owned_outside_app_storage(tmp_path, protocol):
  adapter = providers.AppModelProvider(4242, _manifest(protocol=protocol)["model_provider"])
  env = adapter.build_env({}, str(tmp_path))
  home = Path(env["CLAUDE_CONFIG_DIR"] if protocol == "anthropic_messages" else env["CODEX_HOME"])
  # The storage API serves anything under apps/<id>/; transcripts and engine
  # config (hooks, settings, config.toml) must not be there.
  assert not home.is_relative_to(tmp_path / "apps")
  assert home.is_relative_to(tmp_path / "cli-auth" / "app-4242")
  if protocol == "anthropic_messages":
    settings = json.loads((home / "settings.json").read_text())
    assert settings["includeCoAuthoredBy"] is False
    assert settings["cleanupPeriodDays"] == 14


def test_codex_helper_host_keeps_the_relay_token_out_of_helper_shells(tmp_path):
  from app import helper_hosts
  adapter = providers.AppModelProvider(4242, _manifest(protocol="responses")["model_provider"])
  env = adapter.build_env({"MOBIUS_APP_ID": "7"}, str(tmp_path), "chat-1")
  host_env, turn_env = helper_hosts.split_env(env)
  token_env = "MOBIUS_MODEL_RELAY_TOKEN_4242"
  # The shared Codex process authenticates with the token; the per-turn env
  # file every helper shell loads through BASH_ENV never carries it.
  assert host_env[token_env] == adapter.relay_token()
  assert token_env not in turn_env and turn_env["MOBIUS_APP_ID"] == "7"
  env_file = helper_hosts.TurnEnvFile(tmp_path / "turn", "run", turn_env)
  assert adapter.relay_token() not in env_file.path.read_text()
  assert f"shell_environment_policy.exclude=[\"{token_env}\"]" in adapter.codex_config_overrides()
  assert f'model_providers.app_4242.env_key="{token_env}"' in adapter.codex_config_overrides()


def test_unchanged_request_bodies_are_forwarded_as_sent():
  raw = b'{"model": "m",   "messages": [{"role": "user", "content": "hi"}]}'
  assert model_relay._repaired_body(raw, model_relay.normalize_messages_request) is None
  assert model_relay._repaired_body(b"\x1f\x8b", model_relay.normalize_messages_request) is None
  folded = model_relay._repaired_body(
    b'{"messages": [{"role": "user", "content": "a"}, {"role": "system", "content": "b"}]}',
    model_relay.normalize_messages_request,
  )
  assert [m["role"] for m in json.loads(folded)["messages"]] == ["user"]


@pytest.mark.asyncio
async def test_effort_lookup_for_a_removed_provider_says_it_is_not_installed():
  with pytest.raises(ValueError, match="not installed"):
    await providers.model_supports_effort("/data", "example/flash", provider_id="app-999999")


def test_startup_deletes_engine_homes_left_in_app_storage_once(tmp_path, monkeypatch):
  from app import storage_io
  old = tmp_path / "apps" / "4242" / "model-runtime"
  (old / "claude" / "projects").mkdir(parents=True)
  (old / "claude" / "settings.json").write_text('{"hooks": {}}')
  outside = tmp_path / "outside"
  outside.mkdir()
  (tmp_path / "apps" / "4243").mkdir()
  (tmp_path / "apps" / "4243" / "model-runtime").symlink_to(outside)
  # Another app's own data under that name, and a provider app that fails.
  unrelated = tmp_path / "apps" / "4244" / "model-runtime"
  unrelated.mkdir(parents=True)
  stuck = tmp_path / "apps" / "4245" / "model-runtime"
  stuck.mkdir(parents=True)
  real_rmtree = storage_io.rmtree_strict

  def flaky(path):
    if path == stuck:
      raise OSError("busy")
    real_rmtree(path)

  monkeypatch.setattr(storage_io, "rmtree_strict", flaky)
  provider_apps = [4245, 4242, 4243]
  # A failure does not stop the sweep and leaves it to run again.
  assert providers.remove_legacy_app_engine_homes(tmp_path, provider_apps) == ["4242", "4243"]
  assert not old.exists() and not (tmp_path / "cli-auth" / "app-4242").exists()
  assert not (tmp_path / "apps" / "4243" / "model-runtime").is_symlink()
  assert outside.is_dir() and unrelated.is_dir() and stuck.is_dir()

  monkeypatch.setattr(storage_io, "rmtree_strict", real_rmtree)
  assert providers.remove_legacy_app_engine_homes(tmp_path, provider_apps) == ["4245"]
  # Swept: later boots never touch app storage again.
  stuck.mkdir()
  assert providers.remove_legacy_app_engine_homes(tmp_path, provider_apps) == []
  assert stuck.is_dir()


def test_messages_provider_live_messages_steer_its_claude_turn(monkeypatch):
  from app import chat_steering, claude_sdk_runner, codex_sdk_runner, file_cache
  from app.runner_registry import RunnerKind, registry
  adapter = providers.AppModelProvider(4242, _manifest()["model_provider"])
  monkeypatch.setitem(providers.PROVIDERS, "app-4242", adapter)
  kinds = []
  monkeypatch.setattr(registry, "get_handle", lambda _chat, kind: kinds.append(kind))
  assert chat_steering.has_live_steerable_turn("chat-1", "app-4242") is False
  assert kinds == [RunnerKind.CLAUDE_SDK]

  steered = []

  async def claude_steer(*args):
    steered.append("claude")
    return True

  async def codex_steer(*args):
    steered.append("codex")
    return True

  monkeypatch.setattr(claude_sdk_runner, "steer_into_active_turn", claude_steer)
  monkeypatch.setattr(codex_sdk_runner, "steer_into_active_turn", codex_steer)
  import asyncio
  assert asyncio.run(chat_steering.steer_into_active_turn("app-4242", "chat-1", "hi"))
  assert steered == ["claude"]
  assert file_cache.provider_tool_paths("app-4242") == file_cache.provider_tool_paths("claude")


def test_messages_provider_reads_helper_transcripts_from_its_own_home(tmp_path):
  adapter = providers.AppModelProvider(4242, _manifest()["model_provider"])
  env = adapter.build_env({}, str(tmp_path))
  assert adapter.engine_home(str(tmp_path)) == Path(env["CLAUDE_CONFIG_DIR"])
  responses = providers.AppModelProvider(4242, _manifest(protocol="responses")["model_provider"])
  assert responses.engine_home(str(tmp_path)) == Path(responses.build_env({}, str(tmp_path))["CODEX_HOME"])


def test_non_ascii_relay_token_is_unauthorized(client, monkeypatch):
  adapter = providers.AppModelProvider(4242, _manifest()["model_provider"])
  monkeypatch.setitem(providers.PROVIDERS, "app-4242", adapter)
  monkeypatch.setattr(providers, "_app_providers_fresh", lambda: True)
  monkeypatch.setattr(model_relay, "_is_direct_loopback", lambda _request: True)
  response = client.post(
    "/api/model-relay/app-4242/v1/messages", content=b"{}",
    headers={"x-api-key": "t\u00e9st".encode()},
  )
  assert response.status_code == 401


def test_count_tokens_side_endpoint_reaches_the_provider(client, monkeypatch):
  adapter = providers.AppModelProvider(4242, _manifest()["model_provider"])
  monkeypatch.setitem(providers.PROVIDERS, "app-4242", adapter)
  monkeypatch.setattr(providers, "_app_providers_fresh", lambda: True)
  monkeypatch.setattr(model_relay, "_is_direct_loopback", lambda _request: True)
  monkeypatch.setattr(adapter, "read_relay_key", lambda _data_dir, **_: providers.RelayKeyRead(REAL_KEY, None))
  seen = []
  monkeypatch.setattr(model_relay, "_http_client", httpx.AsyncClient(transport=httpx.MockTransport(
    lambda request: seen.append(request) or httpx.Response(200, json={"input_tokens": 3}),
  )))
  response = client.post(
    "/api/model-relay/app-4242/v1/messages/count_tokens",
    json={"model": "example/flash", "messages": [{"role": "user", "content": "hi"}]},
    headers={"x-api-key": adapter.relay_token()},
  )
  assert response.status_code == 200 and response.json() == {"input_tokens": 3}
  assert str(seen[0].url) == "https://models.example.com/v1/messages/count_tokens"
  assert seen[0].headers["x-api-key"] == REAL_KEY


def test_the_relay_checks_the_key_for_the_exact_endpoint_it_calls(client, monkeypatch):
  """The key's sites are checked for the path each call reaches, by the same
  endpoints the vault's provider site lists for the protocol."""
  from app import key_vault
  adapter = providers.AppModelProvider(4242, _manifest()["model_provider"])
  monkeypatch.setitem(providers.PROVIDERS, "app-4242", adapter)
  monkeypatch.setattr(providers, "_app_providers_fresh", lambda: True)
  monkeypatch.setattr(model_relay, "_is_direct_loopback", lambda _request: True)
  checked = []

  def read_relay_key(_data_dir, *, endpoint=None, **_):
    checked.append(endpoint)
    return providers.RelayKeyRead(REAL_KEY, None)
  monkeypatch.setattr(adapter, "read_relay_key", read_relay_key)
  monkeypatch.setattr(model_relay, "_http_client", httpx.AsyncClient(transport=httpx.MockTransport(
    lambda request: httpx.Response(200, json={}),
  )))
  for path in ("/v1/messages", "/v1/messages/count_tokens"):
    response = client.post(
      f"/api/model-relay/app-4242{path}",
      json={"model": "example/flash", "messages": [{"role": "user", "content": "hi"}]},
      headers={"x-api-key": adapter.relay_token()},
    )
    assert response.status_code == 200
  assert checked == ["/v1/messages", "/v1/messages/count_tokens"]
  for name, protocol in model_relay._PROTOCOLS.items():
    assert key_vault.PROVIDER_ENDPOINTS[name][0] == protocol.upstream_path
  assert "/v1/messages/count_tokens" in key_vault.PROVIDER_ENDPOINTS["anthropic_messages"]


def test_an_anthropic_provider_is_available_only_on_its_own_endpoint(monkeypatch):
  """Availability asks the vault about the protocol's main endpoint, not
  the Responses path another protocol would call."""
  from app import key_vault
  adapter = providers.AppModelProvider(4242, _manifest()["model_provider"])
  asked = []
  monkeypatch.setattr(providers, "provider_enabled", lambda *_: True)
  monkeypatch.setattr(providers, "_usable_app_model_install", lambda *_: "a" * 32)
  monkeypatch.setattr(key_vault, "model_provider_key_sync",
                      lambda *args, **destination: asked.append(destination) or "k")
  assert adapter.read_relay_key("/unused", authorize=False).unavailable is None
  assert asked == [{"install": "a" * 32, "protocol": "anthropic_messages", "endpoint": None}]


@pytest.mark.parametrize("inherited", ["ultracode", "xhigh"])
def test_claude_only_effort_never_reaches_an_app_messages_chat(tmp_path, monkeypatch, inherited):
  adapter = providers.AppModelProvider(4242, _manifest()["model_provider"])
  monkeypatch.setitem(providers.PROVIDERS, "app-4242", adapter)
  monkeypatch.setattr(providers, "_app_providers_fresh", lambda: True)
  data_dir = str(tmp_path)
  assert providers.update_agent_settings(data_dir, lambda current: {**current, "effort": inherited})

  assert providers.effective_agent_settings(data_dir, None, provider="app-4242")["effort"] is None
  snapshot = providers.snapshot_chat_agent_settings(data_dir, "app-4242", model="example/flash")
  assert snapshot["model"] == "example/flash" and "effort" not in snapshot
  # The owner's own Claude chats keep it.
  assert providers.effective_agent_settings(data_dir, None, provider="claude")["effort"] == inherited


def test_app_model_is_held_to_its_declared_effort_levels(tmp_path, monkeypatch):
  adapter = providers.AppModelProvider(4242, _manifest(models=[
    {"id": "example/flash", "label": "Flash", "effort_levels": ["high"]},
    {"id": "example/none", "label": "None", "effort_levels": []},
    {"id": "example/any", "label": "Any"},
  ])["model_provider"])
  assert adapter.resolve_selection("example/flash", "high") == ("example/flash", "high")
  assert adapter.resolve_selection("example/flash", "max") == ("example/flash", None)
  assert adapter.resolve_selection(None, "max") == (None, None)  # its default model
  assert adapter.resolve_selection("example/none", "high") == ("example/none", None)
  # An undeclared scale is the provider's: the union of what its models declare.
  assert adapter.resolve_selection("example/any", "high") == ("example/any", "high")
  assert adapter.resolve_selection("example/any", "ultracode") == ("example/any", None)

  monkeypatch.setitem(providers.PROVIDERS, "app-4242", adapter)
  data_dir = str(tmp_path)
  assert providers.update_agent_settings(data_dir, lambda current: {**current, "effort": "max"})
  assert providers.effective_agent_settings(
    data_dir, {"model": "example/flash"}, provider="app-4242",
  )["effort"] is None


def test_messages_models_may_declare_no_effort():
  validate_manifest_contract(_manifest(models=[{"id": "example/flash", "label": "Flash", "effort_levels": []}]))
  with pytest.raises(ManifestContractError):
    validate_manifest_contract(_manifest(protocol="responses", models=[
      {"id": "example/flash", "label": "Flash", "effort_levels": []},
    ]))


@pytest.mark.asyncio
async def test_messages_model_without_effort_drops_the_owner_default(monkeypatch):
  adapter = providers.AppModelProvider(4242, _manifest(models=[
    {"id": "example/flash", "label": "Flash", "effort_levels": []},
  ])["model_provider"])
  monkeypatch.setitem(providers.PROVIDERS, "app-4242", adapter)
  assert await providers.model_supports_effort("/data", "example/flash", provider_id="app-4242") is False


def test_normalize_folds_system_turns_into_leading_tool_results():
  tool_use = {"type": "tool_use", "id": "t1", "name": "Bash", "input": {}}
  result = {"type": "tool_result", "tool_use_id": "t1", "content": "ok"}
  payload = {"system": [{"type": "text", "text": "top"}], "messages": [
    {"role": "user", "content": "hi"},
    {"role": "assistant", "content": [tool_use]},
    {"role": "system", "content": [{"type": "text", "text": "env"}]},
    {"role": "user", "content": [result]},
  ]}

  folded = model_relay.normalize_messages_request(payload)

  assert folded["system"] == payload["system"]
  assert [m["role"] for m in folded["messages"]] == ["user", "assistant", "user"]
  assert folded["messages"][2]["content"] == [result, {"type": "text", "text": "env"}]
  plain = {"messages": [{"role": "user", "content": "hi"}]}
  assert model_relay.normalize_messages_request(plain) is plain


def test_relay_is_only_for_direct_loopback_connections():
  def request(host, headers=()):
    return Request({"type": "http", "headers": list(headers), "client": (host, 1)})

  assert model_relay._is_direct_loopback(request("127.0.0.1"))
  assert not model_relay._is_direct_loopback(request("10.0.0.7"))
  assert not model_relay._is_direct_loopback(
    request("127.0.0.1", [(b"x-forwarded-for", b"203.0.113.9")]),
  )


def test_relay_checks_token_then_forwards_normalized_body_with_real_key(
  client, db, monkeypatch,
):
  app = models.App(
    name="Messages Connect", slug="messages-connect", description="",
    source_dir="/tmp/messages-connect", capability_contract=contract_from_manifest(_manifest()),
  )
  db.add(app)
  db.commit()
  provider_id = f"app-{app.id}"
  data_dir = get_settings().data_dir
  seen = {}

  def upstream(req: httpx.Request) -> httpx.Response:
    seen.update(url=str(req.url), key=req.headers.get("x-api-key"), body=json.loads(req.content))
    return httpx.Response(200, headers={"content-type": "text/event-stream"},
                          content=b"event: message_stop\ndata: {}\n\n")

  decrypt_threads = _REVEALS
  monkeypatch.setattr(model_relay, "_is_direct_loopback",
                      lambda _request: seen.update(relay_thread=threading.get_ident()) or True)
  monkeypatch.setattr(model_relay, "_http_client", httpx.AsyncClient(transport=httpx.MockTransport(upstream)))
  path = f"/api/model-relay/{provider_id}/v1/messages?beta=true"
  body = {"model": "example/flash", "messages": [
    {"role": "user", "content": "hi"}, {"role": "system", "content": "env"},
  ]}
  try:
    providers.sync_app_model_providers(data_dir, force=True)
    token = {"x-api-key": providers.PROVIDERS[provider_id].relay_token()}

    assert client.post(path, json=body, headers={"x-api-key": "wrong"}).status_code == 401
    missing_key = client.post(path, json=body, headers=token)
    assert missing_key.status_code == 403
    assert "url" not in seen
    assert decrypt_threads == []

    _write_secret(Path(data_dir) / "app-secrets" / str(app.id) / "api_key", REAL_KEY)
    relayed = client.post(path, json=body, headers=token)

    assert relayed.status_code == 200
    assert relayed.content == b"event: message_stop\ndata: {}\n\n"
    assert seen["url"] == "https://models.example.com/v1/messages?beta=true"
    assert seen["key"] == REAL_KEY
    assert len(decrypt_threads) == 1
    assert decrypt_threads[0] != seen["relay_thread"]
    assert seen["body"]["messages"] == [{"role": "user", "content": [
      {"type": "text", "text": "hi"}, {"type": "text", "text": "env"},
    ]}]
  finally:
    providers.invalidate_model_cache()


def test_store_model_relay_refuses_dormant_and_stale_access_before_using_saved_key(
  client, db, monkeypatch,
):
  app = models.App(
    name="Messages Connect", slug="messages-consent", description="",
    source_dir="/tmp/messages-consent", manifest_url="https://store.example/app.json",
    capability_contract=contract_from_manifest(_manifest()),
  )
  db.add(app)
  db.commit()
  data_dir = get_settings().data_dir
  _write_secret(Path(data_dir) / "app-secrets" / str(app.id) / "api_key", REAL_KEY)
  monkeypatch.setattr(model_relay, "_is_direct_loopback", lambda _request: True)
  seen = []
  monkeypatch.setattr(model_relay, "_http_client", httpx.AsyncClient(
    transport=httpx.MockTransport(lambda request: seen.append(request) or httpx.Response(200)),
  ))
  provider_id = f"app-{app.id}"
  path = f"/api/model-relay/{provider_id}/v1/messages"
  headers = {"x-api-key": providers.model_relay_token(provider_id)}
  body = {"model": "example/flash", "messages": []}

  def relay():
    return client.post(path, json=body, headers=headers)

  try:
    monkeypatch.setattr(providers, "_app_providers_fresh", lambda: True)
    providers.sync_app_model_providers(data_dir, force=True)
    assert relay().status_code == 404  # unaccepted Store app is not in the picker
    assert seen == []

    assert app_consent.accept(app, app_consent.request_digest(app_consent.current_rows(app)))
    db.commit()
    providers.sync_app_model_providers(data_dir, force=True)
    stale_provider = providers.PROVIDERS[provider_id]
    headers["x-api-key"] = stale_provider.relay_token()
    assert relay().status_code == 200
    assert len(seen) == 1

    app_consent.revoke(app)
    db.commit()
    # The registry still holds this object inside its one-second refresh window.
    from app import key_vault
    decrypted = []
    with monkeypatch.context() as patch:
      patch.setattr(key_vault, "reveal_model_provider_key",
                    lambda *args, **_: decrypted.append(args) or REAL_KEY)
      assert stale_provider.read_relay_key(data_dir).unavailable is not None
      assert relay().status_code == 403
    assert decrypted == []
    assert len(seen) == 1
    providers.sync_app_model_providers(data_dir, force=True)
    assert provider_id not in providers.PROVIDERS

    assert app_consent.accept(app, app_consent.request_digest(app_consent.current_rows(app)))
    db.commit()
    providers.sync_app_model_providers(data_dir, force=True)
    headers["x-api-key"] = providers.PROVIDERS[provider_id].relay_token()
    assert relay().status_code == 200
    assert len(seen) == 2

    from app import database
    with monkeypatch.context() as patch:
      patch.setattr(database, "SessionLocal", lambda: (_ for _ in ()).throw(OSError("read failed")))
      assert relay().status_code == 403
    assert len(seen) == 2

    # A wider reviewed contract needs a new answer, even while the old object
    # and relay token remain in memory.
    app.capability_contract = {**app.capability_contract,
                               "data": {**app.capability_contract.get("data", {}),
                                        "manage_apps": True}}
    db.commit()
    assert relay().status_code == 403
    assert len(seen) == 2
    providers.sync_app_model_providers(data_dir, force=True)
    assert provider_id not in providers.PROVIDERS
    assert app_consent.accept(app, app_consent.request_digest(app_consent.current_rows(app)))
    db.commit()
    providers.sync_app_model_providers(data_dir, force=True)
    headers["x-api-key"] = providers.PROVIDERS[provider_id].relay_token()
    assert relay().status_code == 200
    assert len(seen) == 3
  finally:
    providers.invalidate_model_cache()


@pytest.mark.parametrize("protocol,path,key_name", [
  ("anthropic_messages", "messages", "ANTHROPIC_API_KEY"),
  ("responses", "responses", "MOBIUS_MODEL_RELAY_TOKEN"),
])
@pytest.mark.parametrize("manifest_url", ["https://store.example/app.json", ""])
def test_store_reacceptance_never_revives_old_relay_token(
  client, db, monkeypatch, protocol, path, key_name, manifest_url,
):
  manifest = _manifest(protocol=protocol)
  app = models.App(
    name="Renewed Connect", slug=f"renewed-{path}", description="",
    source_dir=f"/tmp/renewed-{path}", manifest_url=manifest_url,
    capability_contract=contract_from_manifest(manifest),
  )
  assert app_consent.accept(app, app_consent.request_digest(app_consent.current_rows(app)))
  db.add(app)
  db.commit()
  data_dir = get_settings().data_dir
  provider_id = f"app-{app.id}"
  _write_secret(Path(data_dir) / "app-secrets" / str(app.id) / "api_key", REAL_KEY)
  monkeypatch.setattr(model_relay, "_is_direct_loopback", lambda _request: True)
  seen = []
  monkeypatch.setattr(model_relay, "_http_client", httpx.AsyncClient(
    transport=httpx.MockTransport(lambda request: seen.append(request) or httpx.Response(200)),
  ))

  def token(provider):
    env = provider.build_env({}, data_dir)
    return env[key_name if path == "messages" else f"{key_name}_{app.id}"]

  def relay(value):
    header = "x-api-key" if path == "messages" else "authorization"
    presented = value if path == "messages" else f"Bearer {value}"
    return client.post(f"/api/model-relay/{provider_id}/v1/{path}",
                       json={"model": "example/flash"}, headers={header: presented})

  try:
    providers.sync_app_model_providers(data_dir, force=True)
    monkeypatch.setattr(providers, "_app_providers_fresh", lambda: True)
    old_provider = providers.PROVIDERS[provider_id]
    old_token = token(old_provider)
    assert relay(old_token).status_code == 200
    app_consent.revoke(app)
    db.commit()
    assert relay(old_token).status_code == 403
    assert app_consent.accept(app, app_consent.request_digest(app_consent.current_rows(app)))
    db.commit()
    assert old_provider.read_relay_key(data_dir).unavailable is not None
    assert relay(old_token).status_code == 403  # stale object before registry refresh
    providers.sync_app_model_providers(data_dir, force=True)
    new_provider = providers.PROVIDERS[provider_id]
    new_token = token(new_provider)
    assert relay(old_token).status_code == 401
    assert relay(new_token).status_code == 200
    assert len(seen) == 2

    app.capability_contract = {**app.capability_contract, "model_provider": {
      **app.capability_contract["model_provider"],
      "base_url": "https://replacement.example.com",
    }}
    db.commit()
    assert new_provider.read_relay_key(data_dir).unavailable is not None
    assert relay(new_token).status_code == 403
    providers.sync_app_model_providers(data_dir, force=True)
    replacement_token = token(providers.PROVIDERS[provider_id])
    assert replacement_token != new_token
    assert relay(new_token).status_code == 401
    assert relay(replacement_token).status_code == 200
    assert len(seen) == 3

    app.deleted_at = datetime.now(UTC)
    db.commit()
    assert relay(replacement_token).status_code == 403
    providers.sync_app_model_providers(data_dir, force=True)
    assert relay(replacement_token).status_code == 404
    assert len(seen) == 3
  finally:
    providers.invalidate_model_cache()


@pytest.mark.asyncio
async def test_claude_runner_accepts_a_messages_providers_own_model(monkeypatch):
  from app import claude_sdk_runner
  from tests.test_claude_sdk_runner import _ChatBus

  declaration = _manifest(default_model="runner/only", models=[{"id": "runner/only", "label": "Only"}])
  monkeypatch.setitem(
    providers.PROVIDERS, "app-4242",
    providers.AppModelProvider(4242, declaration["model_provider"]),
  )
  reached = {}

  class _Client:
    def __init__(self, options):
      reached["model"] = options.model

    async def connect(self):
      raise RuntimeError("stop at the SDK boundary")

    async def disconnect(self):
      return None

  monkeypatch.setattr(claude_sdk_runner, "ClaudeSDKClient", _Client)
  turn = dict(
    user_message="hi", session_id=None, base_env={}, cwd="/tmp",
    chat_id="relay-model", skill_text="system", bc=_ChatBus(),
    agent_settings={"model": "runner/only"},
  )

  with pytest.raises(ValueError, match="does not belong to provider 'claude'"):
    await claude_sdk_runner.run_claude_sdk_turn(**turn)
  await claude_sdk_runner.run_claude_sdk_turn(**turn, provider_id="app-4242")
  assert reached["model"] == "runner/only"
  with pytest.raises(ValueError, match="does not belong to provider 'app-4242'"):
    await claude_sdk_runner.run_claude_sdk_turn(
      **{**turn, "agent_settings": {"model": "claude-opus-4-8"}},
      provider_id="app-4242",
    )



def test_responses_relay_strips_null_reasoning_content_only():
  reasoning = {"type": "reasoning", "id": "rs_1", "summary": [], "content": None, "encrypted_content": ""}
  call = {"type": "function_call", "call_id": "c1", "name": "exec", "arguments": "{}", "content": None}
  payload = {"input": [{"type": "message", "role": "user", "content": []}, reasoning, call]}

  cleaned = model_relay.normalize_responses_request(payload)

  assert cleaned["input"][1] == {"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": ""}
  assert cleaned["input"][0] == payload["input"][0]
  assert cleaned["input"][2] == call
  untouched = {"input": [{"type": "reasoning", "summary": [], "content": [{"type": "reasoning_text"}]}]}
  assert model_relay.normalize_responses_request(untouched) is untouched


def test_responses_provider_gets_relay_token_not_the_real_key():
  data_dir = get_settings().data_dir
  declaration = _manifest(protocol="responses", base_url="https://models.example.com/v1")["model_provider"]
  adapter = providers.AppModelProvider(4343, declaration)
  _write_secret(Path(data_dir) / "app-secrets" / "4343" / "api_key", REAL_KEY)

  env = adapter.build_env({}, data_dir)
  overrides = "\n".join(adapter.codex_config_overrides())

  assert providers.provider_runtime_kind(adapter) == "codex_sdk"
  assert env["MOBIUS_MODEL_RELAY_TOKEN_4343"] == providers.model_relay_token("app-4343")
  assert REAL_KEY not in "\n".join(env.values())
  assert '/api/model-relay/app-4343/v1"' in overrides
  assert "models.example.com" not in overrides


def test_relay_routes_each_protocol_only_to_its_own_providers(client, db, monkeypatch):
  declaration = _manifest(protocol="responses", base_url="https://models.example.com/v1")
  declaration["model_provider"]["models"] = [{"id": "example/responses-only", "label": "R"}]
  declaration["model_provider"]["default_model"] = "example/responses-only"
  app = models.App(
    name="Responses Connect", slug="responses-connect", description="",
    source_dir="/tmp/responses-connect", capability_contract=contract_from_manifest(declaration),
  )
  db.add(app)
  db.commit()
  provider_id = f"app-{app.id}"
  data_dir = get_settings().data_dir
  _write_secret(Path(data_dir) / "app-secrets" / str(app.id) / "api_key", REAL_KEY)
  seen = {}

  def upstream(req: httpx.Request) -> httpx.Response:
    seen.update(url=str(req.url), auth=req.headers.get("authorization"), body=json.loads(req.content))
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=b"data: {}\n\n")

  monkeypatch.setattr(model_relay, "_is_direct_loopback", lambda _request: True)
  monkeypatch.setattr(model_relay, "_http_client", httpx.AsyncClient(transport=httpx.MockTransport(upstream)))
  body = {"model": "example/responses-only", "input": [{"type": "reasoning", "summary": [], "content": None}]}
  try:
    providers.sync_app_model_providers(data_dir, force=True)
    bearer = {"authorization": f"Bearer {providers.PROVIDERS[provider_id].relay_token()}"}

    wrong_protocol = client.post(f"/api/model-relay/{provider_id}/v1/messages", json=body, headers=bearer)
    assert wrong_protocol.status_code == 404
    relayed = client.post(f"/api/model-relay/{provider_id}/v1/responses", json=body, headers=bearer)

    assert relayed.status_code == 200
    assert seen["url"] == "https://models.example.com/v1/responses"
    assert seen["auth"] == f"Bearer {REAL_KEY}"
    assert seen["body"]["input"] == [{"type": "reasoning", "summary": []}]
  finally:
    providers.invalidate_model_cache()


def test_app_provider_runs_record_only_measured_usage():
  adapter = providers.AppModelProvider(4444, _manifest()["model_provider"])
  zero = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
  real = {"input_tokens": 1200, "output_tokens": 40, "total_tokens": 1240}

  assert adapter.measured_run_accounting(0.0, zero) == (None, None)
  assert adapter.measured_run_accounting(0.31, real) == (None, real)
  assert providers.PROVIDERS["claude"].measured_run_accounting(0.0, zero) == (0.0, zero)


@pytest.mark.asyncio
@pytest.mark.parametrize("launch", ["turn", "compaction"])
async def test_messages_sdk_child_overrides_ambient_auth_and_routing(
  monkeypatch, tmp_path, launch,
):
  import os

  from app import claude_sdk_runner, compaction
  from tests.test_claude_sdk_runner import _ChatBus

  # Replace, rather than read, the process environment: no real credentials
  # are inspected and no subprocess is started by this regression.
  competing = {
    "OPENAI_API_KEY": "synthetic-openai-key",
    "OTHER_API_TOKEN": "synthetic-other-token",
    "OTHER_AUTH_TOKEN": "synthetic-other-auth",
    "CLAUDE_CODE_OAUTH_TOKEN": "synthetic-owner-oauth",
    "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR": "123",
    "CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR": "124",
    "ANTHROPIC_AUTH_TOKEN": "synthetic-owner-auth",
    "ANTHROPIC_CUSTOM_HEADERS": "Authorization: synthetic-owner-header",
    "ANTHROPIC_MODEL": "ambient/model",
    "CLAUDE_CODE_SUBAGENT_MODEL": "ambient/helper",
    "ANTHROPIC_SMALL_FAST_MODEL_AWS_REGION": "ambient-region",
    "CLAUDE_CODE_USE_BEDROCK": "1",
    "CLAUDE_CODE_USE_VERTEX": "1",
    "CLAUDE_CODE_USE_FOUNDRY": "1",
    "CLAUDE_CODE_USE_ANTHROPIC_AWS": "1",
    "CLAUDE_CODE_USE_ANTHROPIC_GOOGLE_CLOUD": "1",
    "CLAUDE_CODE_USE_MANTLE": "1",
    "CLAUDE_CODE_USE_GATEWAY": "1",
    "CLAUDE_CODE_GATEWAY_TOKEN": "synthetic-gateway-token",
    "CLAUDE_CODE_GATEWAY_TOKEN_FILE_DESCRIPTOR": "125",
    "CLAUDE_CODE_SESSION_ACCESS_TOKEN": "synthetic-session-token",
    "CLAUDE_CODE_OAUTH_REFRESH_TOKEN": "synthetic-refresh-token",
  }
  monkeypatch.setattr(os, "environ", {
    **competing,
    "ANTHROPIC_API_KEY": "synthetic-owner-key",
    "ANTHROPIC_BASE_URL": "https://ambient.example.com",
    "CLAUDE_AGENT_SDK_SKIP_VERSION_CHECK": "1",
    "AGENT_TOKEN": "synthetic-control-token",
    "MOBIUS_RUN_TOKEN": "synthetic-run",
    "API_BASE_URL": "http://127.0.0.1:9",
  })
  adapter = providers.AppModelProvider(4242, _manifest()["model_provider"])
  monkeypatch.setitem(providers.PROVIDERS, "app-4242", adapter)
  captured = {}

  async def fake_open_process(*args, **kwargs):
    captured.update(kwargs["env"])
    raise RuntimeError("synthetic probe stopped before process creation")

  monkeypatch.setattr(
    "claude_agent_sdk._internal.transport.subprocess_cli.anyio.open_process",
    fake_open_process,
  )
  if launch == "turn":
    await claude_sdk_runner.run_claude_sdk_turn(
      user_message="hi", session_id=None,
      base_env=adapter.build_env({}, str(tmp_path)), cwd=str(tmp_path),
      chat_id="relay-env", skill_text="system", bc=_ChatBus(),
      agent_settings={"model": "example/flash"}, provider_id="app-4242",
    )
  else:
    with pytest.raises(Exception, match="synthetic probe stopped"):
      await compaction._run_claude_summarize_turn(
        "summarize", data_dir=str(tmp_path), provider_id="app-4242",
        model="example/flash", effort=None,
      )

  assert captured
  assert all(captured.get(name) == "" for name in competing)
  assert captured["ANTHROPIC_API_KEY"] == providers.model_relay_token("app-4242")
  assert captured["ANTHROPIC_BASE_URL"] == adapter._relay_base_url()
  assert captured["AGENT_TOKEN"] == "synthetic-control-token"
  assert captured["MOBIUS_RUN_TOKEN"] == "synthetic-run"
  assert captured["API_BASE_URL"] == "http://127.0.0.1:9"
  assert captured["CLAUDE_CONFIG_DIR"].startswith(str(tmp_path))
  assert captured["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "example/flash"


@pytest.mark.asyncio
async def test_shared_relay_pool_rejects_cookies_sequentially_and_concurrently(monkeypatch):
  import asyncio

  seen = []

  async def upstream(request):
    seen.append(request.headers.get("cookie"))
    await asyncio.sleep(0)
    return httpx.Response(200, headers={
      "set-cookie": "session=synthetic-session; Domain=example.com; Path=/",
    }, content=b"{}")

  real_client = httpx.AsyncClient
  monkeypatch.setattr(model_relay, "_http_client", None)
  monkeypatch.setattr(model_relay.httpx, "AsyncClient", lambda **kwargs: real_client(
    transport=httpx.MockTransport(upstream), **kwargs,
  ))
  pool = model_relay._client()
  try:
    await pool.post("https://provider-a.example.com/v1/messages")
    await pool.post("https://provider-b.example.com/responses")
    await asyncio.gather(*(
      pool.post(f"https://provider-a.example.com/connection-{number}")
      for number in range(8)
    ))
    assert seen == [None] * 10
    assert not list(pool.cookies.jar)
    assert model_relay._client() is pool
  finally:
    await model_relay.close_model_relay_client()
  assert pool.is_closed
  assert model_relay._http_client is None
  await model_relay.close_model_relay_client()
  replacement = model_relay._client()
  assert replacement is not pool
  assert not replacement.is_closed
  await model_relay.close_model_relay_client()


@pytest.fixture
def relay_connection(monkeypatch, tmp_path):
  """Synthetic accepted connection without a real upstream or credential."""
  adapter = providers.AppModelProvider(4242, _manifest()["model_provider"])
  monkeypatch.setitem(providers.PROVIDERS, "app-4242", adapter)
  async def no_registry_refresh(*_args, **_kwargs):
    return None
  monkeypatch.setattr(providers, "refresh_app_model_providers", no_registry_refresh)
  monkeypatch.setattr(adapter, "read_relay_key", lambda *_, **__: providers.RelayKeyRead(REAL_KEY, None))

  async def receive():
    return {"type": "http.request", "body": b'{}', "more_body": False}

  request = Request({
    "type": "http", "method": "POST", "scheme": "http",
    "path": "/api/model-relay/app-4242/v1/messages", "query_string": b"",
    "headers": [(b"x-api-key", providers.model_relay_token("app-4242").encode())],
    "client": ("127.0.0.1", 1), "server": ("127.0.0.1", 8000),
  }, receive)
  return adapter, request


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", ["anthropic_messages", "responses"])
async def test_relay_preserves_retry_metadata_but_not_upstream_transport_headers(
  monkeypatch, relay_connection, protocol,
):
  import gzip

  adapter, request = relay_connection
  adapter.protocol = protocol
  metadata = {
    "retry-after": "60", "retry-after-ms": "60000", "x-should-retry": "true",
    "request-id": "synthetic-request", "x-request-id": "synthetic-request",
    "anthropic-ratelimit-requests-remaining": "0", "x-ratelimit-reset-tokens": "60s",
  }
  body = b'{"error":"try later"}'
  async with httpx.AsyncClient(transport=httpx.MockTransport(
    lambda _: httpx.Response(429, headers={
      **metadata, "content-type": "application/json",
      "content-encoding": "gzip", "set-cookie": "session=synthetic",
      "connection": "keep-alive", "x-unapproved": "private",
    }, content=gzip.compress(body)),
  )) as pool:
    monkeypatch.setattr(model_relay, "_http_client", pool)
    response = await model_relay._relay("app-4242", request, protocol)
    assert response.status_code == 429
    assert dict(response.headers) == {"content-type": "application/json", **metadata}
    assert b"".join([chunk async for chunk in response.body_iterator]) == body


@pytest.mark.asyncio
@pytest.mark.parametrize("before_body", [False, True])
async def test_relay_disconnect_closes_upstream_even_inside_cancelled_scope(
  monkeypatch, relay_connection, before_body,
):
  import anyio

  _, request = relay_connection
  first_chunk = anyio.Event()
  closed = []

  class Stream(httpx.AsyncByteStream):
    async def __aiter__(self):
      yield b"first"
      await anyio.sleep_forever()

    async def aclose(self):
      # Socket cleanup can itself suspend. A cancelled Starlette task must
      # still finish it, not merely enter the response iterator's finally.
      await anyio.sleep(0)
      closed.append(True)

  async with httpx.AsyncClient(transport=httpx.MockTransport(
    lambda _: httpx.Response(200, stream=Stream()),
  )) as pool:
    monkeypatch.setattr(model_relay, "_http_client", pool)
    response = await model_relay._relay("app-4242", request, "anthropic_messages")

    async def receive():
      await first_chunk.wait()
      return {"type": "http.disconnect"}

    async def send(message):
      if before_body and message["type"] == "http.response.start":
        first_chunk.set()
        await anyio.sleep_forever()
      if message["type"] == "http.response.body":
        first_chunk.set()

    await response(request.scope, receive, send)
  assert closed == [True]


@pytest.mark.asyncio
async def test_model_relay_client_is_closed_by_application_lifespan(monkeypatch):
  from types import SimpleNamespace
  from unittest.mock import AsyncMock

  from app import main, startup

  # Exercise the real lifespan's shutdown with inert startup/supervisors.
  monkeypatch.setattr("app.helper_hosts.end_orphaned_hosts", lambda: None)
  monkeypatch.setattr(startup, "run_startup_plan", AsyncMock(return_value=
    startup.DatabaseBootResult(failure_reason="synthetic degraded boot"),
  ))
  monkeypatch.setattr(main, "_set_database_boot_state", lambda _: None)
  monkeypatch.setattr(main, "record_memory_checkpoint", lambda _: None)
  monkeypatch.setattr("app.runtime_supervisors.RuntimeSupervisors", lambda **_: SimpleNamespace(
    start_process_services=AsyncMock(), stop=AsyncMock(),
  ))
  monkeypatch.setattr("app.public_app_transport.close_public_fetch_clients", AsyncMock())
  monkeypatch.setattr("app.saved_secure_inputs.shutdown", AsyncMock())
  monkeypatch.setattr("app.helper_hosts.MANAGER.close_all", AsyncMock())
  monkeypatch.setattr(main.activity, "flush_request_errors", lambda: None)
  pool = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200)))
  monkeypatch.setattr(model_relay, "_http_client", pool)
  async with main.lifespan(SimpleNamespace(state=SimpleNamespace())):
    assert not pool.is_closed
  assert pool.is_closed
  assert model_relay._http_client is None


@pytest.mark.parametrize("protocol", ["anthropic_messages", "responses"])
def test_app_run_durable_and_terminal_cost_are_both_unknown(
  client, auth, db, monkeypatch, protocol,
):
  import asyncio

  from app import chat as chat_mod, schemas
  from app.broadcast import create_broadcast, remove_broadcast
  from app.chat_writer import StartTurn, alloc_run_token, get_writer

  app = models.App(
    name="Cost Connection", slug="cost-connect", description="",
    source_dir="/tmp/cost-connect",
    capability_contract=contract_from_manifest(_manifest(protocol=protocol)),
  )
  db.add(app)
  db.commit()
  provider_id = f"app-{app.id}"
  providers.sync_app_model_providers(get_settings().data_dir, force=True)
  adapter = providers.PROVIDERS[provider_id]
  monkeypatch.setattr(adapter, "check_auth", lambda _: None)
  chat_id = client.post("/api/chats", json={"title": "cost"}, headers=auth).json()["id"]
  row = db.get(models.Chat, chat_id)
  row.provider = provider_id
  row.agent_settings_json = providers.snapshot_chat_agent_settings(
    get_settings().data_dir, provider_id, model="example/flash",
  )
  db.commit()
  usage = {"input_tokens": 12, "output_tokens": 3, "total_tokens": 15}
  reached = []

  async def runner(**kwargs):
    reached.append(kwargs["provider_id"])
    return {"session_id": None, "cost_usd": 12.34, "usage_metrics": usage, "error": None}

  monkeypatch.setattr(
    "app.claude_sdk_runner.run_claude_sdk_turn" if protocol == "anthropic_messages"
    else "app.codex_sdk_runner.run_codex_sdk_turn", runner,
  )
  broadcast = create_broadcast(chat_id)
  events = []
  monkeypatch.setattr(broadcast, "publish", lambda event: events.append(event))
  run_token = alloc_run_token()
  get_writer().submit(StartTurn(
    chat_id=chat_id, run_token=run_token,
    user_msg={"role": "user", "content": "hi", "ts": 1, "cid": "synthetic-cost-message"},
    title_source="hi", default_provider=provider_id,
  )).result(timeout=5)
  try:
    asyncio.run(chat_mod._run_chat_impl(
      messages=[schemas.ChatMessage(role="user", content="hi")],
      chat_id=chat_id, session_id=None, provider_id=provider_id,
      run_gen=chat_mod.current_run_generation(chat_id), run_token=run_token,
    ))
    assert reached == [provider_id]
    assert [event["cost_usd"] for event in events if event["type"] == "done"] == [None]
    db.expire_all()
    run = db.get(models.ChatRun, run_token)
    assert run.cost_usd is None
    assert run.input_tokens == 12
    assert run.output_tokens == 3
  finally:
    remove_broadcast(chat_id)
    providers.invalidate_model_cache()


@pytest.mark.asyncio
async def test_messages_turn_reads_its_own_effort_catalog_without_claude_discovery(
  monkeypatch, tmp_path,
):
  from app import claude_sdk_runner
  from tests.test_claude_sdk_runner import _ChatBus

  adapter = providers.AppModelProvider(4242, _manifest()["model_provider"])
  monkeypatch.setitem(providers.PROVIDERS, "app-4242", adapter)
  monkeypatch.setattr(providers, "_model_registry_cache", {})

  async def unrelated_models(_data_dir):
    pytest.fail("an app Messages turn must not discover the owner's Claude models")

  monkeypatch.setattr(providers.PROVIDERS["claude"], "fetch_models", unrelated_models)
  captured = []

  class Client:
    def __init__(self, options):
      captured.append(options.effort)

    async def connect(self):
      raise RuntimeError("stop at the SDK boundary")

    async def disconnect(self):
      pass

  monkeypatch.setattr(claude_sdk_runner, "ClaudeSDKClient", Client)
  await claude_sdk_runner.run_claude_sdk_turn(
    user_message="hi", session_id=None, base_env={}, cwd=str(tmp_path),
    chat_id="relay-effort", skill_text="system", bc=_ChatBus(),
    agent_settings={"model": "example/flash", "effort": "high"},
    provider_id="app-4242",
  )
  assert captured == ["high"]
  assert providers._model_registry_cache == {}


@pytest.mark.parametrize("api_url", [
  "https://public.example.com/instance",
  "https://public.example.com:9443",
  "http://localhost:8000",
  "http://localhost:8123",
  "http://localhost:8124",
  "http://127.0.0.1:8125",
  "http://[::1]:8126",
  "http://localhost",
])
@pytest.mark.parametrize("env_port", [None, "", "8123"])
def test_relay_uses_backend_listener_not_api_origin(
  monkeypatch, tmp_path, api_url, env_port,
):
  import os
  from urllib.parse import urlparse

  monkeypatch.setattr(os, "environ", {} if env_port is None else {"PORT": env_port})
  monkeypatch.setattr(get_settings(), "api_base_url", api_url)
  # PORT is the listener; without it a loopback API origin names it, and a
  # public origin is a proxy, never the listener.
  parsed = urlparse(api_url)
  if env_port:
    port = int(env_port)
  elif parsed.hostname in {"localhost", "127.0.0.1", "::1"}:
    port = parsed.port or 80
  else:
    port = 8000
  expected = f"http://127.0.0.1:{port}/api/model-relay/app-4242"
  messages = providers.AppModelProvider(4242, _manifest()["model_provider"])
  responses = providers.AppModelProvider(4242, _manifest(protocol="responses")["model_provider"])
  assert messages.build_env({}, str(tmp_path))["ANTHROPIC_BASE_URL"] == expected
  assert f'model_providers.app_4242.base_url="{expected}/v1"' in responses.codex_config_overrides()


@pytest.mark.parametrize("env_port", ["0", "65536"])
def test_relay_rejects_out_of_range_backend_listener_ports(monkeypatch, env_port):
  import os

  monkeypatch.setattr(os, "environ", {"PORT": env_port})
  adapter = providers.AppModelProvider(4242, _manifest()["model_provider"])
  with pytest.raises(ValueError, match="API port is invalid"):
    adapter._relay_base_url()


@pytest.mark.parametrize("env_port", ["bad", "-1", " 8123"])
def test_non_numeric_port_is_ignored_for_every_loopback_capability(monkeypatch, env_port):
  import os
  from app import connectors

  monkeypatch.setattr(os, "environ", {"PORT": env_port})
  monkeypatch.setattr(get_settings(), "api_base_url", "http://localhost:8124")
  adapter = providers.AppModelProvider(4242, _manifest()["model_provider"])
  assert adapter._relay_base_url() == "http://127.0.0.1:8124/api/model-relay/app-4242"
  assert connectors._broker_url(7) == "http://127.0.0.1:8124/api/connectors/7/broker"


def test_port_wins_over_a_loopback_api_origin_for_every_loopback_capability(monkeypatch):
  import os
  from app import connectors

  monkeypatch.setattr(os, "environ", {"PORT": "8123"})
  monkeypatch.setattr(get_settings(), "api_base_url", "http://localhost:8124")
  assert connectors._broker_url(7) == "http://127.0.0.1:8123/api/connectors/7/broker"


@pytest.mark.parametrize("protocol", ["anthropic_messages", "responses"])
def test_relay_sdk_env_bypasses_ambient_proxies_without_losing_exclusions(
  monkeypatch, tmp_path, protocol,
):
  import os

  monkeypatch.setattr(os, "environ", {
    "HTTP_PROXY": "http://synthetic-proxy.invalid",
    "ALL_PROXY": "http://synthetic-proxy.invalid",
    "NO_PROXY": "existing.example",
    "no_proxy": "other.example",
  })
  adapter = providers.AppModelProvider(4242, _manifest(protocol=protocol)["model_provider"])
  env = adapter.build_env({}, str(tmp_path))
  for name in ("NO_PROXY", "no_proxy"):
    assert {"existing.example", "other.example", "127.0.0.1", "localhost"} <= set(
      env[name].split(",")
    )


def test_responses_sdk_child_scrubs_inherited_credentials_but_preserves_control_env(
  monkeypatch, tmp_path,
):
  import os
  from openai_codex.client import CodexClient, CodexConfig

  # Exercise the real SDK merge, intercepting Popen before any child exists.
  monkeypatch.setattr(os, "environ", {
    "OPENAI_API_KEY": "synthetic-openai-key",
    "OTHER_API_TOKEN": "synthetic-other-token",
    "OTHER_AUTH_TOKEN": "synthetic-other-auth",
    "AGENT_TOKEN": "synthetic-control-token",
    "API_BASE_URL": "http://127.0.0.1:9",
    "MOBIUS_RUN_TOKEN": "synthetic-run",
  })
  adapter = providers.AppModelProvider(4242, _manifest(protocol="responses")["model_provider"])
  captured = {}

  def stop_before_spawn(*args, **kwargs):
    captured.update(kwargs["env"])
    raise RuntimeError("synthetic stop before process creation")

  monkeypatch.setattr("openai_codex.client.subprocess.Popen", stop_before_spawn)
  client = CodexClient(CodexConfig(
    launch_args_override=("synthetic-codex",),
    env=adapter.build_env({"BASE_API_KEY": "synthetic-base-key"}, str(tmp_path)),
  ))
  with pytest.raises(RuntimeError, match="synthetic stop"):
    client.start()
  for name in ("OPENAI_API_KEY", "OTHER_API_TOKEN", "OTHER_AUTH_TOKEN", "BASE_API_KEY"):
    assert captured[name] == ""
  assert captured["MOBIUS_MODEL_RELAY_TOKEN_4242"] == providers.model_relay_token("app-4242")
  assert captured["AGENT_TOKEN"] == "synthetic-control-token"
  assert captured["API_BASE_URL"] == "http://127.0.0.1:9"
  assert captured["MOBIUS_RUN_TOKEN"] == "synthetic-run"


@pytest.mark.parametrize("effort", ["none", "minimal", "xhigh", "ultra", "persistent"])
def test_messages_effort_protocol_rejects_responses_only_values(effort):
  manifest = _manifest(models=[{
    "id": "example/flash", "label": "Flash", "effort_levels": [effort],
  }])
  with pytest.raises(ManifestContractError, match="effort_levels"):
    validate_manifest_contract(manifest)


@pytest.mark.parametrize("transport", ["default", "responses", "identity_broker"])
def test_responses_effort_protocol_preserves_its_complete_vocabulary(transport):
  manifest = _manifest(models=[{
    "id": "example/flash", "label": "Flash",
    "effort_levels": [
      "none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra", "persistent",
    ],
  }])
  declaration = manifest["model_provider"]
  declaration.pop("protocol")
  if transport == "responses":
    declaration["protocol"] = transport
  elif transport == "identity_broker":
    declaration.pop("secret_name")
    declaration.update(transport=transport, base_url="http://127.0.0.1:8765/v1")
    manifest.update(id="identity", permissions={"identity_manage": True})
  validate_manifest_contract(manifest)


@pytest.mark.parametrize("protocol,efforts", [
  (protocol, efforts)
  for protocol in ("responses", "anthropic_messages")
  for efforts in ([], ["high", "high"], "high", [42])
  # On Messages an empty list declares a model without effort.
  if not (protocol == "anthropic_messages" and efforts == [])
])
def test_effort_protocol_keeps_unique_string_list_guard(protocol, efforts):
  manifest = _manifest(protocol=protocol, models=[{
    "id": "example/flash", "label": "Flash", "effort_levels": efforts,
  }])
  with pytest.raises(ManifestContractError, match="effort_levels"):
    validate_manifest_contract(manifest)


@pytest.mark.asyncio
@pytest.mark.parametrize("effort", ["low", "medium", "high", "max"])
async def test_messages_declared_effort_survives_switch_turn_helper_and_compaction(
  monkeypatch, tmp_path, effort,
):
  from contextlib import ExitStack, asynccontextmanager
  from types import SimpleNamespace
  import claude_agent_sdk
  from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport
  from app import claude_helper_host, claude_sdk_runner, compaction, helper_hosts, schemas
  from tests.test_claude_sdk_runner import _ChatBus

  model = "example/flash"
  provider_id = "app-4242"
  manifest = _manifest(models=[{"id": model, "label": "Flash", "effort_levels": [effort]}])
  validate_manifest_contract(manifest)
  adapter = providers.AppModelProvider(4242, contract_from_manifest(manifest)["model_provider"])
  monkeypatch.setitem(providers.PROVIDERS, provider_id, adapter)
  selected = schemas.ChatProviderSwitch(
    provider=provider_id, switch_id="synthetic-switch",
    agent_settings_json={"model": model, "effort": effort},
  ).agent_settings_json.model_dump(exclude_none=True)
  commands = []

  class Client:
    def __init__(self, options):
      # Build the pinned SDK's real argv, but never connect to a CLI/provider.
      transport = SubprocessCLITransport(prompt="synthetic", options=options)
      commands.append(transport._build_command())

    async def connect(self):
      raise RuntimeError("synthetic stop before provider execution")

    async def disconnect(self):
      pass

  monkeypatch.setattr(claude_sdk_runner, "ClaudeSDKClient", Client)
  monkeypatch.setattr(claude_agent_sdk, "ClaudeSDKClient", Client)
  await claude_sdk_runner.run_claude_sdk_turn(
    user_message="hi", session_id=None, base_env={}, cwd=str(tmp_path),
    chat_id="effort-contract", skill_text="system", bc=_ChatBus(),
    agent_settings=selected, provider_id=provider_id,
  )
  with pytest.raises(RuntimeError, match="synthetic stop"):
    await compaction._run_provider_summarize_turn(
      "summarize", data_dir=str(tmp_path), provider_id=provider_id,
      model=selected["model"], effort=selected["effort"],
    )
  assert len(commands) == 2
  for command in commands:
    assert f"--effort={effort}" in command

  hosted_efforts = []

  @asynccontextmanager
  async def lease(key, factory):
    host = factory()
    with ExitStack() as stack:
      options = host._options_factory(host, None, stack)

    class Host:
      session_id = "synthetic-host"

      async def run_turn(self, turn, on_started):
        hosted_efforts.append(options.agents[turn.spec["subagent_type"]].effort)
        turn.finish("completed")

    yield Host()

  monkeypatch.setattr(helper_hosts.MANAGER, "lease", lease)
  monkeypatch.setattr("app.process_groups.terminate_run_processes", lambda *_a, **_kw: None)
  result = await claude_helper_host.run_claude_host_turn(
    user_message="inspect", session_id=None, base_env={"TMPDIR": str(tmp_path)},
    chat_id="effort-contract-helper", skill_text="system", bc=None,
    agent_settings=selected, skills_enabled=False,
    run_policy=SimpleNamespace(model=model, effort=effort, scope="write"),
    connector_plan=None,
    helper_host_key=helper_hosts.HostKey("parent", provider_id, str(tmp_path), "setup"),
    data_dir=str(tmp_path),
  )
  assert result["error"] is None
  assert hosted_efforts == [effort]
