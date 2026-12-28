"""Invite people to a live Project by their Möbius @handle.

A handle invitation is an ordinary single-use Project invitation whose secret
is delivered to the invitee's own Möbius instead of being shown as a link.

Sender:    POST /send creates the invitation, resolves the handle to its
           deployment through the account directory, and delivers
           ``{from_handle, invite_url}`` to that deployment's ``/inbox``.
Receiver:  ``/inbox`` trusts nothing in the envelope. It resolves the claimed
           sender handle itself and requires the invitation URL's host to be
           one of that handle's deployments, then asks that host (``/check``)
           to confirm the secret names a live invitation and to describe it.
           Only then does it store the invite and notify its owner.
Declining: the receiver tells the sender (``/decline``, with the secret as
           proof), which withdraws the invitation so it stops waiting among
           the project's people. Best effort: a sender that can't be reached
           keeps it until it expires or its owner revokes it.
Withdrawing: nothing tells the receiver that the sender withdrew an invitation
           or removed the person. While its owner looks at the Projects list
           it asks (``_ask_senders``): a withdrawn invitation leaves the
           list, and a project they were removed from says access ended.
Accepting: the receiver redeems the secret with the sender's Möbius
           (``/redeem``) and keeps the returned project-only access token, so
           the Projects list can reopen the shared workspace later. Nothing
           is copied: the project stays on the sender's Möbius. When the
           sender offers ``remote_project`` (``project_member_access``), the
           receiver keeps that token fresh (``remote_project_access``).
Leaving:   removing an accepted project here ends the membership there
           (``remote_project_access.leave``).

One person has one place in a project. A newer invitation replaces one still
waiting, on both sides, and accepting one while already a member opens the
place they have (for someone whose Möbius lost its access) rather than a
second one that removing them would miss. A @handle can pass to someone else,
so it alone never opens a place: the invitation must have been delivered to
the same Möbius the place belongs to (``projects.member_host``), and the member
must not have named another one since (``project_agent_relay``). Otherwise the
place under that @handle ends, and a new one begins.

``/check`` also lists ``features``; a receiver that does not know it ignores
it and opens the shared workspace as before.

A lost answer never proves the peer did nothing. Delivery is idempotent and
retried; an invitation whose delivery can't be confirmed stays live for its
owner to revoke. Redemption carries a key the receiver saved before trying,
so a retry gets the same membership back instead of a spent invitation.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import logging
import re
import secrets
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
from cryptography.fernet import Fernet, InvalidToken
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from slowapi import Limiter
from sqlalchemy import and_, or_, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import agent_relay, auth, models, project_guest_chats, remote_project_access, settled
from app.config import get_settings
from app.database import SessionLocal, get_db
from app.deps import (
  get_current_owner, get_current_owner_for_lifecycle_control, reject_cross_site,
)
from app.federation_transport import FederationTransportError, federation_request
from app.push import notify_owner, notify_owner_async
from app.routes.project_member_access import FEATURE as REMOTE_PROJECT
from app.routes.identity import _HANDLE_RE, owner_handle, resolve_handle_hosts
from app.routes.projects import (
  MEMBER_ROLE, _INVITE_TTL, _invite_hash, _issue_project_invite, _live_project,
  _project_response, live_handle_members, member_host, notify_member_change, other_places,
  places_ended, stage_end_places, withdraw_handle_invites,
)
from app.timeutil import now_naive_utc

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/project-invites", tags=["project-invites"])

FORMAT = "mobius-project-invite-v1"
Role = Literal["viewer", "editor", "maintainer"]
SECRET_RE = r"^[A-Za-z0-9_-]{43}$"
HOST_RE = r"^[a-z0-9]([a-z0-9.-]{0,250})(:\d{1,5})?$"
# Unanswered invitations one sender may have waiting here, so nobody can
# crowd out everyone else's. Counted over the invitation lifetime by arrival,
# never by the expiry the sender reports.
MAX_PENDING_PER_SENDER = 10
# An invitation with less time left than this is refused on arrival.
MIN_INVITE_LIFETIME = timedelta(hours=1)
# The receiver makes two bounded outbound calls (directory, then /check)
# before answering a delivery, so one delivery may take longer than either;
# all deliveries of one invitation share one overall budget.
DELIVERY_TIMEOUT_S = 30.0
DELIVERY_BUDGET_S = 45.0
PEER_TIMEOUT_S = 12.0
# An open Projects list is read every minute, and again on each focus or
# change; a sender is asked about one invitation no more often than this.
ASK_AGAIN_S = 30.0
# federation_request refuses hosts that don't resolve or aren't public with an
# HTTPException; to callers here that is one more unreachable peer.
PEER_ERRORS = (FederationTransportError, ValueError, httpx.HTTPError, HTTPException)

# Failures that prove a request never reached the peer, so it changed nothing
# there. Any other failure, or a 5xx, may have come after the peer acted.
NOT_SENT = (ValueError, HTTPException, httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
GONE = "This project invitation is invalid or has expired."

# Deliveries arrive from other people's servers through this instance's own
# proxy, so there is no per-sender address to key on. One bucket caps the
# outbound verification work strangers can cause; MAX_PENDING_PER_SENDER
# keeps any one of them from filling the inbox.
inbox_limiter = Limiter(key_func=lambda request: "project-invite-inbox")


class StrictBody(BaseModel):
  model_config = ConfigDict(extra="forbid")


def clean_handle(value: str) -> str:
  text = value.strip().lower().lstrip("@")
  return text if _HANDLE_RE.fullmatch(text) else ""


class HandleInviteSend(StrictBody):
  project_id: str = Field(min_length=1, max_length=64)
  handle: str = Field(min_length=1, max_length=40)


class InviteSecret(StrictBody):
  invite: str = Field(pattern=SECRET_RE)


class HandleRedeem(StrictBody):
  invite: str = Field(pattern=SECRET_RE)
  redeem_key: str = Field(pattern=SECRET_RE)


class InboxEnvelope(StrictBody):
  format: Literal["mobius-project-invite-v1"]
  from_handle: str = Field(min_length=1, max_length=40)
  invite_url: str = Field(min_length=1, max_length=512)


# Answers from another Möbius. Unknown fields are ignored so a newer sender
# can describe more without breaking this receiver.

class PeerAnswer(BaseModel):
  model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)


class CheckedProject(PeerAnswer):
  name: str = Field(min_length=1, max_length=256)
  project_type: str | None = Field(default=None, max_length=128)
  # An older sender omits it.
  id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,64}$")


class CheckedInvite(PeerAnswer):
  format: Literal["mobius-project-invite-v1"]
  project: CheckedProject
  role: Role
  expires_at: datetime
  invitee: str | None = None
  # What the sender offers beyond the invitation itself; an older sender
  # omits it.
  features: list[str] = Field(default_factory=list, max_length=32)


class RedeemedProject(PeerAnswer):
  id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
  name: str | None = Field(default=None, min_length=1, max_length=256)


class RedeemedAccess(PeerAnswer):
  access_token: str = Field(min_length=20, max_length=4096)
  project: RedeemedProject
  expires_at: datetime | None = None
  # Whether the sender settled the places this owner already had there. An
  # older sender omits it: it only adds a place, next to the earlier one.
  one_place: bool = False


# -- sealing ---------------------------------------------------------------

def _fernet() -> Fernet:
  material = f"mobius-received-project-invite-v1:{get_settings().secret_key}".encode()
  return Fernet(base64.urlsafe_b64encode(hashlib.sha256(material).digest()))


def _seal(value: str) -> str:
  return _fernet().encrypt(value.encode()).decode()


def _unseal(value: str | None) -> str | None:
  if not value:
    return None
  try:
    return _fernet().decrypt(value.encode()).decode()
  except (InvalidToken, ValueError):
    return None


# -- helpers ---------------------------------------------------------------

def _iso(value: datetime | None) -> str | None:
  return value.replace(tzinfo=UTC).isoformat() if value is not None else None


def _naive_utc(value: datetime | None) -> datetime | None:
  """Stored times are naive UTC; a peer may send either form."""
  if value is None or value.tzinfo is None:
    return value
  return value.astimezone(UTC).replace(tzinfo=None)


def _peer_detail(response: httpx.Response) -> str | None:
  try:
    detail = response.json().get("detail")
  except (ValueError, AttributeError):
    return None
  return detail[:300] if isinstance(detail, str) else None


def parse_invite_url(url: str) -> tuple[str, str]:
  """Return ``(host, secret)`` from a Project invitation link, or raise 422."""
  try:
    parsed = urlsplit(url)
    host = (parsed.netloc or "").lower()
  except ValueError as exc:
    raise HTTPException(422, "That is not a project invitation.") from exc
  if (
    parsed.scheme != "https"
    or parsed.path != "/project-invite"
    or parsed.query
    or parsed.username
    or parsed.password
    or not re.fullmatch(HOST_RE, host)
    or not re.fullmatch(SECRET_RE, parsed.fragment or "")
  ):
    raise HTTPException(422, "That is not a project invitation.")
  return host, parsed.fragment


def _view(row: models.ReceivedProjectInvite, now: datetime) -> dict[str, Any]:
  return {
    "id": row.id,
    "from_handle": row.from_handle,
    "from_host": row.from_host,
    "project_name": row.project_name,
    "project_type": row.project_type,
    "role": row.role,
    "status": row.status,
    "received_at": _iso(row.received_at),
    "expires_at": _iso(row.expires_at),
    "responded_at": _iso(row.responded_at),
    # Once an accept attempt may have reached the sender, the invitation
    # stays actionable: only the sender can say it was spent.
    "expired": (
      row.status == "pending" and row.expires_at <= now and row.redeem_key_sealed is None
    ),
    "access_expired": row.status == "accepted" and (
      row.access_expires_at is not None and row.access_expires_at <= now
    ),
  }


def _row(db: Session, invite_id: str) -> models.ReceivedProjectInvite:
  row = db.get(models.ReceivedProjectInvite, invite_id)
  if row is None:
    raise HTTPException(404, "Invitation not found.")
  return row


# -- sender ----------------------------------------------------------------

@router.post("/send", dependencies=[Depends(reject_cross_site)])
async def send_handle_invite(
  body: HandleInviteSend,
  response: Response,
  owner: models.Owner = Depends(get_current_owner_for_lifecycle_control),
  db: Session = Depends(get_db),
):
  handle = clean_handle(body.handle)
  if not handle:
    raise HTTPException(400, "Enter a Möbius @handle, like @alex.")
  project = _live_project(db, body.project_id)
  sender = await owner_handle(db, owner)
  if not sender:
    raise HTTPException(
      409, "Choose your @handle in Settings › Accounts › Möbius before inviting people by handle.",
    )
  if handle == sender:
    raise HTTPException(400, "That’s your own @handle.")
  hosts = await resolve_handle_hosts(db, owner.id, handle)
  if hosts is None:
    raise HTTPException(
      409, "Sign in to your Möbius account in Settings › Accounts › Möbius to invite people by @handle.",
    )
  hosts = [host.lower() for host in hosts if re.fullmatch(HOST_RE, host.lower())][:5]
  if not hosts:
    raise HTTPException(404, f"@{handle} doesn’t have a Möbius online right now.")

  invite = _issue_project_invite(db, project, f"@{handle}", kind="handle")
  envelope = {"format": FORMAT, "from_handle": sender, "invite_url": invite["join_url"]}
  delivered_to = None
  # A host that may hold the invitation although it never said so: one whose
  # answer was lost, or one still being asked if this request is cancelled.
  unconfirmed = None
  holders = set()  # every host that has it, or may
  in_flight = None
  refusal = None

  def tie_to_place(hosts: set[str]) -> None:
    """Whoever uses the invitation does so from one of ``hosts``. When that is
    a single Möbius already in the project, it takes over the place it has. The
    lock keeps a member from naming another Möbius in between."""
    db.commit()
    db.execute(text("BEGIN IMMEDIATE"))
    place = next(
      (m for m in live_handle_members(db, project.id, handle) if member_host(m) in hosts), None,
    ) if len(hosts) == 1 else None
    db.query(models.ProjectInvite).filter(
      models.ProjectInvite.id == invite["id"], models.ProjectInvite.consumed_at.is_(None),
    ).update({models.ProjectInvite.accepted_member_id: place.id if place else None}, synchronize_session=False)
    db.commit()

  deadline = time.monotonic() + DELIVERY_BUDGET_S
  try:
    for host in hosts:
      # It can be used before the delivery answers: /inbox keeps it first.
      tie_to_place(holders | {host})
      # /inbox stores each invitation once, so asking again after a lost
      # answer is safe and settles whether the first delivery landed.
      outcome = None
      for _attempt in range(2):
        remaining = deadline - time.monotonic()
        if remaining <= 1:
          break
        in_flight = host
        outcome, detail = await _deliver(host, envelope, min(DELIVERY_TIMEOUT_S, remaining))
        in_flight = None
        if outcome != "unknown":
          break
        unconfirmed = unconfirmed or host
        holders.add(host)
      if outcome == "delivered":
        delivered_to = host
        holders.add(host)
        break
      if outcome == "refused":
        refusal = detail or refusal
  finally:
    if delivered_to is None and unconfirmed is None and in_flight is None:
      # The secret provably never reached anyone else; retire the row now
      # rather than leaving an unusable pending invitation in the panel.
      row = db.get(models.ProjectInvite, invite["id"])
      if row is not None:
        row.revoked_at = now_naive_utc()
        db.commit()
  tie_to_place(holders)
  if delivered_to is not None:
    # The invitation they have now is the one that counts.
    if withdraw_handle_invites(db, project.id, invite["invitee_name"], before=invite["created_at"]):
      db.commit()
      from app import project_feed
      project_feed.touch(str(project.id), "members")
  result = {
    "id": invite["id"],
    "handle": handle,
    "invitee_name": invite["invitee_name"],
    "role": invite["role"],
    "created_at": invite["created_at"],
    "expires_at": invite["expires_at"],
    "delivered_to": delivered_to,
    "delivery": "delivered" if delivered_to else "unconfirmed",
  }
  if delivered_to is None and unconfirmed is not None:
    # It may be waiting in their Projects. It stays among this project's
    # pending invitations, where the owner can revoke it.
    response.status_code = 202
    return result
  if delivered_to is None:
    message = f"Couldn’t deliver the invitation to @{handle}’s Möbius."
    if refusal:
      message += f" It said: {refusal}"
    raise HTTPException(502, message)
  return result


async def _deliver(host: str, envelope: dict[str, str], timeout: float) -> tuple[str, str | None]:
  """POST one delivery: ``delivered``, ``refused``, ``not_sent`` or ``unknown``."""
  try:
    response = await federation_request(
      "POST", f"https://{host}/api/project-invites/inbox",
      json=envelope, timeout_seconds=timeout,
    )
  except NOT_SENT:
    return "not_sent", None
  except PEER_ERRORS:
    return "unknown", None
  if response.status_code == 200:
    return "delivered", None
  if response.status_code >= 500:
    return "unknown", None
  return "refused", _peer_detail(response)


@router.post("/check")
def check_invite(
  body: InviteSecret, response: Response, db: Session = Depends(get_db),
):
  """Describe one live invitation to whoever already holds its secret."""
  now = now_naive_utc()
  invite = db.query(models.ProjectInvite).filter(
    models.ProjectInvite.token_hash == _invite_hash(body.invite),
    models.ProjectInvite.revoked_at.is_(None),
    models.ProjectInvite.consumed_at.is_(None),
    models.ProjectInvite.expires_at > now,
  ).first()
  if invite is None:
    raise HTTPException(410, "This project invitation is invalid or has expired.")
  project = _live_project(db, str(invite.project_id))
  response.headers["Cache-Control"] = "no-store"
  return {
    "format": FORMAT,
    # Its id tells the receiver which waiting invitation this one replaces.
    "project": {"id": project.id, "name": project.name, "project_type": project.project_type},
    "role": invite.role,
    "expires_at": _iso(invite.expires_at),
    # Whom the invitation was made for: "@handle" for one sent by handle.
    "invitee": invite.invitee_name,
    "features": offered_features(),
  }


@router.post("/decline", dependencies=[Depends(reject_cross_site)])
def decline_handle_invite(body: InviteSecret, db: Session = Depends(get_db)):
  """The invitee said no: withdraw their invitation and tell the owner.
  Holding the secret is the proof, as for ``/redeem``; asking twice, or about
  one already spent, withdrawn or expired, changes nothing."""
  now = now_naive_utc()
  token_hash = _invite_hash(body.invite)
  # One conditional write claims the still-open invitation, so it is ordered
  # against /redeem's write lock: whichever commits first wins, and the
  # owner hears of a decline only when this one did.
  won = db.query(models.ProjectInvite).filter(
    models.ProjectInvite.token_hash == token_hash,
    # ``_for_handle``, as a condition.
    or_(
      models.ProjectInvite.kind == "handle",
      and_(models.ProjectInvite.kind.is_(None), models.ProjectInvite.invitee_name.like("@%")),
    ),
    models.ProjectInvite.revoked_at.is_(None),
    models.ProjectInvite.consumed_at.is_(None),
    models.ProjectInvite.expires_at > now,
  ).update({models.ProjectInvite.revoked_at: now}, synchronize_session=False)
  db.commit()
  if won != 1:
    return {"status": "declined"}
  invite = db.query(models.ProjectInvite).filter(
    models.ProjectInvite.token_hash == token_hash,
  ).one()
  project = db.get(models.Project, invite.project_id)
  from app import project_feed
  project_feed.touch(str(invite.project_id), "members")
  owner = db.query(models.Owner).first()
  if owner is not None and project is not None:
    notify_owner(
      db, owner.id,
      title=f"{invite.invitee_name} declined your invitation",
      body=f"“{project.name}”",
      source_type="system", source_id=invite.id,
      target=f"/shell/?project={project.id}", tag=f"project-invite-declined:{invite.id}",
    )
  return {"status": "declined"}


def _for_handle(invite: models.ProjectInvite) -> bool:
  """Whether an invitation was sent to an @handle. One from before
  invitations kept their kind goes by its label."""
  if invite.kind is None:
    return (invite.invitee_name or "").startswith("@")
  return invite.kind == "handle"


@router.post("/redeem", dependencies=[Depends(reject_cross_site)])
def redeem_handle_invite(body: HandleRedeem, db: Session = Depends(get_db)):
  """Spend a handle invitation once; repeat the answer to whoever spent it.

  The invitee's Möbius saves ``redeem_key`` before its first attempt and
  sends the same key on every retry. The first redemption stores the key's
  digest with the new membership in one transaction. If that answer is lost,
  a retry with the same key gets a fresh pass for the same membership, with
  the same expiry, rather than a 410 for an invitation it already spent.

  Accepting always makes a new membership. One is never opened again: what
  was given or is still under way for an earlier one names a membership that
  has ended, whoever holds it. Someone who already has a place in the project
  finds its chats in the new one. ``one_place`` in the answer says so: only
  then does the invitee's Möbius leave the earlier place, which would delete
  chats that did not move.
  """
  joined = False
  ended: set[str] = set()
  key_hash = _invite_hash(body.redeem_key)

  def addressed_invite() -> models.ProjectInvite:
    # Invitations addressed to an @handle; the rest redeem at
    # /api/projects/invites/redeem.
    invite = db.query(models.ProjectInvite).filter(
      models.ProjectInvite.token_hash == _invite_hash(body.invite),
      models.ProjectInvite.revoked_at.is_(None),
    ).first()
    if invite is None or not _for_handle(invite):
      raise HTTPException(410, GONE)
    return invite

  # Unknown secrets are refused before taking the database write lock.
  addressed_invite()
  db.commit()
  db.execute(text("BEGIN IMMEDIATE"))
  try:
    # Expiry counts from here: the wait for the lock can outlast it.
    now = now_naive_utc()
    invite = addressed_invite()
    project = _live_project(db, str(invite.project_id))
    owner = db.query(models.Owner).first()
    if owner is None:
      raise HTTPException(503, "The project owner is unavailable.")
    if invite.consumed_at is None:
      if invite.expires_at <= now:
        raise HTTPException(410, GONE)
      handle = (invite.invitee_name or "")[1:33] or None
      place = db.get(models.ProjectMember, invite.accepted_member_id) if invite.accepted_member_id else None
      if place is not None and place.revoked_at is not None:
        place = None
      joined = place is None
      member = models.ProjectMember(
        id=str(uuid.uuid4()), project_id=project.id,
        display_name=invite.invitee_name, role=MEMBER_ROLE,
        token_epoch=0, joined_at=now, handle=handle,
      )
      if joined:
        # Whoever had this @handle before, or the same person on a Möbius that
        # nothing here ties to them.
        ended = {str(row.id) for row in live_handle_members(db, project.id, handle)}
      else:
        ended = {str(place.id)} | other_places(db, place)
        member.relay_url, member.relay_secret_sealed = place.relay_url, place.relay_secret_sealed
      db.add(member)
      db.flush()
      if not joined:
        project_guest_chats.hand_over(db, ended, str(member.id))
        # Another invitation not used yet takes over this place in turn.
        db.query(models.ProjectInvite).filter(
          models.ProjectInvite.accepted_member_id.in_(ended),
          models.ProjectInvite.kind == "handle", models.ProjectInvite.consumed_at.is_(None),
        ).update({models.ProjectInvite.accepted_member_id: member.id}, synchronize_session=False)
      stage_end_places(db, ended)
      invite.consumed_at = now
      invite.accepted_member_id = member.id
      db.add(models.ProjectInviteRedemption(
        invite_id=invite.id, key_hash=key_hash, member_id=member.id,
        owner_epoch=owner.token_epoch, redeemed_at=now,
      ))
      redeemed_at, one_place = now, True
    else:
      redemption = db.get(models.ProjectInviteRedemption, invite.id)
      member = db.get(models.ProjectMember, redemption.member_id) if redemption else None
      # A replay only recovers a lost answer: within the invitation's own
      # lifetime, and never across the owner signing out everywhere.
      if (
        redemption is None or member is None or member.revoked_at is not None
        or not hmac.compare_digest(redemption.key_hash, key_hash)
        or redemption.owner_epoch != owner.token_epoch
        or now >= redemption.redeemed_at + _INVITE_TTL
      ):
        raise HTTPException(410, "This project invitation has already been used.")
      # Spent before this Möbius was updated, it may have left an earlier place.
      redeemed_at = redemption.redeemed_at
      one_place = live_handle_members(db, project.id, member.handle).count() == 1
    expires_at = redeemed_at + auth.PROJECT_COLLABORATOR_TTL
    if expires_at <= now:
      raise HTTPException(410, GONE)
    # Mint from the epochs checked under the lock, not ones re-read after it.
    token = auth.create_project_collaborator_token(
      owner_username=owner.username, owner_epoch=owner.token_epoch,
      project_id=str(project.id), member_id=member.id,
      member_epoch=member.token_epoch, expires_delta=expires_at - now,
    )
    answer = {
      "access_token": token,
      "token_type": "bearer",
      "project": _project_response(project, []),
      "role": member.role,
      "member_id": member.id,
      "expires_at": expires_at.replace(tzinfo=UTC),
      "one_place": one_place,
    }
    db.commit()
  except BaseException:
    db.rollback()
    raise
  if ended:
    places_ended(str(answer["project"]["id"]), ended)
  # The project may have just become shared: the owner's agents lock down.
  from app import project_agent_access, project_feed
  project_agent_access.sharing_changed(str(answer["project"]["id"]))
  project_feed.touch(str(answer["project"]["id"]), "members")
  if joined:
    notify_member_change(db, owner, project, member, change="joined")
  return answer


# -- receiver --------------------------------------------------------------

def _admit_sender(db: Session, handle: str, now: datetime) -> None:
  pending = db.query(models.ReceivedProjectInvite).filter(
    models.ReceivedProjectInvite.from_handle == handle,
    models.ReceivedProjectInvite.status == "pending",
    models.ReceivedProjectInvite.received_at > now - _INVITE_TTL,
  ).count()
  if pending >= MAX_PENDING_PER_SENDER:
    raise HTTPException(429, f"@{handle} already has {pending} invitations waiting here.")


@router.post("/inbox")
@inbox_limiter.limit("30/minute")
async def receive_handle_invite(
  request: Request,
  body: InboxEnvelope,
  db: Session = Depends(get_db),
):
  handle = clean_handle(body.from_handle)
  if not handle:
    raise HTTPException(422, "The sender’s @handle is not valid.")
  host, secret = parse_invite_url(body.invite_url)
  owner = db.query(models.Owner).first()
  if owner is None:
    raise HTTPException(503, "This Möbius is not set up yet.")
  delivery_key = hashlib.sha256(f"{host}\n{secret}".encode()).hexdigest()
  if db.query(models.ReceivedProjectInvite).filter_by(delivery_key=delivery_key).first():
    return {"status": "received"}
  now = now_naive_utc()
  # Cheap early refusal before any outbound call; the binding check is
  # repeated at admission below.
  _admit_sender(db, handle, now)

  hosts = await resolve_handle_hosts(db, owner.id, handle)
  if hosts is None:
    raise HTTPException(409, "This Möbius can’t check @handles right now.")
  if host not in {str(item).lower() for item in hosts}:
    raise HTTPException(403, f"That invitation didn’t come from @{handle}’s Möbius.")

  try:
    checked = await federation_request(
      "POST", f"https://{host}/api/project-invites/check",
      json={"invite": secret}, timeout_seconds=PEER_TIMEOUT_S,
    )
  except PEER_ERRORS as exc:
    raise HTTPException(422, f"Couldn’t confirm the invitation with @{handle}’s Möbius.") from exc
  if checked.status_code != 200:
    raise HTTPException(422, "That invitation is no longer valid.")
  try:
    details = CheckedInvite.model_validate_json(checked.content)
  except ValidationError as exc:
    raise HTTPException(422, "The invitation details could not be read.") from exc
  expires_at = _naive_utc(details.expires_at)
  if expires_at < now + MIN_INVITE_LIFETIME:
    raise HTTPException(422, "That invitation is about to expire. Ask for a new one.")
  # Only an invitation made for this person may land in their inbox, not any
  # live link or invitation the sender issued.
  try:
    me = await owner_handle(db, owner)
  except HTTPException as exc:
    raise HTTPException(503, "This Möbius can’t check @handles right now.") from exc
  if me is None or details.invitee != f"@{me}":
    raise HTTPException(403, "That invitation was made for someone else.")

  row = models.ReceivedProjectInvite(
    id=str(uuid.uuid4()), delivery_key=delivery_key, from_handle=handle,
    from_host=host, project_name=details.project.name,
    project_type=details.project.project_type, role=details.role,
    invite_secret_sealed=_seal(secret), received_at=now,
    expires_at=min(expires_at, now + _INVITE_TTL), status="pending",
    remote_project_id=details.project.id,
  )
  # Deliveries that passed the early check together may all have been
  # waiting on the directory and /check. Count and insert under the database
  # write lock so the per-sender limit holds however they interleave. Nothing
  # in this section awaits.
  db.commit()
  db.execute(text("BEGIN IMMEDIATE"))
  try:
    if db.query(models.ReceivedProjectInvite).filter_by(delivery_key=delivery_key).first():
      db.rollback()
      return {"status": "received"}
    _replace_waiting(db, row)
    _admit_sender(db, handle, now)
    db.add(row)
    db.flush()
    _record_features(row, details)
    db.commit()
  except IntegrityError:
    db.rollback()
    return {"status": "received"}
  except BaseException:
    db.rollback()
    raise
  _invites_changed()
  await notify_owner_async(
    db, owner.id,
    title=f"@{handle} invited you to a project",
    body=f"“{row.project_name}”. Open Projects to accept or decline.",
    source_type="system", source_id=row.id,
    target="/shell/?projects=1", tag=f"project-invite:{row.id}",
  )
  return {"status": "received"}


@router.get("")
def list_received_invites(
  background: BackgroundTasks,
  _: models.Owner = Depends(get_current_owner),
  db: Session = Depends(get_db),
):
  now = now_naive_utc()
  rows = db.query(models.ReceivedProjectInvite).filter(
    models.ReceivedProjectInvite.status.in_(("pending", "accepted")),
  ).order_by(models.ReceivedProjectInvite.received_at.desc()).all()
  # The list answers at once with what is known here; if a sender says
  # otherwise, open screens are told to read it again.
  background.add_task(_ask_senders)
  listed = [{**_view(row, now), **_remote_view(row)} for row in rows]
  # Background tasks run before FastAPI closes ``db``: the connection goes back
  # to the pool now, not once every sender has answered.
  db.close()
  return listed


# When each listed invitation's sender was last asked about it (monotonic).
_asked_at: dict[str, float] = {}


async def _ask_senders() -> None:
  """Ask whether each invitation, and each accepted project, still stands."""
  waiting, joined = await asyncio.to_thread(_due_to_ask)
  await asyncio.gather(
    *(_confirm_waiting(*invite) for invite in waiting),
    *(remote_project_access.confirm(due) for due in joined),
  )


def _due_to_ask() -> tuple[list[tuple[str, str, str]], list[remote_project_access._Due]]:
  """Waiting invitations as ``(id, host, secret)``, and accepted projects
  whose access is still thought good, that were not asked about just now."""
  now, clock = now_naive_utc(), time.monotonic()
  with SessionLocal() as db:
    rows = db.query(models.ReceivedProjectInvite).filter(
      models.ReceivedProjectInvite.status.in_(("pending", "accepted")),
    ).all()
    listed = {row.id for row in rows}
    for invite_id in list(_asked_at):
      if invite_id not in listed:
        _asked_at.pop(invite_id, None)
    waiting, joined = [], []
    for row in rows:
      if clock - _asked_at.get(row.id, -ASK_AGAIN_S) < ASK_AGAIN_S:
        continue
      if row.status == "pending":
        # One an accept may have spent already answers like a withdrawn one:
        # accepting again settles it (``accept_received_invite``).
        secret = _unseal(row.invite_secret_sealed)
        if secret is None or row.redeem_key_sealed is not None or row.expires_at <= now:
          continue
        waiting.append((row.id, row.from_host, secret))
      else:
        due = remote_project_access._live_access(row)
        if due is None:
          continue
        joined.append(due)
      _asked_at[row.id] = clock
    return waiting, joined


async def _confirm_waiting(invite_id: str, host: str, secret: str) -> None:
  response = await _ask_check(host, secret)
  if response is not None and response.status_code == 410:
    await asyncio.to_thread(_forget_withdrawn, invite_id)


def _forget_withdrawn(invite_id: str) -> None:
  """The sender withdrew it: it leaves the list, with the notice that asked
  for an answer. One conditional delete, so an accept that began meanwhile
  keeps its row and settles it."""
  invites = models.ReceivedProjectInvite
  with SessionLocal() as db:
    gone = db.query(invites).filter(
      invites.id == invite_id, invites.status == "pending", invites.redeem_key_sealed.is_(None),
    ).delete(synchronize_session=False)
    if gone:
      db.query(models.Notification).filter(
        models.Notification.source_type == "system", models.Notification.source_id == invite_id,
      ).delete(synchronize_session=False)
    db.commit()
  if gone:
    _invites_changed()


def offered_features() -> list[str]:
  """What this Möbius offers an invitee's own Möbius. ``remote_project``:
  the invitee opens the project from here and renews its access here
  (project_member_access)."""
  return [REMOTE_PROJECT]


def _replace_waiting(db: Session, row: models.ReceivedProjectInvite) -> None:
  """Staged in the caller's transaction: ``row`` takes the place of this
  owner's other waiting invitations to the same project on the same host."""
  if row.remote_project_id is None:
    return
  invites = models.ReceivedProjectInvite
  db.query(invites).filter(
    invites.from_host == row.from_host,
    invites.remote_project_id == row.remote_project_id,
    invites.status == "pending",
    invites.id != row.id,
  ).delete(synchronize_session=False)


