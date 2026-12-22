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
  with pytest.raises(kv.VaultError, match="some keys are locked"):
    vault.set_lock_password({"password": "fresh start passphrase", "replace": True}, actor="owner")
  vault.revoke_key("echo")
  # A new lock is chosen explicitly: a missing current password is not a choice.
  with pytest.raises(kv.VaultError, match="choose to replace the lock") as unchosen:
    vault.set_lock_password({"password": "fresh start passphrase"}, actor="owner")
  assert unchosen.value.status == 400
  assert vault.set_lock_password({"password": "fresh start passphrase", "replace": True},
                                 actor="owner")["password_set"]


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


# -- the quantum-resistant (hybrid X25519 + ML-KEM-768) lock -------------------


def _locked_parts(vault, name="echo"):
  return [part for part in json.loads(vault.store_path.read_bytes())["keys"][name]["parts"] if part.get("locked")]


def _make_lock_x25519_only(tmp_path, password=PASSWORD):
  """Rewrite lock.json as a lock made before the hybrid one, then restart."""
  from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

  path = tmp_path / "vault" / "lock.json"
  private = X25519PrivateKey.generate()
  kdf = {**kv.LOCK_KDF, "salt": base64.b64encode(b"s" * 16).decode()}
  nonce = b"n" * 12
  wrapped = kv.KeyLock._kek(password, kdf).encrypt(nonce, private.private_bytes_raw(), kv.LOCK_INFO)
  path.write_text(json.dumps({
    "version": 1, "kdf": kdf, "public": base64.b64encode(private.public_key().public_bytes_raw()).decode(),
    "nonce": base64.b64encode(nonce).decode(), "wrapped": base64.b64encode(wrapped).decode()}))
  return kv.Vault(tmp_path / "vault")


def test_a_new_lock_is_hybrid_and_seals_need_its_ml_kem_half(tmp_path, vault):
  stored = json.loads(vault.lock.path.read_bytes())
  assert stored["version"] == 2 and stored["mlkem_public"]
  vault.put_key("echo", {"locked": True}, actor="owner")
  [part] = _locked_parts(vault)
  assert part["kem"]
  vault.unlock_key("echo", PASSWORD, actor="owner")
  assert use(vault, OWNER) == DUMMY
  # Stripping the ML-KEM ciphertext does not fall back to X25519 alone.
  private = vault.lock.private_for(PASSWORD)
  stripped = {k: v for k, v in part.items() if k != "kem"}
  with pytest.raises(kv.VaultError):
    kv.KeyLock.open(private, stripped, b"echo")


def test_an_x25519_only_lock_still_opens_and_becomes_hybrid_with_its_password(tmp_path, vault):
  vault = _make_lock_x25519_only(tmp_path)
  vault.put_key("echo", {"locked": True}, actor="owner")
  [old] = _locked_parts(vault)
  assert "kem" not in old

  with pytest.raises(kv.VaultError):
    vault.unlock_key("echo", "not the password at all", actor="owner")
  assert "mlkem_public" not in json.loads(vault.lock.path.read_bytes())

  vault.unlock_key("echo", PASSWORD, actor="owner")
  assert use(vault, OWNER) == DUMMY
  stored = json.loads(vault.lock.path.read_bytes())
  assert stored["version"] == 2 and stored["mlkem_public"]
  [new] = _locked_parts(vault)
  assert new["kem"] and new["nonce"] != old["nonce"]

  restarted = kv.Vault(tmp_path / "vault")
  with pytest.raises(kv.KeyLocked):
    use(restarted, OWNER)
  restarted.unlock_key("echo", PASSWORD, actor="owner")
  assert use(restarted, OWNER) == DUMMY


