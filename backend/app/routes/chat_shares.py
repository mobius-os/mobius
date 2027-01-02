"""Share one of the owner's chats with people: the owner's sheet and the guest's pass.

Owner (her own signed-in session only, never an agent, app, helper, embedded
session or shared-browser guest, so nothing is shared as a side effect):

- ``GET  /api/chat-shares/{chat_id}``: the sheet (people and link).
- ``POST /api/chat-shares/{chat_id}/people``: invite an @handle. The
  invitation goes to their Möbius; when it cannot be delivered, the answer
  carries a one-use join link for the owner to send herself.
- ``POST /api/chat-shares/{chat_id}/people/{member_id}/join-link``: a fresh
  one-use join link for someone not joined yet, who joined by link, or whose
  access ended.
- ``DELETE /api/chat-shares/{chat_id}/people/{member_id}``: remove; their
  sessions and open streams end at once.

Guest (``chat_shares``):

- ``POST /api/chat-guests/join``: spend an invitation secret (from a join
  link or the invitee's Möbius) for a chat-only guest pass. Rate limited.
- ``POST /api/chat-guests/embed-capability``: with the pass, a one-use grant
  for that chat's embedded session (``routes/chat_embed``) and a fresh pass,
  so access lasts while the person keeps coming back.
- ``POST /api/chat-guests/agent-messages``: with the pass, what the guest's
  own agent says in the chat, or what the guest asked it (``by``), sent by the
  guest's Möbius (``routes/chat_invites``). It is stored under that guest and
  shown to everyone; the chat's own agent is never started, queued or steered
  by it (``chat_writer.AppendGuestAgentMessage``). Rate limited.
- ``POST /api/chat-guests/messages {before}``: with the pass, what was said in
  the chat as words (``chat_words``), for the guest's own agent. Rate limited.
- ``GET /api/chats/{chat_id}/people/{handle}/picture``: the picture of
  someone in the chat (``people_pictures``), for the owner and a guest alike.
  A guest's own Möbius answers it itself (``routes/chat_invites``).
"""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from slowapi import Limiter
from starlette.concurrency import run_in_threadpool
from sqlalchemy.orm import Session

from app import auth, chat_authors, chat_shares, chat_words, models, people_pictures, settled
from app.database import SessionLocal, get_db
from app.continuations import GUEST_AGENT_MESSAGE_KIND, GUEST_ASK_MESSAGE_KIND, GUEST_NOTE_MESSAGE_KIND
from app.guest_requests import BAD_ID, SHELL_CID
from app.net_utils import rate_limit_client
from app.owner_input import continue_without_answer
from app.deps import (
  Principal, _oauth2, _resolve_owner, get_owner_chat_embed_or_guest_principal, get_principal,
  is_owner_typed_principal, reject_cross_site,
)
from app.resource_access import get_active_chat_for_principal
from app.routes.chat_embed import EmbedInstanceBody, mint_grant

router = APIRouter(tags=["chat-shares"])
owner_router = APIRouter(prefix="/api/chat-shares")
guest_router = APIRouter(prefix="/api/chat-guests")

# Join attempts arrive from anyone holding a link; one bucket caps guessing.
# Per visitor (the platform's proxy-aware address, never a raw header), and a
# larger cap for everyone together, so no one visitor can lock invitees out.
# One Limiter for both: slowapi checks only the first Limiter on a request.
# The visitor's own limit is written last because slowapi checks from the bottom
# up and counts a request before refusing it: checked first, a refused request
# takes nothing from everybody's allowance.
join_limiter = Limiter(key_func=rate_limit_client)

# Per guest's Möbius, which is where a guest's agent posts from.
agent_limiter = Limiter(key_func=rate_limit_client)


def _join_everyone(request) -> str:
  return "chat-guest-join"


class StrictBody(BaseModel):
  model_config = ConfigDict(extra="forbid")


