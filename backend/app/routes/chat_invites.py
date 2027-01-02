"""Chats shared by @handle, between two Möbius instances.

On the sharing owner's Möbius (the host), beside ``routes/chat_shares``:

- ``POST /api/chat-invites/check {secret}``: what a live invitation is, for
  the invitee's Möbius to confirm before storing it. Rate limited.
- ``POST /api/chat-invites/decline {secret}``: the invitee said no; the
  person leaves the chat's people if they never joined.
- Joining is ``POST /api/chat-guests/join`` (``routes/chat_shares``).

On the invitee's Möbius:

- ``POST /api/chat-invites/inbox``: trusts nothing in the envelope. The
  claimed sender's handle must name the link's host in the account
  directory, the host must confirm the secret (``/check``), and the
  invitation must be for this owner's own handle. Only then is it stored
  (secret sealed) and the owner told. Idempotent per delivery, limited per
  sender.
- ``GET /api/chat-invites``: invitations to answer and chats shared with
  this owner, for the Shared tab.
- ``POST /api/chat-invites/{id}/accept`` / ``decline``, ``DELETE`` to leave.
- ``POST /api/chat-invites/{id}/open {instance_id}``: a one-use embed grant
  for the chat, minted on the host with the guest pass (which never leaves
  this server), and the relay root the frame uses in place of ``/api``.
- ``POST /api/chat-invites/{id}/agent-messages {cid, content}``: this
  owner's agent says something in the chat, under this owner's name as
  "@handle's agent". The host stores it without starting its own agent.
- ``GET /api/chat-invites/{id}/messages``: what was said in the chat, as
  words, for this owner's agent (the host's ``chat_words``).
- ``POST /api/chat-invites/{id}/agent-chat``: where this owner's own agent
  works for her in the chat (``own_agent_chats``), which also posts there what
  they say to each other.
- ``POST /api/chat-invites/{id}/notes {note}``: one line that agent shows
  everyone in the chat while it works.
- ``/api/chat-invites/{id}/{key}/<path>``: the relay (``frame_relay``); the
  host decides everything, so a person the host removed loses the relayed
  view on their next call.
"""
from __future__ import annotations

import asyncio
import functools
import hashlib
import logging
import re
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import Literal

import httpx
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from slowapi import Limiter
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import (
  chat_authors, chat_shares, federation_transport, frame_relay, handle_delivery, models, own_agent_chats,
  people_pictures, sealed_secrets, settled,
)
from app.database import SessionLocal, get_db
from app.deps import (
  Principal, acts_for_guest, get_agent_run_principal, get_current_owner, get_principal, reject_cross_site,
)
from app.guest_requests import BAD_ID, SHELL_CID
from app.net_utils import rate_limit_client
from app.owner_input import continue_without_answer
from app.request_body_limits import LARGEST_BODY_BYTES
from app.timeutil import now_naive_utc

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/chat-invites", tags=["chat-invites"])

FORMAT = chat_shares.INVITE_FORMAT
JOIN_PATH = "/join-chat"
RELAY_PURPOSE = "shared-chat"
SEALED = "mobius-received-chat-invite-v1"
MAX_PENDING_PER_SENDER = 10
MIN_LIFETIME = timedelta(hours=1)
PEER_TIMEOUT_S = 12.0
# A whole call, so a host that answers a byte at a time can't hold it open.
PEER_TOTAL_S = 15.0
PEER_ERRORS = (
  federation_transport.FederationTransportError, ValueError, TimeoutError, httpx.HTTPError, HTTPException,
)
FEATURES = ["remote_chat"]

# Each caller has their own allowance (net_utils.rate_limit_client, aware of
# this platform's proxy), under a larger cap for everyone together, so one
# noisy caller can't use up everybody's. Both limits sit on one Limiter, each
# with its own key: slowapi checks only the first Limiter that runs on a
# request, so a second Limiter's limit would never apply.
# The visitor's own limit is written last because slowapi checks from the bottom
# up and counts a request before refusing it: checked first, a refused request
# takes nothing from everybody's allowance.
inbox_limiter = Limiter(key_func=rate_limit_client)
peer_limiter = Limiter(key_func=rate_limit_client)


def _inbox_everyone(request) -> str:
  return "chat-invite-inbox"


def _peer_everyone(request) -> str:
  return "chat-invite-peer"


class StrictBody(BaseModel):
  model_config = ConfigDict(extra="forbid")


