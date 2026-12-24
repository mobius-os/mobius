"""Pairing, daemon shutdown, and capability boundaries for Möbius Connect."""

import asyncio
import base64
import json
import stat
import shlex
import signal
import sys
import threading
import time
import urllib.error
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, inspect, text
from starlette.requests import Request

from app import connect_outbound, connect_runner, models
from app.database import SessionLocal
from app.manifest_contract import ManifestContractError, validate_manifest_contract
from app.routes import connect as connect_routes
from app.schema_migrations import run_migrations, schema_migration_history


@pytest.fixture(autouse=True)
def _clear_connect_channels():
  connect_routes._channels.clear()
  connect_routes._commands.clear()
  connect_routes._host_id_by_token_hash.clear()
  connect_routes._pair_limiter.reset()
  yield
  connect_routes._channels.clear()
  connect_routes._commands.clear()
  connect_routes._host_id_by_token_hash.clear()
  connect_routes._pair_limiter.reset()


def _app_auth(client, auth, *, granted: bool) -> dict[str, str]:
  from test_app_fixtures import create_local_app

  app_id = create_local_app(
    client, auth, name="connect-test", description="test app",
  )["id"]
  session = SessionLocal()
  try:
    app = session.query(models.App).filter(models.App.id == app_id).first()
    app.connect_manage = granted
    session.commit()
  finally:
    session.close()
  minted = client.post(
    "/api/auth/app-token", json={"app_id": app_id}, headers=auth,
  )
  assert minted.status_code == 200, minted.text
  return {"Authorization": f"Bearer {minted.json()['token']}"}


def _paired_host(client, auth, name="Workstation"):
  created = client.post(
    "/api/connect/hosts", headers=auth, json={"name": name},
  )
  assert created.status_code == 200, created.text
  pairing = created.json()
  paired = client.post(
    "/api/connect/pair", json={"code": pairing["pairing_code"]},
  )
  assert paired.status_code == 200, paired.text
  return pairing, paired.json()["token"]


def test_install_command_is_single_fetch_and_serves_shell_bootstrap(client, auth):
  created = client.post(
    "/api/connect/hosts", headers=auth, json={"name": "Laptop"},
  )
  assert created.status_code == 200, created.text
  pairing = created.json()
  code = pairing["pairing_code"]

  # The copyable command is one fetch with the code in the path -- no pipe-into-
  # python arguments and no quotes to be corrupted when it is pasted.
  command = pairing["install_command"]
  assert command.startswith("curl -fsSL ")
  assert command.endswith(f"/api/connect/i/{code} | sh")
  assert '"' not in command

  script = client.get(f"/api/connect/i/{code}")
  assert script.status_code == 200, script.text
  body = script.text
  assert body.startswith("#!/bin/sh")
  # The bootstrap fetches the runner and hands it the same flags the pipe form
  # used, so a machine ends up paired and installed as a service.
  assert "/api/connect/runner" in body
  assert f'code="{code}"' in body
  assert "--pair" in body and "--install" in body

  # A malformed code never reaches the shell template.
  assert client.get("/api/connect/i/nope").status_code == 404
  # A lowercased/ungrouped code is normalized back to canonical form.
  loose = client.get(f"/api/connect/i/{code.replace('-', '').lower()}")
  assert loose.status_code == 200, loose.text
  assert f'code="{code}"' in loose.text


def test_outbound_command_is_parsed_as_data_not_shell():
  base, code = connect_outbound.parse_pairing_command(
    "curl -fsSL https://friend.example/api/connect/i/ABCD-EFGH | sh",
  )
  assert base == "https://friend.example"
  assert code == "ABCD-EFGH"

  for unsafe in (
    "curl -fsSL https://friend.example/api/connect/i/ABCD-EFGH | sh; id",
    "curl -fsSL https://friend.example/anything | sh",
    "echo hello",
  ):
    with pytest.raises(connect_outbound.OutboundConnectError):
      connect_outbound.parse_pairing_command(unsafe)

  with pytest.raises(connect_outbound.OutboundConnectError, match="HTTPS"):
    connect_outbound.parse_pairing_command(
      "curl -fsSL http://friend.example/api/connect/i/ABCD-EFGH | sh",
    )


def test_runner_update_command_pins_the_selected_mobius_instance():
  base = "https://railway.example"
  assert connect_routes._update_command(base) == (
    'curl -fsSL "https://railway.example/api/connect/runner" '
    '| python3 - --url "https://railway.example" --install'
  )


def test_windows_machine_gets_a_powershell_install_and_update(
  client, auth, monkeypatch,
):
  created = client.post(
    "/api/connect/hosts", headers=auth, json={"name": "Desktop"},
  )
  assert created.status_code == 200, created.text
  pairing = created.json()
  code = pairing["pairing_code"]

  # PowerShell has no `sh`; the Windows command is one quote-free fetch too.
  command = pairing["windows_install_command"]
  assert command.startswith("irm ")
  assert command.endswith(f"/api/connect/w/{code} | iex")
  assert '"' not in command and "'" not in command

  script = client.get(f"/api/connect/w/{code}")
  assert script.status_code == 200, script.text
  body = script.text
  assert f"$code = '{code}'" in body
  assert "/api/connect/runner" in body
  assert "--pair $code --url $base --install" in body
  # It runs inside the owner's own PowerShell session: `exit` would close it.
  assert not any(
    line.strip().lower().startswith("exit") for line in body.splitlines()
  )
  assert client.get("/api/connect/w/nope").status_code == 404

  update = connect_routes._update_command("https://railway.example", "Windows 11")
  # The app runs it through cmd.exe and the owner may paste it into
  # PowerShell: one readable form that neither shell reparses.
  assert update == (
    "powershell -NoProfile -NonInteractive -Command "
    "\"irm 'https://railway.example/api/connect/windows-update' | iex\""
  )
  monkeypatch.setattr(connect_routes, "_base_url", lambda: "https://railway.example")
  served = client.get("/api/connect/windows-update")
  assert served.status_code == 200
  update = served.text
  assert "| python3" not in update
  assert "--url $base --install" in update
  assert "$base = 'https://railway.example'" in update
  # A failed or partial download must stop the update, never run a truncated
  # or stale runner left in a shared temporary path.
  assert "$ErrorActionPreference = 'Stop'" in update
  assert "Invoke-WebRequest" in update and "curl.exe" not in update
  assert "NewGuid()" in update and "finally" in update
  assert update.index("Invoke-WebRequest") < update.index("--install")
  # It runs in its own PowerShell process, so it reports the installer's
  # result rather than the cleanup's: a failed update must not look fine.
  assert update.count("$status = $LASTEXITCODE") == 2
  assert update.rstrip().endswith("exit $status\n}")
  assert connect_routes._update_command("https://railway.example", "Linux 6.1") == (
    connect_routes._update_command("https://railway.example")
  )

  # Removing Connect runs in the same shell, so Windows gets PowerShell too.
  remove = connect_routes._disconnect_command("Windows 10")
  assert "python3" not in remove and "~/" not in remove
  assert "Join-Path $HOME '.mobius-connect\\runner.py'" in remove
  assert remove.endswith("else { & python $r --uninstall } }")
  assert connect_routes._disconnect_command("Darwin 23.1") == (
    "python3 ~/.mobius-connect/runner.py --uninstall"
  )


def test_windows_install_registers_sign_in_start_and_uninstall_removes_it(
  monkeypatch, tmp_path,
):
  registry = {}

  class FakeKey:
    def __enter__(self):
      return self

    def __exit__(self, *exc):
      return False

  def delete(key, name):
    registry.pop(name)

  fake_winreg = SimpleNamespace(
    HKEY_CURRENT_USER=object(), KEY_SET_VALUE=2, REG_SZ=1,
    CreateKey=lambda root, path: FakeKey(),
    OpenKey=lambda root, path, *args: FakeKey(),
    SetValueEx=lambda key, name, reserved, kind, value: registry.__setitem__(name, value),
    DeleteValue=delete,
  )
  started = []
  monkeypatch.setattr(connect_runner, "winreg", fake_winreg)
  monkeypatch.setattr(connect_runner, "_start_detached", started.append)
  monkeypatch.setattr(connect_runner, "RUNNER_PATH", str(tmp_path / "runner.py"))
  monkeypatch.setattr(connect_runner, "CONFIG_PATH", str(tmp_path / "config.json"))
  monkeypatch.setattr(connect_runner, "PID_PATH", str(tmp_path / "runner.pid"))
  monkeypatch.setattr(connect_runner.platform, "system", lambda: "Windows")
  (tmp_path / "pythonw.exe").write_text("")
  python = str(tmp_path / "python.exe")

  assert connect_runner._install_windows(python) is True
  # It runs now and again at every sign-in, without a console window.
  assert started == [str(tmp_path / "pythonw.exe")]
  entry = registry[connect_runner.WINDOWS_RUN_VALUE]
  assert "pythonw.exe" in entry and "--background-service" in entry

  connect_runner._uninstall_service(stop_running=False)
  assert connect_runner.WINDOWS_RUN_VALUE not in registry


def test_windowless_python_covers_versioned_interpreter_names(tmp_path):
  for console, windowless in [
    ("python.exe", "pythonw.exe"),
    ("python3.exe", "pythonw3.exe"),
    ("Python3.12.exe", "pythonw3.12.exe"),
  ]:
    (tmp_path / windowless).write_text("")
    assert connect_runner._windowless_python(str(tmp_path / console)) == (
      str(tmp_path / windowless)
    )
  # No windowless twin next to it: keep the interpreter that was used.
  assert connect_runner._windowless_python(str(tmp_path / "python3.13.exe")) == (
    str(tmp_path / "python3.13.exe")
  )


def test_windows_uninstall_continues_when_sign_in_entry_cannot_be_removed(
  monkeypatch, tmp_path,
):
  class FakeKey:
    def __enter__(self):
      return self

    def __exit__(self, *exc):
      return False

  def refuse(key, name):
    raise PermissionError("access denied")

  monkeypatch.setattr(connect_runner, "winreg", SimpleNamespace(
    HKEY_CURRENT_USER=object(), KEY_SET_VALUE=2,
    OpenKey=lambda root, path, *args: FakeKey(), DeleteValue=refuse,
  ))
  config = tmp_path / "config.json"
  config.write_text("{}", encoding="utf-8")
  monkeypatch.setattr(connect_runner, "CONFIG_PATH", str(config))
  monkeypatch.setattr(connect_runner, "RUNNER_PATH", str(tmp_path / "runner.py"))
  monkeypatch.setattr(connect_runner, "PID_PATH", str(tmp_path / "runner.pid"))
  monkeypatch.setattr(connect_runner.platform, "system", lambda: "Windows")

  connect_runner._uninstall_service(stop_running=False)

  # The saved connections are still removed.
  assert not config.exists()


def test_installer_leaves_the_pid_entry_to_the_runner_it_starts(
  monkeypatch, tmp_path,
):
  # A launcher can report a different PID than the runner it starts; an
  # installer-written entry would make the new runner think it was replaced.
  pid_path = tmp_path / "runner.pid"
  monkeypatch.setattr(connect_runner, "PID_PATH", str(pid_path))
  monkeypatch.setattr(connect_runner, "LOG_PATH", str(tmp_path / "service.log"))
  monkeypatch.setattr(
    connect_runner.subprocess, "Popen",
    lambda *args, **kwargs: SimpleNamespace(pid=999_999),
  )

  connect_runner._start_detached("/usr/bin/python3")

  assert not pid_path.exists()


def test_runner_install_honors_explicit_instance_when_multiple_are_saved(
  monkeypatch,
):
  installed_from = []
  monkeypatch.setattr(
    connect_runner, "_connections",
    lambda: [{"url": "https://main.example", "token": "not-used"}],
  )
  monkeypatch.setattr(connect_runner, "_install_service", installed_from.append)
  monkeypatch.setattr(
    sys, "argv",
    ["runner.py", "--url", "https://railway.example", "--install"],
  )

  connect_runner.main()

  assert installed_from == ["https://railway.example"]


def test_outbound_json_replaces_an_existing_public_mode_with_private_storage(
  tmp_path,
):
  path = tmp_path / "config.json"
  path.write_text("stale", encoding="utf-8")
  path.chmod(0o644)

  connect_outbound._atomic_json(path, {"token": "remote-secret"})

  assert json.loads(path.read_text(encoding="utf-8")) == {
    "token": "remote-secret",
  }
  assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_inbound_host_registry_is_private(tmp_path, monkeypatch):
  monkeypatch.setattr(connect_routes, "_hosts_dir", lambda: tmp_path)

  connect_routes._save_host({"id": "h_0123456789abcdef", "pairing_code": "ABCD-EFGH"})

  path = tmp_path / "h_0123456789abcdef.json"
  assert json.loads(path.read_text(encoding="utf-8"))["pairing_code"] == "ABCD-EFGH"
  assert stat.S_IMODE(path.stat().st_mode) == 0o600


@pytest.mark.asyncio
async def test_outbound_profile_keeps_pairing_code_out_of_saved_record(
  tmp_path, monkeypatch,
):
  profiles = tmp_path / "outbound"
  monkeypatch.setattr(connect_outbound, "_profiles_dir", lambda: profiles)
  monkeypatch.setattr(
    connect_outbound,
    "_download_runner",
    lambda _base: b"#!/usr/bin/env python3\n# Mobius Connect runner\n",
  )

  class Running:
    pid = 424242

    def poll(self):
      return None

  launched = []

  def launch(profile_id, *args):
    launched.append(args)
    connect_outbound._atomic_json(
      connect_outbound._runner_config_path(profile_id),
      {
        "url": "https://friend.example",
        "host_id": "h_remote",
        "token": "remote-secret",
      },
    )
    return Running()

  monkeypatch.setattr(connect_outbound, "_launch", launch)
  monkeypatch.setattr(connect_outbound, "_process_alive", lambda _id: True)
  created = await connect_outbound.create_profile(
    "Alex",
    "curl -fsSL https://friend.example/api/connect/i/ABCD-EFGH | sh",
  )

  # The one-time code reaches the runner only as argv, never the saved record.
  assert launched == [("--pair", "ABCD-EFGH", "--url", "https://friend.example")]
  meta = json.loads(
    connect_outbound._meta_path(created["id"]).read_text(encoding="utf-8"),
  )
  assert meta["base_url"] == "https://friend.example"
  assert "ABCD-EFGH" not in json.dumps(meta)
  assert "remote-secret" not in json.dumps(meta)
  assert created["status"] == "active"
  assert "remote-secret" not in json.dumps(created)


def _saved_outbound(tmp_path, monkeypatch, *, agent, status="active"):
  profiles = tmp_path / "outbound"
  monkeypatch.setattr(connect_outbound, "_profiles_dir", lambda: profiles)
  profile_id = "o_" + "a" * 16
  connect_outbound._profile_dir(profile_id).mkdir(parents=True)
  connect_outbound._atomic_json(connect_outbound._meta_path(profile_id), {
    "id": profile_id, "label": "Alex", "base_url": "https://friend.example",
    "status": status, "agent": agent,
  })
  return profile_id


def test_outbound_agent_access_gives_commands_a_revocable_agent_bearer(
  client, auth, tmp_path, monkeypatch,
):
  from app import deps

  profile_id = _saved_outbound(tmp_path, monkeypatch, agent=False)
  assert "AGENT_TOKEN" not in connect_outbound._runner_env(profile_id)

  connect_outbound._atomic_json(connect_outbound._meta_path(profile_id), {
    **connect_outbound._read_json(connect_outbound._meta_path(profile_id)),
    "agent": True,
  })
  env = connect_outbound._runner_env(profile_id)
  bearer = {"Authorization": f"Bearer {env['AGENT_TOKEN']}"}
  assert env["API_BASE_URL"]
  assert client.get("/api/apps/", headers=bearer).status_code == 200
  with SessionLocal() as db:
    principal = deps.get_principal(env["AGENT_TOKEN"], db)
  # It acts as an agent, so it can never answer owner cards or approvals.
  assert not deps.is_owner_input_principal(principal)

  # A saved profile outlives restarts; ending the connection ends the bearer.
  for status in ("ended", "error", "revoked"):
    meta = connect_outbound._read_json(connect_outbound._meta_path(profile_id))
    connect_outbound._atomic_json(
      connect_outbound._meta_path(profile_id), {**meta, "status": status},
    )
    assert client.get("/api/apps/", headers=bearer).status_code == 401
  meta = connect_outbound._read_json(connect_outbound._meta_path(profile_id))
  connect_outbound._atomic_json(
    connect_outbound._meta_path(profile_id), {**meta, "status": "active"},
  )
  assert client.get("/api/apps/", headers=bearer).status_code == 200

  monkeypatch.setattr(connect_outbound, "_stop_process_tree", lambda _id: None)
  relaunched = []
  monkeypatch.setattr(connect_outbound, "_launch", relaunched.append)
  response = client.patch(
    f"/api/connect/outbound/{profile_id}", headers=auth, json={"agent": False},
  )
  assert response.status_code == 200, response.text
  assert response.json()["agent"] is False
  assert relaunched == [profile_id]
  listed = client.get("/api/connect/outbound", headers=auth).json()
  assert listed["agent_access"] is True
  assert listed["connections"][0]["agent"] is False
  assert client.get("/api/apps/", headers=bearer).status_code == 401

  connect_outbound._discard(profile_id)
  assert client.patch(
    f"/api/connect/outbound/{profile_id}", headers=auth, json={"agent": True},
  ).status_code == 404


