"""Keeping access to projects opened from another Möbius.

Accepting an @handle invitation (``routes.project_handle_invites``) keeps a
project-only token for the project, which stays on the inviting Möbius.
The token lasts 30 days. When the inviting Möbius offers remote projects
(``routes.project_member_access`` there), this loop exchanges each token
for a fresh one about once a day (``RENEW_WITHIN``), so access lasts as
long as the membership does. The inviting Möbius grants a renewal only
while the person is still a member; an expired token can't be renewed, and
the person is then asked to get invited again. A renewal the inviting Möbius
refuses for the token itself (the person was removed) ends the access here
at once (``end_access``), and with it the inviting Möbius's use of this
one's model relay (``agent_relay.grant_current``). Nothing announces a
removal, so the Projects list asks too, while it is on screen (``confirm``).

Leaving works the same way from this side (``leave``): the project is gone
here at once, its row kept as ``LEAVING`` only until the inviting Möbius has
heard that the membership ended. It is told in the background, and one that
can't be reached is told again by the same loop.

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
from sqlalchemy.orm import Session

from app import agent_relay, models, settled
from app.database import SessionLocal
from app.federation_transport import FederationTransportError, federation_request
from app.timeutil import now_naive_utc

log = logging.getLogger(__name__)

# A day after a token was issued, not shortly before it runs out: whenever this
# Möbius or the inviting one goes offline, the token still has weeks left.
RENEW_WITHIN = timedelta(days=29)
MAX_ACCESS = timedelta(days=31)
CHECK_EVERY_S = 6 * 3600
PEER_TIMEOUT_S = 20.0
# A ``ReceivedProjectInvite`` whose owner left while its host has yet to hear it.
LEAVING = "leaving"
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
  is over here too, and the owner's open screens say so."""
  from app.routes.project_handle_invites import _invites_changed
  with SessionLocal() as db:
    invite = db.get(models.ReceivedProjectInvite, invite_id)
    if invite is None or invite.status != "accepted":
      return
    invite.access_expires_at = now_naive_utc()
    db.commit()
  _invites_changed()


def ended_message(handle: str) -> str:
  return f"Your access to this project ended. Ask @{handle} to invite you again."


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


async def confirm(due: _Due) -> None:
  """Ask the inviting Möbius whether this access still stands, and end it
  here if not. One that can't be reached, or answers anything else, changes
  nothing."""
  try:
    response = await federation_request(
      "GET", f"https://{due.host}/api/projects/{due.project_id}/collaboration",
      headers={"Authorization": f"Bearer {due.token}"}, timeout_seconds=PEER_TIMEOUT_S,
    )
  except _PEER_ERRORS:
    return
  if response.status_code == 401:
    await asyncio.to_thread(end_access, due.invite_id)


async def renew_due() -> None:
  for due in await asyncio.to_thread(_due, now_naive_utc()):
    await renew(due)


def _live_access(row: models.ReceivedProjectInvite) -> _Due | None:
  """What the host can be told with this row's pass, while it still works."""
  from app.routes.project_handle_invites import _unseal
  if row.status not in ("accepted", LEAVING) or not row.remote_project_id:
    return None
  if row.access_expires_at is not None and row.access_expires_at <= now_naive_utc():
    return None
  token = _unseal(row.access_token_sealed)
  return _Due(row.id, row.from_host, str(row.remote_project_id), token) if token else None


def stage_leave_earlier(
  db: Session, joined: models.ReceivedProjectInvite,
) -> tuple[list[str], list[_Due]]:
  """Staged in the caller's transaction: ``joined`` takes the place of every
  earlier access to the same project. Returns the ids of those that were still
  open here, and what the host has to hear once this is committed
  (``tell_left``)."""
  invites = models.ReceivedProjectInvite
  earlier = db.query(invites).filter(
    invites.from_host == joined.from_host, invites.remote_project_id == joined.remote_project_id,
    invites.status.in_(("accepted", LEAVING)), invites.id != joined.id,
  )
  rows = earlier.all()
  closed = [row.id for row in rows if row.status == "accepted"]
  owed = [due for row in rows if (due := _live_access(row))]
  telling = invites.id.in_([due.invite_id for due in owed])
  earlier.filter(~telling).delete(synchronize_session=False)
  earlier.filter(telling).update({invites.status: LEAVING}, synchronize_session=False)
  return closed, owed


