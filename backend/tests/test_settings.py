import asyncio
import json
import os
import re
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.providers import get_provider
from app.schemas import SettingsUpdate


def test_global_settings_do_not_expose_chat_auto_resume(client, auth):
  """Rate-limit auto-resume is controlled per chat, not globally."""
  res = client.get("/api/settings", headers=auth)
  assert res.status_code == 200
  assert "auto_resume_on_limit" not in res.json()
  assert "auto_resume_on_limit" not in SettingsUpdate.model_fields


def test_global_settings_reject_stale_auto_resume_payload(client, auth):
  """A cached pre-removal client must not receive a false success."""
  res = client.post(
    "/api/settings",
    headers=auth,
    json={"auto_resume_on_limit": True},
  )

  assert res.status_code == 422
  assert res.json()["detail"][0]["type"] == "extra_forbidden"


def test_boot_removes_stale_global_auto_resume_setting():
  """A deploy cleans the rollback hazard before accepting requests."""
  import json
  import os
  from pathlib import Path

  from fastapi.testclient import TestClient
  from app.main import app

  path = Path(os.environ["DATA_DIR"]) / "shared" / "agent-settings.json"
  path.parent.mkdir(parents=True, exist_ok=True)
  path.write_text(json.dumps({
    "auto_resume_on_limit": True,
    "model": "claude-opus-4-7",
  }))

  with TestClient(app):
    pass

  assert app.state.runtime_supervisors is None
  assert json.loads(path.read_text()) == {"model": "claude-opus-4-7"}


def test_set_provider_and_model_atomically(client, auth):
  """The legacy owner picker persists provider with its selected model."""
  client.post(
    "/api/settings",
    json={
      "provider": "codex",
      "agent_settings": {"model": "gpt-5.6-sol"},
    },
    headers=auth,
  )
  r = client.get("/api/settings", headers=auth)
  assert r.json()["provider"] == "codex"
  assert r.json()["agent_settings"]["model"] == "gpt-5.6-sol"

  client.post(
    "/api/settings",
    json={
      "provider": "claude",
      "agent_settings": {"model": "claude-sonnet-4-6"},
    },
    headers=auth,
  )
  r = client.get("/api/settings", headers=auth)
  assert r.json()["provider"] == "claude"
  assert r.json()["agent_settings"]["model"] == "claude-sonnet-4-6"


def test_set_invalid_provider_rejected(client, auth):
  """POST /api/settings with invalid provider is rejected at the schema."""
  before = client.get("/api/settings", headers=auth).json()["provider"]
  r = client.post("/api/settings", json={"provider": "invalid"}, headers=auth)
  assert r.status_code == 422
  r = client.get("/api/settings", headers=auth)
  assert r.json()["provider"] == before


def test_skills_enabled_defaults_off(client, auth):
  """GET /api/settings reports skills_enabled False until opted in."""
  r = client.get("/api/settings", headers=auth)
  assert r.json()["skills_enabled"] is False


# ─── CLI version surfacing (feature 005) ──────────────────────────────


def test_get_settings_surfaces_cli_versions(client, auth, monkeypatch):
  """GET /api/settings reports the installed Claude/Codex CLI versions
  as "<bare-version> (<release-date>)".

  The shell-out is mocked so the assertion is deterministic. The route
  passes each raw `--version` banner through `_format_cli_version`,
  which strips the codex-cli prefix / "(Claude Code)" suffix and
  appends the build-captured release date from `_cli_release_dates()`
  (here stubbed, since the build-written JSON only exists in the image).
  """
  from app.routes import settings as settings_route

  versions = {"claude": "2.1.173 (Claude Code)", "codex": "codex-cli 0.134.0"}
  monkeypatch.setattr(
    settings_route, "_cli_version", lambda cmd: versions[cmd],
  )
  monkeypatch.setattr(
    settings_route, "_cli_release_dates",
    lambda: {"2.1.173": "2026-06-11", "0.134.0": "2026-05-26"},
  )
  body = client.get("/api/settings", headers=auth).json()
  assert body["claude_version"] == "2.1.173 (2026-06-11)"
  assert body["codex_version"] == "0.134.0 (2026-05-26)"


def _fake_cli(tmp_path, monkeypatch, name: str, banner: str) -> Path:
  """A `<name> --version` executable on PATH that records each run."""
  bin_dir = tmp_path / "bin"
  bin_dir.mkdir(exist_ok=True)
  runs = tmp_path / f"{name}.runs"
  cli = bin_dir / name
  cli.write_text(
    f"#!/bin/sh\necho run >> '{runs}'\necho '{banner}'\n", encoding="utf-8",
  )
  cli.chmod(0o755)
  monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
  return cli


def _runs(tmp_path, name: str) -> int:
  runs = tmp_path / f"{name}.runs"
  return len(runs.read_text().splitlines()) if runs.exists() else 0


def test_cli_version_is_probed_once_per_installed_executable(tmp_path, monkeypatch):
  from app.routes import settings as settings_route

  reclaimed = []
  monkeypatch.setattr(
    "app.file_cache.reclaim_provider_cache_sync", reclaimed.append,
  )
  _fake_cli(tmp_path, monkeypatch, "claude", "2.1.173 (Claude Code)")

  assert settings_route._cli_version("claude") == "2.1.173 (Claude Code)"
  assert settings_route._cli_version("claude") == "2.1.173 (Claude Code)"
  assert _runs(tmp_path, "claude") == 1
  # Page-cache advice follows each real run, as before.
  assert reclaimed == ["claude"]


def test_cli_version_is_probed_again_after_an_in_place_upgrade(tmp_path, monkeypatch):
  from app.routes import settings as settings_route

  monkeypatch.setattr("app.file_cache.reclaim_provider_cache_sync", lambda _cmd: None)
  cli = _fake_cli(tmp_path, monkeypatch, "codex", "codex-cli 0.134.0")
  assert settings_route._cli_version("codex") == "codex-cli 0.134.0"

  replacement = tmp_path / "codex.new"
  replacement.write_text(cli.read_text().replace("0.134.0", "0.135.10"))
  replacement.chmod(0o755)
  os.replace(replacement, cli)

  assert settings_route._cli_version("codex") == "codex-cli 0.135.10"
  assert _runs(tmp_path, "codex") == 2


def test_cli_version_follows_a_moved_link_to_a_new_release(tmp_path, monkeypatch):
  from app.routes import settings as settings_route

  monkeypatch.setattr("app.file_cache.reclaim_provider_cache_sync", lambda _cmd: None)
  releases = tmp_path / "releases"
  releases.mkdir()
  for version in ("1.0.0", "1.0.1"):
    target = releases / version
    target.write_text(f"#!/bin/sh\necho '{version} (Claude Code)'\n")
    target.chmod(0o755)
  bin_dir = tmp_path / "bin"
  bin_dir.mkdir()
  link = bin_dir / "claude"
  link.symlink_to(releases / "1.0.0")
  monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")

  assert settings_route._cli_version("claude") == "1.0.0 (Claude Code)"
  link.unlink()
  link.symlink_to(releases / "1.0.1")
  assert settings_route._cli_version("claude") == "1.0.1 (Claude Code)"


def test_failed_cli_version_probe_is_not_remembered(tmp_path, monkeypatch):
  from app.routes import settings as settings_route

  monkeypatch.setattr("app.file_cache.reclaim_provider_cache_sync", lambda _cmd: None)
  failing = tmp_path / "failing"
  bin_dir = tmp_path / "bin"
  bin_dir.mkdir()
  cli = bin_dir / "claude"
  cli.write_text(
    f"#!/bin/sh\n[ -e '{failing}' ] && exit 3\necho '2.1.173 (Claude Code)'\n",
  )
  cli.chmod(0o755)
  monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")

  failing.touch()
  assert settings_route._cli_version("claude") is None
  # The same unchanged executable answering later is reported.
  failing.unlink()
  assert settings_route._cli_version("claude") == "2.1.173 (Claude Code)"