def _record_features(row: models.ReceivedProjectInvite, details: CheckedInvite) -> None:
  """Keep what the sender offers in ``details``."""
  row.remote_project = REMOTE_PROJECT in details.features


def _remote_view(row: models.ReceivedProjectInvite) -> dict[str, Any]:
  """Whether an accepted invitation opens here as a remote project (by its
  id on the sender's Möbius, reached through ``remote_projects``)."""
  remote = bool(row.remote_project) and row.status == "accepted"
  return {
    "remote_project": bool(row.remote_project),
    "remote_project_id": row.remote_project_id if remote else None,
  }


def _accepted(db: Session, row: models.ReceivedProjectInvite, now: datetime) -> dict[str, Any]:
  return {**_view(row, now), **_remote_view(row), "open_url": _open_url(row)}


@router.post("/{invite_id}/accept", dependencies=[Depends(reject_cross_site)])
async def accept_received_invite(
  invite_id: str,
  _: models.Owner = Depends(get_current_owner_for_lifecycle_control),
  db: Session = Depends(get_db),
):
  row = _row(db, invite_id)
  now = now_naive_utc()
  if row.status == "accepted":
    return _accepted(db, row, now)
  if row.status != "pending":
    raise HTTPException(409, "This invitation was declined.")
  secret = _unseal(row.invite_secret_sealed)
  # After an attempt that may have reached the sender, only the sender can
  # say whether the invitation was spent, so local expiry no longer decides.
  if secret is None or (row.expires_at <= now and row.redeem_key_sealed is None):
    raise HTTPException(410, "This invitation has expired. Ask for a new one.")
  if row.redeem_key_sealed is None:
    # One key per invitation, saved before the first attempt: a concurrent
    # accept must reuse it, never replace it.
    db.query(models.ReceivedProjectInvite).filter(
      models.ReceivedProjectInvite.id == row.id,
      models.ReceivedProjectInvite.redeem_key_sealed.is_(None),
    ).update({
      models.ReceivedProjectInvite.redeem_key_sealed: _seal(secrets.token_urlsafe(32)),
    }, synchronize_session=False)
    db.commit()
    db.refresh(row)
  redeem_key = _unseal(row.redeem_key_sealed)
  if redeem_key is None:
    raise HTTPException(410, "This invitation has expired. Ask for a new one.")
  # The sender's current answer decides what it offers now. Once spent (a
  # retry after a lost answer) it no longer answers, and what it offered
  # when the invitation arrived stands.
  details = await _check_details(row.from_host, secret)
  if details is not None:
    _record_features(row, details)
    db.commit()
  try:
    response = await federation_request(
      "POST", f"https://{row.from_host}/api/project-invites/redeem",
      json={"invite": secret, "redeem_key": redeem_key},
      timeout_seconds=PEER_TIMEOUT_S,
    )
  except PEER_ERRORS as exc:
    # The sender may have spent it; the saved key makes trying again safe.
    raise HTTPException(502, f"Couldn’t reach @{row.from_handle}’s Möbius. Try again soon.") from exc
  db.expire_all()
  row = _row(db, invite_id)
  if row.status == "accepted":
    return _accepted(db, row, now)
  if response.status_code == 410:
    row.expires_at = now
    row.invite_secret_sealed = None
    row.redeem_key_sealed = None
    db.commit()
    raise HTTPException(410, "This invitation was withdrawn or already used. Ask for a new one.")
  if response.status_code != 200:
    raise HTTPException(502, _peer_detail(response) or "The invitation couldn’t be accepted.")
  try:
    access = RedeemedAccess.model_validate_json(response.content)
  except ValidationError as exc:
    raise HTTPException(502, "The shared project returned an unexpected answer.") from exc
  if access.project.name:
    row.project_name = access.project.name
  row.status = "accepted"
  row.responded_at = now
  row.remote_project_id = access.project.id
  row.access_token_sealed = _seal(access.access_token)
  row.access_expires_at = remote_project_access.access_until(_naive_utc(access.expires_at), now)
  row.invite_secret_sealed = None
  row.redeem_key_sealed = None
  # Joined anew: nothing the host's relay was allowed before carries over, and
  # any earlier time there ends. Its host hears so: under another @handle it
  # was a place of its own, which only that pass can end. Where the host moved
  # the place, the pass is void and ends nothing. An older host moved nothing,
  # so leaving there would delete the earlier place's private chats: both stay.
  agent_relay.drop_grant(db, row.from_host, str(access.project.id))
  replaced, owed = remote_project_access.stage_leave_earlier(db, row) if access.one_place else ([], [])
  db.commit()
  _close_tabs(replaced)
  remote_project_access.tell_left(owed)
  if row.remote_project:
    # The guest's agent there runs on their own subscription, through this
    # Möbius. A host that can't be reached now is asked again when the guest
    # opens the project's chats (``remote_projects``).
    await agent_relay.ensure_registered(row.id)
  return _accepted(db, row, now)