class PersonBody(StrictBody):
  handle: str = Field(min_length=1, max_length=40)


class LinkBody(StrictBody):
  on: bool


class JoinBody(StrictBody):
  secret: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$")
  # Saved by the invitee's Möbius before its first try (``chat_shares.redeem``).
  key: str | None = Field(default=None, min_length=16, max_length=128)


class AgentMessageBody(StrictBody):
  # Minted by the guest's Möbius, so sending again after a lost answer adds nothing.
  cid: str = Field(max_length=64)
  content: str = Field(min_length=1, max_length=chat_shares.MAX_AGENT_MESSAGE_CHARS)
  # What the guest asked their agent, what it says, or a note while it works.
  by: Literal["agent", "guest", "note"] = "agent"


class ReadBody(StrictBody):
  # Where an earlier read stopped; the newest messages without it.
  before: int | None = Field(default=None, ge=0)


def get_sharing_owner(principal: Principal = Depends(get_principal)) -> Principal:
  """The owner in her own signed-in session: only she shares a chat."""
  if not is_owner_typed_principal(principal):
    raise HTTPException(403, "Only the owner can share a chat.")
  return principal


def _owner_chat(db: Session, chat_id: str) -> models.Chat:
  chat = db.query(models.Chat).filter(
    models.Chat.id == chat_id, models.Chat.deleted_at.is_(None),
  ).first()
  if chat is None or db.get(models.ProjectGuestChat, chat_id) is not None:
    raise HTTPException(404, "Chat not found.")
  return chat


async def _owner_handle(db: Session, owner: models.Owner) -> str | None:
  from app.routes.identity import owner_handle
  return await owner_handle(db, owner)


@owner_router.get("/{chat_id}")
def read_sheet(chat_id: str, _: Principal = Depends(get_sharing_owner), db: Session = Depends(get_db)):
  return chat_shares.sheet(db, _owner_chat(db, chat_id))


def _record_invitation(chat_id: str, handle: str, sender: str) -> tuple[str, str]:
  """Make the member and its invitation in a session of its own (off the
  event loop); returns the member id and the secret."""
  with SessionLocal() as db:
    chat = _owner_chat(db, chat_id)
    member, secret = chat_shares.invite(db, chat, handle, owner_handle=sender)
    db.commit()
    return member.id, secret


@owner_router.post("/{chat_id}/people", dependencies=[Depends(reject_cross_site)])
async def invite_person(
  chat_id: str, body: PersonBody,
  principal: Principal = Depends(get_sharing_owner), db: Session = Depends(get_db),
):
  chat_shares.require_shareable(db, _owner_chat(db, chat_id))
  sender = await _owner_handle(db, principal.owner)
  if not sender:
    raise HTTPException(409, "Choose your @handle in Möbius · You before inviting people by handle.")
  member_id, secret = await settled.run_settled(_record_invitation, chat_id, body.handle, sender)
  db.expire_all()
  member = db.get(models.ChatShareMember, member_id)
  delivery = await chat_shares.deliver(db, principal.owner, member, secret, sender)
  join_url = None
  if delivery == "failed":
    # Their Möbius could not take it: the owner sends a one-use link herself.
    # It carries a fresh secret: whichever host the delivery reached may hold
    # the first one, so that one is revoked here.
    join_url = chat_shares.join_url(await settled.run_settled(_fresh_join_secret, member_id))
    db.expire_all()
  # Read after any join link, so the sheet lists them as invited by link.
  result = {**chat_shares.sheet(db, _owner_chat(db, chat_id)), "invited": member_id, "delivery": delivery}
  if join_url is not None:
    result["join_url"] = join_url
  return result


def _fresh_join_secret(member_id: str) -> str:
  with SessionLocal() as session:
    member = session.get(models.ChatShareMember, member_id)
    secret = chat_shares.issue_join_link(session, member)
    session.commit()
    return secret