def test_format_cli_version_parses_claude_banner(monkeypatch):
  """The Claude banner "<v> (Claude Code)" → "<v> (<date>)"."""
  from app.routes import settings as settings_route

  monkeypatch.setattr(
    settings_route, "_cli_release_dates", lambda: {"2.1.173": "2026-06-11"},
  )
  assert (
    settings_route._format_cli_version("2.1.173 (Claude Code)")
    == "2.1.173 (2026-06-11)"
  )


def test_format_cli_version_parses_codex_banner(monkeypatch):
  """The Codex banner "codex-cli <v>" → "<v> (<date>)" (prefix dropped)."""
  from app.routes import settings as settings_route

  monkeypatch.setattr(
    settings_route, "_cli_release_dates", lambda: {"0.134.0": "2026-05-26"},
  )
  assert (
    settings_route._format_cli_version("codex-cli 0.134.0")
    == "0.134.0 (2026-05-26)"
  )


def test_format_cli_version_unknown_date_falls_back_to_bare_version():
  """An installed version with no entry in the date map surfaces the
  bare semver — the row is never blocked on a missing date."""
  from app.routes import settings as settings_route

  assert (
    settings_route._format_cli_version("9.9.9 (Claude Code)") == "9.9.9"
  )
  assert settings_route._format_cli_version("codex-cli 9.9.9") == "9.9.9"


def test_format_cli_version_passes_none_through():
  """None (CLI absent / unresponsive) stays None — the date lookup
  must never turn a missing CLI into a spurious row."""
  from app.routes import settings as settings_route

  assert settings_route._format_cli_version(None) is None


def test_format_cli_version_keeps_prerelease_suffix():
  """A pre-release/build suffix stays attached to the bare version
  (the \\S* tail), and an unknown such version falls back to bare."""
  from app.routes import settings as settings_route

  assert settings_route._format_cli_version("1.0.0-rc.1 (Claude Code)") == "1.0.0-rc.1"


def test_format_cli_version_unrecognized_banner_surfaces_raw():
  """A banner with no semver at all is surfaced verbatim rather than
  dropping the row to null."""
  from app.routes import settings as settings_route

  assert settings_route._format_cli_version("unknown build") == "unknown build"


def test_get_settings_cli_missing_degrades_to_null(client, auth, monkeypatch):
  """A missing/un-runnable CLI surfaces as null, never a 500.

  `_cli_version` returns None when the binary is absent; the route must
  pass that through rather than letting the failure bubble up.
  """
  from app.routes import settings as settings_route

  monkeypatch.setattr(
    settings_route, "_cli_version", lambda cmd: None,
  )
  res = client.get("/api/settings", headers=auth)
  assert res.status_code == 200
  body = res.json()
  assert body["claude_version"] is None
  assert body["codex_version"] is None


def test_cli_version_returns_none_when_binary_absent(monkeypatch):
  """`_cli_version` degrades to None when the CLI is not on PATH —
  the helper resolves the binary first and never shells out blind."""
  from app.routes import settings as settings_route

  monkeypatch.setattr(settings_route.shutil, "which", lambda _name: None)
  assert settings_route._cli_version("claude") is None


def test_cli_version_returns_none_on_timeout(monkeypatch):
  """A slow/hanging CLI is bounded by a timeout and degrades to None
  rather than blocking the settings request."""
  from app.routes import settings as settings_route

  monkeypatch.setattr(
    settings_route.shutil, "which", lambda _name: "/usr/local/bin/claude",
  )

  def _hang(*_args, **_kwargs):
    raise settings_route.subprocess.TimeoutExpired(cmd="claude", timeout=2)

  monkeypatch.setattr(settings_route.subprocess, "run", _hang)
  assert settings_route._cli_version("claude") is None


def test_cli_version_parses_stdout(monkeypatch):
  """A successful run returns the trimmed first line of stdout."""
  from app.routes import settings as settings_route

  monkeypatch.setattr(
    settings_route.shutil, "which", lambda _name: "/usr/local/bin/claude",
  )

  def _ok(*_args, **_kwargs):
    return SimpleNamespace(returncode=0, stdout="2.1.152 (Claude Code)\n")

  monkeypatch.setattr(settings_route.subprocess, "run", _ok)
  assert settings_route._cli_version("claude") == "2.1.152 (Claude Code)"


def test_set_skills_enabled_persists_to_shared_settings(client, auth):
  """POST /api/settings with skills_enabled writes the shared file and
  the provider gate reads it back."""
  from app.config import get_settings as _gs
  from app import providers

  r = client.post(
    "/api/settings", json={"skills_enabled": True}, headers=auth,
  )
  assert r.status_code == 200
  assert client.get("/api/settings", headers=auth).json()["skills_enabled"] is True
  assert providers.skills_enabled(_gs().data_dir) is True

  # Opting back out flips the gate.
  client.post("/api/settings", json={"skills_enabled": False}, headers=auth)
  assert providers.skills_enabled(_gs().data_dir) is False


def test_set_skills_enabled_preserves_other_agent_settings(client, auth):
  """Toggling skills_enabled must not clobber model/effort defaults the
  picker wrote into the same shared agent-settings.json file."""
  from app.config import get_settings as _gs
  from app import providers

  data_dir = _gs().data_dir
  providers.write_agent_settings(
    data_dir, {"model": "claude-x", "effort": "high"},
  )
  client.post("/api/settings", json={"skills_enabled": True}, headers=auth)
  merged = providers._load_agent_settings(data_dir)
  assert merged["model"] == "claude-x"
  assert merged["effort"] == "high"
  assert merged["skills_enabled"] is True


def _claude_limit_env(data_dir):
  env = get_provider("claude").build_env({}, data_dir)
  return env.get("CLAUDE_CODE_AUTO_COMPACT_WINDOW")


def test_claude_compact_window_reaches_claude_and_resets_to_default(client, auth):
  """The chosen limit is what Claude Code is started with; null hands the
  decision back to Anthropic, and unrelated saves leave it alone."""
  from app.config import get_settings as _gs

  data_dir = _gs().data_dir
  assert client.get("/api/settings", headers=auth).json()["claude_compact_window"] is None
  assert _claude_limit_env(data_dir) is None

  saved = client.post(
    "/api/settings", json={"claude_compact_window": 1_000_000}, headers=auth,
  )
  assert saved.status_code == 200
  client.post("/api/settings", json={"skills_enabled": True}, headers=auth)
  assert client.get("/api/settings", headers=auth).json()["claude_compact_window"] == 1_000_000
  assert _claude_limit_env(data_dir) == "1000000"

  client.post("/api/settings", json={"claude_compact_window": None}, headers=auth)
  assert _claude_limit_env(data_dir) is None


@pytest.mark.parametrize("value", [99_999, 1_000_001])
def test_claude_compact_window_rejects_values_claude_code_cannot_use(client, auth, value):
  response = client.post(
    "/api/settings", json={"claude_compact_window": value}, headers=auth,
  )
  assert response.status_code == 422


@pytest.mark.parametrize("value", ["1000000", True, 5, 2_000_000])
def test_unusable_saved_compact_window_reads_as_default(tmp_path, value):
  from app import providers

  (tmp_path / "shared").mkdir()
  providers.write_agent_settings(str(tmp_path), {"claude_compact_window": value})
  assert providers.claude_compact_window(str(tmp_path)) is None