@pytest.mark.asyncio
async def test_outbound_grant_records_the_agent_choice(tmp_path, monkeypatch):
  profile_id = _saved_outbound(tmp_path, monkeypatch, agent=True)
  meta = connect_outbound._read_json(connect_outbound._meta_path(profile_id))
  assert connect_outbound._public_profile(meta)["agent"] is True
  seen = []

  async def create(label, command, agent=False):
    seen.append(agent)
    return {"id": profile_id, "agent": agent}

  monkeypatch.setattr(connect_outbound, "create_profile", create)
  body = connect_routes.CreateOutboundBody(
    label="Alex", command="curl https://friend.example | sh", agent=True,
  )
  assert (await connect_routes.create_outbound_access(body, None))["agent"]
  assert seen == [True]


def test_outbound_reconcile_records_exits_and_relaunches_orphans(
  tmp_path, monkeypatch,
):
  profiles = tmp_path / "outbound"
  monkeypatch.setattr(connect_outbound, "_profiles_dir", lambda: profiles)
  ended, failed, running, adopted, orphan, finished = (
    f"o_{digit * 16}" for digit in "123456"
  )
  for profile_id in (ended, failed, running, adopted, orphan):
    connect_outbound._atomic_json(connect_outbound._meta_path(profile_id), {
      "id": profile_id, "base_url": "https://friend.example", "status": "active",
    })
  connect_outbound._atomic_json(connect_outbound._meta_path(finished), {
    "id": finished, "base_url": "https://friend.example", "status": "ended",
  })
  connect_outbound._runner_path(ended).parent.mkdir(parents=True, exist_ok=True)
  connect_outbound._runner_path(ended).write_text("runner", encoding="utf-8")

  class Owned:
    def __init__(self, result):
      self.result = result

    def poll(self):
      return self.result

  owned = {ended: Owned(0), failed: Owned(1), running: Owned(None)}
  monkeypatch.setattr(connect_outbound, "_owned_processes", owned)
  monkeypatch.setattr(
    connect_outbound, "_process_alive", lambda profile_id: profile_id == adopted,
  )
  launched = []
  monkeypatch.setattr(
    connect_outbound, "_launch",
    lambda profile_id, *args: launched.append((profile_id, args)),
  )
  monkeypatch.setattr(connect_outbound, "_download_relaunch_runners", dict)

  connect_outbound._reconcile_once()

  def status(profile_id):
    return json.loads(
      connect_outbound._meta_path(profile_id).read_text(encoding="utf-8"),
    )["status"]

  assert status(ended) == "ended"
  assert status(failed) == "error"
  assert status(running) == "active"
  # An orphaned active profile is relaunched without a pairing code; a runner
  # found alive by pid, or one that already exited on its own, is left alone.
  assert launched == [(orphan, ())]
  assert set(owned) == {running}


def test_outbound_relaunch_installs_the_connected_mobius_current_runner(
  tmp_path, monkeypatch,
):
  profiles = tmp_path / "outbound"
  monkeypatch.setattr(connect_outbound, "_profiles_dir", lambda: profiles)
  profile_id = "o_" + "7" * 16
  connect_outbound._atomic_json(connect_outbound._meta_path(profile_id), {
    "id": profile_id, "base_url": "https://friend.example", "status": "active",
  })
  runner = connect_outbound._runner_path(profile_id)
  runner.parent.mkdir(parents=True)
  runner.write_bytes(b"old release")
  monkeypatch.setattr(connect_outbound, "_owned_processes", {})
  monkeypatch.setattr(connect_outbound, "_process_alive", lambda _id: False)
  downloads = []
  monkeypatch.setattr(
    connect_outbound, "_download_runner",
    lambda base_url: downloads.append(base_url) or b"current release",
  )
  launched = []
  monkeypatch.setattr(
    connect_outbound, "_launch",
    lambda profile_id, *args: launched.append(runner.read_bytes()),
  )

  connect_outbound._reconcile_once()

  assert downloads == ["https://friend.example"]
  # The refreshed runner is in place before the process starts.
  assert launched == [b"current release"]
  assert stat.S_IMODE(runner.stat().st_mode) == 0o700


def test_outbound_relaunch_keeps_the_saved_runner_when_unreachable(
  tmp_path, monkeypatch,
):
  profiles = tmp_path / "outbound"
  monkeypatch.setattr(connect_outbound, "_profiles_dir", lambda: profiles)
  profile_id = "o_" + "8" * 16
  connect_outbound._atomic_json(connect_outbound._meta_path(profile_id), {
    "id": profile_id, "base_url": "https://friend.example", "status": "active",
  })
  runner = connect_outbound._runner_path(profile_id)
  runner.parent.mkdir(parents=True)
  runner.write_bytes(b"saved release")
  monkeypatch.setattr(connect_outbound, "_owned_processes", {})
  monkeypatch.setattr(connect_outbound, "_process_alive", lambda _id: False)

  def unreachable(_base_url):
    raise connect_outbound.OutboundConnectError("offline")

  monkeypatch.setattr(connect_outbound, "_download_runner", unreachable)
  launched = []
  monkeypatch.setattr(
    connect_outbound, "_launch",
    lambda profile_id, *args: launched.append(runner.read_bytes()),
  )

  connect_outbound._reconcile_once()

  assert launched == [b"saved release"]


def test_outbound_runner_download_never_holds_the_supervisor_lock(
  tmp_path, monkeypatch,
):
  profiles = tmp_path / "outbound"
  monkeypatch.setattr(connect_outbound, "_profiles_dir", lambda: profiles)
  profile_id = "o_" + "a" * 16
  connect_outbound._atomic_json(connect_outbound._meta_path(profile_id), {
    "id": profile_id, "base_url": "https://friend.example", "status": "active",
  })
  monkeypatch.setattr(connect_outbound, "_owned_processes", {})
  monkeypatch.setattr(connect_outbound, "_process_alive", lambda _id: False)
  held = []

  def download(_base_url):
    # An unreachable Möbius must not stall pairing or revocation.
    held.append(connect_outbound._lock._is_owned())
    raise connect_outbound.OutboundConnectError("slow and then offline")

  monkeypatch.setattr(connect_outbound, "_download_runner", download)
  monkeypatch.setattr(connect_outbound, "_launch", lambda profile_id, *a: None)

  connect_outbound._reconcile_once()

  assert held == [False]


def test_outbound_relaunch_survives_a_failed_runner_write(tmp_path, monkeypatch):
  profiles = tmp_path / "outbound"
  monkeypatch.setattr(connect_outbound, "_profiles_dir", lambda: profiles)
  profile_id = "o_" + "b" * 16
  connect_outbound._atomic_json(connect_outbound._meta_path(profile_id), {
    "id": profile_id, "base_url": "https://friend.example", "status": "active",
  })
  runner = connect_outbound._runner_path(profile_id)
  runner.parent.mkdir(parents=True)
  runner.write_bytes(b"saved release")
  monkeypatch.setattr(connect_outbound, "_owned_processes", {})
  monkeypatch.setattr(connect_outbound, "_process_alive", lambda _id: False)
  monkeypatch.setattr(connect_outbound, "_download_runner", lambda _url: b"new")

  def disk_full(*_args, **_kwargs):
    raise OSError("no space left on device")

  monkeypatch.setattr(connect_outbound, "atomic_write", disk_full)
  launched = []
  monkeypatch.setattr(
    connect_outbound, "_launch", lambda profile_id, *a: launched.append(profile_id),
  )

  connect_outbound._reconcile_once()

  assert launched == [profile_id]
  assert runner.read_bytes() == b"saved release"


def test_supervised_runner_announces_its_supervisor(tmp_path, monkeypatch):
  monkeypatch.setattr(connect_outbound, "_profiles_dir", lambda: tmp_path)
  env = connect_outbound._runner_env("o_" + "9" * 16)
  assert env[connect_runner.SUPERVISOR_ENV] == "mobius"

  opened = []

  class Stream:
    def __enter__(self):
      return self

    def __exit__(self, *_args):
      return False

    def __iter__(self):
      return iter([b'data: {"type":"disconnect","request_id":"z"}\n\n'])

  monkeypatch.setenv(connect_runner.SUPERVISOR_ENV, "mobius")
  monkeypatch.setattr(
    connect_runner, "_open_url",
    lambda request, **kwargs: opened.append(request.full_url) or Stream(),
  )
  monkeypatch.setattr(connect_runner, "_remove_connection", lambda url, host_id: 1)
  monkeypatch.setattr(connect_runner, "_post", lambda *args, **kwargs: None)
  connect_runner._serve_connection(
    {"url": "https://friend.example", "host_id": "h_f", "token": "t"},
  )
  assert "&managed=mobius" in opened[0]


@pytest.mark.asyncio
async def test_mobius_supervised_runner_is_not_offered_an_install_command(
  client, auth,
):
  pairing, runner_token = _paired_host(client, auth)

  async def receive():
    return {"type": "http.request", "body": b"", "more_body": False}

  request = Request({
    "type": "http",
    "method": "GET",
    "path": "/api/connect/stream",
    "query_string": (
      f"protocol=4&release={connect_runner.RUNNER_RELEASE - 1}"
      "&platform=Linux&managed=mobius"
    ).encode(),
    "headers": [(b"authorization", f"Bearer {runner_token}".encode())],
  }, receive)
  response = await connect_routes.stream(request)
  public = connect_routes._public_host(connect_routes._load_host(pairing["id"]))

  # Still outdated, but its supervising Möbius updates it on relaunch; the
  # service installer would add a second, unsupervised runner.
  assert public["runner_update_available"] is True
  assert public["runner_managed"] == "mobius"
  assert public["update_command"] is None

  assert await response.body_iterator.__anext__() == ": connected\n\n"
  connect_routes._channels[pairing["id"]].closed.set()
  with pytest.raises(StopAsyncIteration):
    await response.body_iterator.__anext__()


@pytest.mark.asyncio
async def test_outbound_revoke_ends_local_access_when_remote_is_unreachable(
  tmp_path, monkeypatch,
):
  profiles = tmp_path / "outbound"
  monkeypatch.setattr(connect_outbound, "_profiles_dir", lambda: profiles)
  profile_id = "o_0123456789abcdef"
  connect_outbound._atomic_json(connect_outbound._meta_path(profile_id), {
    "id": profile_id,
    "label": "Alex",
    "base_url": "https://friend.example",
    "created_at": 1,
    "status": "active",
  })
  connect_outbound._atomic_json(
    connect_outbound._runner_config_path(profile_id),
    {"connections": [{
      "url": "https://friend.example", "host_id": "h_remote", "token": "secret",
    }]},
  )
  def keep_access(_config):
    raise connect_outbound.OutboundConnectError("access was kept")

  monkeypatch.setattr(connect_outbound, "_disconnect_remote", keep_access)
  stopped = []
  monkeypatch.setattr(connect_outbound, "_stop_process_tree", stopped.append)

  assert await connect_outbound.revoke_profile(profile_id) is False
  assert not connect_outbound._profile_dir(profile_id).exists()
  assert stopped[0] == profile_id


def test_overlapping_outbound_revokes_both_succeed(tmp_path, monkeypatch):
  profiles = tmp_path / "outbound"
  monkeypatch.setattr(connect_outbound, "_profiles_dir", lambda: profiles)
  profile_id = "o_0123456789abcdef"
  connect_outbound._atomic_json(connect_outbound._meta_path(profile_id), {
    "id": profile_id, "base_url": "https://friend.example", "status": "active",
  })
  connect_outbound._atomic_json(
    connect_outbound._runner_config_path(profile_id),
    {"connections": [{"url": "https://friend.example", "host_id": "h", "token": "t"}]},
  )
  monkeypatch.setattr(connect_outbound, "_stop_process_tree", lambda _id: None)

  def other_revoke_finishes_first(_config):
    # The other revoke discards the profile while this notice is in flight.
    with connect_outbound._lock:
      connect_outbound._discard(profile_id)

  monkeypatch.setattr(connect_outbound, "_disconnect_remote", other_revoke_finishes_first)
  assert connect_outbound._revoke_profile(profile_id) is True
  assert not connect_outbound._profile_dir(profile_id).exists()


def test_outbound_revoke_stops_runner_before_contacting_remote(
  tmp_path, monkeypatch,
):
  profiles = tmp_path / "outbound"
  monkeypatch.setattr(connect_outbound, "_profiles_dir", lambda: profiles)
  profile_id = "o_0123456789abcdef"
  connect_outbound._atomic_json(connect_outbound._meta_path(profile_id), {
    "id": profile_id, "base_url": "https://friend.example", "status": "active",
  })
  connect_outbound._atomic_json(
    connect_outbound._runner_config_path(profile_id),
    {"connections": [{"url": "https://friend.example", "host_id": "h", "token": "t"}]},
  )
  events = []
  monkeypatch.setattr(connect_outbound, "_stop_process_tree", lambda _id: events.append("stop"))

  def notify(_config):
    meta = json.loads(connect_outbound._meta_path(profile_id).read_text(encoding="utf-8"))
    # Supervision must not relaunch the runner during the remote notice.
    assert not connect_outbound._needs_relaunch(profile_id, meta)
    events.append("notify")

  monkeypatch.setattr(connect_outbound, "_disconnect_remote", notify)
  assert connect_outbound._revoke_profile(profile_id) is True
  assert events[:2] == ["stop", "notify"]


def test_outbound_revoke_uses_single_connection_from_multi_config(
  tmp_path, monkeypatch,
):
  profiles = tmp_path / "outbound"
  monkeypatch.setattr(connect_outbound, "_profiles_dir", lambda: profiles)
  profile_id = "o_0123456789abcdef"
  connect_outbound._atomic_json(connect_outbound._meta_path(profile_id), {
    "id": profile_id, "base_url": "https://friend.example", "status": "active",
  })
  connection = {
    "url": "https://friend.example", "host_id": "h_remote", "token": "secret",
  }
  connect_outbound._atomic_json(
    connect_outbound._runner_config_path(profile_id), {"connections": [connection]},
  )
  disconnected = []
  monkeypatch.setattr(
    connect_outbound, "_disconnect_remote", lambda config: disconnected.append(config),
  )
  monkeypatch.setattr(connect_outbound, "_stop_process_tree", lambda _id: None)

  assert connect_outbound._revoke_profile(profile_id) is True

  assert disconnected == [{**connection, "name": None}]
  assert not connect_outbound._profile_dir(profile_id).exists()


def test_outbound_revoke_never_sends_ambiguous_credentials_but_ends_access(
  tmp_path, monkeypatch,
):
  profiles = tmp_path / "outbound"
  monkeypatch.setattr(connect_outbound, "_profiles_dir", lambda: profiles)
  profile_id = "o_0123456789abcdef"
  connect_outbound._atomic_json(connect_outbound._meta_path(profile_id), {
    "id": profile_id, "base_url": "https://friend.example", "status": "active",
  })
  connect_outbound._atomic_json(
    connect_outbound._runner_config_path(profile_id), {"connections": [
      {"url": "https://friend.example", "host_id": "h_remote", "token": "one"},
      {"url": "https://other.example", "host_id": "h_other", "token": "two"},
    ]},
  )
  monkeypatch.setattr(
    connect_outbound,
    "_disconnect_remote",
    lambda _config: pytest.fail("ambiguous credentials must not be revoked"),
  )
  stopped = []
  monkeypatch.setattr(connect_outbound, "_stop_process_tree", stopped.append)

  assert connect_outbound._revoke_profile(profile_id) is False

  assert not connect_outbound._profile_dir(profile_id).exists()
  assert stopped[0] == profile_id


