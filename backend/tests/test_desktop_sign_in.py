"""The desktop app's one-use sign-in pass for a locally hosted workspace.

The desktop app mints the pass inside the container (it already has host
access) and carries it into the workspace's fresh window, where the shell
exchanges it for a session. The pass is opaque, one-use, short-lived, and
bound to the owner's current revocation epoch, like the iOS cookie hand-off it
shares a table with.
"""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event, text

from app import auth as auth_lib, models
from app import desktop_sign_in
from app.routes.shell_install_pass import _spend_grant
from app.shell_install_pass import hash_secret


def _redeem(client, pass_, headers=None):
  return client.post(
    "/api/auth/desktop-sign-in/redeem",
    json={"pass": pass_},
    headers=headers,
  )


def test_desktop_pass_mints_inside_the_box_and_redeems_once(client, auth, db):
  # No owner session is needed to mint: host access to the container is the
  # authority, exercised here by calling the module the desktop app runs.
  secret = desktop_sign_in.mint()
  assert secret
  # The browser-visible value is only a random reference, never a bearer.
  assert auth_lib.decode_access_token(secret) is None
  grant = db.query(models.ShellInstallPassGrant).filter(
    models.ShellInstallPassGrant.token_hash == hash_secret(secret),
  ).one()
  assert grant.token_hash != secret

  redeemed = _redeem(client, secret)
  assert redeemed.status_code == 200
  assert redeemed.headers["cache-control"] == "no-store"
  payload = auth_lib.decode_access_token(redeemed.json()["access_token"])
  assert payload["sub"] == "test"
  assert datetime.fromtimestamp(payload["exp"], UTC) >= (
    datetime.now(UTC) + timedelta(days=29)
  )

  db.expire_all()
  assert grant.consumed_at is not None
  # One-use: the spent pass never mints a second session.
  assert _redeem(client, secret).status_code == 401


def test_create_bootstraps_an_owner_on_a_fresh_machine(client, db):
  # A brand-new machine has no owner yet. The Create flow opts in to bootstrap
  # (host access is the authority) so the fresh machine opens signed in, with no
  # setup code and no password shown to anyone.
  assert db.query(models.Owner).first() is None

  secret = desktop_sign_in.mint(create=True)
  assert secret

  owner = db.query(models.Owner).one()
  assert owner.username == "owner"
  assert owner.auth_mode == "local"

  redeemed = _redeem(client, secret)
  assert redeemed.status_code == 200
  assert auth_lib.decode_access_token(redeemed.json()["access_token"])["sub"] == "owner"


def test_open_without_create_never_bootstraps_an_owner(client, db, capsys):
  # Merely opening a machine must not create an owner or retire its setup code.
  # On an unconfigured machine mint reports no owner and the CLI exits cleanly,
  # so the desktop app falls back to the setup screen instead.
  assert db.query(models.Owner).first() is None

  with pytest.raises(LookupError):
    desktop_sign_in.mint()
  assert db.query(models.Owner).first() is None

  assert desktop_sign_in.main([]) == 2
  out = capsys.readouterr()
  assert not out.out
  assert "no owner" in out.err.lower()
  assert db.query(models.Owner).first() is None


def test_create_cli_bootstraps_only_with_the_flag(client, db, capsys):
  # The desktop Create flow passes --create; the CLI then bootstraps and prints
  # exactly one usable pass.
  assert desktop_sign_in.main(["--create"]) == 0
  printed = capsys.readouterr().out.strip()
  assert printed and "\n" not in printed
  assert db.query(models.Owner).count() == 1
  assert _redeem(client, printed).status_code == 200


def test_bootstrap_reuses_the_owner_on_later_opens(client, db):
  # Create makes the owner once; every later Open (no --create) signs in as that
  # same owner rather than minting a second account.
  desktop_sign_in.mint(create=True)
  desktop_sign_in.mint()
  assert db.query(models.Owner).count() == 1


def test_bootstrap_is_refused_under_managed_sso(monkeypatch, db, capsys):
  # Even the Create flow cannot bootstrap under managed SSO: that deployment
  # owns its own sign-in, so there is no local owner to create here.
  assert db.query(models.Owner).first() is None

  class _Managed:
    mobius_sso_enabled = True

  monkeypatch.setattr(desktop_sign_in, "get_settings", lambda: _Managed())
  assert desktop_sign_in.main(["--create"]) == 2
  out = capsys.readouterr()
  assert not out.out
  assert "sign" in out.err.lower()
  assert db.query(models.Owner).first() is None


def test_desktop_redeem_rejects_an_unknown_pass(client, auth):
  assert _redeem(client, "not-a-real-pass").status_code == 401


def test_desktop_redeem_blocks_a_cross_site_caller(client, auth):
  secret = desktop_sign_in.mint()
  blocked = _redeem(client, secret, headers={"Sec-Fetch-Site": "cross-site"})
  assert blocked.status_code == 403


def test_desktop_pass_is_refused_after_the_owner_signs_out(client, auth, db):
  # Signing out rotates the owner's token epoch; a pass minted before it must
  # not still open a session.
  secret = desktop_sign_in.mint()
  owner = db.query(models.Owner).first()
  owner.token_epoch += 1
  db.commit()
  assert _redeem(client, secret).status_code == 401


@pytest.mark.parametrize("sign_out", ["before_spend", "after_spend"])
def test_a_redeem_racing_sign_out_never_yields_a_live_session(
  client, auth, db, sign_out,
):
  # The epoch check passes, then a sign-out rotates the epoch before or right
  # after the one-use spend. Either way the owner signed out, so the redeem
  # must not hand back a session that still works.
  secret = desktop_sign_in.mint()
  rotated = []

  @event.listens_for(db, "do_orm_execute")
  def _sign_out_around_spend(state):
    if not state.is_update or rotated:
      return None
    rotated.append(True)
    if sign_out == "before_spend":
      db.execute(text("UPDATE owner SET token_epoch = token_epoch + 1"))
      return None
    result = state.invoke_statement()
    db.execute(text("UPDATE owner SET token_epoch = token_epoch + 1"))
    return result

  token = _spend_grant(db, secret)
  event.remove(db, "do_orm_execute", _sign_out_around_spend)
  assert rotated

  if sign_out == "before_spend":
    assert token is None
    return
  # The grant was spent before the sign-out landed; the session it minted
  # carries the pre-sign-out epoch, so the sign-out revokes it like any other.
  assert token is not None
  check = client.get("/api/chats", headers={"Authorization": f"Bearer {token}"})
  assert check.status_code == 401


def test_desktop_mint_cli_prints_only_the_pass(client, auth, capsys):
  assert desktop_sign_in.main() == 0
  out = capsys.readouterr()
  printed = out.out.strip()
  assert printed and not out.err
  # Exactly the pass, nothing else, so the desktop app can read stdout whole.
  assert "\n" not in printed
  assert _redeem(client, printed).status_code == 200


def test_desktop_mint_cli_fails_cleanly_without_an_owner(monkeypatch, capsys):
  def _no_owner(*, create=False):
    raise LookupError("This workspace has no owner yet.")

  monkeypatch.setattr(desktop_sign_in, "mint", _no_owner)
  assert desktop_sign_in.main() == 2
  out = capsys.readouterr()
  assert not out.out
  assert "no owner" in out.err.lower()
