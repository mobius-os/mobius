from __future__ import annotations

import json
import copy
import threading
import tomllib
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor

from app import models, providers
from app.schemas import AgentSettingsOverride, ChatProviderSwitch


def _no_effort_catalogue(monkeypatch):
  declaration = copy.deepcopy(_catalogue())
  declaration["models"].append({
    "id": "no-effort", "label": "No effort", "effort_levels": [],
  })
  monkeypatch.setattr(providers.PROVIDERS["mobius"], "declaration", declaration)
  monkeypatch.setattr(providers.MobiusProvider, "check_auth", lambda _self, _dir: None)


def _provider():
  provider = providers.MobiusProvider()
  provider._publish_catalogue(_catalogue())
  return provider


def _catalogue():
  from app.mobius_catalogue import parse_catalogue
  return parse_catalogue(json.loads(
    (Path(__file__).parent / "fixtures" / "mobius_catalogue.json").read_text()
  ))


def test_account_change_while_copying_broker_result_cannot_rehold_old_identity(
  monkeypatch,
):
  from contextlib import contextmanager
  from app import runtime_identity

  provider = _provider()
  copying = threading.Event()
  resume = threading.Event()
  original_copy = providers.copy.deepcopy

  class Client:
    def get(self, _route):
      return self

    def raise_for_status(self):
      pass

    def json(self):
      return {"linked": False}

  @contextmanager
  def broker_client(**_kwargs):
    yield Client()

  def paused_copy(value, *args, **kwargs):
    if isinstance(value, dict) and value == {"linked": False}:
      copying.set()
      assert resume.wait(3)
    return original_copy(value, *args, **kwargs)

  monkeypatch.setattr(runtime_identity, "broker_client", broker_client)
  monkeypatch.setattr(providers.copy, "deepcopy", paused_copy)
  with ThreadPoolExecutor(max_workers=1) as pool:
    future = pool.submit(provider._identity)
    assert copying.wait(3)
    provider.forget_account_reads()
    resume.set()
    assert future.result(timeout=3) == {"linked": False}
  assert "/identity" not in provider._held_reads


def test_trial_provider_requires_linked_broker(monkeypatch, tmp_path):
  provider = _provider()
  monkeypatch.setattr(provider, "_identity", lambda: {"linked": False})
  assert provider.check_auth(str(tmp_path)) == (
    "Sign in to your Möbius account in Settings to use Möbius models."
  )
  monkeypatch.setattr(provider, "_identity", lambda: {"linked": True})
  assert provider.check_auth(str(tmp_path)) is None


def test_trial_provider_config_uses_only_local_broker_marker(tmp_path):
  provider = _provider()
  env = provider.build_env(
    {
      "OPENAI_API_KEY": "must-not-leak",
      "PRIVATE_PROVIDER_API_KEY": "must-not-leak",
    },
    str(tmp_path),
    "chat-1",
  )
  config = (tmp_path / "cli-auth" / "mobius" / "config.toml").read_text()

  assert env["OPENAI_API_KEY"] == ""
  assert env["PRIVATE_PROVIDER_API_KEY"] == ""
  assert env["MOBIUS_LOCAL_BROKER_KEY"] == "local-broker"
  assert env["CODEX_HOME"] == str(tmp_path / "cli-auth" / "mobius")
  assert f'model="{_catalogue()["default_model"]}"' in config
  assert "http://127.0.0.1:8765/v1" in config
  assert "MOBIUS_LOCAL_BROKER_KEY" in config
  assert "PRIVATE_PROVIDER" not in config
  assert "secret" not in config.lower()


def test_subscription_route_reconnects_a_stalled_stream():
  """The subscription route must reconnect through an upstream stall.

  The gateway enforces a 60s no-token ceiling, so one silence can otherwise
  lose a healthy long turn. Turning retries off here is what makes that
  failure terminal.
  """
  overrides = providers.MobiusProvider().codex_config_overrides()

  assert "model_providers.mobius_trial.stream_max_retries=2" in overrides
  assert "model_providers.mobius_trial.request_max_retries=2" in overrides


def test_subscription_codex_home_config_keeps_native_sub_agents_off(tmp_path):
  _provider().build_env({}, str(tmp_path))
  config = tomllib.loads(
    (tmp_path / "cli-auth" / "mobius" / "config.toml").read_text()
  )
  assert config["agents"]["enabled"] is False
  assert config["features"]["multi_agent"] is False
  assert config["features"]["multi_agent_v2"]["enabled"] is False


def test_subscription_search_uses_codex_native_provider_endpoint():
  overrides = providers.MobiusProvider().codex_config_overrides()
  assert "model_providers.mobius_trial.supports_standalone_web_search=true" in overrides
  assert "features.standalone_web_search=true" in overrides
  assert "suppress_unstable_features_warning=true" in overrides
  assert 'web_search="live"' in overrides
  assert 'web_search="disabled"' not in overrides


