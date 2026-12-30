"""A project member's own assistant chats.

A member's chat is an ordinary ``chats`` row of the project. Like every chat
of a shared project it runs in the project's agent room, over its own copy
of the files (``project_agent_access``, ``agent_workspaces``), on the
owner's models; ``models.ProjectGuestChat`` says whose it is:

- the member opens it in the ordinary embedded chat, through a chat embed
  grant that names them (``routes/project_guest_chats``); to everyone else,
  the owner and her agents included, it does not exist until shared
  (``resource_access.get_active_chat_or_404``, ``exclude``, and
  ``owner_event`` for the owner's live event stream);
- its agent edits the project, credited to them (``member_of``), so only a
  member who may edit writes in it (``may_write``), and its turns run only
  while they still may and the project stays confined (``chat.py``);
- it is private to the member until they share it; then everyone in the
  project may read it, and only its author writes in it (``readable_by``).

The owner may share one of her own project chats the same way
(``models.ProjectSharedChat``): members then read it, and only she writes in
it. She reads the chats members shared (``shared_by_members``), never their
private ones, through a read-only embedded chat of her own.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import chat_writer, models, providers
from app.chat_visibility import coerce_agent_settings
from app.config import get_settings
from app.timeutil import now_naive_utc

WRITING_ROLES = frozenset({"editor", "maintainer"})


def row(db: Session, chat_id: str) -> models.ProjectGuestChat | None:
  return db.get(models.ProjectGuestChat, chat_id)


def is_member_chat(chat_id: str) -> bool:
  """For callers without a session: whether the chat is a member's own."""
  from app.database import SessionLocal
  with SessionLocal() as db:
    return row(db, chat_id) is not None


# System-event keys that name one chat, and keys that list several.
_EVENT_CHAT_KEYS = ("chatId", "chat_id", "senderChatId")
_EVENT_CHAT_LIST_KEYS = ("chatIds", "recipientChatIds")


def event_chat_ids(event: dict) -> set[str]:
  """Every chat id a system event names."""
  ids = {str(event[key]) for key in _EVENT_CHAT_KEYS if event.get(key)}
  for key in _EVENT_CHAT_LIST_KEYS:
    if isinstance(event.get(key), list):
      ids.update(str(i) for i in event[key])
  return ids


def member_chat_ids(chat_ids: set[str]) -> set[str]:
  """Which of these chats are members' own, in one query (no session needed)."""
  from app.database import SessionLocal
  with SessionLocal() as db:
    return set(db.scalars(select(models.ProjectGuestChat.chat_id).where(
      models.ProjectGuestChat.chat_id.in_(chat_ids),
    )))


def owner_event(event: dict, is_member) -> dict | None:
  """The system event as the owner's stream may see it: an event about a
  member's chat is dropped, and member chats are left out of a list of chats.
  ``is_member(chat_id)`` answers for one chat id."""
  for key in _EVENT_CHAT_KEYS:
    chat_id = event.get(key)
    if chat_id and is_member(str(chat_id)):
      return None
  for key in _EVENT_CHAT_LIST_KEYS:
    ids = event.get(key)
    if isinstance(ids, list) and any(is_member(str(i)) for i in ids):
      event = {**event, key: [i for i in ids if not is_member(str(i))]}
  return event


def member_of(db: Session, chat_id: str) -> models.ProjectMember | None:
  """The member whose chat this is, or None for anyone else's chat."""
  found = row(db, chat_id)
  return db.get(models.ProjectMember, found.member_id) if found is not None else None


def pays_own_way(db: Session, chat_id: str) -> bool:
  """Whether this chat is the own chat of a member who joined by @handle,
  whose runs their own subscription carries (``agent_relay``)."""
  member = member_of(db, chat_id)
  return member is not None and bool(member.handle)


def may_write(member: models.ProjectMember) -> bool:
  """Whether the member may write in their own chats: its agent edits the
  project, so only a member who may edit it."""
  return member.revoked_at is None and member.role in WRITING_ROLES