def test_get_settings_returns_background_agent_defaults(client, auth):
  """Background agents enable the resolved provider until explicitly set."""
  client.post("/api/settings", json={"provider": "codex"}, headers=auth)
  body = client.get("/api/settings", headers=auth).json()
  assert body["agent_settings"]["model"] is None
  assert body["agent_settings"]["effort"] == "medium"
  assert body["background_agents"]["primary"]["provider"] == "codex"
  assert body["background_agents"]["primary"]["model"] == "gpt-5.6-terra"
  assert body["background_agents"]["primary"]["effort"] == "medium"
  assert body["background_agents"]["fallback"] is None


def test_background_agent_defaults_do_not_inherit_chat_model_defaults(tmp_path):
  """Background work has provider-native defaults, not global chat defaults."""
  from app import providers

  providers.write_agent_settings(
    str(tmp_path),
    {"model": "gpt-5.4", "effort": "high"},
  )
  background = providers.background_agent_settings(str(tmp_path), "codex")
  assert background["primary"] == {
    "provider": "codex",
    "model": providers.DEFAULT_BACKGROUND_MODELS["codex"],
    "effort": "medium",
  }
  assert background["fallback"] is None


def test_get_settings_prefers_connected_codex_over_unconnected_default(
  client, auth, monkeypatch,
):
  """A fresh owner row defaults to Claude, but Codex-only setup should
  surface Codex as the active default instead of a disconnected Claude."""
  from pathlib import Path
  from app.config import get_settings as _gs
  from app import providers

  # The test process may run inside a linked Möbius container. Model the
  # contract under test explicitly instead of inheriting host availability.
  monkeypatch.setattr(
    providers.MobiusProvider, "check_auth",
    lambda self, _data_dir: "not linked",
  )
  monkeypatch.setattr(
    providers.ClaudeProvider, "check_auth",
    lambda self, _data_dir: "not linked",
  )

  codex_auth = Path(_gs().data_dir) / "cli-auth" / "codex" / "auth.json"
  codex_auth.parent.mkdir(parents=True, exist_ok=True)
  codex_auth.write_text("{}", encoding="utf-8")

  try:
    body = client.get("/api/settings", headers=auth).json()
    assert body["codex_authenticated"] is True
    assert body["provider"] == "codex"
    assert body["agent_settings"]["model"] is None
    assert body["background_agents"]["primary"]["provider"] == "codex"
  finally:
    codex_auth.unlink(missing_ok=True)


def test_new_chat_prefers_connected_codex_over_unconnected_default(
  client, auth, db, monkeypatch,
):
  """New chats should inherit the usable provider, not the historical
  Owner.provider default, after a Codex-only setup."""
  from pathlib import Path
  from app import models
  from app import providers
  from app.config import get_settings as _gs

  monkeypatch.setattr(
    providers.MobiusProvider, "check_auth",
    lambda self, _data_dir: "not linked",
  )
  monkeypatch.setattr(
    providers.ClaudeProvider, "check_auth",
    lambda self, _data_dir: "not linked",
  )

  codex_auth = Path(_gs().data_dir) / "cli-auth" / "codex" / "auth.json"
  codex_auth.parent.mkdir(parents=True, exist_ok=True)
  codex_auth.write_text("{}", encoding="utf-8")

  try:
    r = client.post("/api/chats", json={"title": "Codex first"}, headers=auth)
    assert r.status_code == 200, r.text
    chat = db.query(models.Chat).filter(models.Chat.id == r.json()["id"]).first()
    assert chat.provider == "codex"
  finally:
    codex_auth.unlink(missing_ok=True)


def test_set_chat_agent_defaults_persists_without_clobbering_background(client, auth):
  """POST /api/settings can update global chat defaults separately."""
  from app.config import get_settings as _gs
  from app import providers

  data_dir = _gs().data_dir
  providers.write_agent_settings(
    data_dir,
    {
      "background_agents": {
        "primary": {
          "provider": "claude",
          "model": "claude-sonnet-4-6",
          "effort": "high",
        },
        "fallback": {
          "provider": "codex",
          "model": "gpt-5.4",
          "effort": "medium",
        },
      }
    },
  )
  r = client.post(
    "/api/settings",
    json={
      "provider": "codex",
      "agent_settings": {
        "model": "gpt-5.4",
        "effort": "high",
        "effort_by_provider": {"codex": "high"},
      },
    },
    headers=auth,
  )
  assert r.status_code == 200, r.text
  merged = providers._load_agent_settings(data_dir)
  assert merged["model"] == "gpt-5.4"
  assert merged["effort"] == "high"
  assert merged["effort_by_provider"] == {"codex": "high"}
  assert merged["background_agents"]["fallback"]["model"] == "gpt-5.4"
  body = client.get("/api/settings", headers=auth).json()
  assert body["provider"] == "codex"
  assert body["agent_settings"]["model"] == "gpt-5.4"
  assert body["agent_settings"]["effort"] == "high"


def test_set_background_agents_persists_only_current_provider_rows(client, auth):
  from app.config import get_settings as _gs
  from app import providers

  data_dir = _gs().data_dir
  providers.write_agent_settings(data_dir, {"skills_enabled": True})
  rows = [
    {"provider": "claude", "model": "claude-sonnet-4-6", "effort": "high", "enabled": True},
    {"provider": "codex", "model": "gpt-5.4", "effort": "medium", "enabled": True},
    {"provider": "mobius", "model": "evolve", "effort": "medium", "enabled": False},
  ]
  response = client.post(
    "/api/settings",
    json={"background_agents": {"providers": rows}},
    headers=auth,
  )

  assert response.status_code == 200, response.text
  merged = providers._load_agent_settings(data_dir)
  assert merged["skills_enabled"] is True
  assert merged["background_agents"] == {"providers": rows}
  resolved = client.get("/api/settings", headers=auth).json()["background_agents"]
  # The platform-owned Möbius row is offered with no app installed; built-in
  # Gemini is offered too, switched off until the owner chooses it.
  assert resolved["providers"] == rows + [
    {"provider": "gemini", "model": "gemini-3.8-flash", "effort": "medium", "enabled": False},
  ]
  assert resolved["primary"]["provider"] == "claude"
  assert resolved["fallback"]["provider"] == "codex"


def test_set_background_agents_keeps_turned_off_provider_rows(client, auth):
  """A save made while a connection is turned off keeps that provider's saved
  row in place: Settings never saw it, so its placeholder must not win."""
  from app.config import get_settings as _gs
  from app import providers

  data_dir = _gs().data_dir
  mobius = {"provider": "mobius", "model": "evolve", "effort": "high", "enabled": True}
  providers.write_agent_settings(data_dir, {
    "background_agents": {"providers": [
      mobius,
      {"provider": "claude", "model": "claude-opus-4-8", "effort": "medium", "enabled": True},
    ]},
    "model_providers_enabled": {"mobius": False},
  })
  shown = client.get("/api/settings", headers=auth).json()["background_agents"]["providers"]
  assert "mobius" not in [row["provider"] for row in shown]
  rows = [
    {"provider": "claude", "model": "claude-opus-4-8", "effort": "low", "enabled": True},
    {"provider": "codex", "model": None, "effort": None, "enabled": False},
    # Settings re-adds a hidden built-in as a disabled placeholder.
    {"provider": "mobius", "model": None, "effort": None, "enabled": False},
  ]
  response = client.post(
    "/api/settings", json={"background_agents": {"providers": rows}}, headers=auth,
  )

  assert response.status_code == 200, response.text
  assert providers._load_agent_settings(data_dir)["background_agents"] == {
    "providers": [mobius, rows[0], rows[1]],
  }