def test_entering_the_password_reseals_every_old_locked_key_without_unlocking_it(tmp_path, vault):
  vault = _make_lock_x25519_only(tmp_path)
  vault.put_key("echo", {"locked": True}, actor="owner")
  vault.put_key("other", {"parts": [{"name": "id", "secret": False, "value": "client-1"},
                                    {"name": "secret", "value": NEWER}],
                          "inject": {"type": "basic", "username": "id", "password": "secret"},
                          "grants": {"apps": [], "agents": True, "sites": [SITE]}}, actor="owner")
  vault.put_key("other", {"locked": True}, actor="owner")
  revision = json.loads(vault.store_path.read_bytes())["keys"]["other"]["revision"]

  vault.check_password(PASSWORD, actor="owner", purpose="opened Settings › Keys")

  assert all(part["kem"] for name in ("echo", "other") for part in _locked_parts(vault, name))
  assert json.loads(vault.store_path.read_bytes())["keys"]["other"]["revision"] == revision
  with pytest.raises(kv.KeyLocked):
    use(vault, OWNER)
  vault.unlock_key("other", PASSWORD, actor="owner")
  assert vault.authorize("other", OWNER, "GET", "echo.example.com", "/anything/x").values["secret"] == NEWER
  audit = vault.audit_path.read_text()
  assert audit.count('"resealed"') == 2


def test_changing_the_password_of_an_old_lock_keeps_its_keys_openable(tmp_path, vault):
  vault = _make_lock_x25519_only(tmp_path)
  vault.put_key("echo", {"locked": True}, actor="owner")
  vault.set_lock_password({"password": "a brand new password", "current_password": PASSWORD}, actor="owner")
  [part] = _locked_parts(vault)
  assert part["kem"]
  restarted = kv.Vault(tmp_path / "vault")
  with pytest.raises(kv.VaultError):
    restarted.unlock_key("echo", PASSWORD, actor="owner")
  restarted.unlock_key("echo", "a brand new password", actor="owner")
  assert use(restarted, OWNER) == DUMMY


# -- email reset: a recovery wrap split between the lock and the account -------

NEW_PASSWORD = "a password typed after a reset"


def _b(text):
  return base64.urlsafe_b64decode(text + "=")


def _two_locked_keys(vault):
  vault.put_key("echo", {"locked": True}, actor="owner")
  vault.put_key("other", {"parts": [{"name": "id", "secret": False, "value": "client-1"},
                                    {"name": "secret", "value": NEWER}],
                          "inject": {"type": "basic", "username": "id", "password": "secret"},
                          "grants": {"apps": [], "agents": True, "sites": [SITE]}}, actor="owner")
  vault.put_key("other", {"locked": True}, actor="owner")


def _held(vault, split):
  """The server tells the vault the account holds ``split``'s B."""
  return vault.account_holds_recovery({"revision": split["generation"], "held": True}, actor="owner")


def _reset_with(vault, split, password=NEW_PASSWORD, *, share=None):
  """Reset with the B the account handed back for ``split`` (as its revision)."""
  return vault.reset_password_with_share(
    {"share": share or split["share"], "revision": split["generation"], "password": password}, actor="owner")


def _resets(vault, split, password=NEW_PASSWORD):
  try:
    return _reset_with(vault, split, password)
  except kv.VaultError as exc:
    if exc.status == 403:
      return None
    raise


def _kept(vault):
  return [split["generation"] for split in json.loads(vault.lock.path.read_bytes()).get("recovery", [])]


def test_turning_email_reset_on_keeps_a_and_hands_out_b_once(vault):
  assert vault.lock_status()["recovery"] is False
  with pytest.raises(kv.VaultError, match="isn't the vault password"):
    vault.enable_recovery("not the password at all", actor="owner")
  answer = vault.enable_recovery(PASSWORD, actor="owner")
  share = _b(answer["share"])
  assert len(share) == 32 and answer["recovery"] is True
  stored = json.loads(vault.lock.path.read_bytes())
  kept = base64.b64decode(stored["recovery"][0]["share"])
  assert len(kept) == 32 and kept != share
  raw = vault.lock.path.read_bytes()
  assert answer["share"].encode() not in raw and base64.b64encode(share) not in raw
  assert bytes(a ^ b for a, b in zip(kept, share)) not in raw
  # Never confirmed, so a second turn-on is a fresh split.
  again = vault.enable_recovery(PASSWORD, actor="owner")
  assert again["share"] != answer["share"] and again["generation"] != answer["generation"]
  outcomes = [(e["outcome"], e.get("reason")) for e in vault.usage(key="(vault)")]
  assert ("email reset turned on", None) in outcomes
  assert ("denied", "wrong vault password (turning email reset on)") in outcomes