def turn_author(db: Session, chat_id: str, *, confined: bool) -> tuple[bool, models.ProjectMember | None]:
  """Whether a turn of this chat may start, and the member it belongs to. A
  member's chat runs only while they may still edit the project and the
  project keeps its agents confined: never for someone no longer in it, and
  never as the owner's own full-access agent (a project trusted again)."""
  if row(db, chat_id) is None:
    return True, None
  member = member_of(db, chat_id)
  return confined and member is not None and may_write(member), member


def exclude(query):
  """Leave members' chats out of a query over ``models.Chat``."""
  return query.filter(~models.Chat.id.in_(select(models.ProjectGuestChat.chat_id)))


def readable_by(db: Session, chat_id: str, member: models.ProjectMember) -> str | None:
  """``"author"`` for the member's own live chat, ``"reader"`` for one shared
  in their project (another member's, or the owner's), None otherwise."""
  found = row(db, chat_id)
  chat = db.get(models.Chat, chat_id)
  if chat is None or chat.deleted_at is not None or chat.project_id != member.project_id:
    return None
  if found is None:
    return "reader" if owner_shared(db, chat_id) else None
  if found.member_id == member.id:
    return "author"
  return "reader" if found.shared_at is not None else None


def visible_to(db: Session, member: models.ProjectMember) -> list[tuple[models.Chat, models.ProjectGuestChat, models.ProjectMember]]:
  """The member's own chats and those others shared, most recent first."""
  return db.query(models.Chat, models.ProjectGuestChat, models.ProjectMember).join(
    models.ProjectGuestChat, models.ProjectGuestChat.chat_id == models.Chat.id,
  ).join(
    models.ProjectMember, models.ProjectMember.id == models.ProjectGuestChat.member_id,
  ).filter(
    models.Chat.project_id == member.project_id,
    models.Chat.deleted_at.is_(None),
    (models.ProjectGuestChat.member_id == member.id) | models.ProjectGuestChat.shared_at.isnot(None),
  ).order_by(
    models.Chat.activity_at.desc(), models.Chat.updated_at.desc(), models.Chat.id.desc(),
  ).all()


def owner_shared(db: Session, chat_id: str) -> bool:
  """Whether this is one of the owner's chats she shared with the project."""
  return db.get(models.ProjectSharedChat, chat_id) is not None


def report_listed(db: Session, chat: models.Chat) -> None:
  """After a committed change to how ``chat`` is listed (its name, or whether
  it is there at all), tell the project's members if any of them sees it: a
  member's own chat, or one the owner shared."""
  if chat.project_id is None:
    return
  if row(db, chat.id) is None and not owner_shared(db, chat.id):
    return
  from app import project_feed
  project_feed.touch(str(chat.project_id), "chats")


def owner_shared_ids(db: Session, chat_ids) -> set[str]:
  """Which of these chats the owner shared with the project, in one query."""
  ids = [str(i) for i in chat_ids]
  if not ids:
    return set()
  return set(db.scalars(select(models.ProjectSharedChat.chat_id).where(
    models.ProjectSharedChat.chat_id.in_(ids),
  )))


def owner_shared_in(db: Session, project_id: str) -> list[models.Chat]:
  """The owner's live chats of the project that she shared, most recent first."""
  return db.query(models.Chat).join(
    models.ProjectSharedChat, models.ProjectSharedChat.chat_id == models.Chat.id,
  ).filter(
    models.Chat.project_id == project_id,
    models.Chat.deleted_at.is_(None),
  ).order_by(
    models.Chat.activity_at.desc(), models.Chat.updated_at.desc(), models.Chat.id.desc(),
  ).all()


def set_owner_shared(db: Session, chat_id: str, shared: bool) -> None:
  """Share one of the owner's project chats with its members, or stop. The
  caller commits."""
  found = db.get(models.ProjectSharedChat, chat_id)
  if shared and found is None:
    db.add(models.ProjectSharedChat(chat_id=chat_id))
  elif not shared and found is not None:
    db.delete(found)