def test_outbound_observed_remote_revocation_allows_local_profile_cleanup(
  tmp_path, monkeypatch,
):
  profiles = tmp_path / "outbound"
  monkeypatch.setattr(connect_outbound, "_profiles_dir", lambda: profiles)
  profile_id = "o_0123456789abcdef"
  connect_outbound._atomic_json(connect_outbound._meta_path(profile_id), {
    "id": profile_id,
    "base_url": "https://friend.example",
    "status": "active",
  })
  connect_outbound._atomic_json(
    connect_outbound._runner_config_path(profile_id),
    {"url": "https://friend.example", "host_id": "h_remote", "token": "secret"},
  )
  connect_outbound._runner_path(profile_id).write_text("runner", encoding="utf-8")
  connect_outbound._write_pid(profile_id, 424242)

  runner_pid = connect_outbound._runner_path(profile_id).with_name("runner.pid")
  runner_pid.write_text("424242", encoding="ascii")

  class RemotelyRevoked:
    def poll(self):
      return 0

  owned = {profile_id: RemotelyRevoked()}
  monkeypatch.setattr(connect_outbound, "_owned_processes", owned)
  for artifact in (
    connect_outbound._runner_config_path(profile_id),
    connect_outbound._runner_path(profile_id),
    runner_pid,
  ):
    artifact.unlink()

  assert connect_outbound._pid_path(profile_id).exists()
  connect_outbound._reconcile_once()

  meta = json.loads(
    connect_outbound._meta_path(profile_id).read_text(encoding="utf-8"),
  )
  assert meta["status"] == "revoked"
  assert owned == {}
  monkeypatch.setattr(
    connect_outbound,
    "_disconnect_remote",
    lambda _config: pytest.fail("revoked credentials must not be required"),
  )
  assert connect_outbound._revoke_profile(profile_id) is True
  assert not connect_outbound._profile_dir(profile_id).exists()


@pytest.mark.parametrize(
  "config_text",
  [
    None,
    "{not-json",
    json.dumps({"url": "https://friend.example", "host_id": "h_remote"}),
  ],
  ids=["missing-config", "corrupt-config", "missing-credential"],
)
def test_outbound_revoke_ends_access_with_unreadable_credentials(
  tmp_path, monkeypatch, config_text,
):
  profiles = tmp_path / "outbound"
  monkeypatch.setattr(connect_outbound, "_profiles_dir", lambda: profiles)
  profile_id = "o_0123456789abcdef"
  connect_outbound._atomic_json(connect_outbound._meta_path(profile_id), {
    "id": profile_id,
    "base_url": "https://friend.example",
    "status": "ended",
  })
  if config_text is not None:
    connect_outbound._runner_config_path(profile_id).parent.mkdir(
      parents=True, exist_ok=True,
    )
    connect_outbound._runner_config_path(profile_id).write_text(
      config_text, encoding="utf-8",
    )
  stopped = []
  monkeypatch.setattr(connect_outbound, "_stop_process_tree", stopped.append)

  assert connect_outbound._revoke_profile(profile_id) is False

  assert not connect_outbound._profile_dir(profile_id).exists()
  assert stopped[0] == profile_id


def test_outbound_revoke_does_not_signal_a_reused_runner_pid(monkeypatch):
  profile_id = "o_0123456789abcdef"
  monkeypatch.setattr(connect_outbound, "_read_pid", lambda _id: 424242)
  monkeypatch.setattr(connect_outbound, "_process_alive", lambda _id: False)
  monkeypatch.setattr(connect_outbound, "_process_identity", lambda _pid: (1, 100))
  opened = []
  monkeypatch.setattr(connect_outbound, "os", SimpleNamespace(pidfd_open=opened.append))

  connect_outbound._stop_process_tree(profile_id)

  assert opened == []


def test_outbound_teardown_pins_processes_before_term_and_kill(monkeypatch):
  profile_id = "o_0123456789abcdef"
  monkeypatch.setattr(connect_outbound, "_read_pid", lambda _id: 424242)
  monkeypatch.setattr(connect_outbound, "_process_alive", lambda _id: True)
  monkeypatch.setattr(connect_outbound, "_process_identity", lambda _pid: (1, 100))
  monkeypatch.setattr(connect_outbound, "_descendant_processes", lambda _pid: {424243: (424242, 101)})
  opened, closed, signals = [], [], []

  def open_pid(pid):
    opened.append(pid)
    return pid + 10

  monkeypatch.setattr(connect_outbound, "os", SimpleNamespace(pidfd_open=open_pid, close=closed.append))
  monkeypatch.setattr(connect_outbound.signal, "pidfd_send_signal", lambda *args: signals.append(args))
  # No process has exited before the deadline. SIGKILL must reuse the pinned
  # handle, never look up a numeric PID again after SIGTERM.
  clock = iter((0, 4))
  monkeypatch.setattr(connect_outbound, "time", SimpleNamespace(monotonic=lambda: next(clock)))

  connect_outbound._stop_process_tree(profile_id)

  assert opened == [424243, 424242]
  assert signals == [(424252, signal.SIGTERM), (424252, signal.SIGKILL)]
  assert closed == [424253, 424252]  # Reused descendant was rejected before signaling.


def test_outbound_reused_root_does_not_signal_replacement_descendants(monkeypatch):
  profile_id = "o_0123456789abcdef"
  root = 424242
  monkeypatch.setattr(connect_outbound, "_read_pid", lambda _id: root)
  monkeypatch.setattr(connect_outbound, "_process_alive", lambda _id: True)
  root_versions = iter(((1, 100), (1, 200)))
  monkeypatch.setattr(
    connect_outbound, "_process_identity",
    lambda pid: next(root_versions) if pid == root else (root, 300),
  )
  monkeypatch.setattr(connect_outbound, "_descendant_processes", lambda _pid: {root + 1: (root, 300)})
  closed, signals = [], []
  monkeypatch.setattr(connect_outbound, "os", SimpleNamespace(pidfd_open=lambda pid: pid + 10, close=closed.append))
  monkeypatch.setattr(connect_outbound.signal, "pidfd_send_signal", lambda *args: signals.append(args))

  connect_outbound._stop_process_tree(profile_id)

  assert signals == []
  assert set(closed) == {root + 10, root + 11}


@pytest.mark.parametrize("failure_stage", ["launch", "pairing"])
def test_outbound_creation_failure_cleans_profile_and_runner(
  tmp_path, monkeypatch, failure_stage,
):
  profiles = tmp_path / "outbound"
  monkeypatch.setattr(connect_outbound, "_profiles_dir", lambda: profiles)
  monkeypatch.setattr(connect_outbound, "_download_runner", lambda _url: b"runner")
  stopped = []
  monkeypatch.setattr(connect_outbound, "_stop_process_tree", stopped.append)

  def fail(*_args):
    raise OSError("setup failed")

  monkeypatch.setattr(connect_outbound, "_launch", fail if failure_stage == "launch" else lambda *_args: object())
  monkeypatch.setattr(connect_outbound, "_await_pairing", fail)

  with pytest.raises(OSError, match="setup failed"):
    connect_outbound._create_profile(
      "Shared access",
      "curl -fsSL https://friend.example/api/connect/i/ABCD-EFGH | sh",
    )

  assert len(stopped) == 1
  assert list(profiles.iterdir()) == []


@pytest.mark.skipif(sys.platform != "linux", reason="Linux pidfd process ownership")
def test_outbound_pid_write_failure_stops_and_reaps_started_runner(
  tmp_path, monkeypatch,
):
  profiles = tmp_path / "outbound"
  monkeypatch.setattr(connect_outbound, "_profiles_dir", lambda: profiles)
  monkeypatch.setattr(connect_outbound, "_download_runner", lambda _url: b"import time\ntime.sleep(60)\n")
  owned = {}
  monkeypatch.setattr(connect_outbound, "_owned_processes", owned)
  started = []

  def fail_pid_write(profile_id, _pid):
    started.append(owned[profile_id])
    raise OSError("pid write failed")

  monkeypatch.setattr(connect_outbound, "_write_pid", fail_pid_write)
  try:
    with pytest.raises(OSError, match="pid write failed"):
      connect_outbound._create_profile(
        "Shared access",
        "curl -fsSL https://friend.example/api/connect/i/ABCD-EFGH | sh",
      )
    assert len(started) == 1
    assert started[0].poll() is not None
    assert owned == {}
    assert list(profiles.iterdir()) == []
  finally:
    for process in started:
      if process.poll() is None:
        process.kill()
      process.wait(timeout=5)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux pidfd process ownership")
def test_outbound_reconcile_pid_write_failure_stops_started_runner_and_marks_error(
  tmp_path, monkeypatch,
):
  profiles = tmp_path / "outbound"
  monkeypatch.setattr(connect_outbound, "_profiles_dir", lambda: profiles)
  profile_id = "o_0123456789abcdef"
  connect_outbound._atomic_json(connect_outbound._meta_path(profile_id), {
    "id": profile_id,
    "base_url": "https://friend.example",
    "status": "active",
  })
  runner = connect_outbound._runner_path(profile_id)
  runner.parent.mkdir(parents=True, exist_ok=True)
  runner.write_text("import time\ntime.sleep(60)\n", encoding="utf-8")
  owned = {}
  monkeypatch.setattr(connect_outbound, "_owned_processes", owned)
  started = []

  def fail_pid_write(profile_id, _pid):
    started.append(owned[profile_id])
    raise OSError("pid write failed")

  monkeypatch.setattr(connect_outbound, "_write_pid", fail_pid_write)
  try:
    connect_outbound._reconcile_once()

    assert len(started) == 1
    assert started[0].poll() is not None
    assert owned == {}
    assert not connect_outbound._pid_path(profile_id).exists()
    meta = json.loads(
      connect_outbound._meta_path(profile_id).read_text(encoding="utf-8"),
    )
    assert meta["status"] == "error"
  finally:
    for process in started:
      if process.poll() is None:
        process.kill()
      process.wait(timeout=5)


def test_outbound_runner_killed_by_a_signal_keeps_access_and_relaunches(
  tmp_path, monkeypatch,
):
  profiles = tmp_path / "outbound"
  monkeypatch.setattr(connect_outbound, "_profiles_dir", lambda: profiles)
  killed = "o_" + "7" * 16
  connect_outbound._atomic_json(connect_outbound._meta_path(killed), {
    "id": killed, "base_url": "https://friend.example", "status": "active",
  })

  class Owned:
    def poll(self):
      return -9

  owned = {killed: Owned()}
  monkeypatch.setattr(connect_outbound, "_owned_processes", owned)
  monkeypatch.setattr(connect_outbound, "_process_alive", lambda _profile_id: False)
  launched = []
  monkeypatch.setattr(
    connect_outbound, "_launch",
    lambda profile_id, *args: launched.append(profile_id),
  )
  monkeypatch.setattr(connect_outbound, "_download_relaunch_runners", dict)
  monkeypatch.setattr(connect_outbound, "_kill_backoff", {})
  clock = [1000.0]
  monkeypatch.setattr(connect_outbound.time, "monotonic", lambda: clock[0])

  connect_outbound._reconcile_once()
  connect_outbound._reconcile_once()
  # Relaunch waits out the backoff instead of spinning on every pass.
  assert launched == []
  clock[0] += connect_outbound._RECONCILE_SECONDS
  connect_outbound._reconcile_once()

  meta = json.loads(connect_outbound._meta_path(killed).read_text(encoding="utf-8"))
  assert meta["status"] == "active"
  assert launched == [killed]

  # Each further kill doubles the wait, up to the cap.
  first = connect_outbound._record_kill(killed)
  second = connect_outbound._record_kill(killed)
  assert second == 2 * first
  for _ in range(20):
    last = connect_outbound._record_kill(killed)
  assert last == connect_outbound._KILL_BACKOFF_MAX_SECONDS


def test_outbound_reconnect_relaunches_a_stopped_connection_with_its_pairing(
  tmp_path, monkeypatch,
):
  profiles = tmp_path / "outbound"
  monkeypatch.setattr(connect_outbound, "_profiles_dir", lambda: profiles)
  stopped, unpaired = "o_" + "8" * 16, "o_" + "9" * 16
  for profile_id in (stopped, unpaired):
    connect_outbound._atomic_json(connect_outbound._meta_path(profile_id), {
      "id": profile_id, "base_url": "https://friend.example", "status": "error",
    })
  config = connect_outbound._runner_config_path(stopped)
  config.parent.mkdir(parents=True, exist_ok=True)
  config.write_text(json.dumps({
    "url": "https://friend.example", "token": "t", "host_id": "h",
  }), encoding="utf-8")
  monkeypatch.setattr(connect_outbound, "_owned_processes", {})
  monkeypatch.setattr(connect_outbound, "_process_alive", lambda _profile_id: False)
  launched = []
  monkeypatch.setattr(
    connect_outbound, "_launch", lambda profile_id, *args: launched.append(profile_id),
  )

  connect_outbound._reconnect_profile(stopped)
  with pytest.raises(connect_outbound.OutboundConnectError):
    connect_outbound._reconnect_profile(unpaired)
  # Reconnecting a connection that is already running leaves it alone.
  monkeypatch.setattr(connect_outbound, "_process_alive", lambda profile_id: profile_id == stopped)
  monkeypatch.setattr(
    connect_outbound, "_stop_process_tree",
    lambda profile_id: (_ for _ in ()).throw(AssertionError("stopped a live runner")),
  )
  assert connect_outbound._reconnect_profile(stopped)["online"] is True

  def status(profile_id):
    return json.loads(
      connect_outbound._meta_path(profile_id).read_text(encoding="utf-8"),
    )["status"]

  assert launched == [stopped]
  assert status(stopped) == "active"
  assert status(unpaired) == "error"


def test_outbound_routes_use_connect_manage_capability(
  client, auth, monkeypatch,
):
  public = {
    "id": "o_0123456789abcdef",
    "label": "Alex",
    "target": "friend.example",
    "status": "active",
    "online": True,
    "created_at": 1,
  }
  # Profile files are read under the outbound lock pairing also holds, so
  # the listing runs off the event loop.
  listed_on_loop = []

  def list_profiles():
    try:
      asyncio.get_running_loop()
      listed_on_loop.append(True)
    except RuntimeError:
      listed_on_loop.append(False)
    return [public]

  monkeypatch.setattr(connect_outbound, "list_profiles", list_profiles)

  denied = _app_auth(client, auth, granted=False)
  assert client.get("/api/connect/outbound", headers=denied).status_code == 403
  granted = _app_auth(client, auth, granted=True)
  assert client.get("/api/connect/outbound", headers=granted).json() == {
    "connections": [public], "agent_access": True,
  }
  assert listed_on_loop == [False]


def test_outbound_mutations_require_permission_and_report_domain_failures(
  client, auth, monkeypatch,
):
  denied = _app_auth(client, auth, granted=False)
  body = {
    "label": "Shared access",
    "command": "curl -fsSL https://friend.example/api/connect/i/ABCD-EFGH | sh",
  }
  path = "/api/connect/outbound"
  assert client.post(path, headers=denied, json=body).status_code == 403
  assert client.delete(path + "/o_0123456789abcdef", headers=denied).status_code == 403
  assert client.post(path + "/o_0123456789abcdef/reconnect", headers=denied).status_code == 403
  granted = _app_auth(client, auth, granted=True)

  async def unreconnectable(_profile_id):
    raise connect_outbound.OutboundConnectError("Remove it and grant access again.")

  monkeypatch.setattr(connect_outbound, "reconnect_profile", unreconnectable)
  response = client.post(path + "/o_0123456789abcdef/reconnect", headers=granted)
  assert response.status_code == 409
  assert response.json()["detail"] == "Remove it and grant access again."
  assert client.post(path, headers=granted, json={**body, "label": "  "}).status_code == 422

  async def rejected_pairing(_label, _command, agent=False):
    raise connect_outbound.OutboundConnectError("Pairing was rejected.")

  async def unconfirmed_revocation(_profile_id):
    return False

  monkeypatch.setattr(connect_outbound, "create_profile", rejected_pairing)
  monkeypatch.setattr(connect_outbound, "revoke_profile", unconfirmed_revocation)
  response = client.post(path, headers=granted, json=body)
  assert response.status_code == 400
  assert response.json()["detail"] == "Pairing was rejected."
  response = client.delete(path + "/o_0123456789abcdef", headers=granted)
  assert response.status_code == 200
  assert response.json() == {"ok": True, "remote_notified": False}


