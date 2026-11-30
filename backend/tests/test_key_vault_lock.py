"""Password-locked keys: only the owner's vault password opens them.

The vault program is standalone, so it is loaded from its file like the other
vault tests. Argon2id is made cheap here; its real cost is a constant.
"""

from __future__ import annotations

import base64
import importlib.util
import json
import sys
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

VAULT_PATH = Path(__file__).parents[1] / "vault" / "keyvault.py"
SPEC = importlib.util.spec_from_file_location("mobius_key_vault_lock", VAULT_PATH)
kv = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = kv
SPEC.loader.exec_module(kv)

DUMMY = "dummy-key-0123456789/abc+def"
NEWER = "newer-key-9876543210/zyx-wvu"
PASSWORD = "correct horse battery"
HEADER_SLOT = {"type": "header", "name": "Authorization", "prefix": "Bearer "}
SITE = {"host": "echo.example.com", "methods": ["GET"], "paths": ["/anything/*"]}
OWNER = ("owner", "")
AGENT = ("agent", "chat-1")


@pytest.fixture(autouse=True)
def cheap_kdf(monkeypatch):
  monkeypatch.setattr(kv, "LOCK_KDF", {"name": "argon2id", "iterations": 1, "lanes": 1, "memory_kib": 8})


@pytest.fixture
def vault(tmp_path):
  v = kv.Vault(tmp_path / "vault")
  v.put_key("echo", {"value": DUMMY, "inject": HEADER_SLOT,
                     "grants": {"apps": [], "agents": True, "sites": [SITE]}})
  v.set_lock_password({"password": PASSWORD}, actor="owner")
  return v


def use(vault, caller=AGENT):
  return vault.authorize("echo", caller, "GET", "echo.example.com", "/anything/x").values["value"]


def test_a_locked_key_cannot_be_opened_with_the_vaults_own_files(tmp_path, vault):
  vault.put_key("echo", {"locked": True}, actor="agent:chat-1")
  for path in vault.dir.iterdir():
    if path.is_file():
      assert DUMMY.encode() not in path.read_bytes()
  [part] = json.loads(vault.store_path.read_bytes())["keys"]["echo"]["parts"]
  master = AESGCM((vault.dir / "master.key").read_bytes())
  with pytest.raises(Exception):
    master.decrypt(base64.b64decode(part["nonce"]), base64.b64decode(part["sealed"]), b"echo")
  restarted = kv.Vault(tmp_path / "vault")
  with pytest.raises(kv.KeyLocked):
    use(restarted)
  with pytest.raises(kv.KeyLocked):
    restarted.reveal("echo", OWNER)


def test_locking_needs_a_vault_password_first(tmp_path):
  v = kv.Vault(tmp_path / "fresh")
  v.put_key("echo", {"value": DUMMY, "inject": HEADER_SLOT})
  with pytest.raises(kv.VaultError, match="Set a vault password"):
    v.put_key("echo", {"locked": True})
  assert v.list_keys()[0]["locked"] is False


def test_the_password_unlocks_for_an_hour_then_the_key_locks_itself(vault, monkeypatch):
  vault.put_key("echo", {"locked": True})
  with pytest.raises(kv.VaultError, match="isn't the vault password"):
    vault.unlock_key("echo", "wrong password!", actor="owner")
  answer = vault.unlock_key("echo", PASSWORD, actor="owner")
  assert answer["unlocked_until"]
  assert use(vault) == DUMMY
  assert vault.list_keys()[0]["unlocked_until"] == answer["unlocked_until"]
  real = kv.time.monotonic
  monkeypatch.setattr(kv.time, "monotonic", lambda: real() + kv.UNLOCK_SECS + 1)
  with pytest.raises(kv.KeyLocked):
    use(vault)
  assert vault.list_keys()[0]["unlocked_until"] is None
  vault.drop_expired_unlocks()
  assert vault._unlocked == {}
  outcomes = [e["outcome"] for e in vault.usage(key="echo")]
  assert "unlocked" in outcomes and "denied" in outcomes


def test_agents_never_read_a_locked_key_even_while_it_is_unlocked(vault):
  vault.put_key("echo", {"locked": True})
  vault.unlock_key("echo", PASSWORD, actor="owner")
  with pytest.raises(kv.VaultError, match="never read"):
    vault.reveal("echo", AGENT)
  assert vault.reveal("echo", OWNER) == DUMMY
  assert vault.reveal("echo", ("platform", "model-provider")) == DUMMY
  assert use(vault) == DUMMY