class SecretBody(StrictBody):
  secret: str = Field(pattern=handle_delivery.SECRET_RE)


class InboxEnvelope(StrictBody):
  format: Literal["mobius-chat-invite-v1"]
  from_handle: str = Field(min_length=1, max_length=40)
  invite_url: str = Field(min_length=1, max_length=600)


class Checked(BaseModel):
  model_config = ConfigDict(extra="ignore")
  format: Literal["mobius-chat-invite-v1"]
  chat_title: str = Field(max_length=256)
  invitee: str = Field(max_length=40)
  expires_at: datetime
  features: list[str] = Field(default_factory=list, max_length=32)


class Joined(BaseModel):
  model_config = ConfigDict(extra="ignore")
  chat_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
  handle: str = Field(max_length=40)
  # The guest pass: kept sealed here, never shown to the page.
  pass_: str = Field(alias="pass", min_length=20, max_length=4000)


class Capability(BaseModel):
  model_config = ConfigDict(extra="ignore")
  capability: str = Field(min_length=20, max_length=200, pattern=r"^[A-Za-z0-9_-]+$")
  expires_at: str = Field(max_length=64, pattern=r"^[0-9A-Za-z:.+-]+$")
  chat_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
  # Takes the place of the guest pass it was asked with.
  pass_: str = Field(alias="pass", min_length=20, max_length=4000)


class InstanceBody(StrictBody):
  instance_id: str = Field(min_length=16, max_length=160)


class AgentMessageBody(StrictBody):
  # Sending again with the same id and text adds nothing (guest_requests.SHELL_CID).
  cid: str = Field(max_length=64)
  content: str = Field(min_length=1, max_length=chat_shares.MAX_AGENT_MESSAGE_CHARS)


class NoteBody(StrictBody):
  note: str = Field(min_length=1, max_length=chat_shares.MAX_AGENT_NOTE_CHARS)


class Said(BaseModel):
  model_config = ConfigDict(extra="ignore")
  at: str | None = Field(default=None, max_length=64)
  from_: str = Field(alias="from", max_length=80)
  text: str


class OpenQuestion(BaseModel):
  model_config = ConfigDict(extra="ignore")
  question: str
  for_: str = Field(alias="for", max_length=80)
  options: list[str] = Field(default_factory=list, max_length=50)


class ReadBack(BaseModel):
  """What the host's ``chat_words.read_back`` answers, and nothing else."""
  model_config = ConfigDict(extra="ignore")
  title: str
  messages: list[Said] = Field(max_length=1000)
  before: int | None = Field(default=None, ge=0)
  open_questions: list[OpenQuestion] | None = Field(default=None, max_length=200)
  agent_is_writing: bool | None = None


TITLE_MAX = 120
# Control, format (bidi overrides, zero-width) and line/paragraph separators:
# a host's title is shown and spoken here, so none of them pass.
_UNSHOWN = re.compile(r"[\x00-\x1f\x7f-\x9f\u200b-\u200f\u2028-\u202e\u2060-\u206f\ufeff\ufff9-\ufffb]")


def clean_title(value: str | None) -> str:
  """A title another Möbius sent, as it may be shown here: one line, no
  invisible or direction-changing characters, at most ``TITLE_MAX``."""
  text = " ".join(_UNSHOWN.sub(" ", value or "").split())
  return text[:TITLE_MAX].strip() or "Chat"


def _naive(value: datetime) -> datetime:
  return value.astimezone(UTC).replace(tzinfo=None) if value.tzinfo else value


def _iso(value: datetime | None) -> str | None:
  return value.replace(tzinfo=UTC).isoformat() if value is not None else None


async def peer(host: str, path: str, body: dict | None = None, *, guest_pass: str | None = None) -> httpx.Response:
  """POST to another Möbius, bounded per wait and as a whole."""
  async with asyncio.timeout(PEER_TOTAL_S):
    return await federation_transport.federation_request(
      "POST", f"https://{host}{path}", json=body, timeout_seconds=PEER_TIMEOUT_S,
      **({"headers": {"Authorization": f"Bearer {guest_pass}"}} if guest_pass else {}),
    )


# -- the host's side --------------------------------------------------------

