"""Seed a link-invitation grant redeemed before link invitations were retired.

Installations upgraded from that release still hold these rows, and a browser
session they opened stays live while it keeps renewing: it must list, renew,
log out and revoke like any other grant.
"""

import secrets

from app.browser_access import BrowserAccessGrant, BrowserAccessInvite, open_session
from app.timeutil import now_naive_utc

COOKIE = "mobius_shared_browser"
COOKIE_PATH = "/api/connect/browser-access/session"


def link_grant(db, owner, label: str, *, previous_session_secret: str | None = None) -> tuple[BrowserAccessGrant, str]:
  """Return (grant, session secret) for a stored, already redeemed link grant.

  The session opens through ``open_session`` exactly as a sign-in does, so a
  ``previous_session_secret`` retires that browser's earlier session."""
  now = now_naive_utc()
  grant = BrowserAccessGrant(
    id=secrets.token_urlsafe(24), owner_id=owner.id, label=label,
    kind="invitation", created_at=now,
  )
  db.add(grant)
  db.add(BrowserAccessInvite(
    id=secrets.token_urlsafe(24), grant_id=grant.id, secret_hash=secrets.token_hex(32),
    owner_token_epoch=owner.token_epoch, created_at=now, expires_at=now, consumed_at=now,
  ))
  secret, _session = open_session(db, grant, owner, previous_session_secret)
  db.commit()
  return grant, secret


def sign_in(client, db, label: str = "Guest") -> tuple[str, str, str]:
  """Sign ``client`` in as a new link grant's browser; return (grant id, bearer, cookie secret).

  ``client`` must use the shared-browser origin. Like a sign-in, this replaces
  the browser's previous shared session, then renews it for a bearer."""
  from app.models import Owner
  grant, secret = link_grant(db, db.query(Owner).one(), label,
                             previous_session_secret=client.cookies.get(COOKIE))
  client.cookies.set(COOKIE, secret, path=COOKIE_PATH)
  renewed = client.post(COOKIE_PATH)
  assert renewed.status_code == 200, renewed.text
  assert renewed.json()["grant"]["id"] == grant.id
  return grant.id, renewed.json()["access_token"], secret