async def _ask_check(host: str, secret: str) -> httpx.Response | None:
  """The inviting Möbius's answer about the invitation, or None without one."""
  try:
    return await federation_request(
      "POST", f"https://{host}/api/project-invites/check",
      json={"invite": secret}, timeout_seconds=PEER_TIMEOUT_S,
    )
  except PEER_ERRORS:
    return None


async def _check_details(host: str, secret: str) -> CheckedInvite | None:
  """The inviting Möbius's current description of the invitation, or None."""
  checked = await _ask_check(host, secret)
  if checked is None or checked.status_code != 200:
    return None
  try:
    return CheckedInvite.model_validate_json(checked.content)
  except ValidationError:
    return None


def _open_url(row: models.ReceivedProjectInvite) -> str:
  token = _unseal(row.access_token_sealed)
  if row.status != "accepted" or not token or not row.remote_project_id:
    raise HTTPException(409, "Accept this invitation first.")
  if row.access_expires_at is not None and row.access_expires_at <= now_naive_utc():
    raise HTTPException(410, remote_project_access.ended_message(row.from_handle))
  # The token rides in the fragment: it never reaches the host's access logs
  # or a Referer, and the shared workspace moves it into tab storage at once.
  return f"https://{row.from_host}/shared/project/{row.remote_project_id}#access={token}"