def test_a_reset_with_b_keeps_every_locked_key_openable_under_the_new_password(tmp_path, vault):
  _two_locked_keys(vault)
  split = vault.enable_recovery(PASSWORD, actor="owner")
  _held(vault, split)
  answer = _reset_with(vault, split)
  assert answer["recovery"] is True and answer["share"] != split["share"] and len(_b(answer["share"])) == 32
  restarted = kv.Vault(tmp_path / "vault")
  _held(restarted, answer)
  with pytest.raises(kv.VaultError, match="isn't the vault password"):
    restarted.unlock_key("echo", PASSWORD, actor="owner")
  restarted.unlock_key("echo", NEW_PASSWORD, actor="owner")
  restarted.unlock_key("other", NEW_PASSWORD, actor="owner")
  assert use(restarted, OWNER) == DUMMY
  assert restarted.authorize("other", OWNER, "GET", "echo.example.com", "/anything/x").values["secret"] == NEWER
  # Once the fresh B' is with the account, the used B never opens the lock again.
  with pytest.raises(kv.VaultError, match="doesn't open this vault"):
    _reset_with(restarted, split, "yet another password")
  _reset_with(restarted, answer, "yet another password")
  restarted.unlock_key("echo", "yet another password", actor="owner")
  audit = vault.audit_path.read_text()
  assert "vault password reset with an emailed code" in audit
  assert split["share"] not in audit and answer["share"] not in audit and NEW_PASSWORD not in audit


def test_a_wrong_b_is_refused_and_changes_nothing(vault):
  vault.put_key("echo", {"locked": True}, actor="owner")
  split = vault.enable_recovery(PASSWORD, actor="owner")
  before = vault.lock.path.read_bytes()
  with pytest.raises(kv.VaultError, match="doesn't open this vault") as refused:
    _reset_with(vault, split, share=kv._b64url(bytes(32)))
  assert refused.value.status == 403
  # B of this split under a revision the lock doesn't keep opens nothing either.
  with pytest.raises(kv.VaultError, match="doesn't open this vault"):
    _reset_with(vault, {**split, "generation": "a-revision-from-elsewhere"})
  for malformed in ("", "short", split["share"] + "A", split["share"][:-1] + "=", 42, None):
    with pytest.raises(kv.VaultError, match="Give the reset share") as bad:
      _reset_with(vault, {**split, "share": malformed})
    assert bad.value.status == 400
  for revision in (None, "", 42, "x" * 65):
    with pytest.raises(kv.VaultError, match="revision") as bad:
      _reset_with(vault, {**split, "generation": revision})
    assert bad.value.status == 400
  assert vault.lock.path.read_bytes() == before
  vault.unlock_key("echo", PASSWORD, actor="owner")
  assert ("denied", "email reset share doesn't match") in [
    (e["outcome"], e.get("reason")) for e in vault.usage(key="(vault)")]


def test_a_too_short_new_password_is_refused_before_b_is_spent(vault):
  split = vault.enable_recovery(PASSWORD, actor="owner")
  with pytest.raises(kv.VaultError, match="at least") as refused:
    _reset_with(vault, split, "short")
  assert refused.value.status == 400
  _reset_with(vault, split)


def test_a_lock_without_email_reset_works_as_before_and_refuses_a_reset(tmp_path, vault):
  vault.put_key("echo", {"locked": True}, actor="owner")
  assert "recovery" not in json.loads(vault.lock.path.read_bytes())
  with pytest.raises(kv.VaultError, match="not turned on") as refused:
    _reset_with(vault, {"share": kv._b64url(bytes(32)), "generation": "any-revision"})
  assert refused.value.status == 409
  vault.set_lock_password({"password": NEW_PASSWORD, "current_password": PASSWORD}, actor="owner")
  assert kv.Vault(tmp_path / "vault").lock_status()["recovery"] is False
  vault.unlock_key("echo", NEW_PASSWORD, actor="owner")