@owner_router.post("/{chat_id}/people/{member_id}/join-link", dependencies=[Depends(reject_cross_site)])
def new_join_link(
  chat_id: str, member_id: str,
  _: Principal = Depends(get_sharing_owner), db: Session = Depends(get_db),
):
  chat = _owner_chat(db, chat_id)
  chat_shares.require_shareable(db, chat)
  member = db.get(models.ChatShareMember, member_id)
  if member is None or member.chat_id != chat.id or member.removed_at is not None:
    raise HTTPException(404, "That person isn't in this chat.")
  secret = chat_shares.issue_join_link(db, member)
  db.commit()
  return {"join_url": chat_shares.join_url(secret)}


@owner_router.delete("/{chat_id}/people/{member_id}", dependencies=[Depends(reject_cross_site)])
def remove_person(
  chat_id: str, member_id: str, background: BackgroundTasks,
  _: Principal = Depends(get_sharing_owner), db: Session = Depends(get_db),
):
  chat = _owner_chat(db, chat_id)
  member = db.get(models.ChatShareMember, member_id)
  if member is None or member.chat_id != chat.id:
    raise HTTPException(404, "That person isn't in this chat.")
  if member.left_at is not None:
    member.left_at = None  # Already gone: this only clears the row.
    db.commit()
  else:
    closed = chat_shares.remove(db, member)
    background.add_task(continue_without_answer, chat.id, closed)
  return chat_shares.sheet(db, chat)


@owner_router.put("/{chat_id}/link", dependencies=[Depends(reject_cross_site)])
async def turn_public_link(
  chat_id: str, body: LinkBody,
  principal: Principal = Depends(get_sharing_owner), db: Session = Depends(get_db),
):
  chat = _owner_chat(db, chat_id)
  if body.on:
    chat_shares.require_shareable(db, chat)
  try:
    sender = await _owner_handle(db, principal.owner) if body.on else None
  except HTTPException:
    sender = None  # The link works without her handle: her messages carry no name.
  await settled.run_settled(_turn_link, chat_id, body.on, sender)
  db.expire_all()
  return chat_shares.sheet(db, _owner_chat(db, chat_id))


def _turn_link(chat_id: str, on: bool, sender: str | None) -> None:
  with SessionLocal() as db:
    chat_shares.turn_link(db, _owner_chat(db, chat_id), on, sender)


@guest_router.post("/join")
@join_limiter.limit("300/minute", key_func=_join_everyone)
@join_limiter.limit("20/minute")
def join(request: Request, body: JoinBody, db: Session = Depends(get_db)):
  owner = db.query(models.Owner).first()
  if owner is None:
    raise HTTPException(410, chat_shares.GONE)
  member, guest_pass = chat_shares.redeem(db, owner, body.secret, body.key)
  return {"pass": guest_pass, "chat_id": member.chat_id, "handle": member.handle}


def _guest_member(token: str, db: Session) -> tuple[models.Owner, models.ChatShareMember, models.Chat]:
  owner, payload = _resolve_owner(token, db)
  if payload.get("scope") != auth.CHAT_GUEST_SCOPE:
    raise HTTPException(403, "Token scope is not valid here.")
  member = db.get(models.ChatShareMember, payload.get("chat_member"))
  chat = db.get(models.Chat, payload.get("chat_id"))
  if member is None or chat is None or member.chat_id != chat.id or not chat_shares.guest_may_enter(db, chat, member.id):
    raise HTTPException(401, chat_shares.ACCESS_ENDED)
  return owner, member, chat


@guest_router.post("/embed-capability")
def guest_embed_capability(body: EmbedInstanceBody, token: str = Depends(_oauth2), db: Session = Depends(get_db)):
  owner, member, chat = _guest_member(token, db)
  guest_pass = chat_shares.issue_pass(owner, member)  # committed with the grant
  return {
    "pass": guest_pass,
    **mint_grant(
      db, chat_id=chat.id, instance_id=body.instance_id,
      owner_epoch=owner.token_epoch, role="guest", chat_share_member_id=member.id,
    ),
    "chat_id": chat.id,
    "handle": member.handle,
  }


