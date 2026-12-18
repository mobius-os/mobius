"""File the chats that work on an app under that app's Project.

A Project owns an installed app's source in one of two ways: it was imported
as the app's linked source (``imported_from`` with ``management: "linked"``),
or a builder that generates the app (Game Studio publishing a game) names it
in the app's mobius.json as ``"source_project"``. Chats that update such an
app belong with the Project, so:

- the first time a chat updates the app, it is filed under the Project
  (``file_chat``); later updates leave it alone, so a chat the owner took out
  of the Project stays out;
- when a Project is made from an app, the chats that already updated the app
  are filed under it (``file_app_chats``).

Only chats the owner sees in her chat list are filed. A delegated helper's
update files the chat that started it (its root parent), and an app's own
hidden panel chats are left alone, so the Project lists only her chats.

A chat already in a Project is never moved and deleted chats are skipped. The
owner takes a chat back out from the Project's chat list; since only a first
update files a chat, it stays out. An app claimed by more than one live
Project is left for the owner to file. A confined Project is skipped too: its
chats run in an agent room, and a chat that was working on the app unconfined
must not change what its agent can do mid-conversation.
"""

from __future__ import annotations

import json
from pathlib import Path

from sqlalchemy.orm import Session

from app import models, project_agent_access, project_knowledge
from app.chat_visibility import visible_in_owner_drawer
from app.config import get_settings
from app.project_templates import linked_app_id

# Helpers nest only a few levels; the bound also stops a corrupt cycle.
_MAX_HELPER_DEPTH = 16


def declared_source_project_id(app: models.App) -> str | None:
  """The Project a builder recorded as this app's real source, if any."""
  locator = Path(app.source_dir) / "mobius.json"
  if locator.is_symlink() or not locator.is_file():
    return None
  try:
    manifest = json.loads(locator.read_text(encoding="utf-8"))
  except (OSError, UnicodeError, json.JSONDecodeError):
    return None
  project_id = manifest.get("source_project") if isinstance(manifest, dict) else None
  return project_id if isinstance(project_id, str) and project_id else None


def project_for_app(db: Session, app: models.App) -> models.Project | None:
  """The one live Project that owns this app's source, unless it is confined."""
  declared = declared_source_project_id(app)
  owners = [
    project for project in db.query(models.Project).filter(
      models.Project.deleted_at.is_(None),
    ).all()
    if project.id == declared
    or linked_app_id(project.template_snapshot_json or {}) == str(app.id)
  ]
  if len(owners) != 1 or project_agent_access.is_confined(db, owners[0]):
    return None
  return owners[0]


def _root_chat_id(db: Session, chat_id: str) -> str:
  """The chat that started ``chat_id``'s helper chain, or ``chat_id`` itself."""
  seen: set[str] = set()
  while chat_id not in seen and len(seen) < _MAX_HELPER_DEPTH:
    seen.add(chat_id)
    parent = db.query(models.Delegation.parent_chat_id).filter(
      models.Delegation.child_chat_id == chat_id,
    ).scalar()
    if parent is None:
      break
    chat_id = str(parent)
  return chat_id


def _owner_chat(db: Session, chat_id: str) -> models.Chat | None:
  """The owner's chat behind ``chat_id``: a helper's root parent, or the chat
  itself; None unless she sees it in her chat list."""
  chat = db.get(models.Chat, _root_chat_id(db, chat_id))
  if chat is None or not visible_in_owner_drawer(chat):
    return None
  return chat


def _file(db: Session, chat: models.Chat | None, project: models.Project) -> bool:
  if chat is None or chat.deleted_at is not None or chat.project_id is not None:
    return False
  chat.project_id = project.id
  project_knowledge.forget_history_of_filed_chat(
    db, Path(get_settings().data_dir), project, chat,
  )
  return True


def file_chat(db: Session, chat_id: str, app: models.App) -> str | None:
  """File the owner chat behind ``chat_id``'s first update of ``app`` under
  the app's Project; the Project id if it was filed.

  First means no earlier update of the app by that owner chat or any of its
  helpers, so a chat the owner took out stays out whichever helper updates
  the app next. Runs inside the caller's transaction; the caller commits.
  """
  project = project_for_app(db, app)
  if project is None:
    return None
  chat = _owner_chat(db, str(chat_id))
  if chat is None:
    return None
  earlier = db.query(models.ChatAppArtifact.chat_id).filter(
    models.ChatAppArtifact.app_id == app.id,
    models.ChatAppArtifact.chat_id != str(chat_id),
  ).all()
  if any(_root_chat_id(db, str(other)) == chat.id for (other,) in earlier):
    return None
  if not _file(db, chat, project):
    return None
  return str(project.id)


def file_app_chats(db: Session, project: models.Project, app: models.App) -> list[str]:
  """File every unfiled owner chat that updated ``app`` (directly or through
  its helpers) under ``project``, the Project just made from it. Runs inside
  the caller's transaction; the filed chat ids."""
  owner = project_for_app(db, app)
  if owner is None or owner.id != project.id:
    return []
  touches = db.query(models.ChatAppArtifact.chat_id).filter(
    models.ChatAppArtifact.app_id == app.id,
  ).all()
  filed: list[str] = []
  for (chat_id,) in touches:
    chat = _owner_chat(db, str(chat_id))
    if _file(db, chat, project):
      filed.append(str(chat.id))
  return filed