def test_an_x25519_only_lock_gains_its_hybrid_half_before_email_reset_wraps_it(tmp_path, vault):
  vault = _make_lock_x25519_only(tmp_path)
  vault.put_key("echo", {"locked": True}, actor="owner")
  split = vault.enable_recovery(PASSWORD, actor="owner")
  assert all(part["kem"] for part in _locked_parts(vault))
  _reset_with(vault, split)
  restarted = kv.Vault(tmp_path / "vault")
  restarted.unlock_key("echo", NEW_PASSWORD, actor="owner")
  assert use(restarted, OWNER) == DUMMY


def test_changing_the_password_keeps_email_reset_and_a_new_lock_drops_it(vault):
  split = vault.enable_recovery(PASSWORD, actor="owner")
  vault.set_lock_password({"password": NEW_PASSWORD, "current_password": PASSWORD}, actor="owner")
  assert vault.lock_status()["recovery"] is True
  answer = _reset_with(vault, split, "after a change, a reset")
  # No key is locked, so a new lock may replace this one: it has no email reset.
  vault.set_lock_password({"password": "a whole new lock here", "replace": True}, actor="owner")
  assert vault.lock_status()["recovery"] is False
  with pytest.raises(kv.VaultError, match="not turned on"):
    _reset_with(vault, answer)
  # Both splits it dropped are remembered: a share of either is removed from the account.
  for dropped in (split, answer):
    assert _held(vault, dropped)["forget"] == dropped["generation"]


def test_turning_email_reset_off_needs_the_password_or_the_share_it_handed_out(vault):
  split = vault.enable_recovery(PASSWORD, actor="owner")
  _held(vault, split)
  with pytest.raises(kv.VaultError, match="isn't the vault password"):
    vault.disable_recovery({"password": "not the password at all"}, actor="owner")
  with pytest.raises(kv.VaultError, match="doesn't open this vault"):
    vault.disable_recovery({"share": kv._b64url(bytes(32))}, actor="owner")
  assert vault.lock_status()["recovery"] is True
  assert vault.disable_recovery({"password": PASSWORD}, actor="owner")["recovery"] is False
  assert "recovery" not in json.loads(vault.lock.path.read_bytes())
  with pytest.raises(kv.VaultError, match="not turned on"):
    _reset_with(vault, split)
  again = vault.enable_recovery(PASSWORD, actor="owner")
  # The account wrote that B nowhere: only its split goes, and it is not
  # remembered as one the account may hold.
  assert vault.disable_recovery({"share": again["share"]}, actor="owner")["recovery"] is False
  assert _held(vault, again)["forget"] is None and _held(vault, split)["forget"] == split["generation"]
  assert vault.disable_recovery({"password": PASSWORD}, actor="owner")["recovery"] is False, "idempotent"
  vault.check_password(PASSWORD, actor="owner", purpose="opened Settings › Keys")


def test_a_split_is_confirmed_by_the_revision_the_account_holds(vault):
  first = vault.enable_recovery(PASSWORD, actor="owner")
  assert first["recovery"] is True and first["recovery_handed_over"] is False
  assert first["recovery_generation"] is None
  assert isinstance(first["generation"], str) and 16 <= len(first["generation"]) <= kv.MAX_RECOVERY_REVISION
  second = vault.enable_recovery(PASSWORD, actor="owner")
  assert second["generation"] != first["generation"]
  # What the account holds without a share, or a revision kept nowhere here, confirms nothing.
  for revision, held in ((second["generation"], False), (None, True), ("a-revision-from-elsewhere", True)):
    answer = vault.account_holds_recovery({"revision": revision, "held": held}, actor="owner")
    assert answer["recovery_handed_over"] is False and answer["forget"] is None
  for wrong in ("", 42, "x" * 65):
    with pytest.raises(kv.VaultError, match="revision"):
      vault.account_holds_recovery({"revision": wrong, "held": True}, actor="owner")
  assert _kept(vault) == [first["generation"], second["generation"]]
  answer = _held(vault, second)
  assert answer["recovery_handed_over"] is True and answer["recovery_generation"] == second["generation"]
  # Both uploads replaced "no share": the first can never land now, so it goes.
  assert _kept(vault) == [second["generation"]]
  # A password change keeps the split and what the account holds.
  vault.set_lock_password({"password": NEW_PASSWORD, "current_password": PASSWORD}, actor="owner")
  assert vault.lock_status()["recovery_generation"] == second["generation"]
  # A reset confirms the used split (the account held it) and makes a new
  # one in its place, confirmed once the account holds that.
  reset = _reset_with(vault, second, PASSWORD)
  assert reset["generation"] not in (first["generation"], second["generation"])
  assert reset["recovery_generation"] == second["generation"]
  assert _held(vault, reset)["recovery_generation"] == reset["generation"]
  assert _kept(vault) == [reset["generation"]]
  vault.disable_recovery({"password": PASSWORD}, actor="owner")
  assert _held(vault, reset)["recovery_handed_over"] is False


