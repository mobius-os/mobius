from __future__ import annotations

import importlib.util
import hashlib
import json
import os
import re
import signal
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest


BROKER_PATH = Path(__file__).parents[1] / "runtime" / "identity_broker.py"
ENTRYPOINT_PATH = Path(__file__).parents[1] / "scripts" / "entrypoint.sh"
SPEC = importlib.util.spec_from_file_location("mobius_identity_broker", BROKER_PATH)
assert SPEC and SPEC.loader
broker_module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(broker_module)


def test_entrypoint_scrubs_managed_credentials_before_starting_the_app():
  source = ENTRYPOINT_PATH.read_text()
  scrubbed = {
    word
    for line in source.splitlines()
    if line.strip().startswith("unset ")
    for word in line.split()[1:]
  }
  assert {"MOBIUS_SSO_CLIENT_SECRET", "MOBIUS_COMPUTE_INSTANCE_TOKEN"} <= scrubbed
  env_scrub = next(
    line for line in source.splitlines() if line.startswith('_env_scrub="')
  )
  assert "-u MOBIUS_SSO_CLIENT_SECRET" in env_scrub
  assert "-u MOBIUS_COMPUTE_INSTANCE_TOKEN" in env_scrub
  # A developer's staging launcher credential is the broker's alone too.
  for name in ("MOBIUS_STAGING_CLIENT_SECRET", "MOBIUS_STAGING_BOOTSTRAP"):
    assert name in scrubbed
    assert f"-u {name}" in env_scrub
  assert source.index("identity_broker &") < source.index(
    "unset MOBIUS_SSO_CLIENT_SECRET"
  ) < source.index("exec $_env_scrub uvicorn")


def test_served_tree_loses_group_write_after_boot_writers_before_validation():
  """A boot-time revert once left every rewritten file 0664 under su's
  user-private-group umask; the broker check then forced the baked floor on
  every later boot. Normalize after the last writer, before validation."""
  source = ENTRYPOINT_PATH.read_text()
  normalize = source.index("find /data/platform ! -type l -perm /022 -exec chmod go-w {} +")
  # The image's boot transaction (activate, guard, revert) is every writer.
  assert source.index("if ! _platform_boot activate 2>&1; then") < normalize
  assert source.index("elif _platform_boot revert 2>&1") < normalize
  assert source.rindex("_platform_boot guard") < normalize
  assert normalize < source.index("served_runtime_launcher.py \\\n       --check identity_broker")


def test_broker_and_app_consumers_share_the_root_owned_socket():
  backend = Path(__file__).parents[1]
  socket = "/run/mobius-identity-broker.sock"

  # The test runtime deliberately overrides the broker path so it cannot reach
  # a host-owned socket. Verify the production default from the module source.
  assert socket in BROKER_PATH.read_text(encoding="utf-8")
  for relative in ("app/runtime_identity.py", "scripts/entrypoint.sh"):
    source = (backend / relative).read_text(encoding="utf-8")
    assert socket in source
    assert "/data/run/mobius-identity-broker.sock" not in source
  # App broker clients resolve the socket only through runtime_identity.
  for relative in (
    "app/providers.py",
    "app/contribution_broker.py",
    "app/community_broker.py",
  ):
    source = (backend / relative).read_text(encoding="utf-8")
    assert "MOBIUS_IDENTITY_BROKER_SOCKET" not in source
    assert "mobius-identity-broker.sock" not in source


@pytest.fixture()
def broker(tmp_path, monkeypatch):
  private = tmp_path / "identity-broker"
  monkeypatch.setattr(broker_module, "PRIVATE_DIR", private)
  monkeypatch.setattr(broker_module, "KEY_PATH", private / "instance-ed25519.pem")
  monkeypatch.setattr(broker_module, "STATE_PATH", private / "identity.json")
  monkeypatch.setattr(broker_module, "INSTANCE_PATH", private / "instance-id")
  monkeypatch.setattr(
    broker_module, "PENDING_BOOTSTRAP_PATH", private / "pending-enrollment.jwt"
  )
  monkeypatch.setattr(
    broker_module, "OAUTH_STATE_PATH", private / "oauth-states.json"
  )
  monkeypatch.setattr(broker_module.os, "chown", lambda *_args: None)
  monkeypatch.delenv("MOBIUS_SSO_INSTANCE_ID", raising=False)
  value = broker_module.Broker()
  yield value
  value.close()


def test_private_key_and_identity_state_stay_root_only(broker):
  key_mode = stat.S_IMODE(broker_module.KEY_PATH.stat().st_mode)
  private_mode = stat.S_IMODE(broker_module.PRIVATE_DIR.stat().st_mode)

  assert key_mode == 0o600
  assert private_mode == 0o700
  public = broker.identity()
  assert public["linked"] is False
  assert set(public) == {
    "linked", "issuer", "subject", "instance_id", "key_generation",
    "public_key_jwk", "key_thumbprint",
  }
  assert "private" not in json.dumps(public).lower()


def test_private_directory_and_key_reject_precreated_symlinks(tmp_path, monkeypatch):
  private_target = tmp_path / "attacker-controlled"
  private_target.mkdir()
  private_link = tmp_path / "identity-broker-link"
  private_link.symlink_to(private_target, target_is_directory=True)
  monkeypatch.setattr(broker_module, "PRIVATE_DIR", private_link)

  with pytest.raises(RuntimeError, match="private directory is unsafe"):
    broker_module._prepare_private_dir()

  private = tmp_path / "identity-broker"
  private.mkdir(mode=0o700)
  outside_key = tmp_path / "known-key.pem"
  outside_key.write_text("attacker chosen")
  key_link = private / "instance-ed25519.pem"
  key_link.symlink_to(outside_key)
  monkeypatch.setattr(broker_module, "PRIVATE_DIR", private)
  monkeypatch.setattr(broker_module, "KEY_PATH", key_link)

  with pytest.raises(RuntimeError, match="file is unsafe"):
    broker_module._load_or_create_key()


def _legacy_state_paths(tmp_path, monkeypatch):
  private = tmp_path / "identity-broker"
  private.mkdir(mode=0o700)
  key = private / "instance-ed25519.pem"
  key.write_text("legacy-key", encoding="utf-8")
  key.chmod(0o600)
  owner = (os.getuid(), os.getgid())
  monkeypatch.setattr(broker_module, "PRIVATE_DIR", private)
  monkeypatch.setattr(broker_module, "KEY_PATH", key)
  monkeypatch.setattr(broker_module, "STATE_PATH", private / "identity.json")
  monkeypatch.setattr(broker_module, "INSTANCE_PATH", private / "instance-id")
  monkeypatch.setattr(
    broker_module, "PENDING_BOOTSTRAP_PATH", private / "pending-enrollment.jwt"
  )
  monkeypatch.setattr(
    broker_module, "OAUTH_STATE_PATH", private / "oauth-states.json"
  )
  monkeypatch.setattr(broker_module.os, "geteuid", lambda: 0)
  monkeypatch.setattr(
    broker_module.pwd, "getpwnam",
    lambda _name: SimpleNamespace(pw_uid=owner[0], pw_gid=owner[1]),
  )
  return private, key


def _record_adopted_inodes(monkeypatch, on_first_call=None):
  """Capture which inodes the root fixup targets, without needing real root."""
  adopted = []

  def fake_fchown(fd, uid, gid):
    if on_first_call is not None and not adopted:
      on_first_call()
    adopted.append((os.fstat(fd).st_ino, uid, gid))

  monkeypatch.setattr(broker_module.os, "fchown", fake_fchown)
  return adopted


def test_root_broker_reclaims_only_locked_down_legacy_state(tmp_path, monkeypatch):
  private, key = _legacy_state_paths(tmp_path, monkeypatch)
  oauth_state = private / "oauth-states.json"
  oauth_state.write_text("{}", encoding="utf-8")
  oauth_state.chmod(0o600)
  adopted = _record_adopted_inodes(monkeypatch)

  broker_module._reclaim_private_state_after_compat_chown()

  assert adopted == [
    (private.stat().st_ino, 0, 0),
    (key.stat().st_ino, 0, 0),
    (oauth_state.stat().st_ino, 0, 0),
  ]
  assert stat.S_IMODE(private.stat().st_mode) == 0o700
  assert stat.S_IMODE(key.stat().st_mode) == 0o600
  assert stat.S_IMODE(oauth_state.stat().st_mode) == 0o600


def test_root_broker_refuses_symlinked_legacy_state(tmp_path, monkeypatch):
  _private, key = _legacy_state_paths(tmp_path, monkeypatch)
  key.unlink()
  outside = tmp_path / "outside.pem"
  outside.write_text("do not adopt", encoding="utf-8")
  # Locked down like genuine state, so being a symlink is the only reason
  # this can be refused.
  outside.chmod(0o600)
  key.symlink_to(outside)
  adopted = _record_adopted_inodes(monkeypatch)

  with pytest.raises(RuntimeError, match="file is unsafe"):
    broker_module._reclaim_private_state_after_compat_chown()

  assert adopted == []


def test_root_broker_refuses_symlinked_private_directory(tmp_path, monkeypatch):
  private, _key = _legacy_state_paths(tmp_path, monkeypatch)
  outside = tmp_path / "outside-dir"
  outside.mkdir(mode=0o700)
  link = tmp_path / "identity-broker-link"
  link.symlink_to(outside, target_is_directory=True)
  monkeypatch.setattr(broker_module, "PRIVATE_DIR", link)
  adopted = _record_adopted_inodes(monkeypatch)

  with pytest.raises(RuntimeError, match="private directory is unsafe"):
    broker_module._reclaim_private_state_after_compat_chown()

  assert adopted == []
  assert stat.S_IMODE(private.stat().st_mode) == 0o700


def test_root_broker_fixup_survives_entry_swapped_after_validation(
  tmp_path, monkeypatch
):
  """A validated entry replaced mid-run must not redirect the root fixup."""
  private, key = _legacy_state_paths(tmp_path, monkeypatch)
  key_inode = key.stat().st_ino
  outside = tmp_path / "outside.pem"
  outside.write_text("do not adopt", encoding="utf-8")
  outside.chmod(0o644)

  def swap_key_for_symlink():
    key.unlink()
    key.symlink_to(outside)

  adopted = _record_adopted_inodes(monkeypatch, on_first_call=swap_key_for_symlink)

  broker_module._reclaim_private_state_after_compat_chown()

  assert adopted == [(private.stat().st_ino, 0, 0), (key_inode, 0, 0)]
  assert stat.S_IMODE(outside.stat().st_mode) == 0o644


def test_root_broker_refuses_linked_legacy_state(tmp_path, monkeypatch):
  _private, key = _legacy_state_paths(tmp_path, monkeypatch)
  key.unlink()
  outside = tmp_path / "outside"
  outside.write_text("do not adopt", encoding="utf-8")
  os.link(outside, key)

  with pytest.raises(RuntimeError, match="file is unsafe"):
    broker_module._reclaim_private_state_after_compat_chown()


def test_root_broker_refuses_permissive_legacy_state(tmp_path, monkeypatch):
  _private, key = _legacy_state_paths(tmp_path, monkeypatch)
  key.chmod(0o640)

  with pytest.raises(RuntimeError, match="file is unsafe"):
    broker_module._reclaim_private_state_after_compat_chown()


def test_root_broker_refuses_planted_fifo_without_stalling(tmp_path, monkeypatch):
  """The FIFO is refused, and opening it must not wait for a writer.

  A FIFO is the shape that isolates the S_ISREG guard: it has one link, the
  expected owner, and a private mode, so every other rejection clause passes
  it. A planted directory is already refused by the link check.
  """
  _private, key = _legacy_state_paths(tmp_path, monkeypatch)
  key.unlink()
  os.mkfifo(key, 0o600)
  adopted = _record_adopted_inodes(monkeypatch)

  def _stalled(_signum, _frame):
    raise AssertionError("opening the planted FIFO blocked on a writer")

  # Without O_NONBLOCK this open waits forever for a writer that never comes,
  # so fail the assertion instead of hanging the suite.
  previous = signal.signal(signal.SIGALRM, _stalled)
  signal.alarm(5)
  try:
    with pytest.raises(RuntimeError, match="file is unsafe"):
      broker_module._reclaim_private_state_after_compat_chown()
  finally:
    signal.alarm(0)
    signal.signal(signal.SIGALRM, previous)

  assert adopted == []


def test_oauth_state_rejects_a_precreated_symlink(broker, tmp_path):
  target = tmp_path / "attacker-oauth.json"
  target.write_text("{}", encoding="utf-8")
  broker_module.OAUTH_STATE_PATH.symlink_to(target)

  with pytest.raises(RuntimeError, match="file is unsafe"):
    broker._oauth_states()


def test_socket_parent_must_not_be_app_writable(tmp_path, monkeypatch):
  unsafe = tmp_path / "run"
  unsafe.mkdir(mode=0o777)
  unsafe.chmod(0o777)
  monkeypatch.setattr(
    broker_module, "SOCKET_PATH", unsafe / "mobius-identity-broker.sock"
  )

  with pytest.raises(RuntimeError, match="socket directory is unsafe"):
    broker_module._prepare_socket_dir()