def test_pairing_code_exchange_is_rate_limited(client):
  for _ in range(10):
    response = client.post("/api/connect/pair", json={"code": "AAAA-AAAA"})
    assert response.status_code == 400

  blocked = client.post("/api/connect/pair", json={"code": "AAAA-AAAA"})

  assert blocked.status_code == 429


def test_app_token_requires_connect_manage(client, auth):
  denied = _app_auth(client, auth, granted=False)
  response = client.get("/api/connect/hosts", headers=denied)
  assert response.status_code == 403
  assert "permissions.connect_manage=true" in response.json()["detail"]

  granted = _app_auth(client, auth, granted=True)
  assert client.get("/api/connect/hosts", headers=granted).json() == {"hosts": []}
  created = client.post(
    "/api/connect/hosts", headers=granted, json={"name": "Workstation"},
  )
  assert created.status_code == 200
  assert created.json()["name"] == "Workstation"


def test_host_rename_updates_and_trims_the_name(client, auth):
  pairing, _ = _paired_host(client, auth, name="Old name")

  renamed = client.patch(
    f"/api/connect/hosts/{pairing['id']}",
    headers=auth,
    json={"name": "  New name  "},
  )

  assert renamed.status_code == 200, renamed.text
  assert renamed.json()["name"] == "New name"
  assert client.get(
    "/api/connect/hosts", headers=auth,
  ).json()["hosts"][0]["name"] == "New name"


def test_host_rename_rejects_empty_or_unknown_hosts(client, auth):
  pairing, _ = _paired_host(client, auth)

  empty = client.patch(
    f"/api/connect/hosts/{pairing['id']}",
    headers=auth,
    json={"name": "   "},
  )
  missing = client.patch(
    "/api/connect/hosts/h_0123456789abcdef",
    headers=auth,
    json={"name": "New name"},
  )

  assert empty.status_code == 400, empty.text
  assert missing.status_code == 404, missing.text


def test_pairing_accepts_the_code_without_its_hyphen(client, auth):
  pairing = client.post("/api/connect/hosts", headers=auth, json={}).json()

  paired = client.post(
    "/api/connect/pair",
    json={"code": pairing["pairing_code"].replace("-", "").lower()},
  )

  assert paired.status_code == 200, paired.text
  assert paired.json()["host_id"] == pairing["id"]


def test_shared_pairing_link_lasts_until_used_replaced_or_removed(
  client, auth, monkeypatch,
):
  created = client.post("/api/connect/hosts", headers=auth, json={}).json()
  sent = created["pairing_code"]
  assert created["expires_at"] == pytest.approx(time.time() + 7 * 86400, abs=60)
  # Days later, re-opening the command shows the same link and deadline instead
  # of silently breaking the one already sent.
  monkeypatch.setattr(connect_routes, "_now", lambda: time.time() + 6 * 86400)
  shown = client.get(f"/api/connect/hosts/{created['id']}/pairing", headers=auth)
  assert shown.json()["pairing_code"] == sent
  assert shown.json()["expires_at"] == created["expires_at"]

  replaced = client.post(
    f"/api/connect/hosts/{created['id']}/pairing", headers=auth,
  ).json()["pairing_code"]
  assert replaced != sent
  assert client.post("/api/connect/pair", json={"code": sent}).status_code == 400

  removed = client.post("/api/connect/hosts", headers=auth, json={}).json()
  assert client.delete(
    f"/api/connect/hosts/{removed['id']}", headers=auth,
  ).status_code in (200, 204)
  assert client.post(
    "/api/connect/pair", json={"code": removed["pairing_code"]},
  ).status_code == 400

  paired = client.post("/api/connect/pair", json={"code": replaced})
  assert paired.status_code == 200, paired.text
  assert client.post("/api/connect/pair", json={"code": replaced}).status_code == 400


def _age_pairing(host_id, **fields):
  record = connect_routes._load_host(host_id)
  record.pop("pairing_expires_at")
  record.update(fields)
  connect_routes._save_host(record)


@pytest.mark.parametrize("saved", [
  lambda now: {"pairing_expires_at": now - 60},
  # Saved while codes had no time limit: a week from the host entry.
  lambda now: {"created_at": now - 7 * 86400 - 60},
])
def test_an_unused_pairing_code_lapses_and_showing_it_again_makes_a_new_one(
  client, auth, saved,
):
  host = client.post("/api/connect/hosts", headers=auth, json={}).json()
  _age_pairing(host["id"], **saved(time.time()))

  assert client.post(
    "/api/connect/pair", json={"code": host["pairing_code"]},
  ).status_code == 400
  reshown = client.get(
    f"/api/connect/hosts/{host['id']}/pairing", headers=auth,
  ).json()
  assert reshown["pairing_code"] != host["pairing_code"]
  assert reshown["expires_at"] == pytest.approx(time.time() + 7 * 86400, abs=60)
  assert client.post(
    "/api/connect/pair", json={"code": reshown["pairing_code"]},
  ).status_code == 200


def test_a_recent_code_saved_without_a_time_limit_still_pairs(client, auth):
  host = client.post("/api/connect/hosts", headers=auth, json={}).json()
  _age_pairing(host["id"], created_at=time.time() - 6 * 86400)

  assert client.post(
    "/api/connect/pair", json={"code": host["pairing_code"]},
  ).status_code == 200


def test_a_dead_pairing_command_says_so_on_the_machine(monkeypatch):
  def refused(url, payload):
    raise urllib.error.HTTPError(url, 400, "Bad Request", None, None)

  monkeypatch.setattr(connect_runner, "_post", refused)
  with pytest.raises(ValueError, match="no longer works.*Ask for a new one"):
    connect_runner._pair("https://a.test", "AAAA-AAAA")


def test_pairing_is_one_time_and_delete_revokes_runner(client, auth):
  runner = client.get("/api/connect/runner")
  assert runner.status_code == 200
  assert runner.text.startswith("#!/usr/bin/env python3")

  created = client.post(
    "/api/connect/hosts", headers=auth, json={"name": "   "},
  )
  assert created.status_code == 200, created.text
  pairing = created.json()
  assert pairing["name"] == "My machine"
  assert pairing["pairing_code"] in pairing["install_command"]

  before = client.get("/api/connect/hosts", headers=auth).json()["hosts"]
  assert len(before) == 1
  public_host = before[0]
  assert public_host["id"] == pairing["id"]
  assert public_host["name"] == "My machine"
  assert public_host["paired"] is False
  assert public_host["online"] is False
  assert public_host["disconnect_command"] == (
    "python3 ~/.mobius-connect/runner.py --uninstall"
  )
  assert "pairing_code" not in public_host
  assert "token_sha256" not in public_host

  paired = client.post(
    "/api/connect/pair", json={"code": pairing["pairing_code"]},
  )
  assert paired.status_code == 200, paired.text
  runner_token = paired.json()["token"]
  assert client.post(
    "/api/connect/pair", json={"code": pairing["pairing_code"]},
  ).status_code == 400

  runner_auth = {"Authorization": f"Bearer {runner_token}"}
  assert client.post(
    "/api/connect/result", headers=runner_auth,
    json={"request_id": "not-pending"},
  ).status_code == 200

  blocked = client.delete(f"/api/connect/hosts/{pairing['id']}", headers=auth)
  assert blocked.status_code == 409
  assert "cannot stop its daemon" in blocked.json()["detail"]

  removed = client.delete(
    f"/api/connect/hosts/{pairing['id']}?force=true", headers=auth,
  )
  assert removed.status_code == 200
  assert removed.json()["daemon"] == "offline-manual"
  assert client.post(
    "/api/connect/result", headers=runner_auth,
    json={"request_id": "not-pending"},
  ).status_code == 401


@pytest.mark.asyncio
async def test_online_disconnect_waits_for_daemon_ack_before_revoking(client, auth):
  pairing, runner_token = _paired_host(client, auth)
  host_id = pairing["id"]
  channel = connect_routes._Channel()
  connect_routes._channels[host_id] = channel

  removing = asyncio.create_task(
    connect_routes.delete_host(host_id, _owner=object()),
  )
  event = await asyncio.wait_for(channel.queue.get(), timeout=1)
  assert event["type"] == "disconnect"
  channel.control_pending[event["request_id"]].set_result({
    "stdout": "Connect daemon removed.", "stderr": "", "exit_code": 0,
  })

  assert await removing == {"ok": True, "daemon": "acknowledged"}
  assert connect_routes._load_host(host_id) is None
  runner_auth = {"Authorization": f"Bearer {runner_token}"}
  assert client.post(
    "/api/connect/result", headers=runner_auth,
    json={"request_id": "revoked"},
  ).status_code == 401


@pytest.mark.asyncio
async def test_failed_daemon_cleanup_keeps_the_connection(client, auth):
  pairing, _ = _paired_host(client, auth)
  host_id = pairing["id"]
  channel = connect_routes._Channel()
  connect_routes._channels[host_id] = channel

  removing = asyncio.create_task(
    connect_routes.delete_host(host_id, _owner=object()),
  )
  event = await asyncio.wait_for(channel.queue.get(), timeout=1)
  channel.control_pending[event["request_id"]].set_result({
    "stdout": "", "stderr": "systemd disable failed", "exit_code": 1,
  })

  with pytest.raises(connect_routes.HTTPException) as raised:
    await removing
  assert raised.value.status_code == 502
  assert connect_routes._load_host(host_id) is not None
  assert host_id in connect_routes._channels


@pytest.mark.asyncio
async def test_unconfirmed_shutdown_keeps_the_connection(
  client, auth, monkeypatch,
):
  pairing, _ = _paired_host(client, auth)
  host_id = pairing["id"]
  channel = connect_routes._Channel()
  connect_routes._channels[host_id] = channel
  monkeypatch.setattr(connect_routes, "_DISCONNECT_ACK_TIMEOUT", 0.01)

  with pytest.raises(connect_routes.HTTPException) as raised:
    await connect_routes.delete_host(host_id, _owner=object())

  assert raised.value.status_code == 504
  assert connect_routes._load_host(host_id) is not None
  assert host_id in connect_routes._channels


def test_runner_remote_disconnect_removes_restart_registration(
  tmp_path: Path, monkeypatch,
):
  config = tmp_path / "config.json"
  runner = tmp_path / "runner.py"
  pid = tmp_path / "runner.pid"
  unit = tmp_path / "mobius-connect.service"
  for path in (config, runner, pid, unit):
    path.write_text("fixture", encoding="utf-8")
  monkeypatch.setattr(connect_runner, "CONFIG_PATH", str(config))
  monkeypatch.setattr(connect_runner, "RUNNER_PATH", str(runner))
  monkeypatch.setattr(connect_runner, "PID_PATH", str(pid))
  monkeypatch.setattr(connect_runner, "SYSTEMD_UNIT", str(unit))
  monkeypatch.setattr(connect_runner.platform, "system", lambda: "Linux")
  commands = []
  def record(command):
    commands.append(command)
    return SimpleNamespace(returncode=0, stdout="", stderr="")
  monkeypatch.setattr(connect_runner, "_run", record)

  connect_runner._uninstall_service(stop_running=False)

  assert ["systemctl", "--user", "disable", "mobius-connect.service"] in commands
  assert ["systemctl", "--user", "daemon-reload"] in commands
  assert not any("stop" in command for command in commands)
  assert all(not path.exists() for path in (config, runner, pid, unit))


def test_local_uninstall_can_revoke_its_server_connection(client, auth):
  pairing, runner_token = _paired_host(client, auth)
  runner_auth = {"Authorization": f"Bearer {runner_token}"}

  response = client.post("/api/connect/disconnect", headers=runner_auth, json={})

  assert response.status_code == 200
  assert client.get("/api/connect/hosts", headers=auth).json() == {"hosts": []}
  assert connect_routes._load_host(pairing["id"]) is None


def test_exec_rejects_an_offline_machine(client, auth):
  pairing, _ = _paired_host(client, auth)

  response = client.post(
    f"/api/connect/hosts/{pairing['id']}/exec",
    headers=auth,
    json={"cmd": "printf ready"},
  )

  assert response.status_code == 409
  assert response.json()["detail"] == "Workstation is offline right now."


def test_stale_runner_record_offers_an_offline_update(client, auth):
  pairing, _ = _paired_host(client, auth)
  host = connect_routes._load_host(pairing["id"])
  host["runner_protocol"] = 3
  connect_routes._save_host(host)

  public = client.get("/api/connect/hosts", headers=auth).json()["hosts"][0]

  assert public["online"] is False
  assert public["runner_update_available"] is True
  assert "--install" in public["update_command"]


@pytest.mark.parametrize(
  ("runner_release", "update_available"),
  [
    pytest.param(None, True, id="legacy-missing-release"),
    pytest.param(connect_runner.RUNNER_RELEASE, False, id="current-release"),
    pytest.param(connect_runner.RUNNER_RELEASE - 1, True, id="older-release"),
  ],
)
def test_compatible_runner_release_controls_update_offer(
  client, auth, runner_release, update_available,
):
  pairing, _ = _paired_host(client, auth)
  host = connect_routes._load_host(pairing["id"])
  host["runner_protocol"] = connect_runner.RUNNER_PROTOCOL_VERSION
  host["runner_release"] = runner_release
  host["runner_capabilities"] = list(connect_runner.RUNNER_CAPABILITIES)
  connect_routes._save_host(host)

  public = client.get("/api/connect/hosts", headers=auth).json()["hosts"][0]

  assert public["runner_release"] == runner_release
  assert public["runner_update_available"] is update_available
  assert (public["update_command"] is not None) is update_available


def test_old_transport_is_rejected_but_keeps_the_update_path(client, auth):
  pairing, runner_token = _paired_host(client, auth)

  response = client.get(
    "/api/connect/stream?protocol=3&platform=OldOS",
    headers={"Authorization": f"Bearer {runner_token}"},
  )

  assert response.status_code == 426
  assert "Update it in Connect" in response.json()["detail"]
  public = client.get("/api/connect/hosts", headers=auth).json()["hosts"][0]
  assert public["online"] is False
  assert public["runner_protocol"] == 3
  assert public["runner_update_available"] is True
  assert "--install" in public["update_command"]
  assert "/api/connect/socket" not in {
    route.path for route in connect_routes.router.routes
  }


@pytest.mark.asyncio
async def test_protocol_four_without_a_release_stays_online_and_offers_update(
  client, auth,
):
  pairing, runner_token = _paired_host(client, auth)

  async def receive():
    return {"type": "http.request", "body": b"", "more_body": False}

  request = Request({
    "type": "http",
    "method": "GET",
    "path": "/api/connect/stream",
    "query_string": b"protocol=4&platform=LegacyOS",
    "headers": [
      (b"authorization", f"Bearer {runner_token}".encode()),
    ],
  }, receive)

  response = await connect_routes.stream(request)
  host = connect_routes._load_host(pairing["id"])
  public = connect_routes._public_host(host)

  assert public["online"] is True
  assert public["runner_protocol"] == connect_runner.RUNNER_PROTOCOL_VERSION
  assert public["runner_release"] is None
  assert public["runner_update_available"] is True
  assert "--install" in public["update_command"]

  assert await response.body_iterator.__anext__() == ": connected\n\n"
  connect_routes._channels[pairing["id"]].closed.set()
  with pytest.raises(StopAsyncIteration):
    await response.body_iterator.__anext__()