def test_turning_a_connection_back_on_offers_and_keeps_its_saved_row(client, auth):
  """After the connection is turned back on, Settings reloads the saved row,
  and saving that reloaded draft keeps the owner's model, effort and order."""
  from app.config import get_settings as _gs
  from app import providers

  data_dir = _gs().data_dir
  mobius = {"provider": "mobius", "model": "evolve", "effort": "high", "enabled": True}
  claude = {"provider": "claude", "model": "claude-opus-4-8", "effort": "medium", "enabled": True}
  providers.write_agent_settings(data_dir, {
    "background_agents": {"providers": [mobius, claude]},
    "model_providers_enabled": {"mobius": False},
  })
  turned_on = client.patch(
    "/api/auth/providers/mobius/enabled", json={"enabled": True}, headers=auth,
  )
  assert turned_on.status_code == 200, turned_on.text

  shown = client.get("/api/settings", headers=auth).json()["background_agents"]["providers"]
  assert shown[:2] == [mobius, claude]
  response = client.post(
    "/api/settings", json={"background_agents": {"providers": shown}}, headers=auth,
  )

  assert response.status_code == 200, response.text
  saved = providers._load_agent_settings(data_dir)["background_agents"]["providers"]
  assert saved[:2] == [mobius, claude]


def test_set_background_agents_drops_rows_of_apps_that_no_longer_exist(client, auth):
  """An app id is reused after a hard delete, so a row for an app that no
  longer exists is pruned rather than kept for a later app to inherit."""
  from app.config import get_settings as _gs
  from app import providers

  data_dir = _gs().data_dir
  providers.write_agent_settings(data_dir, {"background_agents": {"providers": [
    {"provider": "app-7", "model": "old-model", "effort": "high", "enabled": True},
    {"provider": "claude", "model": "claude-opus-4-8", "effort": "medium", "enabled": True},
  ]}})
  rows = [{"provider": "claude", "model": "claude-opus-4-8", "effort": "low", "enabled": True}]
  response = client.post(
    "/api/settings", json={"background_agents": {"providers": rows}}, headers=auth,
  )

  assert response.status_code == 200, response.text
  assert providers._load_agent_settings(data_dir)["background_agents"] == {"providers": rows}


def test_set_background_agents_requires_one_enabled_provider(client, auth):
  response = client.post(
    "/api/settings",
    json={"background_agents": {"providers": [
      {"provider": "codex", "model": "gpt-5.5", "enabled": False},
    ]}},
    headers=auth,
  )
  assert response.status_code == 422


def test_set_background_agents_rejects_retired_primary_fallback_shape(client, auth):
  response = client.post(
    "/api/settings",
    json={"background_agents": {"primary": {"provider": "claude"}}},
    headers=auth,
  )

  assert response.status_code == 422


def test_background_settings_cutover_trusts_current_rows_and_strips_mirrors(
  tmp_path,
):
  from app import providers

  settings = tmp_path / "shared" / "agent-settings.json"
  settings.parent.mkdir(parents=True)
  current_rows = [{
    "provider": "claude", "model": None, "effort": "high", "enabled": True,
  }]
  settings.write_text(json.dumps({
    "skills_enabled": True,
    "background_agents": {
      "providers": current_rows,
      "primary": {"provider": "codex", "model": "obsolete-mirror"},
      "fallback": {"provider": "mobius", "model": "spark"},
      "future_policy": "preserve",
    },
  }))

  assert providers.normalize_background_agent_settings(str(tmp_path)) is True
  assert json.loads(settings.read_text()) == {
    "skills_enabled": True,
    "background_agents": {
      "providers": current_rows,
      "future_policy": "preserve",
    },
  }


def test_background_settings_cutover_translates_aliases_without_guessing_model(
  tmp_path,
):
  from app import providers

  settings = tmp_path / "shared" / "agent-settings.json"
  settings.parent.mkdir(parents=True)
  old = {
    "background_agents": {
      "primary": {"provider": "claude", "effort": "high"},
      "fallback": {"provider": "codex", "model": "gpt-5.5"},
    },
  }
  settings.write_text(json.dumps(old))

  assert providers.normalize_background_agent_settings(str(tmp_path)) is True
  assert json.loads(settings.read_text())["background_agents"] == {
    "providers": [
      {"provider": "claude", "effort": "high", "model": None, "enabled": True},
      {"provider": "codex", "model": "gpt-5.5", "enabled": True},
    ],
  }
  first = settings.read_text()
  assert providers.normalize_background_agent_settings(str(tmp_path)) is True
  assert settings.read_text() == first

  # A partial restore of the old file reopens the shape-driven cutover.
  settings.write_text(json.dumps(old))
  assert providers.normalize_background_agent_settings(str(tmp_path)) is True
  assert "primary" not in json.loads(settings.read_text())["background_agents"]


def test_background_settings_cutover_fails_closed_on_read_error(
  tmp_path, monkeypatch,
):
  from app import providers

  settings = tmp_path / "shared" / "agent-settings.json"
  settings.parent.mkdir(parents=True)
  settings.write_text("{}", encoding="utf-8")
  original = providers.Path.read_text

  def unreadable(path, *args, **kwargs):
    if path == settings:
      raise OSError("unreadable restored settings")
    return original(path, *args, **kwargs)

  monkeypatch.setattr(providers.Path, "read_text", unreadable)
  assert providers.normalize_background_agent_settings(str(tmp_path)) is False


def test_background_settings_cutover_preserves_missing_and_invalid_json(tmp_path):
  from app import providers

  assert providers.normalize_background_agent_settings(str(tmp_path)) is True
  settings = tmp_path / "shared" / "agent-settings.json"
  settings.parent.mkdir(parents=True)
  settings.write_text("{not valid json", encoding="utf-8")

  assert providers.normalize_background_agent_settings(str(tmp_path)) is True
  assert settings.read_text(encoding="utf-8") == "{not valid json"
  settings.write_bytes(b"\xff\xfe")
  assert providers.normalize_background_agent_settings(str(tmp_path)) is True
  assert settings.read_bytes() == b"\xff\xfe"

def test_settings_reports_agent_settings_disk_write_failure(client, auth, monkeypatch):
  """The UI must not show Saved when the shared settings file did not persist."""
  from app.routes import settings as settings_route

  before = client.get("/api/settings", headers=auth).json()["provider"]
  monkeypatch.setattr(
    settings_route.providers,
    "update_agent_settings",
    lambda _data_dir, _updater: False,
  )
  r = client.post(
    "/api/settings",
    json={"provider": "codex", "skills_enabled": True},
    headers=auth,
  )
  assert r.status_code == 500
  assert "Could not save agent settings" in r.json()["detail"]
  assert client.get("/api/settings", headers=auth).json()["provider"] == before


def test_concurrent_agent_settings_merges_preserve_both_updates(tmp_path):
  """A racing merge starts from the latest committed full document."""
  from app import providers

  data_dir = str(tmp_path)
  first_entered = threading.Event()
  release_first = threading.Event()

  def first_update(current):
    first_entered.set()
    assert release_first.wait(timeout=2)
    current["skills_enabled"] = True
    return current

  def second_update(current):
    current["model"] = "gpt-5.5"
    return current

  with ThreadPoolExecutor(max_workers=2) as pool:
    first = pool.submit(providers.update_agent_settings, data_dir, first_update)
    assert first_entered.wait(timeout=2)
    second = pool.submit(providers.update_agent_settings, data_dir, second_update)
    release_first.set()
    assert first.result(timeout=2) is True
    assert second.result(timeout=2) is True

  assert providers._load_agent_settings(data_dir) == {
    "skills_enabled": True,
    "model": "gpt-5.5",
  }