@router.post("/check")
@peer_limiter.limit("300/minute", key_func=_peer_everyone)
@peer_limiter.limit("30/minute")
def check_invitation(request: Request, body: SecretBody, db: Session = Depends(get_db)):
  row = chat_shares.live_invitation(db, body.secret)
  if row is None:
    raise HTTPException(410, chat_shares.GONE)
  member = db.get(models.ChatShareMember, row.member_id)
  chat = db.get(models.Chat, row.chat_id)
  if member.kind != "handle":
    raise HTTPException(410, chat_shares.GONE)
  return {
    "format": FORMAT, "chat_title": (chat.title or "Chat")[:256], "invitee": member.handle,
    "expires_at": _iso(row.expires_at), "features": FEATURES,
  }


@router.post("/decline")
@peer_limiter.limit("300/minute", key_func=_peer_everyone)
@peer_limiter.limit("30/minute")
def decline_invitation(request: Request, body: SecretBody, background: BackgroundTasks, db: Session = Depends(get_db)):
  row = chat_shares.live_invitation(db, body.secret)
  if row is None:
    return {"status": "gone"}
  member = db.get(models.ChatShareMember, row.member_id)
  if member.joined_at is None:
    closed = chat_shares.remove(db, member)
    background.add_task(continue_without_answer, row.chat_id, closed)
  return {"status": "declined"}


# -- the invitee's side -----------------------------------------------------

def _delivery_key(host: str, secret: str) -> str:
  return hashlib.sha256(f"{host}\n{secret}".encode()).hexdigest()


@router.post("/inbox")
@inbox_limiter.limit("120/minute", key_func=_inbox_everyone)
@inbox_limiter.limit("20/minute")
async def receive_invitation(request: Request, body: InboxEnvelope, db: Session = Depends(get_db)):
  from app.routes import identity
  sender = chat_authors.clean_handle(body.from_handle)
  if sender is None:
    raise HTTPException(422, "The sender's @handle is not valid.")
  host, secret = handle_delivery.parse_invite_url(
    body.invite_url, path=JOIN_PATH, refusal="That is not a chat invitation.",
  )
  owner = db.query(models.Owner).first()
  if owner is None:
    raise HTTPException(503, "This Möbius isn't set up yet.")
  key = _delivery_key(host, secret)
  if db.query(models.ReceivedChatInvite.id).filter_by(delivery_key=key).first():
    return {"status": "received"}
  try:
    hosts = await identity.resolve_handle_hosts(db, owner.id, sender.lstrip("@"))
  except HTTPException as exc:
    raise HTTPException(403, "That sender isn't who they say.") from exc
  if not hosts or host not in {h.lower() for h in hosts}:
    raise HTTPException(403, "That invitation didn't come from the sender's Möbius.")
  try:
    checked = await peer(host, "/api/chat-invites/check", {"secret": secret})
  except PEER_ERRORS as exc:
    raise HTTPException(422, f"Couldn't confirm the invitation with {sender}'s Möbius.") from exc
  if checked.status_code != 200:
    raise HTTPException(422, "That invitation is no longer valid.")
  try:
    details = Checked.model_validate_json(checked.content)
  except ValidationError as exc:
    raise HTTPException(422, "The invitation details could not be read.") from exc
  now = now_naive_utc()
  expires_at = _naive(details.expires_at)
  if expires_at < now + MIN_LIFETIME:
    raise HTTPException(422, "That invitation is about to expire. Ask for a new one.")
  try:
    me = await identity.owner_handle(db, owner)
  except HTTPException as exc:
    raise HTTPException(503, "This Möbius can't check @handles right now.") from exc
  # Only an invitation made for this person may land here.
  if me is None or chat_authors.clean_handle(details.invitee) != chat_authors.clean_handle(me):
    raise HTTPException(403, "That invitation was made for someone else.")
  row = models.ReceivedChatInvite(
    id=str(uuid.uuid4()), delivery_key=key, from_handle=sender, from_host=host,
    chat_title=clean_title(details.chat_title), invite_secret_sealed=sealed_secrets.seal(SEALED, secret),
    received_at=now, expires_at=min(expires_at, now + chat_shares.INVITE_TTL), status="pending",
  )
  await settled.run_settled(_store, row.id, row_fields(row), sender, now)
  from app.push import notify_owner_async
  await notify_owner_async(
    db, owner.id, title=f"{sender} shared a chat with you",
    body=f"“{row.chat_title}”. Open Shared to accept or decline.",
    source_type="system", source_id=row.id, target="/shell/?drawer=shared", tag=f"chat-invite:{row.id}",
  )
  return {"status": "received"}