@pytest.mark.asyncio
async def test_current_stream_rotates_without_losing_running_command(
  client, auth, monkeypatch,
):
  pairing, runner_token = _paired_host(client, auth)
  request_id = "0" * 16
  first = connect_routes._Channel()
  connect_routes._channels[pairing["id"]] = first
  caller = asyncio.create_task(connect_routes.exec_on_host(
    pairing["id"],
    connect_routes.ExecBody(
      cmd="printf rotating", timeout=30, request_id=request_id,
    ),
    _owner=object(),
  ))
  assert (await first.queue.get())["request_id"] == request_id
  connect_routes._mark_command_started(pairing["id"], request_id)

  monkeypatch.setattr(connect_routes, "_STREAM_ROTATION_SECONDS", 0.01)
  monkeypatch.setattr(connect_routes, "_HEARTBEAT_SECONDS", 0.01)

  async def receive():
    return {"type": "http.request", "body": b"", "more_body": False}

  request = Request({
    "type": "http",
    "method": "GET",
    "path": "/api/connect/stream",
    "query_string": (
      f"protocol=4&release={connect_runner.RUNNER_RELEASE}"
      f"&platform=TestOS%201&capability=parallel&capability=live_output"
      f"&capability=command_file&capability=inventory_body"
      f"&active_request_id={request_id}"
    ).encode(),
    "headers": [
      (b"authorization", f"Bearer {runner_token}".encode()),
    ],
  }, receive)
  response = await connect_routes.stream(request)
  current = connect_routes._channels[pairing["id"]]
  assert current is not first
  assert current.queue.get_nowait() == {"type": "hello", "live_output": True}
  assert current.queue.empty()
  host = connect_routes._load_host(pairing["id"])
  assert host["runner_protocol"] == 4
  assert host["runner_release"] == connect_runner.RUNNER_RELEASE
  assert host["platform"] == "TestOS 1"
  assert connect_routes._public_host(host)["runner_update_available"] is False

  # The rotated stream ends on its own; only heartbeats precede the end.
  sent = [item async for item in response.body_iterator]
  assert sent[0] == ": connected\n\n"
  assert set(sent[1:]) <= {": ping\n\n"}

  assert pairing["id"] not in connect_routes._channels
  assert connect_routes._find_command(pairing["id"], request_id) is not None
  assert not caller.done()
  host = connect_routes._load_host(pairing["id"])
  assert connect_routes._public_host(host)["runner_update_available"] is False
  connect_routes._runner_result(pairing["id"], connect_routes.ResultBody(
    request_id=request_id,
    stdout="rotating",
    exit_code=0,
    outcome="completed",
  ))
  assert (await caller)["stdout"] == "rotating"


@pytest.mark.asyncio
async def test_reconnect_keeps_one_command_and_returns_its_result(client, auth):
  pairing, _ = _paired_host(client, auth)
  request_id = "7" * 16
  first = connect_routes._Channel()
  connect_routes._channels[pairing["id"]] = first
  caller = asyncio.create_task(connect_routes.exec_on_host(
    pairing["id"],
    connect_routes.ExecBody(
      cmd="printf durable", timeout=30, request_id=request_id,
    ),
    _owner=object(),
  ))
  event = await first.queue.get()
  assert event["request_id"] == request_id
  connect_routes._mark_command_started(pairing["id"], request_id)

  connect_routes._channels.pop(pairing["id"])
  second = connect_routes._Channel()
  connect_routes._replace_channel(pairing["id"], second)
  connect_routes._reconcile_runner(pairing["id"], {
    "active_request_ids": [request_id], "pending_result_ids": [],
  })
  assert second.queue.empty()
  connect_routes._runner_result(pairing["id"], connect_routes.ResultBody(
    request_id=request_id,
    stdout="durable",
    exit_code=0,
    outcome="completed",
  ))
  response = await caller
  assert response["stdout"] == "durable"
  # The same stable id is an idempotent read of the retained result, not work.
  retry = await connect_routes.exec_on_host(
    pairing["id"],
    connect_routes.ExecBody(
      cmd="printf durable", timeout=30, request_id=request_id,
    ),
    _owner=object(),
  )
  assert retry == response
  with pytest.raises(connect_routes.HTTPException) as reused:
    await connect_routes.exec_on_host(
      pairing["id"],
      connect_routes.ExecBody(
        cmd="different work", timeout=30, request_id=request_id,
      ),
      _owner=object(),
    )
  assert reused.value.status_code == 409
  assert "different command" in reused.value.detail


@pytest.mark.asyncio
async def test_exec_correlates_the_runner_result(client, auth):
  pairing, _ = _paired_host(client, auth)
  channel = connect_routes._Channel()
  connect_routes._channels[pairing["id"]] = channel
  request_id = "a" * 16

  request = asyncio.create_task(connect_routes.exec_on_host(
    pairing["id"],
    connect_routes.ExecBody(
      cmd="printf ready", cwd="/tmp", timeout=7, request_id=request_id,
    ),
    _owner=object(),
  ))
  event = await asyncio.wait_for(channel.queue.get(), timeout=1)
  assert event["type"] == "exec"
  assert event["request_id"] == request_id
  assert event["cmd"] == "printf ready"
  assert event["cwd"] == "/tmp"
  assert event["timeout"] == 7
  assert event["not_after"] > time.time()
  connect_routes._mark_command_started(pairing["id"], request_id)
  connect_routes._finish_command(pairing["id"], request_id, {
    "stdout": "ready", "stderr": "", "exit_code": 0,
    "outcome": "completed",
  })

  assert await request == {
    "request_id": request_id,
    "stdout": "ready",
    "stderr": "",
    "exit_code": 0,
    "outcome": "completed",
    "truncated": False,
    "timed_out": False,
    "canceled": False,
  }
  assert connect_routes._host_commands(pairing["id"]) == {}


@pytest.mark.asyncio
async def test_protocol_four_carries_a_literal_script_separately(
  client, auth,
):
  pairing, _ = _paired_host(client, auth)
  channel = connect_routes._Channel()
  connect_routes._channels[pairing["id"]] = channel
  request_id = "d" * 16
  script = "set -eu\nname='$literal'\nprintf '%s\\n' \"$name\"\n"

  request = asyncio.create_task(connect_routes.exec_on_host(
    pairing["id"],
    connect_routes.ExecBody(
      script=script,
      shell="bash",
      cwd="/srv/app",
      timeout=7,
      request_id=request_id,
    ),
    _owner=object(),
  ))
  event = await asyncio.wait_for(channel.queue.get(), timeout=1)

  assert event["script"] == script
  assert event["shell"] == "bash"
  assert event["cwd"] == "/srv/app"
  assert "cmd" not in event
  [persisted] = connect_routes._load_host(pairing["id"])["active_commands"]
  assert persisted["script"] == script
  assert persisted["shell"] == "bash"

  connect_routes._mark_command_started(pairing["id"], request_id)
  [persisted] = connect_routes._load_host(pairing["id"])["active_commands"]
  assert "script" not in persisted
  assert "shell" not in persisted
  connect_routes._finish_command(pairing["id"], request_id, {
    "stdout": "$literal\n", "stderr": "", "exit_code": 0,
    "outcome": "completed",
  })
  assert (await request)["stdout"] == "$literal\n"


def test_exec_body_requires_exactly_one_work_form():
  with pytest.raises(ValueError, match="exactly one"):
    connect_routes.ExecBody()
  with pytest.raises(ValueError, match="exactly one"):
    connect_routes.ExecBody(cmd="echo ready", script="echo ready")
  with pytest.raises(ValueError, match="only valid with script"):
    connect_routes.ExecBody(cmd="echo ready", shell="bash")


@pytest.mark.asyncio
async def test_persisted_running_command_accepts_result_after_runtime_restart(
  client, auth,
):
  pairing, _ = _paired_host(client, auth)
  request_id = "8" * 16
  command = connect_routes._ActiveCommand(
    request_id,
    30,
    cmd="sensitive argument",
    started_at=time.time(),
    state="running",
  )
  connect_routes._host_commands(pairing["id"])[request_id] = command
  connect_routes._persist_commands(pairing["id"])
  [record] = connect_routes._load_host(pairing["id"])["active_commands"]
  assert "cmd" not in record

  # A backend restart drops futures and sockets, but the host record survives.
  connect_routes._commands.clear()
  connect_routes._host_id_by_token_hash.clear()
  channel = connect_routes._Channel()
  connect_routes._channels[pairing["id"]] = channel
  connect_routes._reconcile_runner(pairing["id"], {
    "active_request_ids": [],
    "pending_result_ids": [request_id],
  })
  assert channel.queue.empty()
  assert connect_routes._find_command(pairing["id"], request_id) is not None

  connect_routes._runner_result(pairing["id"], connect_routes.ResultBody(
    request_id=request_id,
    stdout="finished after restart",
    exit_code=0,
    outcome="completed",
  ))
  assert connect_routes._host_commands(pairing["id"]) == {}
  last = connect_routes.connect_output.finished(pairing["id"], request_id)
  assert last["result"]["stdout"] == "finished after restart"


@pytest.mark.asyncio
async def test_offline_cancel_is_delivered_when_current_runner_reconnects(
  client, auth,
):
  pairing, _ = _paired_host(client, auth)
  host = connect_routes._load_host(pairing["id"])
  host["runner_protocol"] = 4
  connect_routes._save_host(host)
  request_id = "6" * 16
  command = connect_routes._ActiveCommand(
    request_id, 30, started_at=time.time(), state="running",
  )
  connect_routes._host_commands(pairing["id"])[request_id] = command
  connect_routes._persist_commands(pairing["id"])

  response = await connect_routes.cancel_host_command(
    pairing["id"], request_id, _owner=object(),
  )
  assert response["state"] == "canceling"
  channel = connect_routes._Channel()
  connect_routes._channels[pairing["id"]] = channel
  connect_routes._reconcile_runner(pairing["id"], {
    "active_request_ids": [request_id],
    "pending_result_ids": [],
  })
  assert await channel.queue.get() == {
    "type": "cancel", "request_id": request_id,
  }


@pytest.mark.asyncio
async def test_exec_caps_large_output_and_reports_runner_timeout(client, auth):
  pairing, _ = _paired_host(client, auth)
  channel = connect_routes._Channel()
  connect_routes._channels[pairing["id"]] = channel
  request_id = "b" * 16
  request = asyncio.create_task(connect_routes.exec_on_host(
    pairing["id"],
    connect_routes.ExecBody(cmd="large command", request_id=request_id),
    _owner=object(),
  ))
  event = await asyncio.wait_for(channel.queue.get(), timeout=1)
  connect_routes._mark_command_started(pairing["id"], request_id)
  oversized = "head-" + ("x" * connect_routes._MAX_EXEC_STREAM) + "-tail"
  connect_routes._finish_command(pairing["id"], event["request_id"], {
    "stdout": oversized,
    "stderr": "runner timed out",
    "exit_code": 124,
    "outcome": "timed_out",
  })

  result = await request

  assert result["stdout"].startswith("head-")
  assert result["stdout"].endswith("-tail")
  assert "output truncated" in result["stdout"]
  assert len(result["stdout"]) == connect_routes._MAX_EXEC_STREAM
  assert result["stderr"] == "runner timed out"
  assert result["exit_code"] == 124
  assert result["truncated"] is True
  assert result["timed_out"] is True
  assert result["outcome"] == "timed_out"


def test_result_preserves_runner_reported_truncation():
  result = connect_routes._format_result("d" * 16, {
    "stdout": "already capped by runner",
    "stderr": "",
    "exit_code": 0,
    "outcome": "completed",
    "truncated": True,
  })

  assert result["stdout"] == "already capped by runner"
  assert result["truncated"] is True


@pytest.mark.asyncio
async def test_busy_host_rejects_work_instead_of_queueing_it(client, auth):
  pairing, _ = _paired_host(client, auth)
  channel = connect_routes._Channel()
  connect_routes._channels[pairing["id"]] = channel
  request_id = "c" * 16
  first = asyncio.create_task(connect_routes.exec_on_host(
    pairing["id"],
    connect_routes.ExecBody(cmd="first", request_id=request_id),
    _owner=object(),
  ))
  await asyncio.wait_for(channel.queue.get(), timeout=1)

  blocked = await connect_routes.exec_on_host(
    pairing["id"],
    connect_routes.ExecBody(cmd="must not queue", request_id="d" * 16),
    _owner=object(),
  )
  assert blocked.status_code == 409
  assert b"busy" in blocked.body and b"host_busy" in blocked.body
  assert channel.queue.empty()
  assert connect_routes._public_host(
    connect_routes._load_host(pairing["id"]),
  )["busy"] is True

  connect_routes._mark_command_started(pairing["id"], request_id)
  connect_routes._finish_command(pairing["id"], request_id, {
    "stdout": "", "stderr": "", "exit_code": 0,
    "outcome": "completed",
  })
  await first


@pytest.mark.asyncio
async def test_cancel_keeps_host_busy_until_runner_confirms_exit(client, auth):
  pairing, _ = _paired_host(client, auth)
  channel = connect_routes._Channel()
  connect_routes._channels[pairing["id"]] = channel
  request_id = "e" * 16
  running = asyncio.create_task(connect_routes.exec_on_host(
    pairing["id"],
    connect_routes.ExecBody(cmd="long task", request_id=request_id),
    _owner=object(),
  ))
  await asyncio.wait_for(channel.queue.get(), timeout=1)
  connect_routes._mark_command_started(pairing["id"], request_id)

  canceled = await connect_routes.cancel_host_command(
    pairing["id"], request_id, _owner=object(),
  )
  assert canceled["state"] == "canceling"
  assert await asyncio.wait_for(channel.queue.get(), timeout=1) == {
    "type": "cancel", "request_id": request_id,
  }
  assert connect_routes._find_command(pairing["id"], request_id).state == "canceling"

  connect_routes._finish_command(pairing["id"], request_id, {
    "stdout": "", "stderr": "command canceled", "exit_code": 130,
    "outcome": "canceled",
  })
  assert (await running)["canceled"] is True
  assert connect_routes._host_commands(pairing["id"]) == {}


@pytest.mark.asyncio
async def test_current_runner_keeps_retryable_result_after_server_timeout(
  client, auth, monkeypatch,
):
  pairing, _ = _paired_host(client, auth)
  channel = connect_routes._Channel()
  connect_routes._channels[pairing["id"]] = channel
  request_id = "4" * 16
  command = connect_routes._ActiveCommand(
    request_id, 1, started_at=time.time() - 2, state="running",
  )
  connect_routes._host_commands(pairing["id"])[request_id] = command
  connect_routes._persist_commands(pairing["id"])

  with pytest.raises(connect_routes.HTTPException) as raised:
    await connect_routes._await_command_result(pairing["id"], command)

  assert raised.value.status_code == 504
  assert await asyncio.wait_for(channel.queue.get(), timeout=1) == {
    "type": "cancel", "request_id": request_id,
  }
  [persisted] = connect_routes._load_host(pairing["id"])["active_commands"]
  assert persisted["state"] == "canceling"

  # Current runners retry terminal results after reconnect, so a long
  # transport loss must not be mistaken for a permanently lost result.
  connect_routes._commands.clear()
  connect_routes._host_id_by_token_hash.clear()
  monkeypatch.setattr(connect_routes, "_now", lambda: time.time() + 3600)
  assert connect_routes._public_host(
    connect_routes._load_host(pairing["id"]),
  )["busy"] is True
  connect_routes._runner_result(pairing["id"], connect_routes.ResultBody(
    request_id=request_id,
    stdout="reported after reconnect",
    exit_code=124,
    outcome="timed_out",
  ))
  assert connect_routes._host_commands(pairing["id"]) == {}
  assert connect_routes.connect_output.finished(
    pairing["id"], request_id,
  )["result"]["outcome"] == "timed_out"


@pytest.mark.asyncio
async def test_unacknowledged_dispatch_expires_and_sends_cancel(
  client, auth, monkeypatch,
):
  pairing, _ = _paired_host(client, auth)
  channel = connect_routes._Channel()
  connect_routes._channels[pairing["id"]] = channel
  request_id = "f" * 16
  monkeypatch.setattr(connect_routes, "_START_ACK_TIMEOUT", 0.01)
  dispatch_requested_at = time.time()
  request = asyncio.create_task(connect_routes.exec_on_host(
    pairing["id"],
    connect_routes.ExecBody(cmd="must expire", request_id=request_id),
    _owner=object(),
  ))
  dispatched = await asyncio.wait_for(channel.queue.get(), timeout=1)
  # The deliberately tiny deadline may pass while a busy test worker resumes
  # this coroutine. Verify that dispatch minted a forward deadline instead of
  # requiring it to still be in the future when the observer is scheduled.
  assert dispatched["not_after"] > dispatch_requested_at

  raised = await request
  assert raised.status_code == 504
  assert b"did not start" in raised.body
  assert b"command_expired" in raised.body
  assert await asyncio.wait_for(channel.queue.get(), timeout=1) == {
    "type": "cancel", "request_id": request_id,
  }
  assert connect_routes._host_commands(pairing["id"]) == {}
  assert connect_routes.connect_output.finished(
    pairing["id"], request_id,
  )["result"]["outcome"] == "expired"


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [True, False])
async def test_cancel_before_start_finishes_canceled_at_once(client, auth, stream):
  pairing, runner_token = _paired_host(client, auth)
  channel = connect_routes._Channel()
  connect_routes._channels[pairing["id"]] = channel
  request_id = "a1" * 8
  caller = asyncio.create_task(connect_routes.exec_on_host(
    pairing["id"],
    connect_routes.ExecBody(cmd="never starts", request_id=request_id, stream=stream),
    _owner=object(),
  ))
  assert (await asyncio.wait_for(channel.queue.get(), timeout=1))["type"] == "exec"

  canceled = await connect_routes.cancel_host_command(
    pairing["id"], request_id, _owner=object(),
  )

  assert canceled["state"] == "finished"
  reply = await asyncio.wait_for(caller, timeout=1)
  if stream:
    assert reply == {"request_id": request_id, "state": "finished"}
  else:
    assert reply["outcome"] == "canceled" and reply["canceled"] is True
  assert await asyncio.wait_for(channel.queue.get(), timeout=1) == {
    "type": "cancel", "request_id": request_id,
  }
  assert connect_routes._host_commands(pairing["id"]) == {}
  assert connect_routes.connect_output.finished(
    pairing["id"], request_id,
  )["result"]["outcome"] == "canceled"
  # A late start acknowledgement is refused, so the runner never spawns it.
  late_start = client.post(
    "/api/connect/state",
    headers={"Authorization": f"Bearer {runner_token}"},
    json={"request_id": request_id, "state": "started"},
  )
  assert late_start.status_code == 409