def test_non_openai_models_skip_the_text_codex_writes_for_its_own_models():
  """These runs have full access and none of Codex's own bundled tools."""
  overrides = providers.MobiusProvider().codex_config_overrides()
  assert "include_permissions_instructions=false" in overrides
  assert "skills.bundled.enabled=false" in overrides


def test_tool_search_follows_the_selected_models_catalogue_row():
  provider = _provider()
  first = provider.declaration["models"][0]
  first["supports_search_tool"] = False
  provider.declaration["default_model"] = first["id"]
  assert provider.searches_tools(first["id"]) is False
  first["supports_search_tool"] = True
  assert provider.searches_tools(first["id"]) is True
  assert provider.searches_tools(None) is True
  assert provider.searches_tools("unknown") is False
  assert providers.PROVIDERS["codex"].searches_tools("any") is True


def test_subscription_catalog_comes_from_discovered_snapshot(tmp_path, monkeypatch):
  provider = _provider()
  monkeypatch.setitem(providers.PROVIDERS, "mobius", provider)
  catalogue = _catalogue()
  ids = [model["id"] for model in catalogue["models"]]
  labels = [model["label"] for model in catalogue["models"]]
  env = provider.build_env({}, str(tmp_path))
  payload = json.loads((tmp_path / "cli-auth" / "mobius" / "catalog.json").read_text())
  assert [row["slug"] for row in payload["models"]] == ids
  assert [row["display_name"] for row in payload["models"]] == labels
  assert all(row["supports_parallel_tool_calls"] is False for row in payload["models"])
  assert all(row["support_verbosity"] is False for row in payload["models"])
  assert providers.known_model_ids("mobius") == ids
  assert providers.provider_runtime_kind("mobius") == "codex_sdk"
  assert [row["label"] for row in providers._fallback_models("mobius")] == labels
  assert env["CODEX_HOME"] == str(tmp_path / "cli-auth" / "mobius")


def test_discovered_catalogue_updates_both_runtime_defaults():
  assert providers.DEFAULT_MODELS["mobius"] == _catalogue()["default_model"]
  assert providers.DEFAULT_BACKGROUND_MODELS["mobius"] == _catalogue()["default_model"]


def test_turned_off_subscription_points_to_settings(monkeypatch, tmp_path):
  provider = _provider()
  monkeypatch.setattr(providers, "provider_enabled", lambda _d, _p: False)
  assert provider.check_auth(str(tmp_path)) == "Möbius models are turned off in Settings."


def test_saved_evolve_selection_keeps_inkling_id_for_atomic_provider_handoff():
  switch = ChatProviderSwitch(
    provider="mobius",
    agent_settings_json=AgentSettingsOverride(model="inkling", effort="high"),
    switch_id="switch-to-evolve",
  )
  assert switch.provider == "mobius"


def test_no_effort_model_patch_clears_old_effort_and_rejects_new_effort(
  client, auth, chat, db, monkeypatch,
):
  _no_effort_catalogue(monkeypatch)
  chat.provider = "mobius"
  chat.agent_settings_json = {"model": "spark", "effort": "high"}
  db.commit()
  invalid = client.patch(f"/api/chats/{chat.id}", headers=auth, json={
    "agent_settings_json": {"model": "no-effort", "effort": "none"},
  })
  assert invalid.status_code == 422, invalid.text
  db.expire_all()
  assert db.get(models.Chat, chat.id).agent_settings_json["model"] == "spark"
  valid = client.patch(f"/api/chats/{chat.id}", headers=auth, json={
    "agent_settings_json": {"model": "no-effort", "effort": None},
  })
  assert valid.status_code == 200, valid.text
  assert valid.json()["effective"]["effort"] is None
  db.expire_all()
  row = db.get(models.Chat, chat.id)
  assert row.agent_settings_json["model"] == "no-effort"
  assert "effort" not in row.agent_settings_json


def test_no_effort_model_provider_switch_omits_effort(
  client, auth, chat, db, monkeypatch,
):
  from app import transcript_rows
  _no_effort_catalogue(monkeypatch)
  chat.agent_settings_json = {"model": "claude-opus-4-8", "effort": "high"}
  transcript_rows.replace_all(
    db, chat, [{"role": "user", "content": "Keep this context", "ts": 1}],
  )
  db.commit()
  rejected = client.post(f"/api/chats/{chat.id}/provider-switch", headers=auth, json={
    "provider": "mobius", "switch_id": "bad-effort",
    "agent_settings_json": {"model": "no-effort", "effort": "medium"},
  })
  assert rejected.status_code == 422, rejected.text
  accepted = client.post(f"/api/chats/{chat.id}/provider-switch", headers=auth, json={
    "provider": "mobius", "switch_id": "no-effort-switch",
    "agent_settings_json": {"model": "no-effort", "effort": None,
                            "effort_by_provider": {"claude": "high"}},
  })
  assert accepted.status_code == 200, accepted.text
  db.expire_all()
  row = db.get(models.Chat, chat.id)
  assert row.provider == "mobius"
  assert "effort" not in row.agent_settings_json
  assert row.agent_settings_json["effort_by_provider"] == {"claude": "high"}