def row_fields(row: models.ReceivedChatInvite) -> dict:
  return {c.name: getattr(row, c.name) for c in models.ReceivedChatInvite.__table__.columns}


def _store(row_id: str, fields: dict, sender: str, now: datetime) -> None:
  """Count and insert under the write lock, so the per-sender limit holds
  however deliveries interleave."""
  with SessionLocal() as db:
    db.execute(text("BEGIN IMMEDIATE"))
    try:
      if db.query(models.ReceivedChatInvite.id).filter_by(delivery_key=fields["delivery_key"]).first():
        db.rollback()
        return
      pending = db.query(models.ReceivedChatInvite).filter(
        models.ReceivedChatInvite.from_handle == sender,
        models.ReceivedChatInvite.status == "pending",
        models.ReceivedChatInvite.received_at > now - chat_shares.INVITE_TTL,
      ).count()
      if pending >= MAX_PENDING_PER_SENDER:
        db.rollback()
        raise HTTPException(429, f"{sender} already has {pending} invitations waiting here.")
      db.add(models.ReceivedChatInvite(**fields))
      db.commit()
    except IntegrityError:
      db.rollback()
  _changed()


def _changed() -> None:
  from app.broadcast import get_system_broadcast
  try:
    get_system_broadcast().publish({"type": "chat_invites_changed"})
  except Exception:
    pass  # a screen that missed it reads them at its next look


def _view(db: Session, row: models.ReceivedChatInvite) -> dict:
  return {
    "id": row.id, "from_handle": row.from_handle, "chat_title": row.chat_title,
    "status": row.status, "received_at": _iso(row.received_at), "expires_at": _iso(row.expires_at),
    # The host's chat id, which the frame checks its session against, and the
    # owner's own last activity in it (joining, then writing): never the
    # host's, so her chat list only moves for what she did.
    **({
      "chat_id": row.remote_chat_id, "activity_at": _iso(row.last_wrote_at or row.responded_at or row.received_at),
      # Her own agent's side of it (``own_agent_chats``), whether something she
      # or it said has not reached the chat yet, and whether its last answer
      # never will.
      "agent_chat_id": row.agent_chat_id, "agent_unposted": bool(row.agent_unposted),
      "agent_broke_off": own_agent_chats.broke_off(db, row.agent_chat_id),
    } if row.status == "accepted" and row.remote_chat_id else {}),
  }


def get_receiving_owner(principal: Principal = Depends(get_principal)) -> Principal:
  """Only the owner, in her own session, answers or opens a shared chat."""
  from app.deps import is_owner_typed_principal
  if not is_owner_typed_principal(principal):
    raise HTTPException(403, "Only the owner can do this.")
  return principal


def get_told_owner(
  _: models.Owner = Depends(get_current_owner), principal: Principal = Depends(get_principal),
) -> Principal:
  """The owner or her agent, never a shared-browser guest or work one started."""
  if acts_for_guest(principal):
    raise HTTPException(403, "Only the owner sees the chats shared with them.")
  return principal


@router.get("")
def list_received(_: Principal = Depends(get_told_owner), db: Session = Depends(get_db)):
  now = now_naive_utc()
  rows = db.query(models.ReceivedChatInvite).filter(
    models.ReceivedChatInvite.status.in_(("pending", "accepted")),
  ).order_by(models.ReceivedChatInvite.received_at.desc()).all()
  return {
    "invitations": [_view(db, r) for r in rows if r.status == "pending" and r.expires_at > now],
    "shared_with_me": [_view(db, r) for r in rows if r.status == "accepted"],
  }


def _received(db: Session, invite_id: str, status: str | None = None) -> models.ReceivedChatInvite:
  row = db.get(models.ReceivedChatInvite, invite_id)
  if row is None or (status is not None and row.status != status):
    raise HTTPException(404, "That invitation isn't here.")
  return row


def _accept_target(invite_id: str) -> tuple[dict | None, str | None, str, str, str]:
  """The invitation's secret and a redeem key saved before the first try,
  so a lost answer can be repeated. Returns (view if already accepted, ...)."""
  with SessionLocal() as db:
    row = _received(db, invite_id)
    if row.status == "accepted":
      return _view(db, row), None, "", "", ""
    if row.status != "pending" or row.expires_at <= now_naive_utc():
      raise HTTPException(410, "That invitation has expired.")
    secret = sealed_secrets.unseal(SEALED, row.invite_secret_sealed)
    key = sealed_secrets.unseal(SEALED, row.redeem_key_sealed)
    if key is None:
      key = secrets.token_urlsafe(32)
      row.redeem_key_sealed = sealed_secrets.seal(SEALED, key)
      db.commit()
    if secret is None:
      raise HTTPException(410, "That invitation can't be opened any more.")
    return None, secret, key, row.from_host, row.from_handle