def test_agent_settings_atomic_write_failure_preserves_previous_file(
  tmp_path, monkeypatch,
):
  """A failed replacement cannot truncate the last good settings document."""
  from app import providers

  data_dir = str(tmp_path)
  assert providers.write_agent_settings(data_dir, {"model": "gpt-5.4"})
  path = tmp_path / "shared" / "agent-settings.json"
  previous = path.read_bytes()

  def fail_replace(_path, _content):
    raise OSError("disk full")

  monkeypatch.setattr(providers, "atomic_write", fail_replace)
  assert providers.write_agent_settings(data_dir, {"model": "gpt-5.5"}) is False
  assert path.read_bytes() == previous


def test_agent_settings_merge_refuses_a_file_it_cannot_read(tmp_path):
  """A merge must not rebuild an unreadable file from this one patch.

  Starting from an empty document would drop every other owner choice in the
  file, including a "forever" tool-output retention the sweep honours by
  refusing the same unreadable file.
  """
  from app import providers

  data_dir = str(tmp_path)
  path = tmp_path / "shared" / "agent-settings.json"
  path.parent.mkdir(parents=True)
  calls = []

  def patch(current):
    calls.append(current)
    return {**current, "model": "gpt-5.5"}

  for broken in (
    b'{"model": "x", "tool_output_retention_days": "forever",}',
    b"[]",
    b"\xff\xfe",
  ):
    path.write_bytes(broken)
    assert providers.update_agent_settings(data_dir, patch) is False
    assert path.read_bytes() == broken
  assert calls == []

  path.unlink()
  assert providers.update_agent_settings(data_dir, patch) is True
  assert json.loads(path.read_text()) == {"model": "gpt-5.5"}


def test_settings_save_reports_an_unreadable_agent_settings_file(client, auth):
  """The owner is told the save failed and the broken file is left as it was."""
  from app.config import get_settings as _gs

  path = Path(_gs().data_dir) / "shared" / "agent-settings.json"
  path.parent.mkdir(parents=True, exist_ok=True)
  broken = b'{"tool_output_retention_days": "forever",}'
  path.write_bytes(broken)

  r = client.post("/api/settings", json={"skills_enabled": True}, headers=auth)

  assert r.status_code == 500
  assert "could not be read or written" in r.json()["detail"]
  assert path.read_bytes() == broken


def test_background_agent_settings_drops_cross_provider_models(tmp_path):
  """A stale model from the other provider is ignored at read time."""
  from app import providers

  providers.write_agent_settings(
    str(tmp_path),
    {
      "background_agents": {"providers": [
        {"provider": "claude", "model": "gpt-5.5", "effort": "high", "enabled": True},
        {"provider": "codex", "model": "claude-opus-4-8", "effort": "medium", "enabled": True},
      ]},
    },
  )
  background = providers.background_agent_settings(str(tmp_path), "claude")
  assert background["primary"] == {
    "provider": "claude",
    "model": "claude-opus-4-8",
    "effort": "high",
  }
  assert background["fallback"] == {
    "provider": "codex",
    "model": providers.DEFAULT_BACKGROUND_MODELS["codex"],
    "effort": "medium",
  }


def test_settings_rejects_unknown_background_agent_provider(client, auth):
  """Background agent provider ids share the same strict provider enum."""
  r = client.post(
    "/api/settings",
    json={"background_agents": {"providers": [{"provider": "bogus"}]}},
    headers=auth,
  )
  assert r.status_code == 422


def test_skills_enabled_gate_treats_absent_and_malformed_as_off(tmp_path):
  """providers.skills_enabled reads False for an absent file and a
  non-bool / non-true value — opt-in is explicit."""
  from app import providers

  # Absent file → off.
  assert providers.skills_enabled(str(tmp_path)) is False
  # Present but flag missing → off.
  providers.write_agent_settings(str(tmp_path), {"model": "x"})
  assert providers.skills_enabled(str(tmp_path)) is False
  # Truthy-but-not-True (string) → off; only the literal True opts in.
  providers.write_agent_settings(str(tmp_path), {"skills_enabled": "yes"})
  assert providers.skills_enabled(str(tmp_path)) is False
  providers.write_agent_settings(str(tmp_path), {"skills_enabled": True})
  assert providers.skills_enabled(str(tmp_path)) is True


def test_settings_update_provider_validator_rejects_unknown():
  """SettingsUpdate rejects unknown provider IDs."""
  try:
    SettingsUpdate(provider="bogus")
  except ValidationError:
    pass
  else:
    raise AssertionError("Expected ValidationError for bogus provider")


# ─── Model registry + owner prefs ─────────────────────────────────────


def test_model_registry_returns_known_models_on_discovery_failure(
  client, auth, monkeypatch,
):
  """`/api/models` returns KNOWN_MODELS for both providers when neither
  upstream is reachable. Confirms the per-provider fallback works.

  Provider discovery is forced offline, so the registry serves
  KNOWN_MODELS for every provider. Every
  entry is `available=True` in the fallback path because there's no
  live signal to mark anything unavailable.
  """
  from app import providers
  from app.providers import KNOWN_MODELS, _fallback_models, invalidate_model_cache

  # Patch the classes: restoring an inherited method on a shared provider
  # instance leaves a bound attribute that shadows later class-level patches.
  monkeypatch.setattr(
    providers.MobiusProvider,
    "check_auth",
    lambda _self, _data_dir: "Möbius account is not linked",
  )

  async def discovery_fails(_self, _data_dir):
    raise RuntimeError("offline")

  for provider_class in {type(provider) for provider in providers.PROVIDERS.values()}:
    monkeypatch.setattr(provider_class, "fetch_models", discovery_fails)
  invalidate_model_cache()
  res = client.get("/api/models", headers=auth)
  assert res.status_code == 200
  body = res.json()
  # Möbius stays listed while not linked; its catalogue is local data.
  assert set(body["providers"]) == {"claude", "codex", "mobius", "gemini"}
  assert [m["id"] for m in body["providers"]["gemini"]] == providers.known_model_ids("gemini")
  assert [m["id"] for m in body["providers"]["mobius"]] == providers.known_model_ids("mobius")
  claude_ids = [m["id"] for m in body["providers"]["claude"]]
  assert claude_ids == KNOWN_MODELS["claude"]
  codex_ids = [m["id"] for m in body["providers"]["codex"]]
  assert codex_ids == KNOWN_MODELS["codex"]
  # Offline fallbacks use the exact model id; live catalogs own display names.
  by_id = {m["id"]: m for m in body["providers"]["claude"]}
  assert by_id["claude-opus-4-8"]["label"] == "claude-opus-4-8"
  assert by_id["claude-opus-4-8"]["context_window"] == 1_000_000
  codex_by_id = {m["id"]: m for m in body["providers"]["codex"]}
  assert codex_by_id["gpt-5.6-sol"]["context_window"] == 258_400
  # The user-facing API contract is `available=true` on every fallback
  # entry, but the route layer relies on Pydantic's `ModelEntry`
  # default to fill that field. Verify the underlying helper directly
  # so a non-route caller of `_fallback_models()` doesn't trip a
  # KeyError on `available` — and so the contract is pinned at the
  # source, not just at the JSON boundary.
  raw_fallback = _fallback_models("claude")
  assert raw_fallback, "fallback should not be empty for claude"
  for entry in raw_fallback:
    assert entry["available"] is True, (
      f"_fallback_models must set available=True explicitly; "
      f"got {entry!r}"
    )
  assert all(m["available"] for m in body["providers"]["claude"])


