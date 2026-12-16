"""Durable data contract for the Home Screen / desktop shell sign-in handoff.

One table backs two hand-offs that carry the owner's sign-in across a fresh,
empty web storage: iOS copies a cookie into a newly installed Home Screen
shell, and the desktop app carries a one-use pass into a locally hosted
workspace's window. Both are opaque, one-use and short-lived, and both redeem
into an ordinary owner session; they differ only in how the opaque secret
reaches the redeeming page.
"""

import hashlib
import secrets
from datetime import timedelta

from sqlalchemy import Column, DateTime, ForeignKey, Integer, String
from sqlalchemy.exc import IntegrityError

from app.database import Base
from app.timeutil import now_naive_utc


COOKIE_NAME = "mobius_shell_install"
COOKIE_PATH = "/api/auth/shell-install-pass/redeem"
GRANT_TTL = timedelta(minutes=30)
SESSION_TTL = timedelta(days=30)


def hash_secret(secret: str) -> str:
  """Hash the browser-visible opaque secret before durable storage."""
  return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def create_grant(db, owner_id: int, owner_epoch: int) -> str:
  """Insert one opaque one-use grant for the owner; return its raw secret.

  Shared by the iOS prepare endpoint (minted by an authenticated owner) and
  the desktop mint (minted inside the container, authorized by host access).
  Expired rows carry no value, so this prunes them in the same transaction
  rather than needing a background sweep. A unique-constraint collision on the
  random secret is cryptographically implausible; the constraint is the
  authority, so retry instead of raising on it.
  """
  now = now_naive_utc()
  db.query(ShellInstallPassGrant).filter(
    ShellInstallPassGrant.expires_at <= now,
  ).delete(synchronize_session=False)
  for _attempt in range(3):
    secret = secrets.token_urlsafe(32)
    db.add(ShellInstallPassGrant(
      token_hash=hash_secret(secret),
      owner_id=owner_id,
      owner_epoch=owner_epoch,
      expires_at=now + GRANT_TTL,
    ))
    try:
      db.commit()
      return secret
    except IntegrityError:
      db.rollback()
  raise RuntimeError("Could not create a sign-in handoff.")


class ShellInstallPassGrant(Base):
  """Opaque one-use session copied into a newly installed iOS shell.

  This protocol has its own table so neither its raw opaque cookie nor a
  mobius.you handoff ``jti`` can ever be interpreted by the other redemption
  path. ``create_all`` adds the table to existing installations without an
  in-place column migration.
  """

  __tablename__ = "shell_install_pass_grants"

  id = Column(Integer, primary_key=True, autoincrement=True)
  token_hash = Column(String(64), nullable=False, unique=True, index=True)
  owner_id = Column(Integer, ForeignKey("owner.id"), nullable=False, index=True)
  owner_epoch = Column(Integer, nullable=False)
  created_at = Column(DateTime, nullable=False, default=now_naive_utc)
  expires_at = Column(DateTime, nullable=False, index=True)
  consumed_at = Column(DateTime, nullable=True, default=None, index=True)
