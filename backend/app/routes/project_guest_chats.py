"""A project member's own assistant chats (``project_guest_chats``).

A member lists, starts, shares and deletes their chats here, and opens one
(theirs, or one someone else shared) in the ordinary embedded chat:
``embed-capability`` mints the same one-time grant an app mints for its
chats (``routes/chat_embed``), naming the member instead of an app. The
author's session may do what an app's embedded chat may; a reader's only
reads. An author who joined by @handle pays for their chat, so their session
may also read its usage, condense it and switch its provider
(``chat_embed.OWN_SUBSCRIPTION_OPERATIONS``); one invited by link condenses
and switches too, among the owner's models, but never sees the owner's spend
(``chat_embed.LINK_MEMBER_OPERATIONS``). Everything else a chat does goes
through the ordinary chat routes under that session.

A link guest's chats run on this Möbius's subscription. A member who joined
by @handle pays with their own: their runs' model requests go through their
own Möbius (``agent_relay``), so their chats open only once it has
registered as their relay.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import agent_relay, agent_workspaces, models, project_feed, project_guest_chats, providers
from app.database import get_db
from app.deps import ProjectPrincipal, get_current_owner, get_project_principal, reject_cross_site
from app.routes.chat_embed import EmbedInstanceBody, mint_grant
from app.timeutil import now_naive_utc

router = APIRouter(prefix="/api/projects", tags=["project-guest-chats"])


class ChangeBody(BaseModel):
  """Share or stop sharing, and rename: either or both."""
  shared: bool | None = None
  title: str | None = Field(default=None, min_length=1, max_length=256)


class StartBody(BaseModel):
  """A member who pays with their own subscription starts on their own
  Möbius's model choice; anyone else on this Möbius's."""
  provider: str | None = None
  model: str | None = None
  # The member's page names a new chat itself, as in POST /api/chats: New chat
  # opens its tab under this id before the request answers, and a repeat of the
  # request returns the same chat.
  id: uuid.UUID | None = None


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
    # An untouched blank stays off the member's list, as in the Möbius
    # sidebar; New chat reopens it once its tab is closed, unless its author
    # kept it by naming it.
    "has_messages": bool(chat.has_messages),
    "title_locked": bool(chat.title_locked),
  }


def _owner_view(chat: models.Chat, owner_name: str) -> dict:
  """One of the owner's chats she shared: read-only to every member."""
  return {
    "id": chat.id,
    "title": chat.title or "New chat",
    "mine": False,
    "author": owner_name,
    "shared": True,
    "has_messages": bool(chat.has_messages),
  }


def _recency(chat: models.Chat) -> tuple:
  return (chat.activity_at or chat.updated_at or chat.created_at, chat.updated_at or chat.created_at, chat.id)


def _own_choice(provider: str, model: str) -> tuple[str, dict]:
  """A @handle member's own provider and model for a new chat. The chat runs
  confined in the project's room, which takes Claude, Codex and Möbius models
  only, so anything else is refused up front, never swapped for this
  Möbius's choice, which the member's subscription may not cover."""
  from app.agent_roles import ROOM_PROVIDERS
  if (
    provider not in ROOM_PROVIDERS
    or not model
    or providers._model_belongs_to_other_provider(model, provider)
  ):
    raise HTTPException(
      422,
      "Chats in a shared project run on Claude, Codex or Möbius models. "
      "Choose one in your own model settings, then start the chat again.",
    )
  return provider, {"model": model}