def test_unlink_clears_only_matching_identity_and_keeps_instance_keys(broker):
  state = {
    "issuer": "https://www.mobius.you",
    "subject": "user_example",
    "instance_id": broker.instance_id,
    "key_thumbprint": broker.thumbprint(),
    "key_generation": 1,
  }
  broker_module._atomic_root_write(
    broker_module.STATE_PATH,
    json.dumps(state, separators=(",", ":")).encode(),
  )
  broker_module._atomic_root_write(broker_module.OAUTH_STATE_PATH, b"{}")
  broker.state = state
  key_before = broker_module.KEY_PATH.read_bytes()
  instance_before = broker.instance_id

  with pytest.raises(PermissionError):
    broker.unlink("another_user")
  assert broker.identity()["linked"] is True
  assert broker_module.STATE_PATH.exists()

  unlinked = broker.unlink("user_example")
  assert unlinked["linked"] is False
  assert not broker_module.STATE_PATH.exists()
  assert not broker_module.OAUTH_STATE_PATH.exists()
  assert broker_module.KEY_PATH.read_bytes() == key_before
  assert broker.instance_id == instance_before


def _unsigned_receipt(instance_id, *, expires_in=600, issuer=None):
  header = broker_module._b64(b'{"alg":"HS256","typ":"JWT"}')
  claims = {
    "instance_id": instance_id,
    "jti": "receipt_test_123456789",
    "exp": int(time.time()) + expires_in,
  }
  if issuer:
    claims["iss"] = issuer
  payload = broker_module._b64(json.dumps(claims).encode())
  return f"{header}.{payload}.signature"


STAGING_LAUNCHER = "https://staging.launcher.example"


@pytest.mark.parametrize(("environ", "expected"), [
  ({}, "https://www.mobius.you"),
  ({"MOBIUS_IDENTITY_ISSUER": ""}, "https://www.mobius.you"),
  ({"MOBIUS_IDENTITY_ISSUER": "HTTPS://WWW.MOBIUS.YOU/"}, "https://www.mobius.you"),
  # Managed sign-in alone never moves an installation to another launcher.
  ({"MOBIUS_SSO_ISSUER": STAGING_LAUNCHER}, "https://www.mobius.you"),
  ({"MOBIUS_IDENTITY_ISSUER": STAGING_LAUNCHER + "/"}, STAGING_LAUNCHER),
])
def test_only_the_explicit_identity_issuer_moves_an_instance_to_another_launcher(
  environ, expected,
):
  assert broker_module.launcher_origin(environ) == expected


def test_default_launcher_keeps_its_historical_link_files(tmp_path):
  for name in broker_module.LAUNCHER_FILES:
    assert broker_module.launcher_file(
      tmp_path, name, broker_module.DEFAULT_LAUNCHER
    ) == tmp_path / name


def test_each_other_launcher_gets_its_own_link_files(tmp_path):
  other = "https://other.launcher.example"
  for name in broker_module.LAUNCHER_FILES:
    staging = broker_module.launcher_file(tmp_path, name, STAGING_LAUNCHER)
    assert staging.parent == tmp_path
    assert staging != tmp_path / name
    assert staging.suffix == Path(name).suffix
    assert staging == broker_module.launcher_file(tmp_path, name, STAGING_LAUNCHER)
    assert staging != broker_module.launcher_file(tmp_path, name, other)


def _use_launcher(monkeypatch, launcher):
  private = broker_module.PRIVATE_DIR
  for attribute, name in (
    ("STATE_PATH", "identity.json"),
    ("PENDING_BOOTSTRAP_PATH", "pending-enrollment.jwt"),
    ("OAUTH_STATE_PATH", "oauth-states.json"),
  ):
    monkeypatch.setattr(
      broker_module, attribute,
      broker_module.launcher_file(private, name, launcher),
    )
  monkeypatch.setattr(broker_module, "IDENTITY_BASE_URL", launcher)


def test_linking_with_another_launcher_never_touches_the_default_link(
  broker, monkeypatch,
):
  production_link = json.dumps({
    "issuer": broker_module.DEFAULT_LAUNCHER,
    "subject": "user_example",
    "instance_id": broker.instance_id,
    "key_thumbprint": broker.thumbprint(),
    "key_generation": 1,
  }, separators=(",", ":")).encode()
  default_link_path = broker_module.STATE_PATH
  broker_module._atomic_root_write(default_link_path, production_link)

  _use_launcher(monkeypatch, STAGING_LAUNCHER)
  on_staging = broker_module.Broker()
  try:
    assert on_staging.identity()["linked"] is False
    posted = {}

    class Enrolled:
      def raise_for_status(self):
        return None

      def json(self):
        return {"identity": {
          "issuer": STAGING_LAUNCHER,
          "subject": "user_example",
          "instance_id": on_staging.instance_id,
          "key_thumbprint": on_staging.thumbprint(),
          "key_generation": 1,
        }}

    def post(url, **_kwargs):
      posted["url"] = url
      return Enrolled()

    monkeypatch.setattr(on_staging.client, "post", post)
    linked = on_staging.enroll(_unsigned_receipt(on_staging.instance_id))
    assert posted["url"] == STAGING_LAUNCHER + "/identity/runtime-enroll"
    assert linked["issuer"] == STAGING_LAUNCHER
    assert broker_module.STATE_PATH.exists()
    assert broker_module.STATE_PATH != default_link_path
    assert default_link_path.read_bytes() == production_link

    on_staging.unlink("user_example")
    assert default_link_path.read_bytes() == production_link
  finally:
    on_staging.close()

  _use_launcher(monkeypatch, broker_module.DEFAULT_LAUNCHER)
  back_on_production = broker_module.Broker()
  try:
    identity = back_on_production.identity()
    assert identity["linked"] is True
    assert identity["issuer"] == broker_module.DEFAULT_LAUNCHER
    assert default_link_path.read_bytes() == production_link
  finally:
    back_on_production.close()


def test_pending_enrollment_for_another_launcher_survives_a_switch_back(
  broker, monkeypatch,
):
  _use_launcher(monkeypatch, STAGING_LAUNCHER)
  staging_receipt = _unsigned_receipt(broker.instance_id)
  on_staging = broker_module.Broker()
  try:
    on_staging.queue_bootstrap(staging_receipt)
    staging_pending = broker_module.PENDING_BOOTSTRAP_PATH
  finally:
    on_staging.close()

  _use_launcher(monkeypatch, broker_module.DEFAULT_LAUNCHER)
  on_production = broker_module.Broker()
  try:
    on_production.state = {"subject": "user_example"}
    assert on_production.retry_pending_once() is True
    assert staging_pending.read_text() == staging_receipt
  finally:
    on_production.close()


def _link(broker, issuer):
  return json.dumps({
    "issuer": issuer,
    "subject": "user_example",
    "instance_id": broker.instance_id,
    "key_thumbprint": broker.thumbprint(),
    "key_generation": 1,
  }, separators=(",", ":")).encode()


def test_an_existing_link_with_another_launcher_survives_the_update(
  broker, monkeypatch,
):
  # Earlier versions saved every launcher's link under the historical name.
  historical = broker_module.STATE_PATH
  staging_link = _link(broker, STAGING_LAUNCHER)
  broker_module._atomic_root_write(historical, staging_link)

  _use_launcher(monkeypatch, STAGING_LAUNCHER)
  updated = broker_module.Broker()
  try:
    identity = updated.identity()
    assert identity["linked"] is True
    assert identity["issuer"] == STAGING_LAUNCHER
    assert broker_module.STATE_PATH.read_bytes() == staging_link
    assert not historical.exists()
  finally:
    updated.close()

  _use_launcher(monkeypatch, broker_module.DEFAULT_LAUNCHER)
  on_default = broker_module.Broker()
  try:
    assert on_default.identity()["linked"] is False
  finally:
    on_default.close()


def test_a_pending_enrollment_for_another_launcher_survives_the_update(
  broker, monkeypatch,
):
  historical = broker_module.PENDING_BOOTSTRAP_PATH
  receipt = _unsigned_receipt(broker.instance_id, issuer=STAGING_LAUNCHER)
  broker_module._atomic_root_write(historical, receipt.encode("ascii"))

  _use_launcher(monkeypatch, STAGING_LAUNCHER)
  updated = broker_module.Broker()
  try:
    assert not historical.exists()
    enrolled = []
    monkeypatch.setattr(updated, "enroll", enrolled.append)
    assert updated.retry_pending_once() is True
    assert enrolled == [receipt]
  finally:
    updated.close()


@pytest.mark.parametrize("issuer", [broker_module.DEFAULT_LAUNCHER, None])
def test_the_update_leaves_files_another_launcher_did_not_issue(
  broker, monkeypatch, issuer,
):
  link = _link(broker, issuer)
  receipt = _unsigned_receipt(broker.instance_id, issuer=issuer).encode("ascii")
  historical_link = broker_module.STATE_PATH
  historical_receipt = broker_module.PENDING_BOOTSTRAP_PATH
  broker_module._atomic_root_write(historical_link, link)
  broker_module._atomic_root_write(historical_receipt, receipt)

  _use_launcher(monkeypatch, STAGING_LAUNCHER)
  on_staging = broker_module.Broker()
  try:
    assert on_staging.identity()["linked"] is False
    assert on_staging.retry_pending_once() is False
    assert historical_link.read_bytes() == link
    assert historical_receipt.read_bytes() == receipt
    assert not broker_module.STATE_PATH.exists()
    assert not broker_module.PENDING_BOOTSTRAP_PATH.exists()
  finally:
    on_staging.close()


def test_the_update_never_replaces_a_launchers_own_link(broker, monkeypatch):
  historical = broker_module.STATE_PATH
  older = _link(broker, STAGING_LAUNCHER)
  broker_module._atomic_root_write(historical, older)
  _use_launcher(monkeypatch, STAGING_LAUNCHER)
  current = _link(broker, STAGING_LAUNCHER).replace(b"user_example", b"user_current")
  broker_module._atomic_root_write(broker_module.STATE_PATH, current)

  on_staging = broker_module.Broker()
  try:
    assert on_staging.identity()["subject"] == "user_current"
    assert broker_module.STATE_PATH.read_bytes() == current
    assert historical.read_bytes() == older
  finally:
    on_staging.close()


def test_root_broker_reclaims_the_default_link_while_another_launcher_is_active(
  tmp_path, monkeypatch,
):
  private, key = _legacy_state_paths(tmp_path, monkeypatch)
  _use_launcher(monkeypatch, STAGING_LAUNCHER)
  default_link = private / "identity.json"
  default_link.write_text("{}", encoding="utf-8")
  default_link.chmod(0o600)
  staging_link = broker_module.STATE_PATH
  staging_link.write_text("{}", encoding="utf-8")
  staging_link.chmod(0o600)
  adopted = _record_adopted_inodes(monkeypatch)

  broker_module._reclaim_private_state_after_compat_chown()

  assert {inode for inode, _uid, _gid in adopted} == {
    private.stat().st_ino,
    key.stat().st_ino,
    default_link.stat().st_ino,
    staging_link.stat().st_ino,
  }


def test_transient_bootstrap_is_root_persisted_and_survives_restart(
  broker, monkeypatch,
):
  receipt = _unsigned_receipt(broker.instance_id)
  broker.queue_bootstrap(receipt)
  assert broker_module.PENDING_BOOTSTRAP_PATH.read_text() == receipt
  assert stat.S_IMODE(broker_module.PENDING_BOOTSTRAP_PATH.stat().st_mode) == 0o600

  monkeypatch.setattr(
    broker, "enroll", lambda _receipt: (_ for _ in ()).throw(httpx.ConnectError("down"))
  )
  assert broker.retry_pending_once() is False
  assert broker_module.PENDING_BOOTSTRAP_PATH.exists()

  # A fresh broker process loads the same root key/instance and can consume the
  # still-pending receipt after the central service recovers.
  restarted = broker_module.Broker()
  try:
    def recovered(_receipt):
      restarted.state = {
        "issuer": "https://www.mobius.you",
        "subject": "user_example",
        "instance_id": restarted.instance_id,
        "key_thumbprint": restarted.thumbprint(),
        "key_generation": 1,
      }
      return restarted.identity()

    monkeypatch.setattr(restarted, "enroll", recovered)
    assert restarted.retry_pending_once() is True
    assert not broker_module.PENDING_BOOTSTRAP_PATH.exists()
  finally:
    restarted.close()


def test_browser_oauth_state_is_root_persisted_multi_worker_safe_and_single_use(broker):
  state = "state_" + ("x" * 40)
  value = {
    "state": state,
    "owner": "owner",
    "verifier": "verifier_" + ("v" * 40),
    "instance_id": broker.instance_id,
    "public_key_jwk": broker.public_jwk(),
    "redirect_uri": "https://example.test/api/auth/provider/mobius/callback",
    "expires_at": time.time() + 300,
  }
  broker.save_oauth_state(value)
  assert stat.S_IMODE(broker_module.OAUTH_STATE_PATH.stat().st_mode) == 0o600

  # A second broker object represents another backend worker/process using the
  # same root-owned state boundary.
  other_worker = broker_module.Broker()
  try:
    assert other_worker.consume_oauth_state(state) == value
    assert broker.consume_oauth_state(state) is None
  finally:
    other_worker.close()


def test_browser_oauth_state_preserves_explicit_account_selection(broker):
  state = "state_" + ("s" * 40)
  value = {
    "state": state,
    "owner": "owner",
    "verifier": "verifier_" + ("v" * 40),
    "instance_id": broker.instance_id,
    "public_key_jwk": broker.public_jwk(),
    "redirect_uri": "https://example.test/api/auth/provider/mobius/callback",
    "expires_at": time.time() + 300,
    "select_account": True,
  }

  broker.save_oauth_state(value)

  assert broker.consume_oauth_state(state) == value


def test_browser_oauth_state_rejects_invalid_account_selection(broker):
  value = {
    "state": "state_" + ("s" * 40),
    "owner": "owner",
    "verifier": "verifier_" + ("v" * 40),
    "instance_id": broker.instance_id,
    "public_key_jwk": broker.public_jwk(),
    "redirect_uri": "https://example.test/api/auth/provider/mobius/callback",
    "expires_at": time.time() + 300,
    "select_account": "yes",
  }

  with pytest.raises(ValueError, match="invalid OAuth state"):
    broker.save_oauth_state(value)


