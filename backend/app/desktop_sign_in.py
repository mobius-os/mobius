"""Mint a one-use owner sign-in pass for the desktop app, from inside the box.

A locally hosted workspace is its own Möbius with its own owner, so opening it
would ask the owner to sign in again even though the desktop app already knows
who they are. The desktop app has host access to the container (it already
reads ``/data/setup-code`` as root), which is the same authority that created
the owner. It uses that access to run this module inside the container:

    python3 -m app.desktop_sign_in

This prints one opaque, one-use, short-lived pass to stdout (nothing else). On a
brand-new machine with no owner yet, it first creates the owner (host access to
the container is the same authority that would read ``/data/setup-code``), so a
fresh machine also opens signed in. It exits non-zero with a message on stderr
only when no owner exists and none can be created here (a managed-SSO
deployment, which owns its own sign-in). The desktop app carries the pass into
the workspace window, where the shell exchanges it for a session at
``/api/auth/desktop-sign-in/redeem``. The secret never leaves the machine and no
password or network-authenticated door is involved: the trust is simply that the
caller runs this server's container.
"""

from __future__ import annotations

import secrets
import sys

from app.database import SessionLocal
from app import models, owner_provision
from app.config import get_settings
from app.shell_install_pass import create_grant


def mint() -> str:
  """Create a sign-in pass for the single owner, bootstrapping one if needed.

  A brand-new locally hosted machine has no owner yet, so without this the
  desktop app would have to fall back to the setup screen the first time it
  opens the machine — defeating single sign-in on a fresh machine. Running
  inside the container is the same host authority that reads ``/data/setup-code``
  and created the owner on every later open, so it is enough to create the owner
  here too, with no setup code. Raises ``LookupError`` only when no owner exists
  and one cannot be created (for example a managed-SSO deployment, which owns
  its own sign-in).
  """
  db = SessionLocal()
  try:
    owner = db.query(models.Owner).first()
    if owner is None:
      owner = _bootstrap_owner(db)
    return create_grant(db, owner.id, owner.token_epoch)
  finally:
    db.close()


def _bootstrap_owner(db) -> models.Owner:
  """Create the owner for a fresh machine that has none yet.

  The generated password is never surfaced: the owner signs in through the
  desktop pass, so a fresh machine opens with no setup code and no password. If
  they ever want to open the machine directly in a browser (not through the
  desktop app), they can set a password of their own with
  ``scripts/update-owner-credentials.py``.
  """
  if get_settings().mobius_sso_enabled:
    raise LookupError(
      "This workspace signs in through its managed account, not a local owner."
    )
  try:
    return owner_provision.provision_owner(db, "owner", secrets.token_urlsafe(32))
  except owner_provision.OwnerAlreadyConfigured:
    owner = db.query(models.Owner).first()
    if owner is None:  # Lost the race, then it vanished: nothing to sign in as.
      raise LookupError("This workspace has no owner yet.")
    return owner


def main() -> int:
  try:
    sys.stdout.write(mint() + "\n")
    return 0
  except LookupError as exc:
    sys.stderr.write(f"{exc}\n")
    return 2
  except Exception as exc:  # noqa: BLE001 - surface any failure to the caller
    sys.stderr.write(f"Could not create a sign-in pass: {exc}\n")
    return 1


if __name__ == "__main__":
  raise SystemExit(main())