def test_subscription_never_becomes_an_implicit_connected_default(monkeypatch):
  monkeypatch.setattr(
    providers.MobiusProvider, "check_auth", lambda self, _data_dir: None,
  )
  monkeypatch.setattr(
    providers.CodexProvider, "check_auth", lambda self, _data_dir: "missing",
  )
  monkeypatch.setattr(
    providers.ClaudeProvider, "check_auth", lambda self, _data_dir: "missing",
  )

  assert providers.authenticated_provider_ids("/data") == []
  assert providers.resolve_default_provider("/data", "claude") == "claude"


class _FakeBroker:
  """Counts broker GETs; each response comes from `answers[route]`."""

  def __init__(self, answers):
    self.answers = answers
    self.calls: list[str] = []
    self.during_call = None

  def client(self, *, timeout):
    broker = self

    class _Response:
      def __init__(self, route):
        self.route = route

      def raise_for_status(self):
        value = broker.answers[self.route]
        if isinstance(value, Exception):
          raise value

      def json(self):
        return broker.answers[self.route]

    class _Client:
      def __enter__(self):
        return self

      def __exit__(self, *_exc):
        return False

      def get(self, route):
        broker.calls.append(route)
        if broker.during_call:
          broker.during_call()
        return _Response(route)

    return _Client()


def _broker(monkeypatch, answers):
  from app import runtime_identity
  broker = _FakeBroker(answers)
  monkeypatch.setattr(runtime_identity, "broker_client", broker.client)
  return broker


def test_trial_balance_is_held_between_status_reads_and_dropped_when_account_changes(monkeypatch):
  provider = _provider()
  monkeypatch.setitem(providers.PROVIDERS, "mobius", provider)
  broker = _broker(monkeypatch, {"/v1/balance": {"spendable_units": 0}})

  assert provider.trial_status() == {"spendable_units": 0}
  assert provider.trial_status() == {"spendable_units": 0}
  assert broker.calls == ["/v1/balance"]

  # Activating credit (or linking) must be visible on the very next read.
  broker.answers["/v1/balance"] = {"spendable_units": 500}
  providers.mobius_account_changed()
  assert provider.trial_status() == {"spendable_units": 500}
  assert broker.calls == ["/v1/balance", "/v1/balance"]


def test_balance_hold_expires(monkeypatch):
  provider = _provider()
  broker = _broker(monkeypatch, {"/v1/balance": {"spendable_units": 1}})
  provider.trial_status()
  held_at, value = provider._held_reads["/v1/balance"]
  provider._held_reads["/v1/balance"] = (
    held_at - provider.BALANCE_HOLD_SECONDS - 1, value,
  )
  provider.trial_status()
  assert broker.calls == ["/v1/balance", "/v1/balance"]


def test_identity_link_is_held_briefly_but_a_sign_in_is_seen_at_once(monkeypatch, tmp_path):
  provider = _provider()
  monkeypatch.setitem(providers.PROVIDERS, "mobius", provider)
  broker = _broker(monkeypatch, {"/identity": {"linked": False}})
  data_dir = str(tmp_path)

  assert provider.check_auth(data_dir) is not None
  assert provider.check_auth(data_dir) is not None
  assert broker.calls == ["/identity"]

  broker.answers["/identity"] = {"linked": True}
  providers.mobius_account_changed()
  assert provider.check_auth(data_dir) is None


def test_failed_identity_read_is_never_held(monkeypatch, tmp_path):
  """A transient broker error must not pin the account as unlinked."""
  provider = _provider()
  broker = _broker(monkeypatch, {"/identity": RuntimeError("broker down")})
  assert provider.check_auth(str(tmp_path)) is not None
  broker.answers["/identity"] = {"linked": True}
  assert provider.check_auth(str(tmp_path)) is None
  assert broker.calls == ["/identity", "/identity"]


def test_balance_read_in_flight_when_account_changes_is_not_held(monkeypatch):
  provider = _provider()
  broker = _broker(monkeypatch, {"/v1/balance": {"spendable_units": 0}})
  broker.during_call = provider.forget_account_reads
  assert provider.trial_status() == {"spendable_units": 0}
  assert "/v1/balance" not in provider._held_reads


def test_held_balance_cannot_be_mutated_by_a_caller(monkeypatch):
  provider = _provider()
  _broker(monkeypatch, {"/v1/balance": {"spendable_units": 3}})
  provider.trial_status()["spendable_units"] = 0
  assert provider.trial_status() == {"spendable_units": 3}