def _end_here(invite_id: str) -> _Due | None:
  """End an invitation's row here. Returns what its host still has to hear,
  for a membership only that host can end. Raises ``LookupError`` for a row
  that is not there."""
  invites = models.ReceivedProjectInvite
  with SessionLocal() as db:
    row = db.get(invites, invite_id)
    if row is None or row.status == LEAVING:
      raise LookupError(invite_id)
    # The relay secret the host holds under this invitation stops working with
    # it, and so do the tickets of runs still in progress there.
    agent_relay.forget_grant(db, invite_id)
    due = _live_access(row)
    if due is None:
      db.delete(row)
      db.commit()
      return None
    row.status = LEAVING
    db.commit()
    return due


async def leave(invite_id: str) -> bool:
  """Remove an invitation here and, for a project this owner is in, start
  telling its host, which may take a while to answer: whatever becomes of
  that, the row says it is still owed. False when there is no such
  invitation."""
  try:
    due = await settled.run_settled(_end_here, invite_id)
  except LookupError:
    return False
  if due is not None:
    tell_left([due])
  return True


_telling: set[asyncio.Task] = set()


def tell_left(owed: list[_Due]) -> None:
  """Start telling hosts of projects left, without waiting for their answers."""
  for due in owed:
    task = asyncio.create_task(_tell_left(due), name=f"leave-{due.invite_id}")
    _telling.add(task)
    task.add_done_callback(_telling.discard)


async def _tell_left(due: _Due) -> None:
  try:
    response = await federation_request(
      "POST", f"https://{due.host}/api/projects/{due.project_id}/member-access/leave",
      headers={"Authorization": f"Bearer {due.token}"}, timeout_seconds=PEER_TIMEOUT_S,
    )
  except _PEER_ERRORS as exc:
    log.info("leaving remote project %s isn't heard yet: %s", due.invite_id, type(exc).__name__)
    return
  # Any answer that is the host's own settles it: it ended the membership, or
  # had already, or is too old to be told.
  if response.status_code < 500 and response.status_code != 429:
    await settled.run_settled(_forget_left, due.invite_id)


def _forget_left(invite_id: str) -> None:
  with SessionLocal() as db:
    db.query(models.ReceivedProjectInvite).filter(
      models.ReceivedProjectInvite.id == invite_id,
      models.ReceivedProjectInvite.status == LEAVING,
    ).delete(synchronize_session=False)
    db.commit()


def _still_leaving() -> list[_Due]:
  """Projects left whose host has yet to hear it. A pass that ran out can no
  longer say so: its row goes."""
  from app.routes.project_handle_invites import _unseal
  invites = models.ReceivedProjectInvite
  with SessionLocal() as db:
    db.query(invites).filter(
      invites.status == LEAVING, invites.access_expires_at <= now_naive_utc(),
    ).delete(synchronize_session=False)
    db.commit()
    return [
      _Due(row.id, row.from_host, str(row.remote_project_id), token)
      for row in db.query(invites).filter(invites.status == LEAVING).all()
      if (token := _unseal(row.access_token_sealed))
    ]


async def supervise() -> None:
  """Renew tokens that run out soon, tell hosts of projects left meanwhile,
  and register this Möbius as the model relay with any host that has not
  confirmed it (``agent_relay``), from boot on."""
  while True:
    try:
      for due in await asyncio.to_thread(_still_leaving):
        await _tell_left(due)
      await renew_due()
      await agent_relay.register_missing()
    except Exception as exc:  # noqa: BLE001 - the next pass tries again
      log.error("remote project access renewal failed: %s", exc, exc_info=True)
    await asyncio.sleep(CHECK_EVERY_S)