@router.post("/{invite_id}/open", dependencies=[Depends(reject_cross_site)])
def open_received_project(
  invite_id: str,
  _: models.Owner = Depends(get_current_owner),
  db: Session = Depends(get_db),
):
  row = _row(db, invite_id)
  return {"url": _open_url(row)}


def _invites_changed() -> None:
  """This owner's open screens read their invitations again."""
  _tell_screens({"type": "project_invites_changed"})


def _close_tabs(invite_ids: list[str]) -> None:
  """The projects these invitations opened (api/client.js `remoteProjectId`)
  are gone from here, like deleted ones: open screens close their tabs."""
  for invite_id in invite_ids:
    _tell_screens({"type": "project_deleted", "projectId": f"remote-{invite_id}", "chatIds": []})


def _tell_screens(event: dict[str, Any]) -> None:
  from app.broadcast import get_system_broadcast
  try:
    get_system_broadcast().publish(event)
  except Exception:
    pass  # a screen that missed it reads the list at its next look


@router.post("/{invite_id}/decline", dependencies=[Depends(reject_cross_site)])
async def decline_received_invite(
  invite_id: str,
  _: models.Owner = Depends(get_current_owner),
):
  sender = await settled.run_settled(_decline_target, invite_id)
  if sender is not None:
    # Tell the sender, so it stops waiting there. An older sender, or one
    # that can't be reached, keeps it until it expires or is revoked.
    host, secret = sender
    try:
      await federation_request(
        "POST", f"https://{host}/api/project-invites/decline",
        json={"invite": secret}, timeout_seconds=PEER_TIMEOUT_S,
      )
    except PEER_ERRORS:
      log.info("could not tell %s about a declined invitation", host)
  return await settled.run_settled(_mark_declined, invite_id)


