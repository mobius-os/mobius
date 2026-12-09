"""A project member's own assistant chats (``project_guest_chats``).

A member lists, starts, shares and deletes their chats here, and opens one
(theirs, or one someone else shared) in the ordinary embedded chat:
``embed-capability`` mints the same one-time grant an app mints for its
chats (``routes/chat_embed``), naming the member instead of an app. The
author's session may do what an app's embedded chat may; a reader's only
reads. An author who joined by @handle pays for their chat, so their session
may also read its usage, condense it and switch its provider
(``chat_embed.OWN_SUBSCRIPTION_OPERATIONS``). Everything else a chat does goes
through the ordinary chat routes under that session.

A link guest's chats run on this Möbius's subscription. A member who joined
by @handle pays with their own: their runs' model requests go through their
own Möbius (``agent_relay``), so their chats open only once it has
registered as their relay.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app import agent_relay, models, project_guest_chats, providers
from app.database import get_db
from app.deps import ProjectPrincipal, get_project_principal, reject_cross_site
from app.routes.chat_embed import EmbedInstanceBody, mint_grant
from app.timeutil import now_naive_utc

router = APIRouter(prefix="/api/projects", tags=["project-guest-chats"])


class ShareBody(BaseModel):
  shared: bool


class StartBody(BaseModel):
  """A member who pays with their own subscription starts on their own
  Möbius's model choice; anyone else on this Möbius's."""
  provider: str | None = None
  model: str | None = None


def _member(db: Session, project_id: str, principal: ProjectPrincipal) -> tuple[models.Project, models.ProjectMember]:
  from app.routes.projects import _project_for
  project = _project_for(db, project_id, principal, "viewer")
  member = db.get(models.ProjectMember, principal.member_id) if principal.member_id else None
  if member is None:
    raise HTTPException(403, "Only a project member has chats here.")
  try:
    agent_relay.guest_relay(member)
  except agent_relay.RelayNotConnected as exc:
    raise HTTPException(403, str(exc)) from exc
  return project, member


def _own_chat(db: Session, chat_id: str, member: models.ProjectMember) -> None:
  if project_guest_chats.readable_by(db, chat_id, member) != "author":
    raise HTTPException(404, "Chat not found.")


def _view(chat: models.Chat, row: models.ProjectGuestChat, author: models.ProjectMember, member: models.ProjectMember) -> dict:
  return {
    "id": chat.id,
    "title": chat.title or "New chat",
    "mine": author.id == member.id,
    "author": author.display_name,
    "shared": row.shared_at is not None,
  }


@router.get("/{project_id}/guest-chats")
def list_guest_chats(
  project_id: str,
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  """The member's own chats and those others shared, most recent first."""
  _project, member = _member(db, project_id, principal)
  return [_view(chat, row, author, member) for chat, row, author in project_guest_chats.visible_to(db, member)]


@router.post("/{project_id}/guest-chats", status_code=201, dependencies=[Depends(reject_cross_site)])
def start_guest_chat(
  project_id: str,
  body: StartBody | None = None,
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  """A new chat, or the member's newest one they never wrote in: pressing New
  twice opens one blank chat, not two."""
  project, member = _member(db, project_id, principal)
  if not project_guest_chats.may_write(member):
    raise HTTPException(403, "A viewer can read shared chats but not start one.")
  choice = None
  if member.handle and body is not None and body.provider and body.model:
    if body.provider not in providers.PROVIDERS or not body.model.strip():
      raise HTTPException(422, "Unknown provider or model.")
    choice = (body.provider, {"model": body.model.strip()})
  for chat, row, author in project_guest_chats.visible_to(db, member):
    if author.id == member.id and not chat.has_messages:
      return _view(chat, row, author, member)
  chat = project_guest_chats.create(db, project, member, choice=choice)
  db.commit()
  return _view(chat, project_guest_chats.row(db, chat.id), member, member)


@router.patch("/{project_id}/guest-chats/{chat_id}", dependencies=[Depends(reject_cross_site)])
def share_guest_chat(
  project_id: str,
  chat_id: str,
  body: ShareBody,
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  """Share the member's chat with the project, or stop sharing it."""
  _project, member = _member(db, project_id, principal)
  _own_chat(db, chat_id, member)
  project_guest_chats.set_shared(db, chat_id, body.shared)
  db.commit()
  return _view(db.get(models.Chat, chat_id), project_guest_chats.row(db, chat_id), member, member)


@router.delete("/{project_id}/guest-chats/{chat_id}", status_code=204, dependencies=[Depends(reject_cross_site)])
async def delete_guest_chat(
  project_id: str,
  chat_id: str,
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  """Delete the member's chat as any chat is deleted (the owner, who never
  saw it, gets no recovery notice)."""
  from app.routes.chats import soft_delete_chat
  _project, member = _member(db, project_id, principal)
  _own_chat(db, chat_id, member)
  await soft_delete_chat(chat_id, principal.owner, db)
  return Response(status_code=204)


@router.post("/{project_id}/guest-chats/{chat_id}/embed-capability", dependencies=[Depends(reject_cross_site)])
def mint_guest_chat_capability(
  project_id: str,
  chat_id: str,
  body: EmbedInstanceBody,
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  """A one-use grant to open one chat in an embedded chat frame: as its
  author, or read-only when someone else shared it (or the member may no
  longer edit the project)."""
  _project, member = _member(db, project_id, principal)
  standing = project_guest_chats.readable_by(db, chat_id, member)
  if standing is None:
    raise HTTPException(404, "Chat not found.")
  writes = standing == "author" and project_guest_chats.may_write(member)
  return mint_grant(
    db, chat_id=chat_id, instance_id=body.instance_id,
    owner_epoch=principal.owner.token_epoch,
    role="participant" if writes else "reader", project_member_id=member.id,
  )


@router.delete(
  "/{project_id}/guest-chats/{chat_id}/embed-sessions/{instance_id}",
  dependencies=[Depends(reject_cross_site)],
)
def revoke_guest_chat_sessions(
  project_id: str,
  chat_id: str,
  instance_id: str,
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  """Close the member's embedded chat frame for good."""
  _project, member = _member(db, project_id, principal)
  count = db.query(models.ChatEmbedGrant).filter(
    models.ChatEmbedGrant.project_member_id == member.id,
    models.ChatEmbedGrant.chat_id == chat_id,
    models.ChatEmbedGrant.instance_id == instance_id,
    models.ChatEmbedGrant.revoked_at.is_(None),
  ).update({models.ChatEmbedGrant.revoked_at: now_naive_utc()}, synchronize_session=False)
  db.commit()
  return {"revoked": count}