def _audit_fails(monkeypatch, vault):
  real = vault._append

  def append(path, *args, **kwargs):
    if path == vault.audit_path:
      raise OSError(28, "No space left on device")
    return real(path, *args, **kwargs)
  monkeypatch.setattr(vault, "_append", append)


def test_a_reset_that_is_saved_answers_its_new_share_even_if_the_audit_line_fails(
  tmp_path, monkeypatch, capsys, vault,
):
  vault.put_key("echo", {"locked": True}, actor="owner")
  split = vault.enable_recovery(PASSWORD, actor="owner")
  _audit_fails(monkeypatch, vault)
  answer = _reset_with(vault, split)
  assert len(_b(answer["share"])) == 32 and answer["recovery"] is True
  assert "saved, but could not audit 'vault password reset with an emailed code'" in capsys.readouterr().err
  # Committed: the new password opens, and the answered share is the one that resets next.
  kv.Vault(tmp_path / "vault").unlock_key("echo", NEW_PASSWORD, actor="owner")
  _reset_with(vault, answer, "and once more after")
  # Turning on, off and changing the password commit the same way.
  assert len(_b(vault.enable_recovery("and once more after", actor="owner", replace=True)["share"])) == 32
  assert vault.disable_recovery({"password": "and once more after"}, actor="owner")["recovery"] is False
  vault.set_lock_password({"password": NEW_PASSWORD, "current_password": "and once more after"}, actor="owner")
  kv.Vault(tmp_path / "vault").unlock_key("echo", NEW_PASSWORD, actor="owner")


def test_a_reset_the_vault_could_not_save_changes_nothing(monkeypatch, vault):
  vault.put_key("echo", {"locked": True}, actor="owner")
  split = vault.enable_recovery(PASSWORD, actor="owner")
  before = vault.lock.path.read_bytes()

  real = kv._atomic_write
  full = [True]

  def full_disk(path, data):
    if full[0]:
      raise OSError(28, "No space left on device")
    return real(path, data)
  monkeypatch.setattr(kv, "_atomic_write", full_disk)
  with pytest.raises(OSError):
    _reset_with(vault, split)
  full[0] = False
  assert vault.lock.path.read_bytes() == before
  vault.unlock_key("echo", PASSWORD, actor="owner")
  # The account's share still resets: nothing was spent but the code.
  _reset_with(vault, split)


def test_a_split_whose_upload_may_still_land_keeps_opening_the_lock(tmp_path, vault):
  vault.put_key("echo", {"locked": True}, actor="owner")
  working = vault.enable_recovery(PASSWORD, actor="owner")
  _held(vault, working)
  # A replacement whose upload timed out: the account holds the working B
  # or the new one, and either resets.
  pending = vault.enable_recovery(PASSWORD, actor="owner", replace=True, replaces=working["generation"])
  assert vault.lock_status()["recovery_generation"] == working["generation"]
  # Seen holding the working revision still: the replacement may yet land.
  _held(vault, working)
  assert _kept(vault) == [working["generation"], pending["generation"]]
  assert _resets(vault, pending) is not None
  kv.Vault(tmp_path / "vault").unlock_key("echo", NEW_PASSWORD, actor="owner")