def _mark_accepted(invite_id: str, chat_id: str, guest_pass: str) -> dict:
  with SessionLocal() as db:
    row = _received(db, invite_id)
    if row.status != "accepted":
      row.status = "accepted"
      row.responded_at = now_naive_utc()
      row.remote_chat_id = chat_id
      row.pass_sealed = sealed_secrets.seal(SEALED, guest_pass)
      row.invite_secret_sealed = None
      # Invited again after being removed: this pass replaces the ended one,
      # so the same chat is listed once, and keeps the owner's own agent's chat.
      for ended in db.query(models.ReceivedChatInvite).filter(
        models.ReceivedChatInvite.id != row.id,
        models.ReceivedChatInvite.status == "accepted",
        models.ReceivedChatInvite.from_host == row.from_host,
        models.ReceivedChatInvite.from_handle == row.from_handle,
        models.ReceivedChatInvite.remote_chat_id == chat_id,
      ).order_by(models.ReceivedChatInvite.responded_at):
        if ended.agent_chat_id is not None:
          row.agent_chat_id, row.agent_posted_seq = ended.agent_chat_id, ended.agent_posted_seq
        db.delete(ended)
      db.commit()
    view = _view(db, row)
  _changed()
  return view


@router.post("/{invite_id}/accept", dependencies=[Depends(reject_cross_site)])
async def accept_received(invite_id: str, _: Principal = Depends(get_receiving_owner)):
  view, secret, key, host, sender = await settled.run_settled(_accept_target, invite_id)
  if view is not None:
    return view
  try:
    joined = await peer(host, "/api/chat-guests/join", {"secret": secret, "key": key})
  except PEER_ERRORS as exc:
    raise HTTPException(502, f"Couldn't reach {sender}'s Möbius. Try again soon.") from exc
  if joined.status_code != 200:
    raise HTTPException(410, "That invitation is no longer valid.")
  try:
    answer = Joined.model_validate_json(joined.content)
  except ValidationError as exc:
    raise HTTPException(502, "The answer could not be read.") from exc
  return await settled.run_settled(_mark_accepted, invite_id, answer.chat_id, answer.pass_)


def _mark_declined(invite_id: str) -> tuple[dict, str | None, str]:
  with SessionLocal() as db:
    row = _received(db, invite_id, "pending")
    secret = sealed_secrets.unseal(SEALED, row.invite_secret_sealed)
    row.status = "declined"
    row.responded_at = now_naive_utc()
    row.invite_secret_sealed = None
    db.commit()
    view, host = _view(db, row), row.from_host
  _changed()
  return view, secret, host


@router.post("/{invite_id}/decline", dependencies=[Depends(reject_cross_site)])
async def decline_received(invite_id: str, _: Principal = Depends(get_receiving_owner)):
  view, secret, host = await settled.run_settled(_mark_declined, invite_id)
  if secret:
    try:
      await peer(host, "/api/chat-invites/decline", {"secret": secret})
    except PEER_ERRORS:
      pass  # Best effort: the sender's invitation expires on its own.
  return view


@router.delete("/{invite_id}", status_code=204, dependencies=[Depends(reject_cross_site)])
async def leave_received(invite_id: str, background: BackgroundTasks, _: Principal = Depends(get_receiving_owner),
                         db: Session = Depends(get_db)):
  """Leave or forget the chat here at once; then, after answering, tell the
  sender's Möbius (best effort) so it ends this pass and shows that we left.
  Her own agent's side of it goes with it, stopped if it was working."""
  await own_agent_chats.close_chat(db, _received(db, invite_id).agent_chat_id)
  host, guest_pass = await settled.run_settled(_forget, db, invite_id)
  _changed()
  if guest_pass:
    background.add_task(_tell_host_we_left, host, guest_pass)


def _forget(db: Session, invite_id: str) -> tuple[str, str | None]:
  """Take the chat off her list; its host and, when it was open to her, the
  pass that ends there."""
  row = _received(db, invite_id)
  guest_pass = sealed_secrets.unseal(SEALED, row.pass_sealed) if row.status == "accepted" and row.pass_sealed else None
  host = row.from_host
  db.delete(row)
  db.commit()
  return host, guest_pass