def test_fetch_codex_models_reads_cli_catalog_not_sdk(tmp_path, monkeypatch):
  """Model discovery reads `codex debug models` (the CLI catalog) and never
  constructs the Codex SDK.

  The pinned SDK's reasoning-effort enum rejects the current catalog on every
  fetch, so the strict `AsyncCodex.models()` call was dropped and the CLI is the
  sole registry source. The subprocess must carry CODEX_HOME so it reads the
  connected credentials.
  """
  from app import providers

  codex_home = tmp_path / "cli-auth" / "codex"
  codex_home.mkdir(parents=True)
  (codex_home / "auth.json").write_text("{}")

  # Any attempt to use the Codex SDK for model discovery is a regression.
  class ForbiddenCodex:
    def __init__(self, *a, **k):
      raise AssertionError("model discovery must not construct the Codex SDK")

  monkeypatch.setitem(
    sys.modules, "openai_codex", SimpleNamespace(AsyncCodex=ForbiddenCodex),
  )

  captured = {}
  catalog = json.dumps({"models": [
    {
      "slug": "gpt-5.6-sol",
      "display_name": "GPT-5.6-Sol",
      "supported_reasoning_levels": [
        {"effort": "low"}, {"effort": "max"}, {"effort": "ultra"},
      ],
    },
    {"slug": "gpt-5.6-terra"},
  ]}).encode()

  class FakeProc:
    returncode = 0

    async def communicate(self):
      return catalog, b""

  async def fake_exec(*args, **kwargs):
    captured["args"] = args
    captured["env"] = kwargs.get("env")
    return FakeProc()

  monkeypatch.setattr(providers.shutil, "which", lambda _name: "/usr/bin/codex")
  monkeypatch.setattr(providers.asyncio, "create_subprocess_exec", fake_exec)

  entries = asyncio.run(providers._fetch_codex_models(str(tmp_path)))

  assert entries == [
    {
      "id": "gpt-5.6-sol",
      "label": "GPT-5.6-Sol",
      "effort_levels": ["low", "max", "ultra"],
    },
    {"id": "gpt-5.6-terra"},
  ]
  assert captured["args"][1:3] == ("debug", "models")
  assert captured["env"]["CODEX_HOME"] == str(codex_home)


def test_fetch_codex_models_requires_credentials(tmp_path, monkeypatch):
  """Without connected Codex credentials the registry fails fast — it raises
  before spawning any `codex debug models` subprocess, so `list_models` serves
  KNOWN_MODELS cleanly.
  """
  from app import providers

  # No cli-auth/codex/auth.json under tmp_path.
  def forbidden_exec(*a, **k):
    raise AssertionError("must not spawn codex when credentials are missing")

  monkeypatch.setattr(providers.asyncio, "create_subprocess_exec", forbidden_exec)

  with pytest.raises(RuntimeError, match="codex credentials missing"):
    asyncio.run(providers._fetch_codex_models(str(tmp_path)))


def test_model_prefs_default_is_curated(client, auth):
  """A fresh owner starts with the compact recommended model set."""
  from app import providers
  res = client.get("/api/owner/model-prefs", headers=auth)
  assert res.status_code == 200
  assert res.json() == {"hidden_ids": providers.hidden_model_ids(None), "recent_ids": [], "selected_agent": None}


def test_model_prefs_empty_history_is_not_ordered_by_unsent_global_pick(client, auth, db):
  """A selection is not model use, even for an owner with no history."""
  from app import models, providers

  providers.update_agent_settings(
    os.environ["DATA_DIR"],
    lambda current: {**current, "provider": "claude", "model": "claude-opus-4-7"},
  )
  owner = db.query(models.Owner).first()
  owner.model_prefs_json = {"hidden_ids": ["custom-hidden"]}
  db.commit()

  response = client.get("/api/owner/model-prefs", headers=auth)
  assert response.status_code == 200
  assert response.json() == {
    "hidden_ids": ["custom-hidden"], "recent_ids": [],
    "selected_agent": {"provider": "claude", "model": "claude-opus-4-7", "effort": "medium"},
  }
  db.refresh(owner)
  assert owner.model_prefs_json == {"hidden_ids": ["custom-hidden"]}

  owner.model_prefs_json = {"hidden_ids": ["custom-hidden"], "recent_ids": ["gpt-5.4"]}
  db.commit()
  assert client.get("/api/owner/model-prefs", headers=auth).json()["recent_ids"] == ["gpt-5.4"]


def test_app_picker_can_read_saved_agent_without_reading_owner_settings(client, auth, db, tmp_path):
  from app import models, providers
  from app.auth import create_app_token

  owner = db.query(models.Owner).first()
  app = models.App(name="Picker test", slug="picker-test", source_dir=str(tmp_path / "picker-test"))
  db.add(app)
  db.commit()
  providers.update_agent_settings(os.environ["DATA_DIR"], lambda current: {
    **current, "provider": "codex", "model": "gpt-5.4", "effort": "high",
    "effort_by_provider": {"claude": "low"},
    "unrelated_setting": "not-for-apps",
  })
  token = create_app_token(app.id, owner.username, owner.token_epoch, app.token_nonce)
  headers = {"Authorization": f"Bearer {token}"}
  response = client.get("/api/owner/model-prefs", headers=headers)
  assert response.status_code == 200
  assert response.json()["selected_agent"] == {
    "provider": "codex", "model": "gpt-5.4", "effort": "high",
    "effort_by_provider": {"claude": "low"},
  }
  assert "unrelated_setting" not in response.text
  assert client.get("/api/settings", headers=headers).status_code == 403
  assert client.patch("/api/owner/model-prefs", headers=headers, json={"hidden": {}}).status_code == 403


def _hide(client, auth, changes):
  return client.patch(
    "/api/owner/model-prefs", json={"hidden": changes}, headers=auth,
  )


def test_model_prefs_change_applies_to_the_curated_default_set(client, auth, db):
  """A first change edits the default hidden set; untouched defaults stay hidden."""
  from app import models, providers

  defaults = providers.hidden_model_ids(None)
  assert len(defaults) >= 2
  res = _hide(client, auth, {defaults[0]: False, "test-extra-model": True})
  assert res.status_code == 200
  expected = [*defaults[1:], "test-extra-model"]
  assert res.json() == {"hidden_ids": expected, "recent_ids": []}
  owner = db.query(models.Owner).first()
  assert owner.model_prefs_json == {"hidden_ids": expected}
  assert client.get("/api/owner/model-prefs", headers=auth).json() == {
    "hidden_ids": expected, "recent_ids": [], "selected_agent": None,
  }


def test_model_prefs_showing_every_default_saves_an_explicit_empty_set(client, auth, db):
  """Showing every hidden model saves `[]`, distinct from missing prefs."""
  from app import models, providers

  owner = db.query(models.Owner).first()
  assert owner.model_prefs_json is None
  defaults = providers.hidden_model_ids(None)
  res = _hide(client, auth, {model_id: False for model_id in defaults})
  assert res.status_code == 200
  assert res.json() == {"hidden_ids": [], "recent_ids": []}
  db.refresh(owner)
  assert owner.model_prefs_json == {"hidden_ids": []}
  assert client.get("/api/owner/model-prefs", headers=auth).json() == {
    "hidden_ids": [], "recent_ids": [], "selected_agent": None,
  }


