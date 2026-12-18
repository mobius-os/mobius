"""Tests password-hash format compatibility and long-password coverage."""

import os
import subprocess
import sys
from pathlib import Path

import bcrypt

os.environ.setdefault("SECRET_KEY", "test-secret-key-exactly-32-chars!!")
os.environ.setdefault("DATABASE_URL", "sqlite:////tmp/mobius_pwtrunc/test.db")
os.environ.setdefault("DATA_DIR", "/tmp/mobius_pwtrunc")

from app import auth

LONG_ASCII = "a" * 100  # 100 bytes (> 72)
LONG_UNICODE = "🔒" * 30  # 120 UTF-8 bytes (> 72), multi-byte
BACKEND_DIR = Path(__file__).resolve().parent.parent


def test_long_ascii_password_round_trips():
  h = auth.hash_password(LONG_ASCII)
  assert h.startswith(auth.PASSWORD_HASH_PREFIX)
  assert auth.verify_password(LONG_ASCII, h) is True


def test_long_unicode_password_round_trips():
  h = auth.hash_password(LONG_UNICODE)
  assert auth.verify_password(LONG_UNICODE, h) is True


def test_new_hash_uses_password_bytes_after_bcrypts_old_limit():
  h = auth.hash_password(LONG_ASCII)
  prefix = LONG_ASCII.encode()[:72].decode()
  assert auth.verify_password(prefix, h) is False


def test_legacy_bcrypt_hash_still_verifies_and_requests_upgrade():
  legacy = bcrypt.hashpw(
    LONG_ASCII.encode()[:72], bcrypt.gensalt(rounds=4)
  ).decode()
  prefix = LONG_ASCII.encode()[:72].decode()

  assert auth.verify_password(LONG_ASCII, legacy) is True
  assert auth.verify_password(prefix, legacy) is True
  assert auth.password_needs_rehash(legacy) is True
  assert auth.password_needs_rehash(auth.hash_password("current")) is False


def test_malformed_hash_fails_closed():
  assert auth.verify_password("anything", "not-a-hash") is False


def test_shipped_hash_cost_is_production_strength():
  """tests/conftest.py lowers the cost for speed; production must not.

  A fresh interpreter imports app.auth as the server does, so it sees the
  shipped work factor rather than the suite's override.
  """
  probe = (
    "from app import auth\n"
    "hashed = auth.hash_password('probe')\n"
    "bcrypt_hash = hashed.removeprefix(auth.PASSWORD_HASH_PREFIX)\n"
    "print(auth.BCRYPT_ROUNDS, hashed.startswith(auth.PASSWORD_HASH_PREFIX),\n"
    "  bcrypt_hash[:7], auth.verify_password('probe', hashed))\n"
  )
  result = subprocess.run(
    [sys.executable, "-c", probe], cwd=BACKEND_DIR,
    capture_output=True, text=True, timeout=120,
  )
  assert result.returncode == 0, result.stderr
  assert result.stdout.split()[-4:] == ["12", "True", "$2b$12$", "True"]


def test_suite_hashes_at_bcrypts_minimum_cost():
  """Guards the suite's speed: a production-cost hash per owner_token costs
  ~0.2 s, and about a third of the tests provision an owner."""
  hashed = auth.hash_password("probe").removeprefix(auth.PASSWORD_HASH_PREFIX)
  assert hashed.startswith("$2b$04$")