async def _tell_host_we_left(host: str, guest_pass: str) -> None:
  try:
    await peer(host, "/api/chat-guests/leave", guest_pass=guest_pass)
  except Exception as exc:  # Best effort: leaving here already happened.
    log.info("telling %s we left failed: %s", host, type(exc).__name__)


def _keep_pass(invite_id: str, guest_pass: str) -> None:
  with SessionLocal() as db:
    row = db.get(models.ReceivedChatInvite, invite_id)
    if row is not None:  # not left meanwhile
      row.pass_sealed = sealed_secrets.seal(SEALED, guest_pass)
      db.commit()


def _guest_pass(row: models.ReceivedChatInvite) -> str:
  guest_pass = sealed_secrets.unseal(SEALED, row.pass_sealed)
  if guest_pass is None:
    raise HTTPException(410, "This chat can't be opened any more.")
  return guest_pass


def _ended(sender: str) -> HTTPException:
  return HTTPException(410, f"Your access to this chat has ended. Ask {sender} to invite you again.")


@router.post("/{invite_id}/open", dependencies=[Depends(reject_cross_site)])
async def open_received(invite_id: str, body: InstanceBody, _: Principal = Depends(get_receiving_owner),
                        db: Session = Depends(get_db)):
  """A one-use grant for the chat's frame and where it sends its calls. The
  guest pass stays here: only the grant (60 seconds, one use, this frame)
  reaches the page."""
  row = _received(db, invite_id, "accepted")
  guest_pass = _guest_pass(row)
  try:
    minted = await peer(
      row.from_host, "/api/chat-guests/embed-capability", {"instance_id": body.instance_id}, guest_pass=guest_pass,
    )
  except PEER_ERRORS as exc:
    raise HTTPException(502, f"Couldn't reach {row.from_handle}'s Möbius. Try again soon.") from exc
  if minted.status_code in (401, 403, 404, 410):
    raise _ended(row.from_handle)
  if minted.status_code != 200:
    raise HTTPException(502, f"{row.from_handle}'s Möbius couldn't open it right now.")
  try:
    grant = Capability.model_validate_json(minted.content)
  except ValidationError as exc:
    raise HTTPException(502, "The answer could not be read.") from exc
  await settled.run_settled(_keep_pass, invite_id, grant.pass_)
  key, expires = frame_relay.relay_key(RELAY_PURPOSE, invite_id)
  return {
    "capability": grant.capability, "chat_id": grant.chat_id,
    "root": f"/api/chat-invites/{invite_id}/{key}", "expires_at": expires,
    "from_handle": row.from_handle, "chat_title": row.chat_title,
  }


@router.post("/{invite_id}/agent-chat", dependencies=[Depends(reject_cross_site)])
def open_agent_chat(invite_id: str, _: Principal = Depends(get_receiving_owner), db: Session = Depends(get_db)):
  chat_id = own_agent_chats.open_chat(db, invite_id)
  _changed()
  return {"chat_id": chat_id}


@router.get("/{invite_id}/messages")
async def read_messages(invite_id: str, before: int | None = Query(default=None, ge=0),
                        _: Principal = Depends(get_told_owner), db: Session = Depends(get_db)):
  row = _received(db, invite_id, "accepted")
  host, sender, guest_pass = row.from_host, row.from_handle, _guest_pass(row)
  db.close()
  try:
    answer = await peer(host, "/api/chat-guests/messages", {"before": before}, guest_pass=guest_pass)
  except PEER_ERRORS as exc:
    raise HTTPException(502, f"Couldn't reach {sender}'s Möbius. Try again soon.") from exc
  if answer.status_code != 200:
    raise _refused(answer.status_code, sender, "read the chat")
  try:
    return ReadBack.model_validate_json(answer.content).model_dump(by_alias=True, exclude_none=True)
  except ValidationError as exc:
    raise HTTPException(502, "The answer could not be read.") from exc


def _refused(status: int, sender: str, what: str) -> HTTPException:
  """Why the host refused this owner's agent, said here and never repeated
  from the host: its text is another Möbius's."""
  if status in (401, 403, 410):
    return _ended(sender)
  return HTTPException(*{
    404: (409, f"{sender}'s Möbius needs an update before your agent can {what}."),
    405: (409, f"{sender}'s Möbius needs an update before your agent can {what}."),
    422: (409, f"{sender}'s Möbius needs an update before your agent can {what}."),
    409: (409, "Another message there has that id. Use a new one."),
    423: (409, f"{sender} has a card to answer in that chat first. Try again after that."),
    429: (429, "Too many calls at once. Try again in a minute."),
  }.get(status, (502, f"{sender}'s Möbius couldn't do that right now.")))