def end_owner_sharing(db: Session, project_id: str) -> None:
  """Stop sharing every chat the owner shared with the project: each share was
  a decision about the people who were in it. The caller commits."""
  db.query(models.ProjectSharedChat).filter(models.ProjectSharedChat.chat_id.in_(
    select(models.Chat.id).where(models.Chat.project_id == project_id),
  )).delete(synchronize_session=False)


def shared_by_members(db: Session, project_id: str) -> list[tuple[models.Chat, models.ProjectMember]]:
  """Members' live chats they shared in the project, with whose, most recent
  first: what the owner may read."""
  return db.query(models.Chat, models.ProjectMember).join(
    models.ProjectGuestChat, models.ProjectGuestChat.chat_id == models.Chat.id,
  ).join(
    models.ProjectMember, models.ProjectMember.id == models.ProjectGuestChat.member_id,
  ).filter(
    models.Chat.project_id == project_id,
    models.Chat.deleted_at.is_(None),
    models.ProjectGuestChat.shared_at.isnot(None),
  ).order_by(
    models.Chat.activity_at.desc(), models.Chat.updated_at.desc(), models.Chat.id.desc(),
  ).all()


def chats_of(db: Session, member_id: str) -> list[models.ProjectGuestChat]:
  return db.query(models.ProjectGuestChat).filter(models.ProjectGuestChat.member_id == member_id).all()


def hand_over(db: Session, member_ids: set[str], member_id: str) -> None:
  """These memberships' chats become ``member_id``'s, another membership of
  the same person. The caller commits."""
  db.query(models.ProjectGuestChat).filter(models.ProjectGuestChat.member_id.in_(member_ids)).update(
    {models.ProjectGuestChat.member_id: member_id}, synchronize_session=False,
  )


def create(
  db: Session, project: models.Project, member: models.ProjectMember,
  *, choice: tuple[str, dict] | None = None, chat_id: str | None = None,
) -> models.Chat:
  """A new chat of the member in the project, on ``choice`` (provider and
  agent settings) or else the owner's current model choice, under ``chat_id``
  when the member's page named it. The caller commits."""
  if choice is not None:
    provider, agent_settings = choice
  else:
    owner = db.query(models.Owner).first()
    provider, agent_settings = providers.snapshot_owner_chat_choice(
      get_settings().data_dir, owner.provider if owner else None,
    )
  chat = chat_writer.create_chat(
    id=chat_id or str(uuid.uuid4()),
    title="New chat",
    messages=[],
    provider=provider,
    agent_settings_json={**(agent_settings or {}), "drawer_hidden": True},
    auto_resume_on_limit=False,
    # A turn a restart interrupted is the member's to resume, not Möbius's.
    auto_resume_on_restart=False,
    project_id=str(project.id),
  )
  db.add(chat)
  db.flush()
  db.add(models.ProjectGuestChat(chat_id=chat.id, member_id=str(member.id)))
  return chat


def on_choice(chat: models.Chat, choice: tuple[str, dict]) -> bool:
  """Whether ``chat`` already runs on ``choice``'s provider and model."""
  provider, agent_settings = choice
  return (
    (chat.provider or "claude") == provider
    and coerce_agent_settings(chat.agent_settings_json).get("model") == agent_settings.get("model")
  )


def adopt_choice(chat: models.Chat, choice: tuple[str, dict]) -> None:
  """Move a chat nobody has written in yet onto ``choice``, as if it had
  started there: it has no session, so nothing carries over. The caller
  commits."""
  provider, agent_settings = choice
  chat.provider = provider
  chat.session_id = None
  chat.agent_settings_json = {**agent_settings, "drawer_hidden": True}


def set_shared(db: Session, chat_id: str, shared: bool) -> None:
  found = row(db, chat_id)
  if found is not None:
    found.shared_at = (found.shared_at or now_naive_utc()) if shared else None
