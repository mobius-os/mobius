"""Mint a one-use owner sign-in pass for the desktop app, from inside the box.

A locally hosted workspace is its own Möbius with its own owner, so opening it
would ask the owner to sign in again even though the desktop app already knows
who they are. The desktop app has host access to the container (it already
reads ``/data/setup-code`` as root), which is the same authority that created
the owner. It uses that access to run this module inside the container:

    python3 -m app.desktop_sign_in

This prints one opaque, one-use, short-lived pass to stdout (nothing else). By
default it signs in only an existing owner. The desktop **Create** flow, which
knows it is making a brand-new machine, passes ``--create`` to also bootstrap
the owner when none exists yet (host access to the container is the same
authority that would read ``/data/setup-code``), so a freshly created machine
opens signed in. Merely *opening* a machine never passes ``--create``, so an
ordinary Open of an unconfigured machine creates no owner and leaves its setup
code intact. It exits non-zero with a message on stderr when there is no owner
to sign in as — an Open of an unconfigured machine, or a managed-SSO deployment
(which owns its own sign-in) even under ``--create``. The desktop app carries the pass into
the workspace window, where the shell exchanges it for a session at
``/api/auth/desktop-sign-in/redeem``. The secret never leaves the machine and no
password or network-authenticated door is involved: the trust is simply that the
caller runs this server's container.
"""

from __future__ import annotations

import sys

from app.database import SessionLocal
from app import models, owner_provision
from app.config import get_settings
from app.shell_install_pass import create_grant


def mint(*, create: bool = False) -> str:
  """Create a sign-in pass for the single owner.

  By default this signs in only an owner that already exists, so merely opening
  a machine never creates one. A brand-new locally hosted machine has no owner
  yet; the desktop **Create** flow, which alone knows it is making a fresh
  machine, passes ``create=True`` to bootstrap the owner so that machine opens
  signed in without a setup code. Running inside the container is the same host
  authority that reads ``/data/setup-code``, which is why Create may bootstrap
  with no setup code. Raises ``LookupError`` when there is no owner to sign in
  as: an ordinary Open of an unconfigured machine, or a managed-SSO deployment
  (which owns its own sign-in) even when ``create`` is set.
  """
  db = SessionLocal()
  try:
    owner = db.query(models.Owner).first()
    if owner is None:
      if not create:
        raise LookupError("This workspace has no owner yet.")
      owner = _bootstrap_owner(db)
    return create_grant(db, owner.id, owner.token_epoch)
  finally:
    db.close()


def _bootstrap_owner(db) -> models.Owner:
  """Create the owner for a fresh machine that has none yet.

  The owner is created with no browser password at all: they sign in through
  the desktop pass, so a fresh machine opens with no setup code and no password.
  If they ever want to open the machine directly in a browser (not through the
  desktop app), they set their first password from inside the container with
  ``scripts/update-owner-credentials.py --initial`` — a host-only entry point
  that accepts an initial password with no current one, unreachable through the
  ordinary credential card. Until then browser password login simply has nothing
  to match, so it stays closed.
  """
  if get_settings().mobius_sso_enabled:
    raise LookupError(
      "This workspace signs in through its managed account, not a local owner."
    )
  try:
    return owner_provision.provision_owner(db, "owner", password=None)
  except owner_provision.OwnerAlreadyConfigured:
    owner = db.query(models.Owner).first()
    if owner is None:  # Lost the race, then it vanished: nothing to sign in as.
      raise LookupError("This workspace has no owner yet.")
    return owner


def main(argv: list[str] | None = None) -> int:
  args = sys.argv[1:] if argv is None else argv
  create = "--create" in args
  try:
    sys.stdout.write(mint(create=create) + "\n")
    return 0
  except LookupError as exc:
    sys.stderr.write(f"{exc}\n")
    return 2
  except Exception as exc:  # noqa: BLE001 - surface any failure to the caller
    sys.stderr.write(f"Could not create a sign-in pass: {exc}\n")
    return 1


if __name__ == "__main__":
  raise SystemExit(main())