@pytest.mark.asyncio
async def test_removing_a_host_answers_every_waiting_caller(client, auth):
  pairing, _ = _paired_host(client, auth)
  host = connect_routes._load_host(pairing["id"])
  host["runner_capabilities"] = ["parallel"]
  connect_routes._save_host(host)
  channel = connect_routes._Channel()
  connect_routes._channels[pairing["id"]] = channel
  running_id, starting_id = "b1" * 8, "b2" * 8
  running = asyncio.create_task(connect_routes.exec_on_host(
    pairing["id"],
    connect_routes.ExecBody(cmd="long task", request_id=running_id),
    _owner=object(),
  ))
  await asyncio.wait_for(channel.queue.get(), timeout=1)
  connect_routes._mark_command_started(pairing["id"], running_id)
  starting = asyncio.create_task(connect_routes.exec_on_host(
    pairing["id"],
    connect_routes.ExecBody(cmd="not yet started", request_id=starting_id),
    _owner=object(),
  ))
  await asyncio.wait_for(channel.queue.get(), timeout=1)

  connect_routes._forget_host(pairing["id"])

  for caller in (running, starting):
    result = await asyncio.wait_for(caller, timeout=1)
    assert result["outcome"] == "lost"
    assert "removed" in result["stderr"]


@pytest.mark.asyncio
async def test_a_replaced_stream_answers_a_waiting_disconnect(client, auth):
  pairing, _ = _paired_host(client, auth)
  channel = connect_routes._Channel()
  connect_routes._channels[pairing["id"]] = channel
  waiting = asyncio.create_task(connect_routes._ask_runner_to_disconnect(channel))
  assert (await asyncio.wait_for(channel.queue.get(), timeout=1))["type"] == "disconnect"

  connect_routes._replace_channel(pairing["id"], connect_routes._Channel())

  with pytest.raises(connect_routes.HTTPException) as raised:
    await asyncio.wait_for(waiting, timeout=1)
  assert raised.value.status_code == 502
  assert "closed before it confirmed" in raised.value.detail


def test_incompatible_runner_finishes_the_commands_it_replaced(client, auth):
  pairing, runner_token = _paired_host(client, auth)
  request_id = "c1" * 8
  connect_routes._host_commands(pairing["id"])[request_id] = (
    connect_routes._ActiveCommand(
      request_id, 30, started_at=time.time(), state="running",
    )
  )
  connect_routes._persist_commands(pairing["id"])

  response = client.get(
    "/api/connect/stream?protocol=3",
    headers={"Authorization": f"Bearer {runner_token}"},
  )

  assert response.status_code == 426
  assert connect_routes._host_commands(pairing["id"]) == {}
  assert connect_routes.connect_output.finished(
    pairing["id"], request_id,
  )["result"]["outcome"] == "lost"


def test_stray_incompatible_runner_does_not_end_the_current_runners_work(client, auth):
  pairing, runner_token = _paired_host(client, auth)
  request_id = "c2" * 8
  connect_routes._channels[pairing["id"]] = connect_routes._Channel()
  connect_routes._host_commands(pairing["id"])[request_id] = (
    connect_routes._ActiveCommand(
      request_id, 30, started_at=time.time(), state="running",
    )
  )
  connect_routes._persist_commands(pairing["id"])

  response = client.get(
    "/api/connect/stream?protocol=3",
    headers={"Authorization": f"Bearer {runner_token}"},
  )

  assert response.status_code == 426
  assert request_id in connect_routes._host_commands(pairing["id"])
  assert connect_routes.connect_output.finished(pairing["id"], request_id) is None


def test_stray_incompatible_runner_leaves_the_current_runners_details(client, auth):
  pairing, runner_token = _paired_host(client, auth)
  host = connect_routes._load_host(pairing["id"])
  host.update(
    runner_protocol=connect_routes._RUNNER_PROTOCOL_VERSION,
    runner_capabilities=["parallel"], platform="Linux 6",
  )
  connect_routes._save_host(host)
  connect_routes._channels[pairing["id"]] = connect_routes._Channel()

  response = client.get(
    "/api/connect/stream?protocol=3&platform=OldOS",
    headers={"Authorization": f"Bearer {runner_token}"},
  )

  assert response.status_code == 426
  kept = connect_routes._load_host(pairing["id"])
  assert kept["runner_protocol"] == connect_routes._RUNNER_PROTOCOL_VERSION
  assert kept["runner_capabilities"] == ["parallel"]
  assert kept["platform"] == "Linux 6"


@pytest.mark.asyncio
async def test_never_started_command_at_result_deadline_finishes_expired(
  client, auth, monkeypatch,
):
  pairing, _ = _paired_host(client, auth)
  monkeypatch.setattr(connect_routes, "_RESULT_GRACE_SECONDS", 0)
  request_id = "e1" * 8
  command = connect_routes._ActiveCommand(
    request_id, 1, cmd="never confirmed", created_at=time.time() - 5,
  )
  connect_routes._host_commands(pairing["id"])[request_id] = command
  connect_routes._persist_commands(pairing["id"])

  with pytest.raises(connect_routes.HTTPException) as raised:
    await connect_routes._await_command_result(pairing["id"], command)

  assert raised.value.status_code == 504
  assert connect_routes._host_commands(pairing["id"]) == {}
  assert connect_routes.connect_output.finished(
    pairing["id"], request_id,
  )["result"]["outcome"] == "expired"


def test_a_stray_registry_file_does_not_break_the_host_list(client, auth):
  pairing, _ = _paired_host(client, auth)
  (connect_routes._hosts_dir() / "legacy.json").write_text('{"id": "legacy"}')

  response = client.get("/api/connect/hosts", headers=auth)

  assert response.status_code == 200, response.text
  assert [host["id"] for host in response.json()["hosts"]] == [pairing["id"]]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process-group contract")
def test_runner_timeout_terminates_the_entire_command_tree(tmp_path: Path, monkeypatch):
  """A timed-out command must not leave descendants running on the machine."""
  marker = tmp_path / "descendant-finished"
  descendant = (
    "import pathlib,time; time.sleep(1.5); "
    f"pathlib.Path({str(marker)!r}).touch()"
  )
  launcher = (
    "import subprocess,sys; "
    f"subprocess.Popen([sys.executable, '-c', {descendant!r}])"
  )
  # The launcher and its shell both exit immediately. The descendant retains
  # their captured pipes, reproducing the case where checking only the shell's
  # status would mistake a still-running command tree for completed work.
  cmd = f"{shlex.quote(sys.executable)} -c {shlex.quote(launcher)}"

  result = _run_command_through_runner(cmd, monkeypatch, timeout=1)

  assert result["stdout"] == ""
  assert "timed out" in result["stderr"]
  assert result["exit_code"] == 124
  assert result["timed_out"] is True
  time.sleep(0.6)
  assert not marker.exists()


def _run_command_through_runner(cmd, monkeypatch, *, timeout):
  finished = threading.Event()
  results = []

  def post(url, payload, **_kwargs):
    if url.endswith("/result"):
      results.append(payload)
      finished.set()
    return {"ok": True}

  monkeypatch.setattr(connect_runner, "_post", post)
  runner = connect_runner._CommandRunner("https://example.test", "token")
  runner.start({
    "request_id": "runner-test-command", "cmd": cmd,
    "timeout": timeout, "not_after": time.time() + 5,
  })
  assert finished.wait(10), "runner did not report a final result"
  return results[0]


def test_runner_does_not_mislabel_command_exit_124_as_timeout(monkeypatch):
  result = _run_command_through_runner("exit 124", monkeypatch, timeout=1)

  assert result["stdout"] == ""
  assert result["stderr"] == ""
  assert result["exit_code"] == 124
  assert result["timed_out"] is False


def test_runner_uses_standard_urllib_for_protocol_four_stream(monkeypatch):
  opened = []
  posted = []

  class Stream:
    def __enter__(self):
      return self

    def __exit__(self, *_args):
      return False

    def __iter__(self):
      return iter([
        b'data: {"type":"disconnect","request_id":"abcd"}\n\n',
      ])

  def fake_urlopen(request, **kwargs):
    opened.append((request, kwargs))
    return Stream()

  monkeypatch.setattr(connect_runner, "_open_url", fake_urlopen)
  monkeypatch.setattr(
    connect_runner, "_uninstall_service", lambda stop_running: None,
  )
  # The disconnected connection is the last one, so the whole service is torn
  # down and the runner reports the daemon removed.
  monkeypatch.setattr(
    connect_runner, "_remove_connection", lambda url, host_id: 0,
  )
  monkeypatch.setattr(
    connect_runner, "_post",
    lambda url, payload, token=None, context=None: posted.append((url, payload, token)),
  )

  connect_runner._serve_connection(
    {"url": "https://mobius.test", "host_id": "h_a", "token": "secret"},
  )

  request, kwargs = opened[0]
  assert request.full_url.startswith(
    "https://mobius.test/api/connect/stream?"
    f"protocol={connect_runner.RUNNER_PROTOCOL_VERSION}"
    f"&release={connect_runner.RUNNER_RELEASE}&platform=",
  )
  assert request.get_header("Authorization") == "Bearer secret"
  assert request.get_header("Accept") == "text/event-stream"
  assert kwargs["timeout"] == connect_runner.STREAM_READ_TIMEOUT_SECONDS
  assert posted == [(
    "https://mobius.test/api/connect/result",
    {
      "request_id": "abcd",
      "stdout": "Connect daemon removed.",
      "stderr": "",
      "exit_code": 0,
    },
    "secret",
  )]


def test_connections_normalizes_legacy_and_multi_formats():
  # A pre-multi-connection config kept one connection at the top level.
  legacy = {"url": "https://a.test", "host_id": "h_a", "token": "ta"}
  assert connect_runner._connections(legacy) == [
    {"url": "https://a.test", "host_id": "h_a", "token": "ta", "name": None},
  ]
  # The multi-connection list is preserved; entries without creds are dropped.
  multi = {
    "connections": [
      {"url": "https://a.test", "host_id": "h_a", "token": "ta", "name": "A"},
      {"url": "https://b.test", "host_id": "h_b", "token": "tb"},
      {"host_id": "h_c"},
    ],
  }
  conns = connect_runner._connections(multi)
  assert [c["url"] for c in conns] == ["https://a.test", "https://b.test"]
  assert connect_runner._connections({}) == []


def test_pair_is_additive_across_instances(tmp_path, monkeypatch):
  monkeypatch.setattr(connect_runner, "CONFIG_DIR", str(tmp_path))
  monkeypatch.setattr(
    connect_runner, "CONFIG_PATH", str(tmp_path / "config.json"),
  )
  responses = {
    "https://a.test/api/connect/pair": {
      "host_id": "h_a", "token": "ta", "name": "A",
    },
    "https://b.test/api/connect/pair": {
      "host_id": "h_b", "token": "tb", "name": "B",
    },
  }
  monkeypatch.setattr(
    connect_runner, "_post", lambda url, payload, token=None: responses[url],
  )

  # Pairing a second instance keeps the first: one machine, two Mobius.
  connect_runner._pair("https://a.test", "AAAA-AAAA")
  connect_runner._pair("https://b.test", "BBBB-BBBB")
  assert sorted(c["host_id"] for c in connect_runner._connections()) == [
    "h_a", "h_b",
  ]

  # Re-pairing the same instance refreshes its token in place, no duplicate.
  responses["https://a.test/api/connect/pair"] = {
    "host_id": "h_a", "token": "ta2", "name": "A",
  }
  connect_runner._pair("https://a.test", "AAAA-AAAA")
  conns = connect_runner._connections()
  assert len(conns) == 2
  assert next(c for c in conns if c["host_id"] == "h_a")["token"] == "ta2"


def test_connection_mutations_hold_a_cross_process_file_lock(tmp_path, monkeypatch):
  monkeypatch.setattr(connect_runner, "CONFIG_DIR", str(tmp_path))
  monkeypatch.setattr(
    connect_runner, "CONFIG_PATH", str(tmp_path / "config.json"),
  )
  calls = []

  class Fcntl:
    LOCK_EX = "exclusive"
    LOCK_UN = "unlock"

    @staticmethod
    def flock(fd, operation):
      calls.append((fd, operation))

  monkeypatch.setattr(connect_runner, "fcntl", Fcntl)
  connect_runner._add_connection({
    "url": "https://a.test", "host_id": "h_a", "token": "ta",
  })
  connect_runner._remove_connection("https://a.test", "h_a")

  assert [operation for _fd, operation in calls] == [
    Fcntl.LOCK_EX, Fcntl.LOCK_UN, Fcntl.LOCK_EX, Fcntl.LOCK_UN,
  ]
  assert (tmp_path / "config.json.lock").exists()


def test_connection_mutations_lock_and_unlock_the_same_windows_byte(
  tmp_path, monkeypatch,
):
  monkeypatch.setattr(connect_runner, "CONFIG_DIR", str(tmp_path))
  monkeypatch.setattr(
    connect_runner, "CONFIG_PATH", str(tmp_path / "config.json"),
  )
  calls = []

  class Msvcrt:
    LK_NBLCK = "lock"
    LK_UNLCK = "unlock"

    @staticmethod
    def locking(fd, operation, length):
      calls.append((fd, operation, length))

  monkeypatch.setattr(connect_runner, "fcntl", None)
  monkeypatch.setattr(connect_runner, "msvcrt", Msvcrt)
  connect_runner._add_connection({
    "url": "https://a.test", "host_id": "h_a", "token": "ta",
  })

  assert [call[1:] for call in calls] == [
    (Msvcrt.LK_NBLCK, 1), (Msvcrt.LK_UNLCK, 1),
  ]
  assert (tmp_path / "config.json.lock").read_bytes() == b"\0"


def test_runner_disconnect_scopes_to_one_of_several_connections(monkeypatch):
  posted = []
  uninstalled = []

  class Stream:
    def __enter__(self):
      return self

    def __exit__(self, *_args):
      return False

    def __iter__(self):
      return iter([b'data: {"type":"disconnect","request_id":"z"}\n\n'])

  monkeypatch.setattr(
    connect_runner, "_open_url", lambda request, **kwargs: Stream(),
  )
  monkeypatch.setattr(
    connect_runner, "_uninstall_service",
    lambda stop_running: uninstalled.append(True),
  )
  # A second connection remains, so the shared service stays installed.
  monkeypatch.setattr(
    connect_runner, "_remove_connection", lambda url, host_id: 1,
  )
  monkeypatch.setattr(
    connect_runner, "_post",
    lambda url, payload, token=None, context=None: posted.append(payload),
  )

  connect_runner._serve_connection(
    {"url": "https://a.test", "host_id": "h_a", "token": "ta"},
  )
  assert uninstalled == []
  assert posted == [{
    "request_id": "z",
    "stdout": "Disconnected from https://a.test.",
    "stderr": "",
    "exit_code": 0,
  }]


def test_runner_refuses_expired_command_without_spawning(
  monkeypatch,
):
  monkeypatch.setattr(
    connect_runner, "_spawn_command",
    lambda *args, **kwargs: pytest.fail("expired command was spawned"),
  )
  runner = connect_runner._CommandRunner("https://mobius.test", "token")
  monkeypatch.setattr(runner, "_wake_result_worker", lambda: None)
  reported = threading.Event()
  original_post_result = runner._post_result

  def post_result(*args, **kwargs):
    original_post_result(*args, **kwargs)
    reported.set()

  monkeypatch.setattr(runner, "_post_result", post_result)

  runner.start({
    "request_id": "1" * 16,
    "cmd": "must not run",
    "timeout": 30,
    "not_after": time.time() - 1,
  })
  assert reported.wait(2)

  messages = runner.pending_messages()
  assert messages[-1]["outcome"] == "expired"
  assert messages[-1]["exit_code"] == 124
  assert runner.active == {}


