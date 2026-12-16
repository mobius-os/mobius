"""The login timing equaliser is real bcrypt, hashed on first use."""

import subprocess
import sys
import threading
import time
from pathlib import Path

from app import auth, setup_code
from app.routes import auth as auth_routes

BACKEND_DIR = Path(__file__).resolve().parent.parent


def _bcrypt_cost(password_hash: str) -> int:
  """The work factor of a stored hash: $2b$<cost>$<salt+digest>."""
  return int(password_hash.removeprefix(auth.PASSWORD_HASH_PREFIX).split("$")[2])


def _forget_equalizer(monkeypatch) -> None:
  monkeypatch.setattr(auth_routes, "_dummy_password_hash", None)


def test_importing_the_auth_routes_does_not_hash_a_password():
  """A restart imports the server twice; no import may pay for a bcrypt hash."""
  probe = (
    "import bcrypt\n"
    "calls = []\n"
    "real = bcrypt.hashpw\n"
    "bcrypt.hashpw = lambda *a, **k: calls.append(1) or real(*a, **k)\n"
    "import app.routes.auth\n"
    "print(len(calls))\n"
  )
  result = subprocess.run(
    [sys.executable, "-c", probe], cwd=BACKEND_DIR,
    capture_output=True, text=True, timeout=120,
  )
  assert result.returncode == 0, result.stderr
  assert result.stdout.strip().splitlines()[-1] == "0"


def test_equalizer_is_hashed_once_even_when_logins_race_for_it(monkeypatch):
  _forget_equalizer(monkeypatch)
  hashed = []
  real_hash = auth.hash_password

  def slow_hash(password):
    hashed.append(password)
    time.sleep(0.05)  # Widen the race so unlocked callers would all hash.
    return real_hash(password)

  monkeypatch.setattr(auth, "hash_password", slow_hash)
  results = []
  threads = [
    threading.Thread(
      target=lambda: results.append(auth_routes._login_timing_equalizer_hash()),
    )
    for _ in range(8)
  ]
  for thread in threads:
    thread.start()
  for thread in threads:
    thread.join()

  assert len(hashed) == 1
  assert len(set(results)) == 1


def test_unknown_user_login_still_verifies_against_a_hash_at_the_current_cost(
  client, monkeypatch,
):
  _forget_equalizer(monkeypatch)
  verified = []
  real_verify = auth.verify_password
  monkeypatch.setattr(
    auth, "verify_password",
    lambda plain, hashed: verified.append(hashed) or real_verify(plain, hashed),
  )

  response = client.post(
    "/api/auth/token", data={"username": "nobody", "password": "wrong-password"},
  )

  assert response.status_code == 401
  assert len(verified) == 1
  assert verified[0].startswith(auth.PASSWORD_HASH_PREFIX)
  assert _bcrypt_cost(verified[0]) == _bcrypt_cost(auth.hash_password("probe"))


def test_no_password_owner_login_verifies_against_the_equalizer_and_is_rejected(
  client, db, monkeypatch,
):
  # A desktop-bootstrapped owner has no browser password (an unusable marker).
  # Its login must pay the same bcrypt cost as an unknown user — verifying
  # against the dummy, not short-circuiting on the marker — and always reject,
  # so the no-password state cannot be told apart by timing.
  from app import desktop_sign_in

  desktop_sign_in.mint(create=True)
  _forget_equalizer(monkeypatch)
  verified = []
  real_verify = auth.verify_password
  monkeypatch.setattr(
    auth, "verify_password",
    lambda plain, hashed: verified.append(hashed) or real_verify(plain, hashed),
  )

  response = client.post(
    "/api/auth/token", data={"username": "owner", "password": "any-password"},
  )

  assert response.status_code == 401
  assert len(verified) == 1
  # The equalizer hash, never the unusable marker, so the work is identical.
  assert verified[0].startswith(auth.PASSWORD_HASH_PREFIX)
  assert _bcrypt_cost(verified[0]) == _bcrypt_cost(auth.hash_password("probe"))


def test_known_user_login_pays_the_one_off_hashing_too(client, monkeypatch):
  """The first attempt after a restart is as slow for a real name as a fake one."""
  client.post("/api/auth/setup", json={
    "setup_code": setup_code.current(),
    "username": "admin", "password": "securepassword123",
  })
  _forget_equalizer(monkeypatch)
  hashed = []
  real_hash = auth.hash_password
  monkeypatch.setattr(
    auth, "hash_password", lambda password: hashed.append(1) or real_hash(password),
  )

  response = client.post(
    "/api/auth/token", data={"username": "admin", "password": "wrong-password"},
  )

  assert response.status_code == 401
  assert hashed == [1]