@router.post("/{invite_id}/agent-messages", dependencies=[Depends(reject_cross_site)])
async def post_agent_message(invite_id: str, body: AgentMessageBody,
                             _: Principal = Depends(get_told_owner), db: Session = Depends(get_db)):
  """What this owner's agent says in a chat shared with them. The guest pass
  stays here; the host names the agent from it, never from this call."""
  row = _received(db, invite_id, "accepted")
  host, sender, title, guest_pass = row.from_host, row.from_handle, row.chat_title, _guest_pass(row)
  if not SHELL_CID.fullmatch(body.cid):
    raise HTTPException(422, f"{BAD_ID} Use a random UUID.")
  db.close()
  try:
    posted = await peer(host, "/api/chat-guests/agent-messages", body.model_dump(), guest_pass=guest_pass)
  except PEER_ERRORS as exc:
    raise HTTPException(
      502, f"Couldn't confirm this with {sender}'s Möbius. Send it again with the same id; it won't post twice.",
    ) from exc
  if posted.status_code != 200:
    raise _refused(posted.status_code, sender, "write there")
  return {"status": "posted", "from_handle": sender, "chat_title": title}


@router.post("/{invite_id}/notes")
async def post_note(invite_id: str, body: NoteBody, principal: Principal = Depends(get_agent_run_principal),
                    db: Session = Depends(get_db)):
  """One line for everyone in the chat from this owner's agent there, while it
  works. It is posted now or not at all: her agent's reply says it again."""
  from app.chat import is_chat_running
  row = _received(db, invite_id, "accepted")
  if principal.chat_id != row.agent_chat_id or not is_chat_running(row.agent_chat_id):
    raise HTTPException(409, "Only your person's agent in that chat writes notes there, while it works.")
  host, sender, guest_pass = row.from_host, row.from_handle, _guest_pass(row)
  line = " ".join(body.note.split())
  db.close()
  # What she asked comes first there.
  reached = await own_agent_chats.post_owed(invite_id)
  try:
    posted = await peer(
      host, "/api/chat-guests/agent-messages",
      {"cid": str(uuid.uuid4()), "content": line, "by": "note"}, guest_pass=guest_pass,
    ) if reached else None
  except PEER_ERRORS:
    posted = None
  if posted is None:
    raise HTTPException(502, f"The note didn't reach {sender}'s Möbius. Go on without it.")
  if posted.status_code != 200:
    raise _refused(posted.status_code, sender, "write notes there")
  return {"status": "posted"}


@router.post("/{invite_id}/relay", dependencies=[Depends(reject_cross_site)])
def open_relay(invite_id: str, _: Principal = Depends(get_receiving_owner), db: Session = Depends(get_db)):
  """Where the chat frame sends its calls (the embed runtime asks for this
  apart from the grant, as it does for a remote project chat)."""
  _received(db, invite_id, "accepted")
  key, expires = frame_relay.relay_key(RELAY_PURPOSE, invite_id)
  return {"root": f"/api/chat-invites/{invite_id}/{key}", "expires_at": expires}


# The biggest body the relay reads: what the host's own upload route takes
# (request_body_limits gives the relayed upload route the same limit; every
# other relayed call keeps the 1 MiB default there).
MAX_REQUEST_BYTES = LARGEST_BODY_BYTES
# A host this owner does not control: answers are capped, live streams end
# after a while (the frame reconnects and catches up by itself), and anything
# but pictures, sound and video is offered as a download.
MAX_ANSWER_BYTES = LARGEST_BODY_BYTES
STREAM_SECONDS = 30 * 60
# Characters a decoded path segment may not hold: the router has already
# decoded %3F, %23 and the like, so they would become a query, a fragment or
# another encoding level in the host's URL.
_ODD_PATH = re.compile(r"[?#\\%\x00-\x1f\x7f]")

# What the relay passes on: only the routes a shared chat's guest may reach
# (deps.guest_routes: the routes that declare ``admits_chat_guests``, the one
# list), and only for the chat this invitation was accepted for. The host
# still decides; this keeps the owner's server from being a general proxy
# to it.


