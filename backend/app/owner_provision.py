"""Create the singleton owner, shared by first-boot setup and desktop bootstrap.

Two callers create the one owner: the first-boot HTTP setup route (a person who
proved they run this server by presenting the setup code) and the desktop app's
in-box bootstrap for a brand-new locally hosted machine (host access to the
container is the same authority). Both must insert exactly one owner, retire the
setup code, start the new install on its release channel with the agent's edit
mode off, and write the owner's service token. Keeping that in one place means
the two doors can never drift into different owner-creation behaviour.

Policy gates stay with the caller: the HTTP route verifies the setup code and
refuses managed-SSO deployments; the in-box bootstrap refuses managed-SSO too
and needs no setup code because running inside the container already proves host
access. This helper only performs the creation once those gates have passed.
"""

from __future__ import annotations

import logging

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import auth, models, platform_channel, platform_edit_mode, setup_code

log = logging.getLogger("moebius.auth")


class OwnerAlreadyConfigured(Exception):
  """Raised when an owner already exists, so this caller lost the first-boot race."""


def provision_owner(
  db: Session, username: str, password: str | None
) -> models.Owner:
  """Insert the single owner, retire the setup code, and write its service token.

  ``password`` is the owner's password, or ``None`` to create an owner with no
  browser password at all — the desktop bootstrap, whose owner signs in through
  the desktop pass and sets a password later if they ever want browser access.
  A ``None`` stores an unusable marker rather than a real hash, so browser login
  has nothing to match until the owner sets their first password.

  The emptiness check and this insert are separate statements, so two
  concurrent first-boot callers with different usernames could both pass an
  earlier check and leave two owners — a silent second account with full owner
  authority. Flushing takes SQLite's single write lock for the rest of this
  transaction, so the count below sees any owner committed before it, and a
  concurrent caller waits and then sees this one, raising
  ``OwnerAlreadyConfigured`` instead of creating a second.
  """
  owner = models.Owner(
    username=username,
    hashed_password=(
      auth.hash_password(password)
      if password is not None
      else auth.UNUSABLE_PASSWORD_HASH
    ),
  )
  db.add(owner)
  try:
    db.flush()
    if db.query(models.Owner).count() != 1:
      db.rollback()
      raise OwnerAlreadyConfigured()
    db.commit()
  except IntegrityError:
    db.rollback()
    raise OwnerAlreadyConfigured()
  db.refresh(owner)
  setup_code.retire()
  # A new install starts with "Let the agent change Möbius itself" off.
  platform_edit_mode.mark_new_install()
  platform_channel.start_new_install(platform_edit_mode.platform_root())
  try:
    auth.write_service_token(owner.username, owner.token_epoch)
  except OSError as exc:
    log.warning("Could not write service token: %s", exc)
  return owner
