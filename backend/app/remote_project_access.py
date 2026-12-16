"""Keeping access to projects opened from another Möbius.

Accepting an @handle invitation (``routes.project_handle_invites``) keeps a
project-only token for the project, which stays on the inviting Möbius.
The token lasts 30 days. When the inviting Möbius offers remote projects
(``routes.project_member_access`` there), this loop exchanges each token
for a fresh one within ``RENEW_WITHIN`` of its expiry, so access lasts as
long as the membership does. The inviting Möbius grants a renewal only
while the person is still a member; an expired token can't be renewed, and
the person is then asked to get invited again. A renewal the inviting Möbius
refuses for the token itself (the person was removed) ends the access here
at once (``end_access``), and with it the inviting Möbius's use of this
one's model relay (``agent_relay.grant_current``).

How long access lasts here is never only the inviting Möbius's word: it is
kept to at most ``MAX_ACCESS`` from now (``access_until``).
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import httpx
from fastapi import HTTPException

from app import agent_relay, models
from app.database import SessionLocal
from app.federation_transport import FederationTransportError, federation_request
from app.timeutil import now_naive_utc

log = logging.getLogger(__name__)

RENEW_WITHIN = timedelta(days=10)
MAX_ACCESS = timedelta(days=31)
CHECK_EVERY_S = 6 * 3600
PEER_TIMEOUT_S = 20.0
_PEER_ERRORS = (FederationTransportError, ValueError, httpx.HTTPError, HTTPException)


def token_expiry(token: str) -> datetime | None:
  """Read a token's ``exp`` for display and scheduling; the issuing Möbius
  still enforces it."""
  try:
    part = token.split(".")[1]
    claims = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
    return datetime.fromtimestamp(int(claims["exp"]), UTC).replace(tzinfo=None)
  except (IndexError, KeyError, TypeError, ValueError, OverflowError, OSError):
    return None


def access_until(expires_at: datetime | None, now: datetime) -> datetime:
  """When access the inviting Möbius says lasts until ``expires_at`` ends
  here: never later than ``MAX_ACCESS`` from now, whatever it said, or
  whether it said anything. Renewal starts ``RENEW_WITHIN`` before then."""
  limit = now + MAX_ACCESS
  return limit if expires_at is None else min(expires_at, limit)


def store_token(invite_id: str, token: str) -> None:
  """Keep a renewed token for an accepted invitation."""
  from app.routes.project_handle_invites import _seal
  with SessionLocal() as db:
    invite = db.get(models.ReceivedProjectInvite, invite_id)
    if invite is not None and invite.status == "accepted":
      invite.access_token_sealed = _seal(token)
      invite.access_expires_at = access_until(token_expiry(token), now_naive_utc())
      db.commit()


def end_access(invite_id: str) -> None:
  """The inviting Möbius no longer takes this invitation's token: the access
  is over here too."""
  with SessionLocal() as db:
    invite = db.get(models.ReceivedProjectInvite, invite_id)
    if invite is not None and invite.status == "accepted":
      invite.access_expires_at = now_naive_utc()
      db.commit()


@dataclass(frozen=True)
class _Due:
  invite_id: str
  host: str
  project_id: str
  token: str


def _due(now: datetime) -> list[_Due]:
  """Accepted remote projects whose token is still valid but runs out soon."""
  from app.routes.project_handle_invites import _unseal
  with SessionLocal() as db:
    rows = db.query(models.ReceivedProjectInvite).filter(
      models.ReceivedProjectInvite.status == "accepted",
      models.ReceivedProjectInvite.remote_project.is_(True),
      models.ReceivedProjectInvite.remote_project_id.isnot(None),
      models.ReceivedProjectInvite.access_expires_at > now,
      models.ReceivedProjectInvite.access_expires_at <= now + RENEW_WITHIN,
    ).all()
    due = []
    for row in rows:
      token = _unseal(row.access_token_sealed)
      if token:
        due.append(_Due(row.id, row.from_host, str(row.remote_project_id), token))
    return due


async def renew(due: _Due) -> bool:
  """Exchange one token for a fresh one. False when the inviting Möbius
  couldn't be reached or refused; a later pass tries again while the token
  is still valid."""
  try:
    response = await federation_request(
      "POST", f"https://{due.host}/api/projects/{due.project_id}/member-access/renew",
      headers={"Authorization": f"Bearer {due.token}"}, timeout_seconds=PEER_TIMEOUT_S,
    )
  except _PEER_ERRORS as exc:
    log.info("access to remote project %s couldn't be renewed yet: %s", due.invite_id, type(exc).__name__)
    return False
  if response.status_code == 401:
    # The token itself is refused: the membership ended there.
    await asyncio.to_thread(end_access, due.invite_id)
    log.info("access to remote project %s ended at its host", due.invite_id)
    return False
  token = response.json().get("access_token") if response.status_code == 200 else None
  if not isinstance(token, str) or not 20 <= len(token) <= 4096:
    log.info("access to remote project %s wasn't renewed (%s)", due.invite_id, response.status_code)
    return False
  await asyncio.to_thread(store_token, due.invite_id, token)
  return True


async def renew_due() -> None:
  for due in await asyncio.to_thread(_due, now_naive_utc()):
    await renew(due)


async def supervise() -> None:
  """Renew tokens that run out soon, and register this Möbius as the model
  relay with any host that has not confirmed it (``agent_relay``), from boot
  on."""
  while True:
    try:
      await renew_due()
      await agent_relay.register_missing()
    except Exception as exc:  # noqa: BLE001 - the next pass tries again
      log.error("remote project access renewal failed: %s", exc, exc_info=True)
    await asyncio.sleep(CHECK_EVERY_S)