def test_only_the_password_takes_a_lock_off(vault):
  vault.put_key("echo", {"locked": True})
  with pytest.raises(kv.VaultError, match="needs the vault password"):
    vault.put_key("echo", {"locked": False}, actor="agent:chat-1")
  assert vault.unlock_key("echo", PASSWORD, actor="owner", for_good=True)["locked"] is False
  assert vault.list_keys()[0]["locked"] is False
  assert use(kv.Vault(vault.dir)) == DUMMY


def test_a_value_saved_during_an_unlock_stays_locked_and_serves_only_the_new_value(vault):
  vault.put_key("echo", {"locked": True})
  vault.unlock_key("echo", PASSWORD, actor="owner")
  vault.put_key("echo", {"value": NEWER}, actor="agent:chat-1")
  assert vault.list_keys()[0]["locked"] is True
  assert use(vault) == NEWER, "the unlock carries over to the new value, never the old one"
  vault.relock_key("echo", actor="owner")
  with pytest.raises(kv.KeyLocked):
    use(vault)
  restarted = kv.Vault(vault.dir)
  restarted.unlock_key("echo", PASSWORD, actor="owner")
  assert use(restarted) == NEWER


def test_a_deleted_and_recreated_key_is_not_left_unlocked(vault):
  vault.put_key("echo", {"locked": True})
  vault.unlock_key("echo", PASSWORD, actor="owner")
  vault.revoke_key("echo")
  vault.put_key("echo", {"value": NEWER, "inject": HEADER_SLOT, "locked": True,
                         "grants": {"apps": [], "agents": True, "sites": [SITE]}})
  with pytest.raises(kv.KeyLocked):
    use(vault)


def test_relocking_ends_an_unlock_early(vault):
  vault.put_key("echo", {"locked": True})
  vault.unlock_key("echo", PASSWORD, actor="owner")
  vault.relock_key("echo", actor="agent:chat-1")
  with pytest.raises(kv.KeyLocked):
    use(vault)


def test_changing_the_password_keeps_locked_keys_openable(vault):
  vault.put_key("echo", {"locked": True})
  with pytest.raises(kv.VaultError, match="current vault password"):
    vault.set_lock_password({"password": "someone else's guess"}, actor="agent:chat-1")
  vault.set_lock_password({"password": "a brand new passphrase", "current_password": PASSWORD}, actor="owner")
  with pytest.raises(kv.VaultError, match="isn't the vault password"):
    vault.unlock_key("echo", PASSWORD, actor="owner")
  vault.unlock_key("echo", "a brand new passphrase", actor="owner")
  assert use(vault) == DUMMY


def test_a_forgotten_password_is_replaced_only_once_no_key_is_locked(vault):
  vault.put_key("echo", {"locked": True})
  vault.revoke_key("echo")
  assert vault.set_lock_password({"password": "fresh start passphrase"}, actor="owner")["password_set"]


def test_short_passwords_are_refused(tmp_path):
  v = kv.Vault(tmp_path / "fresh")
  with pytest.raises(kv.VaultError, match="at least"):
    v.set_lock_password({"password": "short"}, actor="owner")
  assert v.lock_status()["password_set"] is False


def test_a_locked_single_value_key_survives_a_restart(vault):
  vault.put_key("echo", {"locked": True})
  assert json.loads(vault.store_path.read_bytes())["version"] == kv.STORE_VERSION
  restarted = kv.Vault(vault.dir)
  restarted.unlock_key("echo", PASSWORD, actor="owner")
  assert use(restarted) == DUMMY


def test_a_vault_whose_keys_are_all_locked_still_starts(vault):
  vault.put_key("echo", {"locked": True})
  assert kv.Vault(vault.dir).list_keys()[0]["locked"] is True