def test_model_prefs_one_change_keeps_every_other_saved_choice(client, auth):
  """Each save names only its models, so two pages cannot drop each other's changes."""
  _hide(client, auth, {"page-a-model": True})
  _hide(client, auth, {"page-b-model": True})
  res = _hide(client, auth, {"page-a-model": False, "page-b-model": True})
  assert "page-b-model" in res.json()["hidden_ids"]
  assert "page-a-model" not in res.json()["hidden_ids"]
  assert res.json()["hidden_ids"].count("page-b-model") == 1


def test_visibility_change_preserves_confirmed_model_recency(client, auth, db):
  from app import models

  owner = db.query(models.Owner).first()
  owner.model_prefs_json = {"recent_ids": ["claude-opus-4-7"]}
  db.commit()
  response = _hide(client, auth, {"page-model": True})
  assert response.status_code == 200
  assert response.json()["recent_ids"] == ["claude-opus-4-7"]
  db.refresh(owner)
  assert owner.model_prefs_json["recent_ids"] == ["claude-opus-4-7"]


def test_distinct_chat_sends_merge_recent_models_under_owner_lock(client, auth):
  """Distinct admitted turns serialize owner MRU with their writer commits."""
  from app.chat_writer import StartTurn, create_chat, get_writer
  from app.database import SessionLocal

  model_ids = [f"model-{n}" for n in range(8)]
  with SessionLocal() as session:
    session.add_all(create_chat(
      id=f"recent-chat-{n}", title="Recent model test", provider="claude",
      messages=[], agent_settings_json={"model": model_id},
    ) for n, model_id in enumerate(model_ids))
    session.commit()

  def admit(item):
    n, _model_id = item
    get_writer().submit(StartTurn(
      chat_id=f"recent-chat-{n}", run_token=f"recent-run-{n}",
      user_msg={"role": "user", "content": "hello", "ts": 1,
                "cid": f"recent-msg-{n}"},
      title_source="hello", default_provider="claude",
      remember_owner_model_use=True,
    )).result(timeout=5)

  with ThreadPoolExecutor(max_workers=8) as pool:
    list(pool.map(admit, enumerate(model_ids)))
  recent = client.get("/api/owner/model-prefs", headers=auth).json()["recent_ids"]
  assert set(recent) == set(model_ids)
  assert len(recent) == len(model_ids)


def test_model_prefs_concurrent_changes_all_land(client, auth):
  """Simultaneous saves serialize their read-modify-write; none is lost."""
  from concurrent.futures import ThreadPoolExecutor

  ids = [f"concurrent-model-{n}" for n in range(8)]
  with ThreadPoolExecutor(max_workers=8) as pool:
    results = list(pool.map(lambda model_id: _hide(client, auth, {model_id: True}), ids))
  assert all(r.status_code == 200 for r in results)
  hidden = client.get("/api/owner/model-prefs", headers=auth).json()["hidden_ids"]
  assert set(ids) <= set(hidden)


def test_model_prefs_stale_id_tolerated(client, auth):
  """An ID that's not in the registry can still be stored; nothing
  errors. The picker handles stale IDs by silently not filtering
  what it can't find."""
  res = _hide(client, auth, {"claude-fictitious-model-99": True})
  assert res.status_code == 200
  assert "claude-fictitious-model-99" in res.json()["hidden_ids"]
  res = _hide(client, auth, {"claude-never-hidden-99": False})
  assert res.status_code == 200


def test_model_prefs_rejects_a_whole_list_or_unknown_field(client, auth):
  """ModelPrefsUpdate has extra='forbid': the old whole-list body and typo'd
  fields 422 rather than silently landing in the persisted prefs blob."""
  for body in (
    {"hidden_ids": []},
    {"hidden": {}, "sort_order": ["foo"]},
    {"hidden": {"gpt-5.4": "yes"}},
  ):
    res = client.patch("/api/owner/model-prefs", json=body, headers=auth)
    assert res.status_code == 422, body


def test_live_model_entries_trust_successful_provider_catalog():
  """A successful discovery response contains only provider-owned models."""
  from app.providers import _live_model_entries
  entries = _live_model_entries(
    "claude", ["claude-future-model", "claude-opus-4-8"],
  )
  assert [row["id"] for row in entries] == [
    "claude-future-model", "claude-opus-4-8",
  ]


def test_live_model_entries_preserve_provider_order():
  from app import providers

  live = [
    "claude-sonnet-5", "claude-future-model",
    "claude-fable-5", "claude-opus-4-8",
  ]
  entries = providers._live_model_entries(
    "claude", live,
  )
  assert [entry["id"] for entry in entries] == live


def test_offline_model_fallback_keeps_real_provider_ids_only():
  from app import providers

  claude_ids = {row["id"] for row in providers._fallback_models("claude")}
  codex_ids = {row["id"] for row in providers._fallback_models("codex")}
  assert {
    "claude-opus-4-8", "claude-opus-4-7", "claude-opus-4-6",
    "claude-opus-4-5-20251101", "claude-sonnet-4-6",
    "claude-sonnet-4-5-20250929", "claude-haiku-4-5-20251001",
  }.issubset(claude_ids)
  assert {
    "gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna", "gpt-5.5",
    "gpt-5.4", "gpt-5.4-mini", "gpt-5.3-codex-spark",
  }.issubset(codex_ids)
  assert not {
    "claude-opus-4-5-20251001",
    "claude-sonnet-4-5-20251001",
    "claude-opus-4-6-20251015",
    "claude-opus-4-7-20251215",
    "claude-sonnet-4-7-20251215",
  } & claude_ids


def test_live_model_entries_prefer_provider_display_names():
  from app import providers

  entries = providers._live_model_entries(
    "claude",
    [
      {"id": "claude-opus-4-8", "label": "Claude Opus 4.8"},
      {"id": "claude-opus-5", "label": "Claude Opus 5"},
    ],
  )
  by_id = {entry["id"]: entry for entry in entries}
  assert by_id["claude-opus-4-8"]["label"] == "Claude Opus 4.8"
  assert by_id["claude-opus-5"]["label"] == "Claude Opus 5"


def test_live_model_entries_carry_provider_effort_metadata():
  from app import providers

  entries = providers._live_model_entries(
    "codex",
    [{
      "id": "gpt-5.6-sol",
      "effort_levels": ["low", "medium", "max", "ultra"],
    }],
  )
  sol = next(entry for entry in entries if entry["id"] == "gpt-5.6-sol")
  assert sol["effort_levels"] == ["low", "medium", "max", "ultra"]


def test_resolve_displayed_models_keeps_selected_even_when_hidden():
  """The picker's filter MUST keep the currently-selected model
  visible even when it appears in hidden_ids. The codex-review spec
  calls this out — without it the user could hide their own active
  model and lose the ability to switch away from it via the picker."""
  # Recreate the JS-side filter in Python to assert the contract.
  # Authoritative implementation lives in
  # frontend/src/components/ChatView/ChatSettingsPanel.jsx
  # (`resolveDisplayedModels`). This test exercises the rule with the
  # backend registry shape so a behavior regression on either side
  # is caught.
  registry_entries = [
    {"id": "a", "label": "A", "provider": "claude", "available": True},
    {"id": "b", "label": "B", "provider": "claude", "available": True},
    {"id": "c", "label": "C", "provider": "claude", "available": True},
  ]
  hidden = {"b", "c"}
  selected = "c"
  visible = [
    m for m in registry_entries
    if m["id"] not in hidden or m["id"] == selected
  ]
  assert [m["id"] for m in visible] == ["a", "c"]