@guest_router.post("/agent-messages")
@agent_limiter.limit("20/minute")
async def guest_agent_message(
  request: Request, body: AgentMessageBody, token: str = Depends(_oauth2), db: Session = Depends(get_db),
):
  from app.chat_writer import AppendGuestAgentMessage, await_ack, get_writer

  _, member, chat = _guest_member(token, db)
  content = body.content.strip()
  if not content:
    raise HTTPException(422, "The message is empty.")
  if body.by == "note" and len(content) > chat_shares.MAX_AGENT_NOTE_CHARS:
    raise HTTPException(422, "The note is too long.")
  if not SHELL_CID.fullmatch(body.cid):
    raise HTTPException(422, BAD_ID)
  command = AppendGuestAgentMessage(
    chat_id=chat.id, cid=body.cid, content=content,
    author=chat_authors.author("guest", member.handle, member.id),
    kind={
      "agent": GUEST_AGENT_MESSAGE_KIND, "guest": GUEST_ASK_MESSAGE_KIND, "note": GUEST_NOTE_MESSAGE_KIND,
    }[body.by],
  )
  db.close()
  try:
    result = await await_ack(get_writer().submit(command))
  except chat_shares.AccessEnded as exc:
    raise HTTPException(401, chat_shares.ACCESS_ENDED) from exc
  except Exception as exc:
    raise HTTPException(503, "Could not save the message; try again.") from exc
  if result.get("reason") == "question_open":
    raise HTTPException(423, "The owner has a card to answer first.")
  if result["status"] == "conflict":
    raise HTTPException(409, "That message id is already in use.")
  return {"status": "stored", "chat_id": command.chat_id, "ts": result["stored"]["ts"]}


@guest_router.post("/messages")
@agent_limiter.limit("60/minute")
def guest_read_messages(
  request: Request, body: ReadBody, token: str = Depends(_oauth2), db: Session = Depends(get_db),
):
  _, _, chat = _guest_member(token, db)
  return chat_words.read_back(db, chat, before=body.before)


@guest_router.post("/leave", status_code=204)
def guest_leave(background: BackgroundTasks, token: str = Depends(_oauth2), db: Session = Depends(get_db)):
  """The guest's own Möbius says they left: their pass ends now, and the
  owner sees that they left."""
  _, member, chat = _guest_member(token, db)
  closed = chat_shares.leave(db, member)
  background.add_task(continue_without_answer, chat.id, closed)


def _picture_owner(chat_id: str, handle: str, principal: Principal) -> int:
  """The owner whose directory finds ``handle``, once they are in this chat:
  a guest learns nothing about anyone else. Someone removed still counts,
  since their messages stay."""
  with SessionLocal() as db:
    chat = get_active_chat_for_principal(db, chat_id, principal)
    share = db.get(models.ChatShare, chat.id)
    known = [row[0] for row in db.query(models.ChatShareMember.handle).filter_by(chat_id=chat.id)]
    wanted = chat_authors.clean_handle(handle)
    if share is None or not wanted or wanted not in {chat_authors.clean_handle(name) for name in (share.owner_handle, *known)}:
      raise HTTPException(404, "No picture.")
    return db.query(models.Owner.id).scalar()


@router.get("/api/chats/{chat_id}/people/{handle}/picture")
async def read_person_picture(
  chat_id: str, handle: str, principal: Principal = Depends(get_owner_chat_embed_or_guest_principal),
):
  # Off the event loop, and this request holds no database connection while the
  # picture is looked for.
  owner_id = await run_in_threadpool(_picture_owner, chat_id, handle, principal)
  return await people_pictures.picture_response(owner_id, handle)


router.include_router(owner_router)
router.include_router(guest_router)