def test_a_multi_part_key_locks_every_secret_part_and_keeps_plain_ones(tmp_path, vault):
  vault.put_key("twilio", {
    "parts": [{"name": "sid", "value": "AC123", "secret": False}, {"name": "token", "value": DUMMY}],
    "inject": {"type": "basic", "username": "sid", "password": "token"},
    "locked": True,
  })
  listed = next(k for k in vault.list_keys() if k["name"] == "twilio")
  assert listed["locked"] and {p["name"]: p.get("text") for p in listed["parts"]} == {"sid": "AC123", "token": None}
  with pytest.raises(kv.KeyLocked):
    vault.reveal("twilio", OWNER, "token")
  assert vault.reveal("twilio", OWNER, "sid") == "AC123"
  vault.unlock_key("twilio", PASSWORD, actor="owner")
  assert vault.reveal("twilio", OWNER, "token") == DUMMY


def test_every_new_key_starts_locked_once_a_password_is_set(vault):
  vault.put_key("fresh", {"value": NEWER, "inject": HEADER_SLOT}, actor="agent:chat-1")
  vault.save_owned(7, "0" * 32, "token", NEWER)
  listed = {key["name"]: key["locked"] for key in vault.list_keys()}
  assert listed["fresh"] is True and listed["app7-token"] is True
  assert listed["echo"] is False, "a key from before the password keeps its choice"


def test_a_new_key_confirmed_with_a_wrong_password_is_not_saved(vault):
  with pytest.raises(kv.VaultError, match="isn't the vault password"):
    vault.put_key("fresh", {"value": NEWER, "inject": HEADER_SLOT, "password": "not the password"})
  assert "fresh" not in {key["name"] for key in vault.list_keys()}
  vault.put_key("fresh", {"value": NEWER, "inject": HEADER_SLOT, "password": PASSWORD})
  assert next(k for k in vault.list_keys() if k["name"] == "fresh")["locked"] is True


def test_an_app_refreshing_its_own_secret_stays_unlocked_for_the_rest_of_the_hour(vault):
  install = "0" * 32
  vault.save_owned(7, install, "token", DUMMY)
  app_use = lambda: vault.authorize("app7-token", ("app", f"7:{install}"), "GET", "echo.example.com", "/anything/x")
  vault.put_key("app7-token", {"grants": {"apps": [{"id": 7, "install": install, "sites": [SITE]}],
                                          "agents": False, "sites": []}})
  with pytest.raises(kv.KeyLocked, match="Settings › Keys"):
    app_use()
  vault.unlock_key("app7-token", PASSWORD, actor="owner")
  assert app_use().values["value"] == DUMMY
  vault.save_owned(7, install, "token", NEWER)
  assert app_use().values["value"] == NEWER, "the refreshed token is usable at once"
  vault.relock_key("app7-token", actor="owner")
  with pytest.raises(kv.KeyLocked):
    app_use()


def test_a_value_saved_while_locked_is_not_unlocked_by_it(vault):
  vault.put_key("echo", {"locked": True})
  vault.put_key("echo", {"value": NEWER})
  with pytest.raises(kv.KeyLocked):
    use(vault)


def test_a_request_for_a_locked_key_says_it_is_locked(vault):
  vault.put_key("echo", {"locked": True})
  vault.request_for_agents({"key": "echo", "reason": "Try it",
                            "sites": [{"host": "other.example.com", "methods": ["GET"], "paths": ["/*"]}]},
                           actor="agent:chat-1")
  [request] = vault.list_requests()
  assert request["key_exists"] and request["key_locked"]


def test_a_key_saved_with_the_password_is_unlocked_for_the_hour(vault):
  vault.put_key("fresh", {"value": NEWER, "inject": HEADER_SLOT, "password": PASSWORD,
                          "grants": {"apps": [], "agents": True, "sites": [SITE]}})
  listed = next(k for k in vault.list_keys() if k["name"] == "fresh")
  assert listed["locked"] and listed["unlocked_until"]
  assert vault.authorize("fresh", AGENT, "GET", "echo.example.com", "/anything/x").values["value"] == NEWER
  vault.put_key("plain", {"value": NEWER, "inject": HEADER_SLOT})
  assert next(k for k in vault.list_keys() if k["name"] == "plain")["unlocked_until"] is None


def test_an_app_secret_erased_and_saved_again_does_not_inherit_the_old_unlock(vault):
  install = "0" * 32
  vault.save_owned(7, install, "token", DUMMY)
  vault.unlock_key("app7-token", PASSWORD, actor="owner")
  vault.erase_owned(7)
  vault.save_owned(7, install, "token", NEWER)
  listed = next(k for k in vault.list_keys() if k["name"] == "app7-token")
  assert listed["locked"] and listed["unlocked_until"] is None