@functools.lru_cache(maxsize=1)
def _relayed() -> tuple[tuple[str, str], ...]:
  """(method, pattern below /api) for every guest route; ``{chat}`` stands
  for the accepted chat id, any other path parameter for one segment (a
  ``:path`` one for the rest)."""
  from app.deps import guest_routes
  from app.main import app

  out = []
  for method, path in sorted(guest_routes(app)):
    if not path.startswith("/api/"):
      continue
    pattern = ""
    for part in re.split(r"(\{[^}]+\})", path[4:]):
      if part.startswith("{"):
        name = part[1:-1]
        pattern += "{chat}" if name == "chat_id" else (".+" if name.endswith(":path") else "[^/]+")
      else:
        pattern += re.escape(part)
    out.append((method, pattern))
  return tuple(out)


def relay_allowed(method: str, suffix: str, chat_id: str | None) -> bool:
  """Whether the relay may pass ``method suffix`` on for ``chat_id``."""
  if not chat_id or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", chat_id):
    return False
  return any(
    method == allowed and re.fullmatch(pattern.replace("{chat}", re.escape(chat_id)), suffix)
    for allowed, pattern in _relayed()
  )


def _carries_own_token(request: Request) -> bool:
  """Whether a call holds a token this Möbius signed (the owner's session or
  one of its app tokens): such a token never goes to another Möbius. The
  frame only ever holds the host's chat-only session."""
  from app.auth import decode_access_token
  bearer = request.headers.get("authorization", "")
  candidates = [bearer[7:].strip()] if bearer[:7].lower() == "bearer " else []
  candidates += request.query_params.getlist("token")
  return any(token and decode_access_token(token) is not None for token in candidates)


# The guest calls that are the owner writing in the chat: a message or answers.
_WRITES = re.compile(r"/chats/[^/]+/(messages|input-requests/answers)")


# A person's picture beside their messages (routes/chat_shares).
_PICTURE = re.compile(r"/chats/[^/]+/people/([^/]+)/picture")


def _wrote(invite_id: str) -> None:
  with SessionLocal() as db:
    row = db.get(models.ReceivedChatInvite, invite_id)
    if row is None:  # left meanwhile
      return
    row.last_wrote_at = now_naive_utc()
    db.commit()
  _changed()


@router.api_route("/{invite_id}/{key}/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def relay_chat_call(invite_id: str, key: str, path: str, request: Request, db: Session = Depends(get_db)):
  if not frame_relay.key_valid(RELAY_PURPOSE, invite_id, key):
    raise HTTPException(403, "Open this chat from your own Möbius again.")
  row = _received(db, invite_id, "accepted")
  host, sender, chat_id = row.from_host, row.from_handle, row.remote_chat_id
  from app.routes.remote_projects import _clean_path
  if _ODD_PATH.search(path):
    raise HTTPException(404, "Not found.")
  suffix = _clean_path(path)
  if not relay_allowed(request.method, suffix, chat_id) or _carries_own_token(request):
    raise HTTPException(403, "Only the chat's owner can do this.")
  owner_id = db.query(models.Owner.id).scalar()
  # A reply can stream for many minutes; hold no database connection.
  db.close()
  if picture := _PICTURE.fullmatch(suffix):
    # Whose picture it is, this Möbius finds out itself, so nobody's address
    # book goes through the host, and it works with a host too old to answer.
    return await people_pictures.picture_response(owner_id, picture[1])
  declared = request.headers.get("content-length", "")
  if declared.isdigit() and int(declared) > MAX_REQUEST_BYTES:
    raise HTTPException(413, "That is too large to send.")
  body = await request.body()
  if len(body) > MAX_REQUEST_BYTES:
    raise HTTPException(413, "That is too large to send.")
  answer = await frame_relay.forward(
    request, host=host, suffix=suffix, body=body,
    unreachable=HTTPException(502, f"Couldn't reach {sender}'s Möbius. Try again soon."),
    what=f"shared chat {invite_id}", stream=federation_transport.federation_stream,
    max_bytes=MAX_ANSWER_BYTES, stream_seconds=STREAM_SECONDS, attachments=True,
  )
  if request.method == "POST" and answer.status_code < 300 and _WRITES.fullmatch(suffix):
    # The message is already in the chat: a failed note of when never fails it.
    try:
      await settled.run_settled(_wrote, invite_id)
    except Exception as exc:
      log.warning("noting a write in shared chat %s failed: %s", invite_id, exc)
  return answer
