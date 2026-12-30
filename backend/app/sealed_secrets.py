"""Seal a secret this Möbius must keep but never show: a peer's invitation
secret, a guest pass, a redeem key.

Each purpose derives its own key from the installation's secret key, so a
value sealed for one purpose never opens under another. A value that no
longer opens (the secret key changed) reads as None.
"""
from __future__ import annotations

import base64
import hashlib

from cryptography.fernet import Fernet, InvalidToken


def _fernet(purpose: str) -> Fernet:
  from app.config import get_settings
  material = f"{purpose}:{get_settings().secret_key}".encode()
  return Fernet(base64.urlsafe_b64encode(hashlib.sha256(material).digest()))


def seal(purpose: str, value: str) -> str:
  return _fernet(purpose).encrypt(value.encode()).decode()


def unseal(purpose: str, value: str | None) -> str | None:
  if not value:
    return None
  try:
    return _fernet(purpose).decrypt(value.encode()).decode()
  except (InvalidToken, ValueError):
    return None
