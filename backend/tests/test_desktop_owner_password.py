"""Setting a browser password for a desktop-bootstrapped owner.

A machine created by the desktop app has an owner with no browser password at
all: sign-in goes through the desktop pass. If the owner later wants to open the
machine directly in a browser, ``scripts/update-owner-credentials.py`` lets them
set their first password with no current one to prove — precisely because none
was ever set. An owner who already has a password still has to prove it, so the
ordinary password change is unchanged.
"""

import importlib.util
import io
import json
from pathlib import Path

from app import auth as auth_lib, desktop_sign_in, models

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "update-owner-credentials.py"


def _run_credentials_script(monkeypatch, payload):
  spec = importlib.util.spec_from_file_location("update_owner_credentials", _SCRIPT)
  module = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(module)
  monkeypatch.setattr(module.sys, "stdin", io.StringIO(json.dumps(payload)))
  return module.main()


def test_bootstrapped_owner_has_no_browser_password(db):
  # The bootstrap stores the unusable marker, so browser login has nothing to
  # match and stays closed until the owner sets a password.
  desktop_sign_in.mint(create=True)
  owner = db.query(models.Owner).one()
  assert not auth_lib.password_is_set(owner.hashed_password)
  assert auth_lib.verify_password("anything", owner.hashed_password) is False


def test_bootstrapped_owner_sets_a_first_password_with_no_current_one(db, monkeypatch):
  desktop_sign_in.mint(create=True)

  code = _run_credentials_script(monkeypatch, {
    "current_password": "",
    "new_username": "owner",
    "new_password": "a-chosen-browser-password",
    "confirm_password": "a-chosen-browser-password",
  })
  assert code == 0

  db.expire_all()
  owner = db.query(models.Owner).one()
  assert auth_lib.password_is_set(owner.hashed_password)
  # The chosen password now works; the old marker is gone.
  assert auth_lib.verify_password("a-chosen-browser-password", owner.hashed_password)


def test_owner_with_a_password_still_proves_the_current_one(db, monkeypatch):
  # Ordinary changes are untouched: once a password is set, a blank or wrong
  # current password is still refused (exit 5).
  desktop_sign_in.mint(create=True)
  _run_credentials_script(monkeypatch, {
    "current_password": "",
    "new_username": "owner",
    "new_password": "first-password",
    "confirm_password": "first-password",
  })

  code = _run_credentials_script(monkeypatch, {
    "current_password": "",
    "new_username": "owner",
    "new_password": "second-password",
    "confirm_password": "second-password",
  })
  assert code == 5

  db.expire_all()
  owner = db.query(models.Owner).one()
  assert auth_lib.verify_password("first-password", owner.hashed_password)