@router.get("/{project_id}/guest-chats")
def list_guest_chats(
  project_id: str,
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  """The member's own chats and those others shared (members' and the
  owner's), most recent first."""
  project, member = _member(db, project_id, principal)
  rows = [(chat, _view(chat, row, author, member)) for chat, row, author in project_guest_chats.visible_to(db, member)]
  owner = db.query(models.Owner).first()
  owner_name = (owner.username if owner else "") or "Owner"
  rows += [(chat, _owner_view(chat, owner_name)) for chat in project_guest_chats.owner_shared_in(db, str(project.id))]
  rows.sort(key=lambda pair: _recency(pair[0]), reverse=True)
  return [view for _chat, view in rows]


def _named(db: Session, chat_id: str, member: models.ProjectMember) -> models.Chat | None:
  """The member's own chat of that id; None while nobody has one."""
  chat = db.get(models.Chat, chat_id)
  if chat is not None and project_guest_chats.readable_by(db, chat_id, member) != "author":
    raise HTTPException(409, "Chat identity is already in use.")
  return chat


@router.post("/{project_id}/guest-chats", status_code=201, dependencies=[Depends(reject_cross_site)])
def start_guest_chat(
  project_id: str,
  body: StartBody | None = None,
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  """The chat named by ``id``, created unless it is already the member's.
  Without an ``id`` (the chat a project opens on), the member's newest one they
  never wrote in, or a new one: opening a project again adds no blank."""
  project, member = _member(db, project_id, principal)
  if not project_guest_chats.may_write(member):
    raise HTTPException(403, "A viewer can read shared chats but not start one.")
  choice = None
  if member.handle and body is not None and body.provider and body.model:
    choice = _own_choice(body.provider, body.model.strip())
  chat_id = str(body.id) if body is not None and body.id else None
  if chat_id is None:
    chat = next((
      chat for chat, _row, author in project_guest_chats.visible_to(db, member)
      if author.id == member.id and not chat.has_messages
    ), None)
  else:
    chat = _named(db, chat_id, member)
  if chat is None:
    try:
      chat = project_guest_chats.create(db, project, member, choice=choice, chat_id=chat_id)
      db.commit()
    except IntegrityError:
      db.rollback()
      # The same request, sent again before the first had answered, got there first.
      chat = _named(db, chat_id, member) if chat_id else None
      if chat is None:
        raise
  elif not chat.has_messages and choice is not None and not project_guest_chats.on_choice(chat, choice):
    # The member may have changed their own model since; the blank chat
    # follows, so it starts where a new one would.
    project_guest_chats.adopt_choice(chat, choice)
    db.commit()
  return _view(chat, project_guest_chats.row(db, chat.id), member, member)


@router.patch("/{project_id}/guest-chats/{chat_id}", dependencies=[Depends(reject_cross_site)])
def change_guest_chat(
  project_id: str,
  chat_id: str,
  body: ChangeBody,
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  """Share the member's chat with the project or stop sharing it, and rename
  it."""
  project, member = _member(db, project_id, principal)
  _own_chat(db, chat_id, member)
  if body.shared is not None:
    project_guest_chats.set_shared(db, chat_id, body.shared)
  title = (body.title or "").strip()
  if title:
    chat = db.get(models.Chat, chat_id)
    chat.title = title
    # A name the author chose stays: the agent no longer retitles it.
    chat.title_locked = True
  db.commit()
  # Everyone else's list gains or loses it.
  project_feed.touch(str(project.id), "chats")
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
  # soft_delete_chat tells everyone who saw it, the project's members too.
  await soft_delete_chat(chat_id, principal.owner, db)
  await agent_workspaces.discard([chat_id])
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


# The owner's side: chats her members shared with the project, which she reads
# (never writes in) in the same embedded chat, through a grant naming neither
# an app nor a member (``deps.chat_embed_owner_reader``). Their private chats
# stay invisible to her and her agents.

def _owner_project(db: Session, project_id: str) -> models.Project:
  project = db.query(models.Project).filter(
    models.Project.id == project_id, models.Project.deleted_at.is_(None),
  ).first()
  if project is None:
    raise HTTPException(404, "Project not found.")
  return project


def _shared_member_chat(db: Session, project: models.Project, chat_id: str) -> models.Chat:
  found = project_guest_chats.row(db, chat_id)
  chat = db.get(models.Chat, chat_id)
  if (
    found is None or found.shared_at is None or chat is None
    or chat.deleted_at is not None or chat.project_id != project.id
  ):
    raise HTTPException(404, "Chat not found.")
  return chat


@router.get("/{project_id}/member-chats")
def list_member_shared_chats(
  project_id: str,
  _: models.Owner = Depends(get_current_owner),
  db: Session = Depends(get_db),
):
  """The chats the project's members shared with it, most recent first."""
  project = _owner_project(db, project_id)
  return [{
    "id": chat.id,
    "title": chat.title or "New chat",
    "mine": False,
    "author": author.display_name,
    "shared": True,
    "activity_at": chat.activity_at,
  } for chat, author in project_guest_chats.shared_by_members(db, str(project.id))]


@router.post("/{project_id}/member-chats/{chat_id}/embed-capability", dependencies=[Depends(reject_cross_site)])
def mint_member_chat_capability(
  project_id: str,
  chat_id: str,
  body: EmbedInstanceBody,
  owner: models.Owner = Depends(get_current_owner),
  db: Session = Depends(get_db),
):
  """A one-use grant for the owner to read one shared member chat."""
  project = _owner_project(db, project_id)
  _shared_member_chat(db, project, chat_id)
  return mint_grant(
    db, chat_id=chat_id, instance_id=body.instance_id,
    owner_epoch=owner.token_epoch, role="reader",
  )


@router.delete(
  "/{project_id}/member-chats/{chat_id}/embed-sessions/{instance_id}",
  dependencies=[Depends(reject_cross_site)],
)
def revoke_member_chat_sessions(
  project_id: str,
  chat_id: str,
  instance_id: str,
  _: models.Owner = Depends(get_current_owner),
  db: Session = Depends(get_db),
):
  """Close the owner's reader frame for good."""
  _owner_project(db, project_id)
  count = db.query(models.ChatEmbedGrant).filter(
    models.ChatEmbedGrant.app_id.is_(None),
    models.ChatEmbedGrant.project_member_id.is_(None),
    models.ChatEmbedGrant.chat_id == chat_id,
    models.ChatEmbedGrant.instance_id == instance_id,
    models.ChatEmbedGrant.revoked_at.is_(None),
  ).update({models.ChatEmbedGrant.revoked_at: now_naive_utc()}, synchronize_session=False)
  db.commit()
  return {"revoked": count}