def _pending_row(db: Session, invite_id: str) -> models.ReceivedProjectInvite:
  row = _row(db, invite_id)
  if row.status != "pending":
    raise HTTPException(409, "Only a waiting invitation can be declined.")
  return row


def _decline_target(invite_id: str) -> tuple[str, str] | None:
  """The sender's host and the invitation secret, while the sender can still
  withdraw it (nothing was redeemed yet)."""
  with SessionLocal() as db:
    row = _pending_row(db, invite_id)
    secret = _unseal(row.invite_secret_sealed)
    if secret is None or row.redeem_key_sealed is not None:
      return None
    return row.from_host, secret


def _mark_declined(invite_id: str) -> dict[str, Any]:
  with SessionLocal() as db:
    row = _pending_row(db, invite_id)
    row.status = "declined"
    row.responded_at = now_naive_utc()
    row.invite_secret_sealed = None
    row.redeem_key_sealed = None
    db.commit()
    return _view(row, now_naive_utc())


@router.delete("/{invite_id}", status_code=204, dependencies=[Depends(reject_cross_site)])
async def remove_received_invite(
  invite_id: str,
  _: models.Owner = Depends(get_current_owner),
):
  """Forget an invitation, or leave the project it opened: here at once,
  without waiting for its owner's Möbius to hear of it."""
  if not await remote_project_access.leave(invite_id):
    raise HTTPException(404, "Invitation not found.")
  _close_tabs([invite_id])
  _invites_changed()
  return Response(status_code=204)