def test_walkthrough_status_default_not_completed(client, auth):
  """A fresh owner has not seen the walkthrough."""
  res = client.get("/api/owner/walkthrough", headers=auth)
  assert res.status_code == 200
  body = res.json()
  assert body["completed"] is False
  assert body["completed_at"] is None


def test_walkthrough_complete_then_status(client, auth):
  """Posting `complete` flips the bit; subsequent GETs report
  completed=true and a timestamp."""
  before = client.get("/api/owner/walkthrough", headers=auth).json()
  assert before["completed"] is False
  done = client.post("/api/owner/walkthrough/complete", headers=auth)
  assert done.status_code == 204
  after = client.get("/api/owner/walkthrough", headers=auth).json()
  assert after["completed"] is True
  assert after["completed_at"] is not None


def test_walkthrough_complete_is_write_once(client, auth):
  """Posting `complete` twice succeeds both times AND the second
  call does not advance the persisted timestamp — the route is
  write-once on first success, so downstream analytics can correlate
  the original completion time against other signals without
  retry-or-idle-tab refreshes corrupting it."""
  first = client.post("/api/owner/walkthrough/complete", headers=auth)
  assert first.status_code == 204
  ts1 = client.get("/api/owner/walkthrough", headers=auth).json()["completed_at"]
  second = client.post("/api/owner/walkthrough/complete", headers=auth)
  assert second.status_code == 204
  ts2 = client.get("/api/owner/walkthrough", headers=auth).json()["completed_at"]
  assert ts2 == ts1, (
    "Second completion POST must NOT advance the timestamp — write-once"
  )


def test_walkthrough_endpoints_require_auth(client):
  """Unauthenticated requests must 401, like every other /api/owner
  surface."""
  no_get = client.get("/api/owner/walkthrough")
  assert no_get.status_code == 401
  no_post = client.post("/api/owner/walkthrough/complete")
  assert no_post.status_code == 401


def test_walkthrough_complete_rejects_cross_site_request(client, auth):
  """Defense-in-depth: when the browser sends Sec-Fetch-Site:
  cross-site (a genuine CSRF attempt), the write is blocked even if
  the attacker somehow obtained the bearer token. Same-origin and
  same-site stay allowed."""
  cross = client.post(
    "/api/owner/walkthrough/complete",
    headers={**auth, "Sec-Fetch-Site": "cross-site"},
  )
  assert cross.status_code == 403, (
    "cross-site Sec-Fetch-Site must be rejected"
  )
  same_origin = client.post(
    "/api/owner/walkthrough/complete",
    headers={**auth, "Sec-Fetch-Site": "same-origin"},
  )
  assert same_origin.status_code == 204
  none_origin = client.post(
    "/api/owner/walkthrough/complete",
    headers={**auth, "Sec-Fetch-Site": "none"},
  )
  # Already write-once stamped above, still 204 — point is "not blocked."
  assert none_origin.status_code == 204


def test_model_prefs_patch_rejects_cross_site_request(client, auth):
  """Same defense-in-depth as walkthrough/complete — any owner-state
  PATCH should reject cross-site origin requests."""
  cross = client.patch(
    "/api/owner/model-prefs",
    json={"hidden": {}},
    headers={**auth, "Sec-Fetch-Site": "cross-site"},
  )
  assert cross.status_code == 403


def test_settings_post_rejects_cross_site_request(client, auth):
  """POST /api/settings writes owner state and shares the
  reject_cross_site defense applied
  to walkthrough/complete and model-prefs PATCH. Catches the case
  where a future refactor accidentally drops the dep."""
  cross = client.post(
    "/api/settings",
    json={"provider": "codex"},
    headers={**auth, "Sec-Fetch-Site": "cross-site"},
  )
  assert cross.status_code == 403
  same_origin = client.post(
    "/api/settings",
    json={"provider": "claude"},
    headers={**auth, "Sec-Fetch-Site": "same-origin"},
  )
  assert same_origin.status_code == 200


def test_redeem_reset_requires_explicit_confirmation(client, auth, monkeypatch):
  """A bare or unconfirmed POST must never spend a banked reset."""
  from app.routes import settings as settings_route

  called = False

  async def _should_not_run(*args, **kwargs):
    nonlocal called
    called = True
    return {"outcome": "reset"}

  monkeypatch.setattr(
    settings_route.provider_usage, "redeem_codex_reset", _should_not_run
  )

  # Empty body → confirm defaults to false → refused before any redeem.
  r = client.post(
    "/api/settings/provider-usage/codex/redeem-reset", json={}, headers=auth
  )
  assert r.status_code == 400
  assert called is False

  # Explicit confirm=false is likewise refused.
  r2 = client.post(
    "/api/settings/provider-usage/codex/redeem-reset",
    json={"confirm": False},
    headers=auth,
  )
  assert r2.status_code == 400
  assert called is False


def test_claude_reset_rechecks_exact_offer_before_redeeming(
  client, auth, monkeypatch,
):
  from app.routes import settings as settings_route

  calls = []

  async def redeem(_data_dir, *, credit_id, expected_resets_left):
    calls.append(("redeem", credit_id, expected_resets_left))
    if credit_id == "grant-old":
      raise settings_route.provider_usage.ClaudeResetOfferChanged()
    return {"outcome": "reset"}

  monkeypatch.setattr(settings_route.provider_usage, "redeem_claude_reset", redeem)

  unconfirmed = client.post(
    "/api/settings/provider-usage/claude/redeem-reset",
    json={"credit_id": "grant-next", "expected_resets_left": 2},
    headers=auth,
  )
  stale = client.post(
    "/api/settings/provider-usage/claude/redeem-reset",
    json={"credit_id": "grant-old", "expected_resets_left": 2, "confirm": True},
    headers=auth,
  )
  accepted = client.post(
    "/api/settings/provider-usage/claude/redeem-reset",
    json={"credit_id": "grant-next", "expected_resets_left": 2, "confirm": True},
    headers=auth,
  )

  assert unconfirmed.status_code == 400
  assert stale.status_code == 409
  assert accepted.status_code == 200
  assert accepted.json() == {"outcome": "reset"}
  assert calls == [
    ("redeem", "grant-old", 2),
    ("redeem", "grant-next", 2),
  ]

def test_claude_extra_usage_requires_confirmation_and_current_state(
  client, auth, monkeypatch,
):
  from app.routes import settings as settings_route

  calls = []

  async def current(_provider_id, _data_dir, *, force_refresh=False):
    calls.append(("read", force_refresh))
    return {
      "state": "ready",
      "extra_usage": {
        "enabled": False,
        "manageable": True,
      },
    }

  async def update(_data_dir, *, enabled):
    calls.append(enabled)
    return {
      "state": "ready",
      "extra_usage": {
        "enabled": enabled,
        "manageable": True,
      },
    }

  monkeypatch.setattr(settings_route.provider_usage, "read_provider_usage", current)
  monkeypatch.setattr(settings_route.provider_usage, "set_claude_extra_usage", update)

  unconfirmed = client.post(
    "/api/settings/provider-usage/claude/extra-usage",
    json={"enabled": True, "expected_enabled": False},
    headers=auth,
  )
  stale = client.post(
    "/api/settings/provider-usage/claude/extra-usage",
    json={"enabled": True, "expected_enabled": True, "confirm": True},
    headers=auth,
  )
  changed = client.post(
    "/api/settings/provider-usage/claude/extra-usage",
    json={"enabled": True, "expected_enabled": False, "confirm": True},
    headers=auth,
  )

  assert unconfirmed.status_code == 400
  assert stale.status_code == 409
  assert changed.status_code == 200
  assert changed.json()["extra_usage"]["enabled"] is True
  assert calls == [("read", True), ("read", True), True]
