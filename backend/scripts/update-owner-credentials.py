#!/usr/bin/env python3
"""Consume owner credentials as stdin JSON and return a fixed outcome code."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys


BACKEND_ROOT = Path(__file__).resolve().parent.parent
if str(BACKEND_ROOT) not in sys.path:
  sys.path.insert(0, str(BACKEND_ROOT))

from app import auth, models
from app.database import SessionLocal


def main(argv: list[str] | None = None) -> int:
  # --initial is a host-only entry point: it lets a desktop-bootstrapped owner,
  # who has no browser password yet, set their first one with no current
  # password to verify. The sealed owner-credentials card invokes this script
  # with no arguments (saved_secure_inputs.validate_consumer_spec fixes the
  # command), so the participant-submit path can never reach this flag and
  # always proves the current password. Only a caller with host access to the
  # container can pass it.
  parser = argparse.ArgumentParser(add_help=False)
  parser.add_argument("--initial", action="store_true")
  args, _ = parser.parse_known_args(sys.argv[1:] if argv is None else argv)

  try:
    values = json.load(sys.stdin)
  except Exception:
    return 2
  if not isinstance(values, dict):
    return 2

  db = SessionLocal()
  try:
    owner = db.query(models.Owner).one_or_none()
    if owner is None:
      return 3
    # Setting a local password only makes sense while local login is the active
    # mode. In 'mobius' mode the either/or gate refuses password login, so a
    # password set here would be inert and misleading; break-glass is the path
    # that restores local mode first.
    if owner.auth_mode != "local":
      return 4

    current_password = values.get("current_password", "")
    new_username = values.get("new_username", "").strip()
    new_password = values.get("new_password", "")
    confirm_password = values.get("confirm_password", "")
    # The hash this change assumes the owner still carries. The write below only
    # lands if the row still holds it, so two overlapping first-password (or
    # ordinary) writes can't both report success while only the last survives.
    prior_hash = owner.hashed_password
    # The current password is skipped only for a genuine host-authorized first
    # set: --initial and an owner with no password yet. An owner who already has
    # a password always proves it (so --initial can never reset a real one), and
    # without --initial the current password is always required, so the
    # participant-submit card path is unchanged.
    if auth.password_is_set(prior_hash) or not args.initial:
      if not auth.verify_password(current_password, prior_hash):
        return 5
    if not 1 <= len(new_username) <= 64:
      return 6
    if not new_password.strip() or len(new_password) > 1024:
      return 7
    if new_password != confirm_password:
      return 8

    # One conditional transition: apply only while the owner row still holds the
    # exact hash we read and verified against. A concurrent write (another host
    # first-password call, or an ordinary change) that landed first leaves the
    # stored hash different, so this matches zero rows and the stale loser is
    # rejected before any service token is written — one winner, never a silent
    # overwrite.
    updated = db.query(models.Owner).filter(
      models.Owner.id == owner.id,
      models.Owner.hashed_password == prior_hash,
    ).update(
      {
        models.Owner.username: new_username,
        models.Owner.hashed_password: auth.hash_password(new_password),
        models.Owner.token_epoch: models.Owner.token_epoch + 1,
      },
      synchronize_session=False,
    )
    if updated != 1:
      db.rollback()
      return 11
    db.commit()
    epoch = db.query(models.Owner.token_epoch).filter(
      models.Owner.id == owner.id
    ).scalar()
  except Exception:
    db.rollback()
    return 9
  finally:
    values.clear()
    db.close()

  try:
    auth.write_service_token(new_username, epoch)
  except OSError:
    return 10
  return 0


if __name__ == "__main__":
  sys.exit(main())
