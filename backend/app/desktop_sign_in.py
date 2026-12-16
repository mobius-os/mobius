"""Mint a one-use owner sign-in pass for the desktop app, from inside the box.

A locally hosted workspace is its own Möbius with its own owner, so opening it
would ask the owner to sign in again even though the desktop app already knows
who they are. The desktop app has host access to the container (it already
reads ``/data/setup-code`` as root), which is the same authority that created
the owner. It uses that access to run this module inside the container:

    python3 -m app.desktop_sign_in

This prints one opaque, one-use, short-lived pass to stdout (nothing else), or
exits non-zero with a message on stderr when there is no owner yet. The desktop
app carries the pass into the workspace window, where the shell exchanges it
for a session at ``/api/auth/desktop-sign-in/redeem``. The secret never leaves
the machine and no password or network-authenticated door is involved: the
trust is simply that the caller runs this server's container.
"""

from __future__ import annotations

import sys

from app.database import SessionLocal
from app import models
from app.shell_install_pass import create_grant


def mint() -> str:
  """Create a pass for the single owner; raise ``LookupError`` if none exists."""
  db = SessionLocal()
  try:
    owner = db.query(models.Owner).first()
    if owner is None:
      raise LookupError("This workspace has no owner yet.")
    return create_grant(db, owner.id, owner.token_epoch)
  finally:
    db.close()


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