def test_a_repeated_or_refused_turn_on_keeps_the_working_split(vault):
  working = vault.enable_recovery(PASSWORD, actor="owner")
  _held(vault, working)
  before = vault.lock.path.read_bytes()
  # A stale Turn on from another tab: already on, nothing changes or leaves the vault.
  again = vault.enable_recovery(PASSWORD, actor="owner")
  assert "share" not in again and again["recovery_handed_over"] is True
  assert vault.lock.path.read_bytes() == before
  # A replacement the account refused goes alone; the working B still resets.
  refused = vault.enable_recovery(PASSWORD, actor="owner", replace=True, replaces=working["generation"])
  assert vault.lock_status()["recovery_handed_over"] is True, "on until the replacement is confirmed"
  vault.disable_recovery({"share": refused["share"]}, actor="owner")
  assert vault.lock_status()["recovery_generation"] == working["generation"]
  assert _resets(vault, working) is not None
  with pytest.raises(kv.VaultError, match="revision"):
    vault.enable_recovery(PASSWORD, actor="owner", replace=True, replaces="x" * 65)


def test_a_reset_whose_answer_was_lost_is_made_again_with_the_same_b(tmp_path, vault):
  vault.put_key("echo", {"locked": True}, actor="owner")
  split = vault.enable_recovery(PASSWORD, actor="owner")
  _held(vault, split)
  lost = _resets(vault, split)
  # The server never saw that answer; the account still holds the used B.
  again = _resets(vault, split)
  assert again is not None and again["share"] != lost["share"]
  kv.Vault(tmp_path / "vault").unlock_key("echo", NEW_PASSWORD, actor="owner")
  # Once the successor is with the account, the used B is spent, and so is
  # the lost answer's split (its upload replaced the used revision).
  _held(vault, again)
  assert _kept(vault) == [again["generation"]]
  assert _resets(vault, split, "a third new password") is None
  assert _resets(vault, again, "a third new password") is not None


def test_a_share_of_a_dropped_split_is_named_for_removal_and_nothing_else_is(vault):
  pending = vault.enable_recovery(PASSWORD, actor="owner")  # its upload timed out
  vault.disable_recovery({"password": PASSWORD}, actor="owner")
  stored = json.loads(vault.lock.path.read_bytes())
  assert stored["recovery_dropped"] == [pending["generation"]] and "recovery_settling_until" not in stored
  # Turning on again needs no wait: a late upload can't replace a newer share.
  on = vault.enable_recovery(PASSWORD, actor="owner")
  # The late upload landed after all (nothing newer was written yet).
  assert _held(vault, pending)["forget"] == pending["generation"]
  assert vault.lock_status()["recovery_handed_over"] is False
  assert _held(vault, on)["forget"] is None
  assert vault.lock_status()["recovery_generation"] == on["generation"]
  # Only a share it held: a deleted one is not named again.
  answer = vault.account_holds_recovery({"revision": pending["generation"], "held": False}, actor="owner")
  assert answer["forget"] is None


def test_the_splits_a_lock_keeps_and_the_ones_it_remembers_dropping_are_bounded(vault):
  splits = [vault.enable_recovery(PASSWORD, actor="owner") for _ in range(kv.MAX_RECOVERY_SPLITS + 3)]
  assert len(_kept(vault)) == kv.MAX_RECOVERY_SPLITS
  assert _kept(vault)[-1] == splits[-1]["generation"]
  assert _resets(vault, splits[0]) is None
  vault.disable_recovery({"password": PASSWORD}, actor="owner")
  vault.enable_recovery(PASSWORD, actor="owner")
  vault.disable_recovery({"password": PASSWORD}, actor="owner")
  dropped = json.loads(vault.lock.path.read_bytes())["recovery_dropped"]
  assert len(dropped) == kv.MAX_RECOVERY_SPLITS


def test_a_lock_from_before_revisions_sheds_its_settling_time(vault):
  split = vault.enable_recovery(PASSWORD, actor="owner")
  stored = json.loads(vault.lock.path.read_bytes())
  stored["recovery_settling_until"] = 1_900_000_000
  vault.lock.path.write_text(json.dumps(stored))
  vault.lock = kv.KeyLock(vault.lock.path)
  _held(vault, split)
  assert "recovery_settling_until" not in json.loads(vault.lock.path.read_bytes())
  assert vault.enable_recovery(PASSWORD, actor="owner", replace=True)["share"]
