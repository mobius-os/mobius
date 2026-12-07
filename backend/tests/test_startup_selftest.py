"""The candidate's smoke uses real local configuration, never provider work."""

import json
import socket
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app import models, providers, startup_selftest


@pytest.mark.parametrize("configured", [False, True])
def test_smoke_resolves_real_provider_configuration_offline(db, tmp_path, monkeypatch, configured):
  data_dir = str(tmp_path)
  monkeypatch.setattr("app.config.get_settings", lambda: SimpleNamespace(data_dir=data_dir))
  monkeypatch.setattr(providers, "_app_provider_sync_at", 0)

  def forbidden(*args, **kwargs):
    raise AssertionError("startup smoke must not authenticate, spawn or use network")

  monkeypatch.setattr(socket.socket, "connect", forbidden)
  monkeypatch.setattr(subprocess, "Popen", forbidden)
  for cls in (providers.ClaudeProvider, providers.CodexProvider,
              providers.MobiusProvider, providers.AppModelProvider):
    for method in ("check_auth", "ensure_auth", "fetch_models", "build_env"):
      monkeypatch.setattr(cls, method, forbidden)

  # Gemini is built in, like Claude, Codex and Möbius.
  expected = {"claude", "codex", "gemini", "mobius"}
  if configured:
    app = models.App(
      name="Smoke provider", slug="smoke-provider", description="",
      source_dir=str(tmp_path / "source"), capability_contract={"model_provider": {
        "name": "Smoke", "base_url": "https://invalid.example/v1",
        "secret_name": "unused", "default_model": "smoke-model",
        "models": [{"id": "smoke-model", "label": "Smoke"}],
      }},
    )
    db.add(app)
    db.commit()
    provider_id = f"app-{app.id}"
    expected.add(provider_id)
    settings_path = tmp_path / "shared" / "agent-settings.json"
    settings_path.parent.mkdir()
    settings_path.write_text(json.dumps({
      "provider": provider_id, "model": "smoke-model",
      "background_agents": {"providers": [{
        "provider": provider_id, "model": "smoke-model", "enabled": True,
      }]},
    }))
    before = settings_path.read_bytes()

  resolve = Mock(wraps=providers.get_provider)
  effective = Mock(wraps=providers.effective_agent_settings)
  background = Mock(wraps=providers.background_agent_settings)
  monkeypatch.setattr(providers, "get_provider", resolve)
  monkeypatch.setattr(providers, "effective_agent_settings", effective)
  monkeypatch.setattr(providers, "background_agent_settings", background)
  try:
    startup_selftest.main()
    assert {call.args[0] for call in resolve.call_args_list} == expected
    assert all(call.kwargs == {"data_dir": data_dir} for call in resolve.call_args_list)
    assert {call.kwargs["provider"] for call in effective.call_args_list} == expected
    background.assert_called_once_with(data_dir)
    if configured:
      assert effective(data_dir, provider=provider_id)["model"] == "smoke-model"
      assert background(data_dir)["primary"]["provider"] == provider_id
      assert settings_path.read_bytes() == before
    assert not (tmp_path / "cli-auth").exists()
  finally:
    if configured:
      db.delete(app)
      db.commit()
    providers.sync_app_model_providers(data_dir, force=True)


def _legacy_database(tmp_path, unconverted):
  from sqlalchemy import create_engine
  eng = create_engine(f"sqlite:///{tmp_path / 'legacy.db'}")
  with eng.begin() as conn:
    conn.exec_driver_sql("CREATE TABLE chats (id VARCHAR(64) PRIMARY KEY, messages JSON NOT NULL)")
    conn.exec_driver_sql("CREATE TABLE chat_transcript_state (chat_id VARCHAR(64) PRIMARY KEY)")
    conn.exec_driver_sql(
      "CREATE TRIGGER chats_messages_written AFTER UPDATE OF messages ON chats "
      "BEGIN DELETE FROM chat_transcript_state WHERE chat_id = NEW.id; END")
    conn.exec_driver_sql("INSERT INTO chats VALUES ('only-in-the-column', '[1]')")
    if not unconverted:
      conn.exec_driver_sql("INSERT INTO chat_transcript_state VALUES ('only-in-the-column')")
  return eng


def test_an_update_the_database_cannot_take_yet_fails_its_startup_check(tmp_path, monkeypatch):
  from app.schema_migrations import TranscriptConversionIncomplete
  monkeypatch.setattr("app.database.engine", _legacy_database(tmp_path, unconverted=True))
  with pytest.raises(TranscriptConversionIncomplete, match="1 chat"):
    startup_selftest.require_database_can_take_this_release()


def test_a_converted_database_passes_the_startup_check(tmp_path, monkeypatch):
  monkeypatch.setattr("app.database.engine", _legacy_database(tmp_path, unconverted=False))
  startup_selftest.require_database_can_take_this_release()


def test_a_database_the_check_cannot_read_leaves_the_verdict_to_boot(monkeypatch):
  from sqlalchemy.exc import OperationalError

  class Unreadable:
    def connect(self):
      raise OperationalError("PRAGMA", {}, Exception("database is locked"))

  monkeypatch.setattr("app.database.engine", Unreadable())
  startup_selftest.require_database_can_take_this_release()


def test_the_installed_entry_point_exits_with_the_reason(tmp_path):
  """What an updater runs: ``python -m app.startup_selftest`` against the live
  DATABASE_URL, whose stderr is the owner's explanation."""
  import os
  import sys
  from pathlib import Path
  _legacy_database(tmp_path, unconverted=True).dispose()
  env = {**os.environ, "DATABASE_URL": f"sqlite:///{tmp_path / 'legacy.db'}",
         "DATA_DIR": str(tmp_path), "MOBIUS_TEST_DATABASE_ISOLATED": "1"}
  completed = subprocess.run(
    [sys.executable, "-m", "app.startup_selftest"], cwd=Path(__file__).resolve().parents[1],
    env=env, capture_output=True, text=True, timeout=120,
  )
  assert completed.returncode != 0
  assert completed.stderr.startswith(startup_selftest.DATABASE_NOT_READY)
  assert "are not converted to per-message storage yet" in completed.stderr
  assert "f51eaad01b431ef59627c3b53d7621a77e22c65e" in completed.stderr
  assert "Traceback" not in completed.stderr