def test_runner_retries_a_result_until_ordinary_https_succeeds(monkeypatch):
  attempts = []
  first_attempt = threading.Event()
  second_attempt = threading.Event()

  def post(_url, payload, token=None, context=None):
    attempts.append((payload, token))
    if len(attempts) == 1:
      first_attempt.set()
      raise urllib.error.URLError("rotating")
    second_attempt.set()
    return {"ok": True}

  monkeypatch.setattr(connect_runner, "_post", post)
  runner = connect_runner._CommandRunner("https://mobius.test", "token")
  request_id = "4" * 16
  runner._post_result(
    connect_runner._Command(request_id, 30), "ready", "", 0, "completed",
  )
  assert first_attempt.wait(2)
  with runner.flush_lock:
    pass

  active_ids, pending_ids = runner.snapshot()
  assert active_ids == []
  assert pending_ids == [request_id]
  assert len(runner.pending_messages()) == 1

  runner._wake_result_worker()
  assert second_attempt.wait(2)
  with runner.flush_lock:
    pass
  assert runner.pending_messages() == []
  assert len(attempts) == 2


def test_runner_finishes_into_pending_result_atomically(monkeypatch):
  runner = connect_runner._CommandRunner("https://example.test", "token")
  command = connect_runner._Command("a" * 16, 30)
  runner.active[command.request_id] = command
  monkeypatch.setattr(runner, "_wake_result_worker", lambda: None)

  runner._post_result(command, "done", "", 0, "completed")

  active_ids, pending_ids = runner.snapshot()
  assert active_ids == []
  assert pending_ids == [command.request_id]


def test_runner_ignores_duplicate_delivery_of_an_accepted_request(monkeypatch):
  runner = connect_runner._CommandRunner("https://example.test", "token")
  spawned = []
  ack_started = threading.Event()
  release_ack = threading.Event()
  spawned_event = threading.Event()
  def spawn(cmd, cwd, *, before_spawn):
    before_spawn()
    spawned.append((cmd, cwd))
    spawned_event.set()
    return object(), None
  monkeypatch.setattr(
    connect_runner,
    "_spawn_command",
    spawn,
  )
  def post_started(_request_id):
    ack_started.set()
    assert release_ack.wait(2)
  monkeypatch.setattr(runner, "_post_started", post_started)
  monkeypatch.setattr(runner, "_wait", lambda _record: None)
  event = {
    "request_id": "b" * 16,
    "cmd": "do it once",
    "cwd": None,
    "timeout": 30,
    "not_after": time.time() + 10,
  }

  runner.start(event)
  assert ack_started.wait(2)
  runner.start(event)
  release_ack.set()
  assert spawned_event.wait(2)

  assert spawned == [("do it once", None)]
  assert list(runner.active) == [event["request_id"]]
  assert runner.pending_messages() == []
  runner.active[event["request_id"]].output.close()


def test_runner_runs_commands_in_parallel_without_queueing(monkeypatch):
  runner = connect_runner._CommandRunner("https://a.test", "ta")
  spawned = []
  both_spawned = threading.Event()
  def spawn(cmd, cwd, *, before_spawn):
    before_spawn()
    spawned.append((cmd, cwd))
    if len(spawned) == 2:
      both_spawned.set()
    return object(), None
  monkeypatch.setattr(
    connect_runner,
    "_spawn_command",
    spawn,
  )
  monkeypatch.setattr(runner, "_post_started", lambda _request_id: None)
  monkeypatch.setattr(runner, "_wait", lambda _record: None)

  for request_id, cmd in (("1" * 16, "first"), ("2" * 16, "second")):
    runner.start({
      "request_id": request_id,
      "cmd": cmd,
      "timeout": 30,
      "not_after": time.time() + 10,
    })
  assert both_spawned.wait(2)

  # Both start at once; neither waits behind the other.
  assert sorted(spawned) == [("first", None), ("second", None)]
  assert runner.snapshot() == (["1" * 16, "2" * 16], [])
  assert runner.pending_messages() == []

  # Cancelling one exact command leaves the other running.
  first = runner.active["1" * 16]
  monkeypatch.setattr(
    connect_runner, "_terminate_process_tree", lambda _proc: None,
  )
  assert runner.cancel("1" * 16) is True
  assert first.stop_reason == "canceled"
  assert runner.active["2" * 16].stop_reason is None
  for command in runner.active.values():
    command.output.close()


def test_runner_keeps_literal_script_off_the_process_command_line(monkeypatch):
  runner = connect_runner._CommandRunner("https://example.test", "token")
  spawned = []
  spawned_event = threading.Event()
  script = "for value in '$literal' one; do printf '%s\\n' \"$value\"; done\n"

  def spawn(cmd, cwd, *, script=None, shell=None, before_spawn):
    before_spawn()
    spawned.append((cmd, cwd, script, shell))
    spawned_event.set()
    return object(), None

  monkeypatch.setattr(connect_runner, "_spawn_command", spawn)
  monkeypatch.setattr(runner, "_post_started", lambda _request_id: None)
  monkeypatch.setattr(runner, "_wait", lambda _record: None)

  runner.start({
    "request_id": "e" * 16,
    "script": script,
    "shell": "bash",
    "cwd": "/srv/app",
    "timeout": 30,
    "not_after": time.time() + 10,
  })
  assert spawned_event.wait(2)

  assert spawned == [(None, "/srv/app", script, "bash")]
  assert runner.active["e" * 16].stdin_text == script
  runner.active["e" * 16].output.close()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell contract")
def test_runner_executes_literal_posix_script_through_stdin():
  script = "name='$literal'\nfor value in \"$name\" two; do printf '<%s>\\n' \"$value\"; done\n"
  proc, _command_file = connect_runner._spawn_command(
    None, None, script=script, shell="sh",
  )

  stdout, stderr = proc.communicate(input=script.encode(), timeout=2)

  assert proc.args == ["sh"]
  assert stdout == b"<$literal>\n<two>\n"
  assert stderr == b""
  assert proc.returncode == 0


def test_windows_children_get_no_console_window(monkeypatch):
  # The background runner has no console, so Windows would open a visible
  # window for every child unless it is told not to.
  calls = []

  class FakeProc:
    pid = 4321

  def fake_popen(command, **kwargs):
    calls.append(("popen", kwargs.get("creationflags")))
    return FakeProc()

  def fake_run(command, **kwargs):
    calls.append(("run", kwargs.get("creationflags")))

  monkeypatch.setattr(connect_runner.os, "name", "nt")
  monkeypatch.setattr(connect_runner, "_NO_WINDOW", 0x08000000)
  monkeypatch.setattr(
    connect_runner.subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200, raising=False,
  )
  monkeypatch.setattr(connect_runner.subprocess, "Popen", fake_popen)
  monkeypatch.setattr(connect_runner.subprocess, "run", fake_run)

  connect_runner._spawn_command("echo hi", None)
  connect_runner._run(["taskkill", "/PID", "4321", "/T", "/F"])

  assert calls == [("popen", 0x200 | 0x08000000), ("run", 0x08000000)]


def test_windows_literal_script_uses_a_fixed_powershell_argv():
  argv = connect_runner._script_argv(None, is_windows=True)
  assert argv[:-1] == [
    "powershell.exe",
    "-NoLogo",
    "-NoProfile",
    "-NonInteractive",
    "-Command",
  ]
  assert argv[-1] == connect_runner._POWERSHELL_STDIN_BOOTSTRAP
  assert "FromBase64String" in argv[-1]
  assert connect_runner._script_argv("pwsh", is_windows=True)[0] == "pwsh"
  with pytest.raises(ValueError, match="powershell or pwsh"):
    connect_runner._script_argv("cmd.exe", is_windows=True)


def test_windows_literal_script_stdin_is_unicode_safe_ascii():
  script = "Write-Output 'café 🛰 $literal'\n"
  encoded = connect_runner._script_input(script, is_windows=True)

  assert encoded.isascii()
  assert connect_runner.base64.b64decode(encoded).decode("utf-8") == script
  assert connect_runner._script_input(script, is_windows=False) == script


def test_runner_rechecks_expiry_after_start_ack_before_spawning(monkeypatch):
  clock = iter((100.0, 100.0, 102.0))
  # Replace this module's clock reference rather than mutating the process-wide
  # time module that pytest and database teardown also use.
  monkeypatch.setattr(
    connect_runner, "time", SimpleNamespace(time=lambda: next(clock)),
  )
  monkeypatch.setattr(
    connect_runner.subprocess, "Popen",
    lambda *args, **kwargs: pytest.fail("late command was spawned"),
  )

  runner = connect_runner._CommandRunner("https://mobius.test", "token")
  reported = threading.Event()
  monkeypatch.setattr(runner, "_post_started", lambda _id: None)
  monkeypatch.setattr(runner, "_wake_result_worker", reported.set)

  runner.start({
    "request_id": "3" * 16,
    "cmd": "must not run after a slow acknowledgement",
    "timeout": 30,
    "not_after": 101.0,
  })
  assert reported.wait(2)

  messages = runner.pending_messages()
  assert [message["type"] for message in messages] == ["result"]
  assert messages[-1]["outcome"] == "expired"
  assert runner.active == {}


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX cancellation timing")
def test_runner_cancel_stops_process_tree_and_reports_once(monkeypatch):
  runner = connect_runner._CommandRunner("https://mobius.test", "token")
  process_started = threading.Event()
  reported = threading.Event()
  supervise = connect_runner._supervise_process

  def process_ready(*args, **kwargs):
    process_started.set()
    return supervise(*args, **kwargs)

  monkeypatch.setattr(connect_runner, "_supervise_process", process_ready)
  monkeypatch.setattr(runner, "_post_started", lambda _id: None)
  monkeypatch.setattr(runner, "_wake_result_worker", reported.set)
  request_id = "2" * 16
  started = time.monotonic()
  runner.start({
    "request_id": request_id,
    "cmd": f'"{sys.executable}" -c "import time; time.sleep(30)"',
    "timeout": 30,
    "not_after": time.time() + 5,
  })
  assert process_started.wait(2)
  assert runner.cancel(request_id) is True
  assert reported.wait(2)
  results = runner.pending_messages()

  assert len(results) == 1
  assert results[0]["outcome"] == "canceled"
  assert results[0]["exit_code"] == 130
  assert time.monotonic() - started < 3
  assert runner.active == {}


def test_runner_systemd_update_restarts_the_existing_service(
  tmp_path, monkeypatch,
):
  commands = []
  monkeypatch.setattr(
    connect_runner, "SYSTEMD_UNIT", str(tmp_path / "mobius-connect.service"),
  )
  monkeypatch.setattr(connect_runner, "RUNNER_PATH", "/tmp/runner.py")

  def fake_run(command):
    commands.append(command)
    return SimpleNamespace(returncode=0, stderr="")

  monkeypatch.setattr(connect_runner, "_run", fake_run)

  assert connect_runner._install_systemd("/usr/bin/python3") is True
  assert ["systemctl", "--user", "enable", "mobius-connect.service"] in commands
  assert ["systemctl", "--user", "restart", "mobius-connect.service"] in commands


def test_manifest_requires_boolean_connect_permission():
  manifest = {
    "id": "connect",
    "name": "Connect",
    "version": "0.1.0",
    "description": "Pair an external machine.",
    "entry": "index.jsx",
    "permissions": {"connect_manage": "yes"},
  }
  with pytest.raises(ManifestContractError, match="connect_manage"):
    validate_manifest_contract(manifest)


def test_connect_manage_reaches_a_ledgered_database(tmp_path: Path):
  eng = create_engine(f"sqlite:///{tmp_path / 'ledgered-apps.db'}")
  with eng.begin() as conn:
    conn.execute(text(
      "CREATE TABLE apps ("
      "id INTEGER PRIMARY KEY, name VARCHAR(255), slug VARCHAR(128), "
      "token_nonce VARCHAR(32), capability_contract JSON)"
    ))
    conn.execute(text(
      "CREATE TABLE schema_migrations ("
      "version VARCHAR(128) PRIMARY KEY, applied_at TIMESTAMP NOT NULL)"
    ))
    for version in (
      "0001_legacy_schema_convergence",
      "0002_chat_run_goal_objective",
      "0003_chat_run_root_identity",
      "0004_app_identity_required",
      "0005_connectors",
      "0006_connector_capability_identity",
      "0007_chat_has_messages",
      "0008_chat_search_documents",
      "0009_app_connections_manage",
      "0010_chat_pending_question_id",
      "0011_delegation_parent_wake",
      "0012_connector_oauth_gcloud",
      "0013_app_hosted_publication",
      "0014_chat_run_goal_plan",
      "0015_chat_run_goal_identity",
    ):
      conn.execute(text(
        "INSERT INTO schema_migrations (version, applied_at) "
        "VALUES (:version, '2026-08-22 00:00:00')"
      ), {"version": version})

  run_migrations(eng)
  columns = {column["name"] for column in inspect(eng).get_columns("apps")}
  assert "connect_manage" in columns
  assert "0016_app_connect_manage" in {
    entry["version"] for entry in schema_migration_history(eng)
  }


@pytest.mark.parametrize("url", [
  "https://mobius.example",
  "https://mobius.example:8443/base",
  "http://localhost:8000",
  "http://127.0.0.1:8000",
  "http://[::1]:8000",
])
def test_connect_runner_accepts_credential_safe_base_urls(url):
  assert connect_runner._validated_base_url(url + "/") == url


@pytest.mark.parametrize("url", [
  "http://mobius.example",
  "http://localhost.example",
  "file:///tmp/runner.py",
  "https://",
  "https://:443",
  "https://user:password@mobius.example",
  "https://mobius.example?redirect=elsewhere",
  "https://mobius.example/#fragment",
  "mobius.example",
])
def test_connect_runner_rejects_urls_that_can_leak_or_redirect_credentials(url):
  with pytest.raises(ValueError):
    connect_runner._validated_base_url(url)


def test_connect_runner_identifies_every_urllib_request(monkeypatch):
  opened = []

  class Opener:
    def open(self, request, timeout):
      opened.append((request, timeout))
      return object()

  monkeypatch.setattr(
    connect_runner.urllib.request,
    "build_opener",
    lambda *_handlers: Opener(),
  )

  connect_runner._open_url(
    "https://mobius.example/api/connect/runner",
    timeout=30,
  )
  explicit = connect_runner.urllib.request.Request(
    "https://mobius.example/api/connect/pair",
    headers={"User-Agent": "connect-test/1"},
  )
  connect_runner._open_url(explicit, timeout=15)

  generated, generated_timeout = opened[0]
  assert isinstance(generated, connect_runner.urllib.request.Request)
  assert generated.get_header("User-agent") == (
    f"mobius-connect/{connect_runner.RUNNER_RELEASE} "
    f"(protocol/{connect_runner.RUNNER_PROTOCOL_VERSION}; "
    "+https://github.com/mobius-os/mobius)"
  )
  assert generated_timeout == 30
  assert opened[1][0].get_header("User-agent") == "connect-test/1"
  assert opened[1][1] == 15


def test_connect_runner_never_redirects_an_authenticated_request():
  request = connect_runner.urllib.request.Request(
    "https://mobius.example/api/connect/result",
    headers={"Authorization": "Bearer secret"},
  )

  redirected = connect_runner._NoRedirect().redirect_request(
    request,
    None,
    302,
    "Found",
    {},
    "https://elsewhere.example/collect",
  )

  assert redirected is None