def test_mobius_uid_cannot_read_broker_files_or_root_process_environment(broker):
  if os.geteuid() != 0:
    pytest.skip("requires root to exercise the production UID boundary")
  if subprocess.run(
    ["id", "mobius"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
  ).returncode:
    pytest.skip("production mobius user is not installed")
  broker_module._atomic_root_write(broker_module.STATE_PATH, b'{"linked":true}')
  for protected in (broker_module.KEY_PATH, broker_module.STATE_PATH):
    result = subprocess.run(
      ["runuser", "-u", "mobius", "--", "cat", str(protected)],
      capture_output=True,
    )
    assert result.returncode != 0

  process = subprocess.Popen(
    ["python3", "-c", "import time; time.sleep(10)"],
    env={**os.environ, "MOBIUS_TEST_DURABLE_SECRET": "must-not-leak"},
  )
  try:
    result = subprocess.run(
      ["runuser", "-u", "mobius", "--", "cat", f"/proc/{process.pid}/environ"],
      capture_output=True,
    )
    assert b"must-not-leak" not in result.stdout
    assert result.returncode != 0
  finally:
    process.terminate()
    process.wait(timeout=5)


def test_loopback_surface_cannot_reach_identity_contribution_or_generic_targets(
  broker, monkeypatch,
):
  monkeypatch.setattr(broker, "_capability", lambda **_kwargs: "capability")

  with pytest.raises(FileNotFoundError):
    broker.proxy(
      method="POST", path="/v1/contributions", body=b"{}", headers={},
      allow_private_routes=False,
    )
  with pytest.raises(FileNotFoundError):
    broker.proxy(
      method="GET", path="/managed/api/instance/v1/identity", body=b"",
      headers={}, allow_private_routes=False,
    )


def test_managed_configuration_is_complete_and_root_owned(monkeypatch):
  monkeypatch.setenv("MOBIUS_SSO_ISSUER", "https://account.example/")
  monkeypatch.setenv("MOBIUS_SSO_INSTANCE_ID", "mob_example")
  monkeypatch.setenv("MOBIUS_SSO_CLIENT_SECRET", "s" * 32)

  assert broker_module._managed_configuration() == (
    "https://account.example", "mob_example", "s" * 32,
  )

  monkeypatch.delenv("MOBIUS_SSO_CLIENT_SECRET")
  with pytest.raises(RuntimeError, match="incomplete"):
    broker_module._managed_configuration()


@pytest.mark.parametrize(
  ("issuer", "instance_id", "secret", "message"),
  [
    ("http://account.example", "mob_example", "s" * 32, "HTTPS origin"),
    ("https://account.example", "invalid", "s" * 32, "instance id"),
    ("https://account.example", "mob_" + "a" * 81, "s" * 32, "instance id"),
    ("https://account.example", "mob_example", "short", "credential"),
  ],
)
def test_managed_configuration_rejects_unsafe_values(
  monkeypatch, issuer, instance_id, secret, message,
):
  monkeypatch.setenv("MOBIUS_SSO_ISSUER", issuer)
  monkeypatch.setenv("MOBIUS_SSO_INSTANCE_ID", instance_id)
  monkeypatch.setenv("MOBIUS_SSO_CLIENT_SECRET", secret)

  with pytest.raises(RuntimeError, match=message):
    broker_module._managed_configuration()


def test_managed_proxy_owns_credentials_and_rejects_other_targets(broker):
  seen = {}

  class FakeClient:
    def build_request(self, method, url, **kwargs):
      seen.update(method=method, url=url, headers=kwargs["headers"])
      return httpx.Request(
        method, url, content=kwargs.get("content"), headers=kwargs["headers"]
      )

    def send(self, request, *, stream):
      seen["stream"] = stream
      return httpx.Response(200, request=request, content=b"{}")

    def close(self):
      return None

  broker.client.close()
  broker.client = FakeClient()
  broker.managed_credentials = (
    "https://account.example", "mob_example", "s" * 32,
  )
  response = broker.proxy(
    method="POST",
    path="/managed/api/instance/v1/railway/plan/refresh",
    body=b"{}",
    headers={"content-type": "application/json", "authorization": "attacker"},
    allow_private_routes=True,
  )
  response.close()

  assert seen["url"] == (
    "https://account.example/api/instance/v1/railway/plan/refresh"
  )
  assert seen["headers"]["Authorization"] == "Bearer " + "s" * 32
  assert seen["headers"]["X-Mobius-Instance-Id"] == "mob_example"
  assert "attacker" not in json.dumps(seen)
  assert seen["stream"] is True

  for method, path in (
    ("GET", "/managed/api/instance/v1/agent"),
    ("POST", "/managed/api/instance/v1/agent/trial"),
    ("POST", "/managed/api/instance/v1/credits/key"),
    ("GET", "/managed/api/instance/v1/railway?region_options=1&workspace_ids=1"),
  ):
    response = broker.proxy(
      method=method, path=path, body=b"", headers={},
      allow_private_routes=True,
    )
    response.close()
    assert seen["method"] == method
    assert seen["url"] == (
      "https://account.example" + path.removeprefix("/managed")
    )

  with pytest.raises(FileNotFoundError):
    broker.proxy(
      method="GET", path="/managed/api/account/v1/identity", body=b"",
      headers={}, allow_private_routes=True,
    )
  with pytest.raises(FileNotFoundError):
    broker.proxy(
      method="GET", path="/managed/api/instance/v1/identity?next=evil", body=b"",
      headers={}, allow_private_routes=True,
    )
  for traversal in ("../agent", "%2e%2e/agent", "//agent"):
    with pytest.raises(FileNotFoundError):
      broker.proxy(
        method="GET",
        path="/managed/api/instance/v1/identity/" + traversal,
        body=b"",
        headers={},
        allow_private_routes=True,
      )
  for method, path in (
    ("DELETE", "/managed/api/instance/v1/identity"),
    ("PATCH", "/managed/api/instance/v1/container-replacement/status"),
    ("POST", "/managed/api/instance/v1/agent"),
    ("GET", "/managed/api/instance/v1/agent/trial"),
    ("POST", "/managed/api/instance/v1/agent/trial/extra"),
    ("GET", "/managed/api/instance/v1/credits/key"),
    ("POST", "/managed/api/instance/v1/credits/key/extra"),
    ("POST", "/managed/api/instance/v1/credits"),
  ):
    with pytest.raises(FileNotFoundError):
      broker.proxy(
        method=method, path=path, body=b"", headers={},
        allow_private_routes=True,
      )
  with pytest.raises(FileNotFoundError):
    broker.proxy(
      method="POST", path="/v1/chat/completions", body=b"{}", headers={},
      allow_private_routes=False,
    )
  with pytest.raises(FileNotFoundError):
    broker.proxy(
      method="GET", path="/identity", body=b"", headers={},
      allow_private_routes=False,
    )


def test_proxy_streams_identity_encoding_and_never_forwards_caller_target(
  broker, monkeypatch,
):
  seen = {}

  class FakeClient:
    def build_request(self, method, url, **kwargs):
      seen["method"] = method
      seen["url"] = url
      seen["kwargs"] = kwargs
      return httpx.Request(method, url, content=kwargs.get("content"), headers=kwargs["headers"])

    def send(self, request, *, stream):
      seen["stream"] = stream
      return httpx.Response(
        200, request=request, stream=httpx.ByteStream(b"event: done\n\n")
      )

    def close(self):
      return None

  broker.client.close()
  broker.client = FakeClient()
  broker.state = {
    "issuer": "https://www.mobius.you",
    "subject": "user_example",
    "key_generation": 1,
  }
  monkeypatch.setattr(broker, "_capability", lambda **_kwargs: "one-use")
  response = broker.proxy(
    method="GET", path="/v1/models", body=b"",
    headers={
      "accept-encoding": "gzip",
      "x-forwarded-host": "attacker.example",
    },
    allow_private_routes=False,
  )
  try:
    assert seen["url"] == broker_module.GATEWAY_BASE_URL + "/v1/models"
    assert seen["stream"] is True
    assert seen["kwargs"]["headers"]["Accept-Encoding"] == "identity"
    assert "attacker.example" not in json.dumps(seen)
    assert response.read() == b"event: done\n\n"
  finally:
    response.close()


def test_contribution_proxy_binds_and_forwards_idempotency_key(broker, monkeypatch):
  seen = {}

  class FakeClient:
    def build_request(self, method, url, **kwargs):
      seen["url"] = url
      seen["headers"] = kwargs["headers"]
      return httpx.Request(method, url, content=kwargs.get("content"), headers=kwargs["headers"])

    def send(self, request, *, stream):
      return httpx.Response(201, request=request, content=b"{}")

    def close(self):
      return None

  broker.client.close()
  broker.client = FakeClient()
  broker.state = {
    "issuer": "https://www.mobius.you",
    "subject": "user_example",
    "key_generation": 1,
  }
  def capability(**kwargs):
    seen["capability"] = kwargs
    return "token"

  monkeypatch.setattr(broker, "_capability", capability)
  key = "contribution:0123456789abcdef"
  response = broker.proxy(
    method="POST",
    path="/v1/contributions",
    body=b'{"repo":"mobius-os/mobius"}',
    headers={"idempotency-key": key, "x-mobius-request-id": "request:12345678"},
    allow_private_routes=True,
  )
  response.close()

  assert seen["url"] == broker_module.CONTRIBUTION_BASE_URL + "/v1/contributions"
  assert seen["headers"]["Idempotency-Key"] == key
  assert seen["capability"]["idempotency_key"] == key
  assert seen["capability"]["audience"] == "mobius-contribution-relay"
  assert seen["capability"]["scope"] == "contribution:submit"

  response = broker.proxy(
    method="GET",
    path="/v1/contributions/ctr_1234567890abcdef1234567890abcdef",
    body=b"",
    headers={"x-mobius-request-id": "request:12345678"},
    allow_private_routes=True,
  )
  response.close()
  assert seen["capability"]["scope"] == "contribution:read"
  assert seen["capability"]["method"] == "GET"

  response = broker.proxy(
    method="POST",
    path="/v1/contributions/ctr_1234567890abcdef1234567890abcdef/withdraw",
    body=b'{"contract_version":1,"revision":1}',
    headers={
      "idempotency-key": "mobius-withdraw:0123456789abcdef",
      "x-mobius-request-id": "request:12345678",
    },
    allow_private_routes=True,
  )
  response.close()
  assert seen["capability"]["scope"] == "contribution:withdraw"
  assert seen["capability"]["method"] == "POST"

  for method, forbidden in (
    ("GET", "/v1/contributions/github/status"),
    ("DELETE", "/v1/contributions/github"),
  ):
    with pytest.raises(FileNotFoundError):
      broker.proxy(
        method=method, path=forbidden, body=b"", headers={},
        allow_private_routes=True,
      )


def test_push_relay_routes_are_exact_socket_only_and_capability_bound(
  broker, monkeypatch,
):
  seen = {}

  class FakeClient:
    def build_request(self, method, url, **kwargs):
      seen["url"] = url
      seen["headers"] = kwargs["headers"]
      return httpx.Request(method, url, content=kwargs.get("content"), headers=kwargs["headers"])

    def send(self, request, *, stream):
      return httpx.Response(200, request=request, content=b'{"results":[]}')

    def close(self):
      return None

  broker.client.close()
  broker.client = FakeClient()

  def capability(**kwargs):
    seen["capability"] = kwargs
    return "token"

  monkeypatch.setattr(broker, "_capability", capability)
  body = b'{"targets":[]}'
  for path, scope in (
    ("/v1/push/send", "push:send"),
    ("/v1/push/devices/bind", "push:register"),
    ("/v1/push/devices/unbind", "push:register"),
  ):
    key = "push-send:0123456789abcdef"
    broker.proxy(
      method="POST", path=path, body=body,
      headers={"idempotency-key": key, "x-mobius-request-id": "request:12345678"},
      allow_private_routes=True,
    ).close()
    assert seen["url"] == broker_module.PUSH_RELAY_BASE_URL + path
    assert seen["capability"]["audience"] == "mobius-push-relay"
    assert seen["capability"]["scope"] == scope
    assert seen["capability"]["body"] == body
    assert seen["headers"]["Idempotency-Key"] == key

  with pytest.raises(ValueError, match="idempotency key is required"):
    broker.proxy(
      method="POST", path="/v1/push/send", body=body, headers={},
      allow_private_routes=True,
    )
  # Agents reach only the loopback surface, which can never send push.
  with pytest.raises(FileNotFoundError):
    broker.proxy(
      method="POST", path="/v1/push/send", body=body,
      headers={"idempotency-key": "push-send:0123456789abcdef"},
      allow_private_routes=False,
    )
  for method, path in (
    ("GET", "/v1/push/send"),
    ("POST", "/v1/push/send?to=other"),
    ("POST", "/v1/push/devices"),
    ("POST", "/v1/push/devices/bind/extra"),
  ):
    with pytest.raises(FileNotFoundError):
      broker.proxy(
        method=method, path=path, body=body,
        headers={"idempotency-key": "push-send:0123456789abcdef"},
        allow_private_routes=True,
      )


def test_capability_request_wraps_exact_signed_request_binding(broker):
  seen = {}

  def handler(request: httpx.Request):
    seen["request"] = request
    return httpx.Response(200, json={"capability": "header.payload.signature"})

  broker.client.close()
  broker.client = httpx.Client(transport=httpx.MockTransport(handler))
  broker.state = {
    "issuer": "https://www.mobius.you",
    "subject": "user_example",
    "key_generation": 7,
  }
  body = b'{"files":[],"repo":"example-owner/mobius"}'
  key = "mobius-pr:1234567890abcdef"

  assert broker._capability(
    audience="mobius-contribution-relay",
    scope="contribution:submit",
    method="POST",
    path="/v1/contributions",
    body=body,
    request_id="contribution:12345678",
    idempotency_key=key,
  ) == "header.payload.signature"

  request = seen["request"]
  assert request.url == httpx.URL(
    broker_module.IDENTITY_BASE_URL + "/identity/capabilities"
  )
  payload = json.loads(request.content)
  assert set(payload) == {"assertion"}
  envelope = payload["assertion"]
  claims = envelope["claims"]
  assert claims["aud"] == "mobius-contribution-relay"
  assert claims["scope"] == "contribution:submit"
  assert claims["method"] == "POST"
  assert claims["path"] == "/v1/contributions"
  assert claims["body_sha256"] == hashlib.sha256(body).hexdigest()
  assert claims["idempotency_key_sha256"] == hashlib.sha256(
    key.encode("utf-8")
  ).hexdigest()
  assert claims["request_id"] == "contribution:12345678"
  canonical = json.dumps(
    claims, sort_keys=True, separators=(",", ":")
  ).encode()
  broker.key.public_key().verify(
    broker_module._unb64(envelope["signature"]), canonical,
  )


class _GatewayAndLauncher:
  """The launcher's capability route and the gateway, as the broker sees them."""

  def __init__(self, *, advertise: bool):
    self.advertise = advertise
    self.refuse_direct = False
    self.capability_requests: list[dict] = []
    self.gateway_tokens: list[str] = []

  def __call__(self, request: httpx.Request) -> httpx.Response:
    if request.url.path == "/identity/capabilities":
      self.capability_requests.append(json.loads(request.content))
      return httpx.Response(200, json={"capability": "header.payload.signature"})
    token = request.headers["authorization"].removeprefix("Bearer ")
    self.gateway_tokens.append(token)
    headers = {"x-mobius-gateway-direct": "v1"} if self.advertise else {}
    if token.startswith("mxa1.") and (self.refuse_direct or not self.advertise):
      return httpx.Response(
        401, headers=headers,
        json={"error": {"code": "identity_link_unavailable"}},
      )
    return httpx.Response(200, headers=headers, json={"object": "list"})


def _direct_broker(broker, *, advertise: bool) -> _GatewayAndLauncher:
  fake = _GatewayAndLauncher(advertise=advertise)
  broker.client.close()
  broker.client = httpx.Client(transport=httpx.MockTransport(fake))
  broker.state = {
    "issuer": "https://www.mobius.you",
    "subject": "user_example",
    "key_generation": 3,
  }
  return fake


def _read_models(broker) -> httpx.Response:
  response = broker.proxy(
    method="GET", path="/v1/models", body=b"",
    headers={"x-mobius-request-id": "models-request-0001"},
    allow_private_routes=False,
  )
  response.read()
  response.close()
  return response


def test_gateway_direct_request_is_used_once_the_gateway_advertises_it(broker):
  fake = _direct_broker(broker, advertise=True)

  assert _read_models(broker).status_code == 200
  assert len(fake.capability_requests) == 1  # nothing advertised yet
  assert _read_models(broker).status_code == 200
  assert len(fake.capability_requests) == 1  # no launcher round trip

  token = fake.gateway_tokens[-1]
  assert token.startswith("mxa1.")
  envelope = json.loads(broker_module._unb64(token.removeprefix("mxa1.")))
  claims = envelope["claims"]
  # Its own audience: the launcher never exchanges it for a capability.
  assert claims["aud"] == "mobius-agent-gateway-direct"
  assert claims["scope"] == "models:read"
  assert claims["method"] == "GET"
  assert claims["path"] == "/v1/models"
  assert claims["body_sha256"] == hashlib.sha256(b"").hexdigest()
  assert claims["request_id"] == "models-request-0001"
  assert claims["instance_id"] == broker.instance_id
  assert claims["key_generation"] == 3
  assert claims["key_thumbprint"] == broker.thumbprint()
  assert claims["exp"] - claims["iat"] == 60
  broker.key.public_key().verify(
    broker_module._unb64(envelope["signature"]),
    json.dumps(claims, sort_keys=True, separators=(",", ":")).encode(),
  )


def test_broker_keeps_launcher_capabilities_for_a_gateway_without_direct_support(
  broker,
):
  fake = _direct_broker(broker, advertise=False)
  for _ in range(3):
    assert _read_models(broker).status_code == 200
  assert len(fake.capability_requests) == 3
  assert not any(token.startswith("mxa1.") for token in fake.gateway_tokens)
  assert all(
    request["assertion"]["claims"]["aud"] == "mobius-agent-gateway"
    for request in fake.capability_requests
  )


def test_broker_falls_back_to_a_capability_when_the_gateway_refuses_direct(
  broker, monkeypatch,
):
  fake = _direct_broker(broker, advertise=True)
  clock = [1000.0]
  monkeypatch.setattr(broker_module.time, "monotonic", lambda: clock[0])
  _read_models(broker)
  fake.refuse_direct = True

  refused_then_recovered = _read_models(broker)
  assert refused_then_recovered.status_code == 200
  assert fake.gateway_tokens[-2].startswith("mxa1.")
  assert fake.gateway_tokens[-1] == "header.payload.signature"
  assert len(fake.capability_requests) == 2

  # The broker does not keep paying for refused direct attempts...
  _read_models(broker)
  assert fake.gateway_tokens[-1] == "header.payload.signature"
  assert len(fake.capability_requests) == 3
  # ...and tries again once the pause is over.
  fake.refuse_direct = False
  clock[0] += broker_module.GATEWAY_DIRECT_PAUSE_SECONDS
  _read_models(broker)
  assert fake.gateway_tokens[-1].startswith("mxa1.")
  assert len(fake.capability_requests) == 3


def test_broker_never_resends_a_request_the_gateway_already_forwarded(broker):
  """A model-service 401 relayed after reservation is returned, not retried."""
  fake = _direct_broker(broker, advertise=True)
  _read_models(broker)
  original = fake.__call__

  def relayed_upstream_refusal(request: httpx.Request) -> httpx.Response:
    if request.headers["authorization"].startswith("Bearer mxa1."):
      fake.gateway_tokens.append(request.headers["authorization"])
      return httpx.Response(
        401,
        headers={
          "x-mobius-gateway-direct": "v1",
          "x-mobius-reservation-id": "reservation-0001",
        },
        json={"error": {"code": "upstream_rejected_request"}},
      )
    return original(request)

  broker.client.close()
  broker.client = httpx.Client(transport=httpx.MockTransport(relayed_upstream_refusal))
  assert _read_models(broker).status_code == 401
  assert len(fake.capability_requests) == 1
  assert len(fake.gateway_tokens) == 2
  # Not a direct refusal, so direct requests carry on.
  assert broker._use_gateway_direct()


def test_broker_stops_direct_requests_when_the_gateway_stops_advertising(broker):
  fake = _direct_broker(broker, advertise=True)
  _read_models(broker)
  _read_models(broker)
  assert fake.gateway_tokens[-1].startswith("mxa1.")
  fake.advertise = False  # e.g. the gateway was rolled back
  assert _read_models(broker).status_code == 200  # refused, then capability
  assert _read_models(broker).status_code == 200
  assert fake.gateway_tokens[-1] == "header.payload.signature"


def test_direct_requests_are_only_for_the_gateway(broker, monkeypatch):
  _direct_broker(broker, advertise=True)
  broker.gateway_direct = True
  capabilities = []
  monkeypatch.setattr(
    broker, "_capability",
    lambda **kwargs: capabilities.append(kwargs) or "header.payload.signature",
  )
  response = broker.proxy(
    method="POST", path="/v1/contributions", body=b'{"draft":true}',
    headers={
      "x-mobius-request-id": "contribution:12345678",
      "idempotency-key": "mobius-pr:1234567890abcdef",
    },
    allow_private_routes=True,
  )
  response.close()
  assert capabilities[0]["audience"] == "mobius-contribution-relay"


def test_community_proxy_binds_canonical_query_and_rejects_route_expansion(
  broker, monkeypatch,
):
  seen = {}

  class FakeClient:
    def build_request(self, method, url, **kwargs):
      seen["url"] = url
      return httpx.Request(
        method, url, content=kwargs.get("content"), headers=kwargs["headers"],
      )

    def send(self, request, *, stream):
      return httpx.Response(200, request=request, content=b"{}")

    def close(self):
      return None

  broker.client.close()
  broker.client = FakeClient()
  broker.state = {
    "issuer": "https://www.mobius.you",
    "subject": "user_example",
    "key_generation": 1,
  }
  monkeypatch.setattr(
    broker, "_capability",
    lambda **kwargs: seen.setdefault("capability", kwargs) or "token",
  )
  target = "/v1/community/apps?limit=25&offset=0&q=latex"
  response = broker.proxy(
    method="GET", path=target, body=b"", headers={}, allow_private_routes=True,
  )
  response.close()

  assert seen["url"] == broker_module.COMMUNITY_BASE_URL + target
  assert seen["capability"]["path"] == target
  assert seen["capability"]["audience"] == "mobius-community-registry"
  assert seen["capability"]["scope"] == "community:read"

  ranked = "/v1/community/apps?limit=12&offset=0&q=&sort=trending"
  response = broker.proxy(
    method="GET", path=ranked, body=b"", headers={}, allow_private_routes=True,
  )
  response.close()
  assert seen["url"] == broker_module.COMMUNITY_BASE_URL + ranked

  for forbidden in (
    "/v1/community/apps?offset=0&limit=25",
    "/v1/community/apps?admin=true",
    "/v1/community/apps?limit=25&sort=rating",
    "/v1/community/apps?sort=trending&limit=25",
    "/v1/community/apps?sort=installs&sort=trending",
    "/v1/community/publications?limit=25&sort=trending",
    "/v1/community/apps?limit=25&review_status=unreviewed",
    "/v1/community/apps/app_12345678?limit=2",
    "/v1/community/private-audit",
  ):
    with pytest.raises(FileNotFoundError):
      broker.proxy(
        method="GET", path=forbidden, body=b"", headers={},
        allow_private_routes=True,
      )


def test_community_mutations_are_narrow_and_require_idempotency(
  broker, monkeypatch,
):
  seen = []

  class FakeClient:
    def build_request(self, method, url, **kwargs):
      seen.append((method, url, kwargs["headers"]))
      return httpx.Request(
        method, url, content=kwargs.get("content"), headers=kwargs["headers"],
      )

    def send(self, request, *, stream):
      return httpx.Response(200, request=request, content=b"{}")

    def close(self):
      return None

  broker.client.close()
  broker.client = FakeClient()
  broker.state = {
    "issuer": "https://www.mobius.you",
    "subject": "user_example",
    "key_generation": 1,
  }
  capabilities = []
  monkeypatch.setattr(
    broker, "_capability",
    lambda **kwargs: capabilities.append(kwargs) or "token",
  )

  publish_path = "/v1/community/apps"
  with pytest.raises(ValueError, match="idempotency key is required"):
    broker.proxy(
      method="POST", path=publish_path, body=b'{}', headers={},
      allow_private_routes=True,
    )
  broker.proxy(
    method="POST", path=publish_path, body=b'{}',
    headers={"idempotency-key": "publish:1234567890abcdef"},
    allow_private_routes=True,
  ).close()
  install_path = (
    "/v1/community/apps/app_12345678/revisions/"
    "rev_12345678/installs"
  )
  broker.proxy(
    method="POST", path=install_path, body=b'{}',
    headers={"idempotency-key": "install:1234567890abcdef"},
    allow_private_routes=True,
  ).close()
  review_path = "/v1/community/apps/app_12345678/review"
  broker.proxy(
    method="PUT", path=review_path, body=b'{"stars":5,"review_text":null}',
    headers={"idempotency-key": "review:1234567890abcdef"},
    allow_private_routes=True,
  ).close()
  reviews_path = "/v1/community/apps/app_12345678/reviews"
  broker.proxy(
    method="GET", path=reviews_path, body=b'', headers={},
    allow_private_routes=True,
  ).close()
  editorial_asset_path = "/v1/community/editorial/assets"
  broker.proxy(
    method="POST", path=editorial_asset_path, body=b'{"data_base64":"abcd"}',
    headers={"idempotency-key": "editorial:1234567890abcdef"},
    allow_private_routes=True,
  ).close()
  editorial_feed_path = "/v1/community/editorial/spotlight"
  broker.proxy(
    method="PUT", path=editorial_feed_path, body=b'{"items":[]}',
    headers={"idempotency-key": "editorial:feed:12345678"},
    allow_private_routes=True,
  ).close()

  assert capabilities[0]["scope"] == "community:publish"
  assert capabilities[0]["path"] == publish_path
  assert capabilities[1]["scope"] == "community:install"
  assert capabilities[1]["path"] == install_path
  assert capabilities[2]["scope"] == "community:review"
  assert capabilities[2]["path"] == review_path
  assert capabilities[3]["scope"] == "community:read"
  assert capabilities[3]["path"] == reviews_path
  assert broker_module.BROKER_ROUTE_EPOCH >= 5
  assert capabilities[4]["scope"] == "community:editorial"
  assert capabilities[4]["path"] == editorial_asset_path
  assert capabilities[5]["scope"] == "community:editorial"
  assert capabilities[5]["path"] == editorial_feed_path
  assert seen[0][2]["Idempotency-Key"] == "publish:1234567890abcdef"

  with pytest.raises(FileNotFoundError):
    broker.proxy(
      method="POST", path="/v1/community/apps/app_12345678/unknown",
      body=b'{}', headers={"idempotency-key": "unknown:1234567890abcdef"},
      allow_private_routes=True,
    )


def test_body_limits_are_only_for_exact_declared_routes():
  for is_unix in (False, True):
    assert broker_module._request_body_limit(
      is_unix=is_unix, method="POST", path="/v1/responses",
    ) == broker_module.MAX_INFERENCE_BODY
    assert broker_module._request_body_limit(
      is_unix=is_unix, method="POST", path="/v1/alpha/search",
    ) == 256_000
  assert broker_module._request_body_limit(
    is_unix=True, method="POST", path="/v1/contributions",
  ) == broker_module.MAX_CONTRIBUTION_BODY
  assert broker_module._request_body_limit(
    is_unix=True, method="POST",
    path="/v1/contributions/ctr_1234567890abcdef1234567890abcdef/withdraw",
  ) == broker_module.MAX_CONTRIBUTION_BODY
  for args in (
    (False, "POST", "/v1/contributions"),
    (True, "POST", "/v1/community/apps"),
    (True, "POST", "/v1/contributions?x=1"),
    (True, "GET", "/v1/responses"),
    (True, "POST", "/v1/responses?x=1"),
    (True, "GET", "/v1/community/publications"),
    (False, "POST", "/v1/alpha/search?x=1"),
  ):
    assert broker_module._request_body_limit(
      is_unix=args[0], method=args[1], path=args[2],
    ) == broker_module.MAX_BODY


def test_standalone_search_preserves_codex_results_and_never_sends_history(broker, monkeypatch):
  calls = []

  def fake_parallel(tool, args):
    calls.append((tool, args))
    if tool == "web_search":
      return {"results": [{
        "url": "https://example.com/report", "title": "Report",
        "excerpts": ["Current official figures"],
      }]}
    return {"results": [{"url": "https://example.com/report",
                        "full_content": "The official rate is 3.75%."}]}

  monkeypatch.setattr(broker, "_parallel", fake_parallel)
  request = {
    "id": "chat-one", "model": "flow",
    "input": [{"role": "user", "content": "private conversation history"}],
    "commands": {"search_query": [{"q": "official rate"}]},
  }
  response = broker.standalone_search(request)
  assert response["results"][0] == {
    "type": "text_result", "ref_id": "turn0search0",
    "url": "https://example.com/report", "title": "Report",
    "snippet": "Current official figures",
  }
  assert "【turn0search0】" in response["output"]
  assert calls[0][0] == "web_search"
  assert calls[0][1]["search_queries"] == ["official rate"]
  assert "private conversation history" not in json.dumps(calls)
  opened = broker.standalone_search({
    "id": "chat-one", "commands": {"open": [{"ref_id": "turn0search0"}]},
  })
  assert "The official rate is 3.75%." in opened["output"]
  assert calls[1][0] == "web_fetch"
  assert calls[1][1]["urls"] == ["https://example.com/report"]
  assert calls[0][1]["session_id"] == calls[1][1]["session_id"]


def test_standalone_search_filters_domains_and_marks_date_advisory(broker, monkeypatch):
  calls = []
  monkeypatch.setattr(broker, "_parallel", lambda tool, args: (
    calls.append((tool, args)) or {"results": [
      {"url": "https://unrelated.example/page", "title": "Unrelated"},
      {"url": "https://www.bankofengland.co.uk/decision", "title": "Bank of England"},
    ]}
  ))
  result = broker.standalone_search({
    "id": "chat-filters",
    "commands": {"search_query": [{
      "q": "official rate", "domains": ["bankofengland.co.uk"], "recency": 7,
    }]},
  })
  assert [hit["url"] for hit in result["results"]] == [
    "https://www.bankofengland.co.uk/decision",
  ]
  assert "Freshness filtering is advisory" in result["output"]
  assert "bankofengland.co.uk" in calls[0][1]["objective"]
  assert "published since" in calls[0][1]["objective"]


def test_standalone_search_limits_after_domain_filtering(broker, monkeypatch):
  hits = [
    {"url": f"https://unrelated.example/{index}", "title": "Unrelated"}
    for index in range(5)
  ] + [
    {"url": f"https://www.bankofengland.co.uk/decision/{index}", "title": "Decision"}
    for index in range(7)
  ]
  monkeypatch.setattr(broker, "_parallel", lambda *_args: {"results": hits})
  result = broker.standalone_search({
    "id": "chat-domain-cap",
    "commands": {"search_query": [{
      "q": "official rate", "domains": ["bankofengland.co.uk"],
    }]},
  })
  assert [hit["url"] for hit in result["results"]] == [
    f"https://www.bankofengland.co.uk/decision/{index}"
    for index in range(5)
  ]
  assert "No results." not in result["output"]


def test_standalone_image_search_is_nonfatal_when_not_supported(broker, monkeypatch):
  monkeypatch.setattr(broker, "_parallel", lambda *_args: pytest.fail("must not call"))
  result = broker.standalone_search({
    "id": "chat-images", "commands": {"image_query": [{"q": "Moon"}]},
  })
  assert result["results"] == []
  assert "Image search is not supported" in result["output"]


def test_standalone_search_rejects_private_urls_without_calling_provider(broker, monkeypatch):
  monkeypatch.setattr(broker, "_parallel", lambda *_args: pytest.fail("must not call"))
  for url in (
    "http://127.0.0.1/admin", "http://localhost/", "http://foo.localhost/",
    "http://foo.localdomain/", "http://127.1/", "http://2130706433/",
    "http://0x7f000001/", "http://0177.0.0.1/", "file:///etc/passwd",
  ):
    with pytest.raises(ValueError, match="public HTTP URL"):
      broker.standalone_search({"id": "chat-one", "commands": {
        "open": [{"ref_id": url}],
      }})


def test_standalone_search_expired_ref_is_nonfatal_without_fetch(broker, monkeypatch):
  calls = []

  def fake_parallel(tool, _args):
    calls.append(tool)
    return {"results": [{"url": "https://example.com/page", "title": "Example"}]}

  monkeypatch.setattr(broker, "_parallel", fake_parallel)
  searched = broker.standalone_search({
    "id": "chat-expired", "commands": {"search_query": [{"q": "example"}]},
  })
  ref_id = searched["results"][0]["ref_id"]
  broker.search_sessions.clear()
  opened = broker.standalone_search({
    "id": "chat-expired", "commands": {"open": [{"ref_id": ref_id}]},
  })
  assert opened["results"] == []
  assert "Page reference unavailable; search again or open a public URL." in opened["output"]
  assert calls == ["web_search"]
  mixed = broker.standalone_search({
    "id": "chat-mixed", "commands": {
      "search_query": [{"q": "new example"}],
      "find": [{"ref_id": "turn9search0", "pattern": "example"}],
    },
  })
  assert [item["url"] for item in mixed["results"]] == ["https://example.com/page"]
  assert "Page reference unavailable" in mixed["output"]
  assert calls == ["web_search", "web_search"]


def test_standalone_search_names_unsupported_commands(broker, monkeypatch):
  monkeypatch.setattr(broker, "_parallel", lambda *_args: pytest.fail("must not call"))
  response = broker.standalone_search({
    "id": "chat-one", "commands": {"weather": [{"location": "London"}]},
  })
  assert "Unsupported web search operation(s): weather" in response["output"]


def test_codex_search_endpoint_returns_native_response_shape(broker, monkeypatch):
  calls = []

  def fake_parallel(tool, args):
    calls.append((tool, args))
    if tool == "web_search":
      return {"results": [{
        "url": "https://example.com/", "title": "Example", "excerpts": ["A source"],
      }]}
    return {"results": [{"url": "https://example.com/", "full_content": "An official page."}]}

  monkeypatch.setattr(broker, "_parallel", fake_parallel)
  server = broker_module._TcpServer(("127.0.0.1", 0), broker_module._Handler)
  server.broker = broker
  server.is_unix = False
  thread = threading.Thread(target=server.serve_forever, daemon=True)
  thread.start()
  try:
    with httpx.Client(base_url=f"http://127.0.0.1:{server.server_address[1]}") as client:
      response = client.post("/v1/alpha/search", json={
        "id": "chat-one", "model": "reflect",
        "commands": {"search_query": [{"q": "example"}]},
      })
      assert response.status_code == 200
      assert response.json()["results"][0]["url"] == "https://example.com/"
      assert "【turn0search0】" in response.json()["output"]
      opened = client.post("/v1/alpha/search", json={
        "id": "chat-one", "model": "reflect",
        "commands": {"open": [{"ref_id": "turn0search0"}]},
      })
      assert opened.status_code == 200
      assert "An official page." in opened.json()["output"]
      assert opened.json()["results"][0]["url"] == "https://example.com/"
      assert client.post("/v1/alpha/search?unexpected=1", json={}).status_code == 404
    assert [call[0] for call in calls] == ["web_search", "web_fetch"]
  finally:
    server.shutdown()
    server.server_close()
    thread.join(timeout=2)


@pytest.mark.parametrize("upstream_status, expected", [
  (429, "temporarily rate-limited"), (503, "temporarily unavailable"),
])
def test_codex_search_endpoint_reports_provider_failure_without_failing_turn(
  broker, monkeypatch, upstream_status, expected,
):
  request = httpx.Request("POST", "https://search.parallel.ai/mcp")
  response = httpx.Response(upstream_status, request=request)

  def fail_parallel(_tool, _args):
    cause = httpx.HTTPStatusError("Parallel failed", request=request, response=response)
    raise ExceptionGroup("MCP transport failed", [cause])

  monkeypatch.setattr(broker, "_parallel", fail_parallel)
  server = broker_module._TcpServer(("127.0.0.1", 0), broker_module._Handler)
  server.broker = broker
  server.is_unix = False
  thread = threading.Thread(target=server.serve_forever, daemon=True)
  thread.start()
  try:
    with httpx.Client(base_url=f"http://127.0.0.1:{server.server_address[1]}") as client:
      result = client.post("/v1/alpha/search", json={
        "id": "chat-one", "commands": {"search_query": [{"q": "example"}]},
      })
      assert result.status_code == 200
      assert result.json()["results"] == []
      assert expected in result.json()["output"]
      assert "Continue without claiming current facts were verified" in result.json()["output"]
      assert "No results." not in result.json()["output"]
  finally:
    server.shutdown()
    server.server_close()
    thread.join(timeout=2)


def test_page_fetch_rate_limit_is_nonfatal_and_not_a_false_pattern_miss(broker, monkeypatch):
  monkeypatch.setattr(broker, "_parallel", lambda *_args: (_ for _ in ()).throw(
    ValueError("Parallel rate limit exceeded")
  ))
  result = broker.standalone_search({"id": "chat-open", "commands": {
    "find": [{"ref_id": "https://example.org/page", "pattern": "official figure"}],
  }})
  assert "temporarily rate-limited" in result["output"]
  assert "Page text unavailable" in result["output"]
  assert "Pattern not found" not in result["output"]
  assert result["results"] == []


def test_subscription_wire_flattens_only_native_web_tool():
  request = {
    "model": "reflect", "input": [{"role": "user", "content": "private text"}],
    "tools": [
      {"type": "function", "name": "exec_command", "parameters": {"type": "object"}},
      {"type": "namespace", "name": "web", "tools": [{
        "type": "function", "name": "run", "description": "Search the web",
        "parameters": {"type": "object", "properties": {"search_query": {"type": "array"}}},
      }]},
      {"type": "namespace", "name": "mcp__other", "tools": [{
        "type": "function", "name": "other", "parameters": {"type": "object"},
      }]},
    ],
  }
  encoded, changed, bare_run_is_web = broker_module._flatten_web_tool(json.dumps(request).encode())
  assert changed is True
  assert bare_run_is_web is True
  decoded = json.loads(encoded)
  assert decoded["input"] == request["input"]
  assert [tool["name"] for tool in decoded["tools"]] == [
    "exec_command", "mobius_web_run", "mcp__other",
  ]
  assert decoded["tools"][1]["parameters"] == request["tools"][1]["tools"][0]["parameters"]
  assert broker_module._flatten_web_tool(encoded) == (encoded, False, False)


def test_subscription_wire_does_not_guess_ambiguous_bare_run():
  request = {"tools": [
    {"type": "namespace", "name": "web", "tools": [{
      "type": "function", "name": "run", "parameters": {"type": "object"},
    }]},
    {"type": "namespace", "name": "other", "tools": [{
      "type": "function", "name": "run", "parameters": {"type": "object"},
    }]},
  ]}
  _body, changed, bare_run_is_web = broker_module._flatten_web_tool(
    json.dumps(request).encode()
  )
  assert changed is True
  assert bare_run_is_web is False
  event = b'data: {"item":{"type":"function_call","name":"run"}}'
  assert broker_module._restore_web_tool_event(
    event, bare_run_is_web=bare_run_is_web,
  ) == event
  foreign = b'data: {"item":{"type":"function_call","name":"run","namespace":"other"}}'
  assert broker_module._restore_web_tool_event(
    foreign, bare_run_is_web=True,
  ) == foreign
  plain_text = b'data: {"item":{"type":"message","text":"<tool_call>run</tool_call>"}}'
  assert broker_module._restore_web_tool_event(
    plain_text, bare_run_is_web=True,
  ) == plain_text


def test_subscription_wire_flattens_prior_web_call_to_match_advertised_tool():
  request = {
    "tools": [{"type": "namespace", "name": "web", "tools": [{
      "type": "function", "name": "run", "parameters": {"type": "object"},
    }]}],
    "input": [
      {"type": "function_call", "namespace": "web", "name": "run",
       "call_id": "web-call", "arguments": '{"open":[{"ref_id":"turn0search0"}]}'},
      {"type": "function_call_output", "call_id": "web-call", "output": [{
        "type": "input_text", "text": "Search result",
      }]},
      {"type": "function_call", "namespace": "other", "name": "run",
       "call_id": "other-call", "arguments": "{}"},
      {"type": "message", "role": "assistant", "content": "run is ordinary text"},
    ],
  }
  body, changed, _bare_run_is_web = broker_module._flatten_web_tool(
    json.dumps(request).encode()
  )
  assert changed is True
  flattened = json.loads(body)
  assert flattened["tools"][0]["name"] == "mobius_web_run"
  assert flattened["input"][0] == {
    "type": "function_call", "name": "mobius_web_run", "call_id": "web-call",
    "arguments": '{"open":[{"ref_id":"turn0search0"}]}',
  }
  assert flattened["input"][1:] == request["input"][1:]


def test_subscription_wire_restores_streamed_web_call_without_buffering_response():
  events = [
    {"type": "response.output_item.added", "item": {
      "type": "function_call", "name": "mobius_web_run", "call_id": "call-1",
    }},
    {"type": "response.output_item.done", "item": {
      "type": "function_call", "name": "mobius_web_run", "call_id": "call-1",
      "arguments": '{"search_query":[{"q":"test"}]}',
    }},
    {"type": "response.completed", "response": {"output": [{
      "type": "function_call", "name": "mobius_web_run", "call_id": "call-1",
    }]}},
  ]
  raw = b"".join(
    b"event: message\n" + b"data: " + json.dumps(event).encode() + b"\n\n"
    for event in events
  ) + b"data: [DONE]\n\n"
  chunks = [raw[:9], raw[9:37], raw[37:104], raw[104:]]
  rendered = b"".join(broker_module._restore_web_tool_stream(chunks)).decode()
  assert rendered.count('"namespace":"web"') == 3
  assert '"name":"mobius_web_run"' not in rendered
  assert "data: [DONE]" in rendered
  assert "call-1" in rendered


def test_subscription_wire_preserves_non_sse_and_unrelated_function_calls():
  body = b'{"tools":[{"type":"function","name":"exec_command"}]}'
  assert broker_module._flatten_web_tool(body) == (body, False, False)
  unrelated = b'data: {"item":{"type":"function_call","name":"exec_command"}}'
  assert broker_module._restore_web_tool_event(unrelated) == unrelated


@pytest.mark.parametrize("gateway_name, gateway_namespace", [
  ("mobius_web_run", None), ("run", None), ("run", "functions"),
])
def test_subscription_http_response_restores_codex_web_item(gateway_name, gateway_namespace):
  seen = []

  class FakeBroker:
    def proxy(self, *, method, path, body, headers, allow_private_routes):
      seen.append(json.loads(body))
      payload = (
        b'event: response.output_item.done\n'
        + b'data: ' + json.dumps({"type": "response.output_item.done", "item": {
          "type": "function_call", "name": gateway_name,
          **({"namespace": gateway_namespace} if gateway_namespace else {}),
          "call_id": "call-1", "arguments": "{}",
        }}).encode() + b'\n\n'
      )
      return httpx.Response(
        200, request=httpx.Request(method, "https://gateway.test" + path),
        headers={"Content-Type": "text/event-stream"},
        stream=httpx.ByteStream(payload),
      )

  server = broker_module._TcpServer(("127.0.0.1", 0), broker_module._Handler)
  server.broker = FakeBroker()
  server.is_unix = False
  thread = threading.Thread(target=server.serve_forever, daemon=True)
  thread.start()
  try:
    request = {
      "tools": [{"type": "namespace", "name": "web", "tools": [{
        "type": "function", "name": "run", "description": "Search",
        "parameters": {"type": "object"},
      }]}],
      "input": [
        {"type": "function_call", "name": "run", "namespace": "web",
         "call_id": "old-call", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "old-call", "output": "found"},
      ],
    }
    with httpx.Client(base_url=f"http://127.0.0.1:{server.server_address[1]}") as client:
      response = client.post("/v1/responses", json=request)
    assert response.status_code == 200
    assert seen[0]["tools"][0]["name"] == "mobius_web_run"
    assert seen[0]["input"][0]["name"] == "mobius_web_run"
    assert "namespace" not in seen[0]["input"][0]
    assert seen[0]["input"][1] == request["input"][1]
    assert '"namespace":"web"' in response.text
    assert '"name":"run"' in response.text
    assert '"name":"mobius_web_run"' not in response.text
  finally:
    server.shutdown()
    server.server_close()
    thread.join(timeout=2)


def test_handler_supports_feedback_broker_http_methods():
  handler = broker_module._Handler
  assert handler.do_GET is handler._handle
  assert handler.do_POST is handler._handle
  assert handler.do_PUT is handler._handle
  assert handler.do_PATCH is handler._handle
  assert handler.do_DELETE is handler._handle


def test_unix_handler_rejects_identity_queries_and_forwards_feedback_mutations():
  socket_dir = Path(tempfile.mkdtemp(prefix="broker-", dir="/tmp"))
  socket_path = socket_dir / "broker.sock"
  seen = []

  class FakeBroker:
    def identity(self):
      return {"linked": True}

    def proxy(self, *, method, path, body, headers, allow_private_routes):
      seen.append((method, path, body, allow_private_routes))
      request = httpx.Request(method, "https://central.test" + path)
      payload = json.dumps({"method": method}).encode()
      return httpx.Response(
        200,
        request=request,
        headers={"Content-Type": "application/json"},
        stream=httpx.ByteStream(payload),
      )

  server = broker_module._UnixServer(str(socket_path), broker_module._Handler)
  server.broker = FakeBroker()
  server.is_unix = True
  thread = threading.Thread(target=server.serve_forever, daemon=True)
  thread.start()
  try:
    transport = httpx.HTTPTransport(uds=str(socket_path))
    with httpx.Client(transport=transport, base_url="http://broker") as client:
      assert client.get("/identity").json() == {"linked": True}
      assert client.get("/identity?subject=user_other").status_code == 404
      published = client.post(
        "/v1/community/apps",
        content=b'{"github":{}}',
        headers={"Idempotency-Key": "publish:1234567890abcdef"},
      )
      review = client.put(
        "/v1/community/apps/app_12345678/review",
        content=b'{"stars":4,"review_text":null}',
        headers={"Idempotency-Key": "review:1234567890abcdef"},
      )
    assert published.json() == {"method": "POST"}
    assert review.json() == {"method": "PUT"}
    assert seen == [
      ("POST", "/v1/community/apps", b'{"github":{}}', True),
      ("PUT", "/v1/community/apps/app_12345678/review", b'{"stars":4,"review_text":null}', True),
    ]
  finally:
    server.shutdown()
    server.server_close()
    thread.join(timeout=2)
    shutil.rmtree(socket_dir, ignore_errors=True)


@pytest.mark.parametrize("upstream_status", [200, 413])
def test_inference_body_ceiling_distinguishes_local_and_upstream_rejection(
  monkeypatch, caplog, upstream_status,
):
  monkeypatch.setattr(broker_module, "MAX_INFERENCE_BODY", 64)
  seen = []
  upstream_body = b'{"error":"upstream fixture refusal"}'

  class FakeBroker:
    def proxy(self, *, body, **_kwargs):
      seen.append(body)
      return httpx.Response(
        upstream_status,
        headers={"Content-Type": "application/json"},
        stream=httpx.ByteStream(upstream_body),
      )

  server = broker_module._TcpServer(("127.0.0.1", 0), broker_module._Handler)
  server.broker = FakeBroker()
  server.is_unix = False
  thread = threading.Thread(target=server.serve_forever, daemon=True)
  thread.start()
  try:
    with httpx.Client(base_url=f"http://127.0.0.1:{server.server_address[1]}") as client:
      # The exact ceiling is accepted, not an off-by-one rejection.
      payload = b'{"private_fixture":"do-not-log"}'.ljust(63)
      assert len(payload) == 63
      response = client.post("/v1/responses", content=payload + b' ')
      assert response.status_code == upstream_status
      assert response.content == upstream_body
      assert seen == [payload + b' ']
      if upstream_status == 413:
        assert "origin=upstream status=413 received_bytes=64 forwarded_bytes=64" in caplog.text
      response = client.post("/v1/responses", content=payload + b'  ')
      assert response.status_code == 413
      assert response.json() == {
        "error": "request body is too large",
        "code": "request_body_too_large",
        "origin": "local_broker",
        "request_bytes": 65,
        "limit_bytes": 64,
      }
      assert len(seen) == 1
      assert "origin=local_broker status=413 request_bytes=65 limit_bytes=64" in caplog.text
      assert "do-not-log" not in caplog.text
  finally:
    server.shutdown()
    server.server_close()
    thread.join(timeout=2)


def test_oversized_body_is_rejected_before_reading_payload():
  class UnreadableBody:
    def read(self, _length):
      pytest.fail("oversized body must not be read")

  handler = object.__new__(broker_module._Handler)
  handler.headers = {"content-length": "65"}
  handler.rfile = UnreadableBody()
  with pytest.raises(broker_module.RequestBodyTooLarge) as caught:
    handler._body(maximum=64)
  assert (caught.value.length, caught.value.maximum) == (65, 64)


@pytest.mark.parametrize("length", ["-1", "not-a-number"])
def test_malformed_body_length_is_not_classified_as_oversized(length):
  handler = object.__new__(broker_module._Handler)
  handler.headers = {"content-length": length}
  with pytest.raises(ValueError, match="invalid content length") as caught:
    handler._body(maximum=64)
  assert not isinstance(caught.value, broker_module.RequestBodyTooLarge)


@pytest.mark.parametrize('text', [
  'Latin: č ć ž š đ; 中文; العربية; 😀; e\u0301',
  'Literal escape: \\u010d; quote: "; control: \n\t\x00',
  'Lone surrogate: \ud800; low: \udfff; valid: 😀',
])
def test_web_tool_rewrite_preserves_unicode_without_ascii_expansion(text):
  request = {
    'input': [{'role': 'user', 'content': text}],
    'tools': [{'type': 'namespace', 'name': 'web', 'tools': [
      {'type': 'function', 'name': 'run', 'description': text,
       'parameters': {'type': 'object', 'properties': {text: {'type': 'string'}}}},
    ]}],
  }
  encoded, changed, bare = broker_module._flatten_web_tool(json.dumps(request).encode())
  assert changed and bare
  expected = dict(request, tools=[dict(request['tools'][0]['tools'][0], name='mobius_web_run')])
  assert json.loads(encoded) == expected
  assert encoded == json.dumps(expected, ensure_ascii=False, separators=(',', ':')).encode(
    'utf-8', errors='backslashreplace',
  )
  assert broker_module._flatten_web_tool(encoded) == (encoded, False, False)


def test_web_tool_rewrite_keeps_multibyte_history_within_real_inference_envelope():
  request = {
    'input': [{'role': 'user', 'content': 'é' * 2_700_000}],
    'tools': [{'type': 'namespace', 'name': 'web', 'tools': [
      {'type': 'function', 'name': 'run', 'parameters': {'type': 'object'}},
    ]}],
  }
  body = json.dumps(request, ensure_ascii=False, separators=(',', ':')).encode()
  rewritten, changed, _ = broker_module._flatten_web_tool(body)
  assert changed
  assert len(body) < broker_module.MAX_INFERENCE_BODY
  assert len(rewritten) < broker_module.MAX_INFERENCE_BODY
  assert json.loads(rewritten)['input'] == request['input']


@pytest.mark.parametrize('headroom', [-1, 0, 1])
def test_inference_final_byte_limit_runs_after_real_web_rewrite(monkeypatch, caplog, headroom):
  request = {
    'input': [{'role': 'user', 'content': 'private fixture'}],
    'tools': [{'type': 'namespace', 'name': 'web', 'tools': [
      {'type': 'function', 'name': 'run'},
    ]}],
  }
  body = json.dumps(request, separators=(',', ':')).encode()
  rewritten, changed, _ = broker_module._flatten_web_tool(body)
  maximum = len(rewritten) + headroom
  assert changed and len(body) < maximum
  monkeypatch.setattr(broker_module, 'MAX_INFERENCE_BODY', maximum)
  seen = []

  class FakeBroker:
    def proxy(self, *, body, **_kwargs):
      seen.append(body)
      return httpx.Response(200, headers={'Content-Type': 'application/json'},
                            stream=httpx.ByteStream(b'{"ok":true}'))

  server = broker_module._TcpServer(('127.0.0.1', 0), broker_module._Handler)
  server.broker = FakeBroker()
  server.is_unix = False
  thread = threading.Thread(target=server.serve_forever, daemon=True)
  thread.start()
  try:
    with httpx.Client(base_url=f'http://127.0.0.1:{server.server_address[1]}', trust_env=False) as client:
      response = client.post('/v1/responses', content=body)
    if headroom < 0:
      assert response.status_code == 413
      assert seen == []
      assert response.json() == {
        'error': 'request body is too large', 'code': 'request_body_too_large',
        'origin': 'local_broker', 'request_bytes': len(rewritten),
        'limit_bytes': maximum, 'stage': 'rewritten', 'received_bytes': len(body),
      }
      assert f'request_bytes={len(rewritten)}' in caplog.text
      assert 'private fixture' not in caplog.text
    else:
      assert response.status_code == 200
      assert seen == [rewritten]
  finally:
    server.shutdown()
    server.server_close()
    thread.join(timeout=2)


def test_shared_inbox_broker_exposes_only_exact_response_route():
  path = "/api/instance/v1/browser-access/shared/respond"
  assert broker_module._managed_upstream_path("POST", "/managed" + path) == path
  assert broker_module.BROKER_ROUTE_EPOCH >= 7
  for method, suffix in (("GET", ""), ("DELETE", ""), ("POST", "/other"),
                         ("POST", "?subject=other"), ("POST", "/../grants")):
    assert broker_module._managed_upstream_path(method, "/managed" + path + suffix) is None


@pytest.mark.parametrize("method, path", [
  ("POST", "/api/instance/v1/railway/instances"),
  ("POST", "/api/instance/v1/railway/instances/mob_example/retry"),
  ("DELETE", "/api/instance/v1/railway/instances/mob_example"),
  ("PATCH", "/api/instance/v1/railway/instances/mob_example/compute"),
  ("PATCH", "/api/instance/v1/railway/instances/mob_example/storage"),
  ("POST", "/api/instance/v1/railway/instances/mob_example/recovery"),
  ("POST", "/api/instance/v1/railway/instances/mob_example/confirm-absent"),
  ("POST", "/api/instance/v1/railway/workspace"),
  ("POST", "/api/instance/v1/railway/disconnect"),
  ("PATCH", "/api/instance/v1/railway/instances/mob_example/updates/extra"),
])
def test_broker_never_forwards_owner_only_deployment_actions(method, path):
  # These reach every deployment the owner has; only the owner's own account
  # session on the website may take them, so an instance cannot ask for them.
  assert broker_module._managed_upstream_path(method, "/managed" + path) is None


@pytest.mark.parametrize("method, path", [
  ("GET", "/api/instance/v1/railway"),
  ("GET", "/api/instance/v1/railway/instances/mob_example/metrics"),
  ("GET", "/api/instance/v1/railway/instances/mob_example/recovery/status"),
  ("POST", "/api/instance/v1/railway/connect/start"),
  ("POST", "/api/instance/v1/railway/plan/refresh"),
  ("PATCH", "/api/instance/v1/railway/instances/mob_example"),
  ("PATCH", "/api/instance/v1/railway/instances/mob_example/updates"),
])
def test_broker_keeps_reads_and_reviewed_deployment_writes(method, path):
  assert broker_module._managed_upstream_path(method, "/managed" + path) == path


@pytest.mark.parametrize("sort", ["updated", "trending", "installs"])
def test_broker_admits_every_listing_query_the_community_route_sends(sort):
  """The App Store's listing reaches the registry only through the broker's
  query allowlist, so drive the real route and broker client encoding into it."""
  import asyncio

  from app.community_broker import CommunityBrokerClient
  from app.routes import community

  sent = []

  def registry(request):
    sent.append(request.url.raw_path.decode("ascii"))
    return httpx.Response(200, json={"items": [], "sort": sort})

  client = CommunityBrokerClient(transport=httpx.MockTransport(registry))
  original = community.community_broker
  community.community_broker = client
  try:
    response = asyncio.run(community.list_community_apps(
      q="latex", limit=25, offset=0, sort=sort, _=None,
    ))
  finally:
    community.community_broker = original

  assert response.status_code == 200
  (target,) = sent
  route_path, _, query = target.partition("?")
  assert broker_module._community_scope("GET", route_path, query) == "community:read"
  # The default listing stays the request every broker version accepts.
  assert ("sort=" in query) == (sort != "updated")
  assert broker_module.BROKER_ROUTE_EPOCH >= 10


@pytest.mark.parametrize("region_options, workspace_ids", [
  (False, True), (True, False), (True, True),
])
def test_broker_forwards_every_railway_inventory_option_identity_sends(
  region_options, workspace_ids,
):
  from app.routes.identity import _railway_inventory_query

  path = "/api/instance/v1/railway" + _railway_inventory_query(
    include_region_options=region_options, include_workspace_ids=workspace_ids,
  )
  assert "?" in path
  assert broker_module._managed_upstream_path("GET", "/managed" + path) == path
  assert broker_module.BROKER_ROUTE_EPOCH >= 9


def test_broker_forwards_only_the_display_cost_metrics_read_opt_in():
  path = "/api/instance/v1/railway/instances/mob_example/metrics?cost=1"
  assert broker_module._managed_upstream_path("GET", "/managed" + path) == path
  assert broker_module.BROKER_ROUTE_EPOCH >= 11


def test_broker_forwards_the_credits_key_route_account_pairing_depends_on():
  # A served broker older than this route would 404 every one-tap pairing, so
  # the epoch must reject it in favour of the baked copy.
  from app.credits_client import ACCOUNT_KEY_ROUTE

  upstream = ACCOUNT_KEY_ROUTE.removeprefix("/managed")
  assert broker_module._managed_upstream_path("POST", ACCOUNT_KEY_ROUTE) == upstream
  assert broker_module.BROKER_ROUTE_EPOCH >= 12


@pytest.mark.parametrize("suffix", [
  "?", "?cost", "?cost=", "?cost=0", "?cost=true", "?cost=%31",
  "?%63ost=1", "?cost=1&", "?cost=1&cost=1", "?cost=1&next=evil",
  "?cost=1&region_options=1", "?cost=1#fragment", "/?cost=1",
])
def test_broker_rejects_noncanonical_or_extra_metrics_queries(suffix):
  path = "/managed/api/instance/v1/railway/instances/mob_example/metrics" + suffix
  assert broker_module._managed_upstream_path("GET", path) is None


@pytest.mark.parametrize("method, path", [
  ("POST", "/api/instance/v1/railway/instances/mob_example/metrics"),
  ("PATCH", "/api/instance/v1/railway/instances/mob_example/metrics"),
  ("DELETE", "/api/instance/v1/railway/instances/mob_example/metrics"),
  ("GET", "/api/instance/v1/railway/instances/not_an_instance/metrics"),
  ("GET", "/api/instance/v1/railway/instances/mob_example/recovery/status"),
  ("GET", "/api/instance/v1/railway"),
  ("GET", "/api/instance/v1/identity"),
])
def test_broker_cost_opt_in_cannot_escape_the_metrics_read(method, path):
  assert broker_module._managed_upstream_path(method, "/managed" + path + "?cost=1") is None


@pytest.mark.parametrize("method, path", [
  ("GET", "/api/instance/v1/railway?"),
  ("GET", "/api/instance/v1/railway?next=evil"),
  ("GET", "/api/instance/v1/railway?region_options=1&next=evil"),
  ("GET", "/api/instance/v1/railway?region_options=1&region_options=1"),
  ("GET", "/api/instance/v1/railway?workspace_ids=1&region_options=1"),
  ("GET", "/api/instance/v1/railway?region_options=1&"),
  ("GET", "/api/instance/v1/railway?region_options"),
  ("GET", "/api/instance/v1/railway?region_options=0"),
  ("GET", "/api/instance/v1/railway?region_options=%31"),
  ("GET", "/api/instance/v1/railway?region_options=1#x"),
  ("GET", "/api/instance/v1/railway/?region_options=1"),
  ("GET", "/api/instance/v1/railway/instances/mob_example/metrics?region_options=1"),
  ("GET", "/api/instance/v1/identity?region_options=1"),
  ("GET", "/api/instance/v1/agent?workspace_ids=1"),
  ("POST", "/api/instance/v1/railway/plan/refresh?region_options=1"),
  ("PATCH", "/api/instance/v1/railway?region_options=1"),
])
def test_broker_refuses_every_other_managed_query(method, path):
  assert broker_module._managed_upstream_path(method, "/managed" + path) is None


def test_stray_link_from_other_launcher_is_not_loaded(broker):
  broker_module._atomic_root_write(broker_module.STATE_PATH, _link(broker, STAGING_LAUNCHER))
  assert broker._load_state() is None
  broker_module._atomic_root_write(broker_module.STATE_PATH, _link(broker, "HTTPS://WWW.MOBIUS.YOU/"))
  assert broker._load_state() is not None


@pytest.mark.parametrize("occupied", [False, True])
def test_case_sensitive_launcher_files_are_adopted_without_overwrite(
  broker, monkeypatch, occupied,
):
  raw = "HTTPS://STAGING.LAUNCHER.EXAMPLE"
  launcher = broker_module.launcher_origin({"MOBIUS_IDENTITY_ISSUER": raw})
  _use_launcher(monkeypatch, launcher)
  old_link = broker_module.launcher_file(broker_module.PRIVATE_DIR, "identity.json", raw)
  old_receipt = broker_module.launcher_file(broker_module.PRIVATE_DIR, "pending-enrollment.jwt", raw)
  link = _link(broker, raw)
  receipt = _unsigned_receipt(broker.instance_id, issuer=raw).encode("ascii")
  broker_module._atomic_root_write(old_link, link)
  broker_module._atomic_root_write(old_receipt, receipt)
  if occupied:
    current = _link(broker, launcher).replace(b"user_example", b"user_current")
    broker_module._atomic_root_write(broker_module.STATE_PATH, current)
    broker_module._atomic_root_write(broker_module.PENDING_BOOTSTRAP_PATH, b"current")
  updated = broker_module.Broker()
  try:
    assert updated.identity()["subject"] == ("user_current" if occupied else "user_example")
    assert broker_module.STATE_PATH.read_bytes() == (current if occupied else link)
    assert broker_module.PENDING_BOOTSTRAP_PATH.read_bytes() == (b"current" if occupied else receipt)
    assert old_link.exists() is occupied
    assert old_receipt.exists() is occupied
  finally:
    updated.close()


def test_case_sensitive_default_file_is_adopted(broker, monkeypatch):
  raw = "HTTPS://WWW.MOBIUS.YOU"
  old = broker_module.launcher_file(broker_module.PRIVATE_DIR, "identity.json", raw)
  link = _link(broker, raw)
  broker_module._atomic_root_write(old, link)
  updated = broker_module.Broker()
  try:
    assert updated.identity()["linked"] is True
    assert broker_module.STATE_PATH.read_bytes() == link
    assert not old.exists()
  finally:
    updated.close()


def test_case_sensitive_file_with_wrong_issuer_is_not_adopted(broker, monkeypatch):
  raw = "HTTPS://STAGING.LAUNCHER.EXAMPLE"
  _use_launcher(monkeypatch, broker_module.launcher_origin({"MOBIUS_IDENTITY_ISSUER": raw}))
  old = broker_module.launcher_file(broker_module.PRIVATE_DIR, "identity.json", raw)
  broker_module._atomic_root_write(old, _link(broker, broker_module.DEFAULT_LAUNCHER))
  updated = broker_module.Broker()
  try:
    assert updated.identity()["linked"] is False
    assert old.exists()
    assert not broker_module.STATE_PATH.exists()
  finally:
    updated.close()


def test_case_changed_at_upgrade_finds_unambiguous_hashed_files(broker, monkeypatch):
  old_spelling = "HTTPS://STAGING.LAUNCHER.EXAMPLE"
  launcher = "https://staging.launcher.example"
  _use_launcher(monkeypatch, launcher)
  old_link = broker_module.launcher_file(broker_module.PRIVATE_DIR, "identity.json", old_spelling)
  old_receipt = broker_module.launcher_file(broker_module.PRIVATE_DIR, "pending-enrollment.jwt", old_spelling)
  link = _link(broker, launcher)
  receipt = _unsigned_receipt(broker.instance_id, issuer=launcher).encode("ascii")
  broker_module._atomic_root_write(old_link, link)
  broker_module._atomic_root_write(old_receipt, receipt)
  updated = broker_module.Broker()
  try:
    assert updated.identity()["linked"] is True
    assert broker_module.STATE_PATH.read_bytes() == link
    assert broker_module.PENDING_BOOTSTRAP_PATH.read_bytes() == receipt
    assert not old_link.exists() and not old_receipt.exists()
  finally:
    updated.close()


def test_multiple_matching_legacy_files_are_not_arbitrarily_adopted(broker, monkeypatch):
  launcher = "https://staging.launcher.example"
  _use_launcher(monkeypatch, launcher)
  for name in ("identity.json", "pending-enrollment.jwt"):
    for spelling in ("HTTPS://STAGING.LAUNCHER.EXAMPLE", "https://STAGING.launcher.example"):
      path = broker_module.launcher_file(broker_module.PRIVATE_DIR, name, spelling)
      value = (_link(broker, launcher) if name == "identity.json" else
               _unsigned_receipt(broker.instance_id, issuer=launcher).encode("ascii"))
      broker_module._atomic_root_write(path, value)
  updated = broker_module.Broker()
  try:
    assert updated.identity()["linked"] is False
    assert not broker_module.PENDING_BOOTSTRAP_PATH.exists()
    assert len(list(broker_module.PRIVATE_DIR.glob("identity.*.json"))) == 2
    assert len(list(broker_module.PRIVATE_DIR.glob("pending-enrollment.*.jwt"))) == 2
  finally:
    updated.close()


def test_hashed_and_unsuffixed_matching_links_are_ambiguous(broker, monkeypatch):
  launcher = "https://staging.launcher.example"
  historical = broker_module.STATE_PATH
  link = _link(broker, launcher)
  broker_module._atomic_root_write(historical, link)
  _use_launcher(monkeypatch, launcher)
  hashed = broker_module.launcher_file(
    broker_module.PRIVATE_DIR, "identity.json", "HTTPS://STAGING.LAUNCHER.EXAMPLE"
  )
  broker_module._atomic_root_write(hashed, link)
  updated = broker_module.Broker()
  try:
    assert updated.identity()["linked"] is False
    assert not broker_module.STATE_PATH.exists()
    assert historical.read_bytes() == hashed.read_bytes() == link
  finally:
    updated.close()


def test_compat_reclaim_includes_inactive_launcher_files_before_scanning(
  tmp_path, monkeypatch,
):
  private, _key = _legacy_state_paths(tmp_path, monkeypatch)
  inactive = []
  for name in broker_module.LAUNCHER_FILES:
    path = broker_module.launcher_file(private, name, STAGING_LAUNCHER)
    path.write_text('{}', encoding='utf-8')
    path.chmod(0o600)
    inactive.append(path)
  adopted = _record_adopted_inodes(monkeypatch)

  broker_module._reclaim_private_state_after_compat_chown()

  assert {path.stat().st_ino for path in inactive} <= {
    inode for inode, _uid, _gid in adopted
  }


@pytest.mark.parametrize('kind', ['symlink', 'hardlink', 'permissive'])
def test_compat_reclaim_refuses_unsafe_inactive_launcher_file(
  tmp_path, monkeypatch, kind,
):
  private, _key = _legacy_state_paths(tmp_path, monkeypatch)
  path = broker_module.launcher_file(private, 'identity.json', STAGING_LAUNCHER)
  target = tmp_path / 'outside'
  target.write_text('{}', encoding='utf-8')
  target.chmod(0o600)
  if kind == 'symlink':
    path.symlink_to(target)
  elif kind == 'hardlink':
    os.link(target, path)
  else:
    path.write_text('{}', encoding='utf-8')
    path.chmod(0o644)
  adopted = _record_adopted_inodes(monkeypatch)
  with pytest.raises(RuntimeError, match='file is unsafe'):
    broker_module._reclaim_private_state_after_compat_chown()
  assert adopted == []
  assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_boot_reclaims_inactive_link_before_issuer_scan(tmp_path, monkeypatch):
  private, _key = _legacy_state_paths(tmp_path, monkeypatch)
  monkeypatch.setattr(broker_module, 'IDENTITY_BASE_URL', broker_module.DEFAULT_LAUNCHER)
  inactive = broker_module.launcher_file(private, 'identity.json', STAGING_LAUNCHER)
  inactive.write_text(json.dumps({'issuer': STAGING_LAUNCHER}), encoding='utf-8')
  inactive.chmod(0o600)
  adopted = _record_adopted_inodes(monkeypatch)
  real_lstat = os.lstat

  def simulated_lstat(path, *args, **kwargs):
    info = real_lstat(path, *args, **kwargs)
    # Simulate ownership restored by the fake fchown, without requiring root.
    if info.st_ino in {inode for inode, _uid, _gid in adopted}:
      fields = list(info)
      fields[stat.ST_UID] = fields[stat.ST_GID] = 0
      return os.stat_result(fields)
    return info

  monkeypatch.setattr(broker_module.os, 'lstat', simulated_lstat)
  with pytest.raises(RuntimeError, match='file is unsafe'):
    broker_module._adopt_historical_launcher_files()
  broker_module._reclaim_private_state_after_compat_chown()
  broker_module._adopt_historical_launcher_files()
  assert inactive.exists()


@pytest.mark.parametrize('crash_after_rename', [False, True])
def test_interrupted_adoption_does_not_leave_hard_links(
  broker, monkeypatch, crash_after_rename,
):
  historical = broker_module.STATE_PATH
  link = _link(broker, STAGING_LAUNCHER)
  broker_module._atomic_root_write(historical, link)
  _use_launcher(monkeypatch, STAGING_LAUNCHER)
  real_rename = broker_module._rename_noreplace

  def interrupted(source, destination):
    if crash_after_rename:
      assert real_rename(source, destination)
    raise RuntimeError('simulated crash')

  monkeypatch.setattr(broker_module, '_rename_noreplace', interrupted)
  with pytest.raises(RuntimeError, match='simulated crash'):
    broker_module._adopt_historical_launcher_files()
  paths = [path for path in (historical, broker_module.STATE_PATH) if path.exists()]
  assert len(paths) == 1
  assert paths[0].stat().st_nlink == 1
  assert paths[0].read_bytes() == link
  # Simulate the next root boot's reclamation, without requiring root.
  with monkeypatch.context() as boot:
    boot.setattr(broker_module.os, 'geteuid', lambda: 0)
    boot.setattr(broker_module.os, 'fchown', lambda *_args: None)
    boot.setattr(
      broker_module.pwd, 'getpwnam',
      lambda _name: SimpleNamespace(pw_uid=os.getuid(), pw_gid=os.getgid()),
    )
    broker_module._reclaim_private_state_after_compat_chown()
  monkeypatch.setattr(broker_module, '_rename_noreplace', real_rename)
  broker_module._adopt_historical_launcher_files()
  assert broker_module.STATE_PATH.read_bytes() == link
  assert not historical.exists()
  assert broker_module.STATE_PATH.stat().st_nlink == 1


def test_noreplace_rename_does_not_overwrite_destination_created_during_adoption(
  broker, monkeypatch,
):
  historical = broker_module.STATE_PATH
  original = _link(broker, STAGING_LAUNCHER)
  broker_module._atomic_root_write(historical, original)
  _use_launcher(monkeypatch, STAGING_LAUNCHER)
  current = original.replace(b'user_example', b'user_current')
  real_rename = broker_module._rename_noreplace

  def race(source, destination):
    broker_module._atomic_root_write(destination, current)
    return real_rename(source, destination)

  monkeypatch.setattr(broker_module, '_rename_noreplace', race)
  broker_module._adopt_historical_launcher_files()
  assert broker_module.STATE_PATH.read_bytes() == current
  assert historical.read_bytes() == original
  assert historical.stat().st_nlink == broker_module.STATE_PATH.stat().st_nlink == 1


def test_unavailable_atomic_rename_leaves_legacy_file_untouched(broker, monkeypatch):
  historical = broker_module.STATE_PATH
  value = _link(broker, STAGING_LAUNCHER)
  broker_module._atomic_root_write(historical, value)
  _use_launcher(monkeypatch, STAGING_LAUNCHER)
  monkeypatch.setattr(broker_module.ctypes, 'CDLL', lambda *_args, **_kwargs: object())
  broker_module._adopt_historical_launcher_files()
  assert historical.read_bytes() == value
  assert not broker_module.STATE_PATH.exists()


def test_reclaim_still_rejects_two_known_names_with_same_inode(tmp_path, monkeypatch):
  private, _key = _legacy_state_paths(tmp_path, monkeypatch)
  source = private / 'identity.json'
  source.write_text('{}', encoding='utf-8')
  source.chmod(0o600)
  dest = broker_module.launcher_file(private, 'identity.json', STAGING_LAUNCHER)
  os.link(source, dest)
  adopted = _record_adopted_inodes(monkeypatch)
  with pytest.raises(RuntimeError, match='file is unsafe'):
    broker_module._reclaim_private_state_after_compat_chown()
  assert adopted == []
  assert source.exists() and dest.exists()


@pytest.mark.parametrize("method", ["GET", "PUT", "DELETE", "POST"])
def test_broker_forwards_the_vault_email_reset_routes_identity_sends(method):
  # A served broker without PUT and DELETE on the share would leave a managed
  # Möbius unable to turn email reset on, so the epoch rejects it.
  path = "/api/instance/v1/identity/vault-recovery" + ("/share" if method in ("PUT", "DELETE") else "")
  assert broker_module._managed_upstream_path(method, "/managed" + path) == path
  for suffix in ("/code", "/redeem"):
    assert broker_module._managed_upstream_path("POST", "/managed/api/instance/v1/identity/vault-recovery" + suffix)
  assert broker_module.BROKER_ROUTE_EPOCH >= 13


@pytest.mark.parametrize("method, path", [
  ("PUT", "/api/instance/v1/identity"),
  ("PUT", "/api/instance/v1/identity/vault-recovery"),
  ("DELETE", "/api/instance/v1/identity/vault-recovery"),
  ("DELETE", "/api/instance/v1/identity/profile"),
  ("PUT", "/api/instance/v1/identity/vault-recovery/share/extra"),
])
def test_broker_email_reset_writes_stay_exact(method, path):
  assert broker_module._managed_upstream_path(method, "/managed" + path) is None


def test_broker_forwards_the_revision_a_share_delete_names(broker):
  # The share delete names the exact revision to remove in a JSON body: the
  # broker reads a DELETE's body like any other and forwards it with its type.
  seen = {}

  class FakeClient:
    def build_request(self, method, url, **kwargs):
      seen.update(method=method, url=url, content=kwargs.get("content"), headers=kwargs["headers"])
      return httpx.Request(method, url, content=kwargs.get("content"), headers=kwargs["headers"])

    def send(self, request, *, stream):
      return httpx.Response(204, request=request)

    def close(self):
      return None

  broker.client.close()
  broker.client = FakeClient()
  broker.managed_credentials = ("https://account.example", "mob_example", "s" * 32)
  body = b'{"revision":"gen-1234567890abcdef"}'
  broker.proxy(
    method="DELETE", path="/managed/api/instance/v1/identity/vault-recovery/share", body=body,
    headers={"content-type": "application/json"}, allow_private_routes=True,
  ).close()
  assert seen["method"] == "DELETE" and seen["content"] == body
  assert seen["url"] == "https://account.example/api/instance/v1/identity/vault-recovery/share"
  assert seen["headers"]["Content-Type"] == "application/json"

  socket_dir = Path(tempfile.mkdtemp(prefix="broker-", dir="/tmp"))
  socket_path = socket_dir / "broker.sock"
  received = []

  class FakeBroker:
    def proxy(self, *, method, path, body, headers, allow_private_routes):
      received.append((method, path, body, headers.get("content-type")))
      return httpx.Response(204, request=httpx.Request(method, "https://account.example" + path))

  server = broker_module._UnixServer(str(socket_path), broker_module._Handler)
  server.broker = FakeBroker()
  server.is_unix = True
  thread = threading.Thread(target=server.serve_forever, daemon=True)
  thread.start()
  try:
    transport = httpx.HTTPTransport(uds=str(socket_path))
    with httpx.Client(transport=transport, base_url="http://broker") as client:
      answer = client.request("DELETE", "/managed/api/instance/v1/identity/vault-recovery/share",
                              json={"revision": "gen-1234567890abcdef"})
    assert answer.status_code == 204
    assert received == [("DELETE", "/managed/api/instance/v1/identity/vault-recovery/share",
                         b'{"revision":"gen-1234567890abcdef"}', "application/json")]
  finally:
    server.shutdown()
    server.server_close()
    thread.join(timeout=2)
    shutil.rmtree(socket_dir, ignore_errors=True)


def _link_broker(broker) -> None:
  """Give the broker a saved link, as an earlier enrollment left it."""
  state = {
    "issuer": broker_module.IDENTITY_BASE_URL,
    "subject": "user_example",
    "instance_id": broker.instance_id,
    "key_thumbprint": broker.thumbprint(),
    "key_generation": 1,
  }
  broker_module._atomic_root_write(
    broker_module.STATE_PATH, json.dumps(state).encode(),
  )
  broker.state = state


def _launcher_answers(broker, handler) -> None:
  broker.client.close()
  broker.client = httpx.Client(transport=httpx.MockTransport(handler))


@pytest.mark.parametrize("gateway_direct", [False, True])
def test_a_link_the_launcher_ended_is_forgotten_so_sign_in_can_enroll_again(
  broker, gateway_direct,
):
  _link_broker(broker)
  broker.gateway_direct = gateway_direct
  broker_module._atomic_root_write(broker_module.OAUTH_STATE_PATH, b"{}")
  key_before = broker_module.KEY_PATH.read_bytes()

  def handler(request: httpx.Request):
    if request.url.path == "/identity/capabilities":
      return httpx.Response(401, json={"error": "identity_link_revoked"})
    return httpx.Response(401, json={"error": {"code": "identity_link_unavailable"}})

  _launcher_answers(broker, handler)
  with pytest.raises(httpx.HTTPStatusError):
    _read_models(broker)

  assert broker.identity()["linked"] is False
  assert not broker_module.STATE_PATH.exists()
  # A sign-in already under way, and this server's own identity, survive.
  assert broker_module.OAUTH_STATE_PATH.exists()
  assert broker_module.KEY_PATH.read_bytes() == key_before
  restarted = broker_module.Broker()
  try:
    assert restarted.identity()["linked"] is False
    assert restarted.instance_id == broker.instance_id
  finally:
    restarted.close()


@pytest.mark.parametrize("answer", [
  {"status_code": 401, "json": {"error": "invalid_assertion"}},
  {"status_code": 401, "json": {"error": {"code": "identity_link_revoked"}}},
  {"status_code": 401, "text": "identity_link_revoked"},
  {"status_code": 403, "json": {"error": "identity_link_revoked"}},
  {"status_code": 409, "json": {"error": "assertion_replayed"}},
  {"status_code": 503, "json": {"error": "identity_link_revoked"}},
])
def test_other_launcher_failures_keep_the_link(broker, answer):
  _link_broker(broker)
  _launcher_answers(broker, lambda _request: httpx.Response(**answer))

  with pytest.raises(httpx.HTTPStatusError):
    _read_models(broker)

  assert broker.identity()["linked"] is True
  assert broker_module.STATE_PATH.exists()


def test_a_refusal_older_than_a_new_enrollment_keeps_the_new_link(broker):
  _link_broker(broker)

  def handler(_request: httpx.Request):
    # The owner's sign-in finishes while this request is still in flight.
    broker.state = {**broker.state, "linked_at": 2}
    return httpx.Response(401, json={"error": "identity_link_revoked"})

  _launcher_answers(broker, handler)
  with pytest.raises(httpx.HTTPStatusError):
    _read_models(broker)

  assert broker.identity()["linked"] is True
  assert broker_module.STATE_PATH.exists()