def test_outbound_runner_env_excludes_backend_secrets(monkeypatch, tmp_path):
  """The outbound runner serves commands from the remote instance, so its
  environment must not carry this backend's secrets."""
  monkeypatch.setattr(connect_outbound, "_profile_dir", lambda pid: tmp_path / pid)
  monkeypatch.setenv("SECRET_KEY", "super-secret-signing-key")
  monkeypatch.setenv("MOBIUS_SSO_CLIENT_SECRET", "sso-secret")
  monkeypatch.setenv("DATABASE_URL", "postgres://user:pw@host/db")
  monkeypatch.setenv("PATH", "/usr/bin:/bin")
  monkeypatch.setenv("LANG", "en_US.UTF-8")
  monkeypatch.setenv("SSL_CERT_FILE", "/etc/private-ca.pem")
  monkeypatch.setenv("SSL_CERT_DIR", "/etc/private-ca.d")

  env = connect_outbound._runner_env("o_test")

  assert "SECRET_KEY" not in env
  assert "MOBIUS_SSO_CLIENT_SECRET" not in env
  assert "DATABASE_URL" not in env
  assert not any(k.startswith("MOBIUS_") for k in env)
  assert env["PATH"] == "/usr/bin:/bin"
  assert env["LANG"] == "en_US.UTF-8"
  assert env["SSL_CERT_FILE"] == "/etc/private-ca.pem"
  assert env["SSL_CERT_DIR"] == "/etc/private-ca.d"
  assert env["HOME"] == str(tmp_path / "o_test" / "home")
  assert env["XDG_CONFIG_HOME"] == str(tmp_path / "o_test" / "home" / ".config")

def test_serve_connection_retries_after_auth_rejection(monkeypatch):
  """A 401/403 must not permanently drop a connection. A transient auth failure
  (e.g. during a deploy) should be retried with backoff, not silently
  abandoned while the runner's other connections keep working."""
  opened = []
  posted = []

  class DisconnectStream:
    def __enter__(self):
      return self

    def __exit__(self, *exc):
      return False

    def __iter__(self):
      return iter([b'data: {"type":"disconnect","request_id":"z"}\n\n'])

  def fake_urlopen(request, **kwargs):
    opened.append(request)
    if len(opened) == 1:
      raise urllib.error.HTTPError(
        request.full_url, 401, "Unauthorized", {}, None,
      )
    return DisconnectStream()

  monkeypatch.setattr(connect_runner, "_open_url", fake_urlopen)
  monkeypatch.setattr(connect_runner.time, "sleep", lambda *_: None)
  monkeypatch.setattr(
    connect_runner, "_uninstall_service", lambda stop_running: None,
  )
  monkeypatch.setattr(
    connect_runner, "_remove_connection", lambda url, host_id: 0,
  )
  monkeypatch.setattr(
    connect_runner, "_post",
    lambda url, payload, token=None, context=None: posted.append(payload),
  )

  connect_runner._serve_connection(
    {"url": "https://mobius.test", "host_id": "h_a", "token": "secret"},
  )

  # Reconnected after the 401 instead of returning on the first attempt.
  assert len(opened) == 2
  assert posted and posted[-1]["stdout"] == "Connect daemon removed."


def test_serve_connection_retries_when_proxy_stops_forwarding_heartbeats(
  monkeypatch,
):
  """A proxy-held socket must not keep an instance offline forever after its
  backend restarts. Missing several server heartbeats reopens the stream."""
  opened = []
  posted = []

  class StalledStream:
    def __enter__(self):
      return self

    def __exit__(self, *exc):
      return False

    def __iter__(self):
      raise connect_runner.socket.timeout("proxy retained a dead stream")

  class DisconnectStream:
    def __enter__(self):
      return self

    def __exit__(self, *exc):
      return False

    def __iter__(self):
      return iter([b'data: {"type":"disconnect","request_id":"z"}\n\n'])

  def fake_urlopen(request, **kwargs):
    opened.append((request, kwargs))
    return StalledStream() if len(opened) == 1 else DisconnectStream()

  monkeypatch.setattr(connect_runner, "_open_url", fake_urlopen)
  monkeypatch.setattr(connect_runner.time, "sleep", lambda *_: None)
  monkeypatch.setattr(
    connect_runner, "_uninstall_service", lambda stop_running: None,
  )
  monkeypatch.setattr(
    connect_runner, "_remove_connection", lambda url, host_id: 0,
  )
  monkeypatch.setattr(
    connect_runner, "_post",
    lambda url, payload, token=None, context=None: posted.append(payload),
  )

  connect_runner._serve_connection(
    {"url": "https://mobius.test", "host_id": "h_a", "token": "secret"},
  )

  assert len(opened) == 2
  assert all(
    kwargs["timeout"] == connect_runner.STREAM_READ_TIMEOUT_SECONDS
    for _request, kwargs in opened
  )
  assert posted and posted[-1]["stdout"] == "Connect daemon removed."


def test_serve_connection_stops_before_opening_a_removed_connection(monkeypatch):
  stop_event = connect_runner.threading.Event()
  stop_event.set()
  monkeypatch.setattr(
    connect_runner,
    "_open_url",
    lambda *args, **kwargs: pytest.fail("removed connection opened a stream"),
  )

  connect_runner._serve_connection({
    "url": "https://removed.test", "host_id": "h_removed", "token": "token",
  }, stop_event=stop_event)


def test_serve_connection_stops_from_inside_a_live_stream(monkeypatch):
  stop_event = connect_runner.threading.Event()
  opened = []
  sleeps = []

  class HeartbeatStream:
    def __enter__(self):
      return self

    def __exit__(self, *exc):
      return False

    def __iter__(self):
      stop_event.set()
      yield b": heartbeat\n\n"

  def fake_open(request, **kwargs):
    opened.append(request.full_url)
    return HeartbeatStream()

  monkeypatch.setattr(connect_runner, "_open_url", fake_open)
  monkeypatch.setattr(connect_runner.time, "sleep", sleeps.append)

  connect_runner._serve_connection({
    "url": "https://live.test", "host_id": "h_live", "token": "token",
  }, stop_event=stop_event)

  assert len(opened) == 1
  assert sleeps == []


def test_serve_connection_reconnects_immediately_after_healthy_rotation(
  monkeypatch,
):
  """The server's planned stream rotation must not manufacture an offline
  interval while the runner is otherwise healthy."""
  opened = []
  sleeps = []
  posted = []

  class RotatedStream:
    def __enter__(self):
      return self

    def __exit__(self, *exc):
      return False

    def __iter__(self):
      return iter([b": ping\n\n"])

  class DisconnectStream:
    def __enter__(self):
      return self

    def __exit__(self, *exc):
      return False

    def __iter__(self):
      return iter([b'data: {"type":"disconnect","request_id":"z"}\n\n'])

  def fake_open(request, **kwargs):
    opened.append(request.full_url)
    return RotatedStream() if len(opened) == 1 else DisconnectStream()

  monkeypatch.setattr(connect_runner, "_open_url", fake_open)
  monkeypatch.setattr(connect_runner, "STREAM_HEALTHY_SECONDS", 0)
  monkeypatch.setattr(connect_runner.time, "sleep", sleeps.append)
  monkeypatch.setattr(
    connect_runner, "_uninstall_service", lambda stop_running: None,
  )
  monkeypatch.setattr(
    connect_runner, "_remove_connection", lambda url, host_id: 0,
  )
  monkeypatch.setattr(
    connect_runner, "_post",
    lambda url, payload, token=None, context=None: posted.append(payload),
  )

  connect_runner._serve_connection({
    "url": "https://live.test", "host_id": "h_live", "token": "token",
  })

  assert len(opened) == 2
  assert sleeps == []
  assert posted and posted[-1]["stdout"] == "Connect daemon removed."


def test_serve_connection_backs_off_across_slow_open_then_early_eof(
  monkeypatch,
):
  """Handshake time must not make an immediate EOF look like a healthy stream."""
  opened = []
  sleeps = []
  clock = {"now": 0}

  def fake_monotonic():
    return clock["now"]

  class ClosedStream:
    def __enter__(self):
      return self

    def __exit__(self, *exc):
      return False

    def __iter__(self):
      return iter(())

  class DisconnectStream:
    def __enter__(self):
      return self

    def __exit__(self, *exc):
      return False

    def __iter__(self):
      return iter([b'data: {"type":"disconnect","request_id":"z"}\n\n'])

  def fake_open(request, **kwargs):
    opened.append(request.full_url)
    if len(opened) <= 3:
      # Every response takes longer than the health window to open, then ends
      # immediately. Handshake time must not reset accumulated backoff.
      clock["now"] += 20
      return ClosedStream()
    return DisconnectStream()

  monkeypatch.setattr(connect_runner, "_open_url", fake_open)
  monkeypatch.setattr(connect_runner.time, "monotonic", fake_monotonic)
  monkeypatch.setattr(connect_runner.time, "sleep", sleeps.append)
  monkeypatch.setattr(
    connect_runner, "_uninstall_service", lambda stop_running: None,
  )
  monkeypatch.setattr(
    connect_runner, "_remove_connection", lambda url, host_id: 0,
  )
  monkeypatch.setattr(connect_runner, "_post", lambda *args, **kwargs: None)

  connect_runner._serve_connection({
    "url": "https://live.test", "host_id": "h_live", "token": "token",
  })

  assert len(opened) == 4
  assert sleeps == [1, 2, 4]


def test_serve_connection_resets_backoff_after_healthy_stream_timeout(
  monkeypatch,
):
  """A long blocking read after health must retry as a later transport loss."""
  opened = []
  sleeps = []
  clock = {"now": 0}

  def fake_monotonic():
    return clock["now"]

  class ClosedStream:
    def __enter__(self):
      return self

    def __exit__(self, *exc):
      return False

    def __iter__(self):
      return iter(())

  class TimedOutStream:
    def __enter__(self):
      return self

    def __exit__(self, *exc):
      return False

    def __iter__(self):
      # No heartbeat arrived during the bounded read, but the stream had
      # already been open beyond the health window before it stalled.
      clock["now"] = 20
      raise connect_runner.socket.timeout("long read stalled")

  class DisconnectStream:
    def __enter__(self):
      return self

    def __exit__(self, *exc):
      return False

    def __iter__(self):
      return iter([b'data: {"type":"disconnect","request_id":"z"}\n\n'])

  def fake_open(request, **kwargs):
    opened.append(request.full_url)
    if len(opened) == 1:
      return ClosedStream()
    if len(opened) == 2:
      return TimedOutStream()
    return DisconnectStream()

  monkeypatch.setattr(connect_runner, "_open_url", fake_open)
  monkeypatch.setattr(connect_runner.time, "monotonic", fake_monotonic)
  monkeypatch.setattr(connect_runner.time, "sleep", sleeps.append)
  monkeypatch.setattr(
    connect_runner, "_uninstall_service", lambda stop_running: None,
  )
  monkeypatch.setattr(
    connect_runner, "_remove_connection", lambda url, host_id: 0,
  )
  monkeypatch.setattr(connect_runner, "_post", lambda *args, **kwargs: None)

  connect_runner._serve_connection({
    "url": "https://live.test", "host_id": "h_live", "token": "token",
  })

  assert len(opened) == 3
  assert sleeps == [1, 1]


def test_serve_all_respawns_and_stops_removed_connections(monkeypatch):
  """The supervisor must respawn a connection whose thread exits and signal a
  connection removed from config to stop, without respawning it afterwards."""
  a = {"url": "https://a.test", "host_id": "h_a", "token": "ta"}
  b = {"url": "https://b.test", "host_id": "h_b", "token": "tb"}

  created = []

  class FakeThread:
    def __init__(self, target=None, args=(), daemon=None, name=None):
      self.args = args
      self.name = name
      self._alive = True
      created.append(self)

    def start(self):
      pass

    def is_alive(self):
      return self._alive

  monkeypatch.setattr(connect_runner.threading, "Thread", FakeThread)

  # One config snapshot per supervisor iteration: both present, both present
  # (to test respawn), then B removed, then B removed.
  conn_seq = [[a, b], [a, b], [a], [a]]
  step = {"i": 0}
  monkeypatch.setattr(
    connect_runner, "_connections",
    lambda *args, **kw: list(conn_seq[min(step["i"], len(conn_seq) - 1)]),
  )

  def fake_sleep(_seconds):
    step["i"] += 1
    if step["i"] == 1:
      created[0]._alive = False   # A's first thread exits -> must respawn
    if step["i"] == 3:
      created[1]._alive = False   # B (already removed) finally dies -> dropped
    if step["i"] >= 4:
      raise KeyboardInterrupt     # end the supervisor loop cleanly
  monkeypatch.setattr(connect_runner.time, "sleep", fake_sleep)

  connect_runner._serve_all()

  names = [t.name for t in created]
  # A respawned after its thread exited; B spawned once and never respawned.
  assert names.count("mobius-connect-h_a") == 2
  assert names.count("mobius-connect-h_b") == 1
  # B's worker was signalled to stop when it left the config.
  b_thread = created[1]
  assert b_thread.name == "mobius-connect-h_b"
  assert b_thread.args[1].is_set()


def test_background_runner_hands_over_to_a_newer_one(monkeypatch, tmp_path):
  """Reinstalling replaces the background runner through its PID file, without
  signalling a PID that an unrelated process may have reused."""
  pid_path = tmp_path / "runner.pid"
  monkeypatch.setattr(connect_runner, "PID_PATH", str(pid_path))
  monkeypatch.setattr(
    connect_runner, "_connections", lambda *args, **kw: [{"host_id": "h_a"}],
  )
  started = []

  class FakeThread:
    def __init__(self, target=None, args=(), daemon=None, name=None):
      started.append(name)

    def start(self):
      pass

    def is_alive(self):
      return True

  monkeypatch.setattr(connect_runner.threading, "Thread", FakeThread)
  newer_pid = connect_runner.os.getpid() + 1
  pid_path.write_text(str(connect_runner.os.getpid()))

  def newer_runner_starts(_seconds):
    pid_path.write_text(str(newer_pid))
  monkeypatch.setattr(connect_runner.time, "sleep", newer_runner_starts)
  killed = []
  monkeypatch.setattr(connect_runner.os, "kill", lambda *args: killed.append(args))

  connect_runner._serve_all(background_service=True)

  assert started == ["mobius-connect-h_a"]
  assert killed == []
  assert pid_path.read_text() == str(newer_pid)


def test_malformed_host_id_is_rejected_before_touching_the_filesystem(client, auth):
  """An overlong or odd id is a 400, not an ENAMETOOLONG server error."""
  for host_id in ("a" * 300, ".hidden", "h_ok$"):
    response = client.get(f"/api/connect/hosts/{host_id}/commands", headers=auth)
    assert response.status_code == 400, response.text
  assert client.get("/api/connect/hosts/h_0123456789abcdef/commands", headers=auth).status_code == 404


@pytest.mark.asyncio
async def test_large_script_crosses_admission_and_executes_through_runner_stdin(
  client, auth,
):
  pairing, _ = _paired_host(client, auth)
  channel = connect_routes._Channel()
  connect_routes._channels[pairing["id"]] = channel
  request_id = "f" * 16
  script = "# café 🛰 '$literal'\n" * 20_000 + "printf '%s' '$literal café 🛰'\n"
  assert len(script.encode("utf-8")) > 64 * 1024

  request = asyncio.create_task(connect_routes.exec_on_host(
    pairing["id"],
    connect_routes.ExecBody(script=script, shell="bash", timeout=10, request_id=request_id),
    _owner=object(),
  ))
  event = await asyncio.wait_for(channel.queue.get(), timeout=1)
  assert event["script"] == script
  assert "cmd" not in event
  [persisted] = connect_routes._load_host(pairing["id"])["active_commands"]
  assert persisted["script"] == script
  proc, _command_file = connect_runner._spawn_command(
    None, event.get("cwd"), script=event["script"], shell=event["shell"],
  )
  connect_routes._mark_command_started(pairing["id"], request_id)
  stdout, stderr = await asyncio.to_thread(
    proc.communicate, input=event["script"].encode("utf-8"), timeout=5,
  )
  connect_routes._finish_command(pairing["id"], request_id, {
    "stdout": stdout.decode("utf-8"), "stderr": stderr.decode("utf-8"),
    "exit_code": proc.returncode, "outcome": "completed",
  })
  result = await request
  assert result["stdout"] == "$literal café 🛰"
  assert result["stderr"] == ""
  assert result["exit_code"] == 0


def test_inline_command_admission_uses_the_shared_body_budget_not_character_count():
  text = "echo ok\n#" + "é" * 100_000
  assert connect_routes.ExecBody(cmd=text).cmd == text


def test_script_requests_still_obey_the_shared_http_body_guard(client, auth):
  from app.main import _MAX_REQUEST_BODY_BYTES

  # Declared oversized bodies are rejected before validation or execution.
  response = client.post(
    "/api/connect/hosts/not-a-real-host/exec",
    headers={**auth, "Content-Length": str(_MAX_REQUEST_BODY_BYTES + 1)},
    json={"script": "echo must-not-run"},
  )
  assert response.status_code == 413, response.text
