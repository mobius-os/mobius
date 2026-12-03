"""File the chats that work on an app under the Project made from its source.

A Project imported from an installed app manages that app's source
(``imported_from`` with ``management: "linked"``). Chats that update the app
belong with the Project, so:

- the first time a chat updates the app, it is filed under the Project
  (``file_chat``); later updates leave it alone, so a chat the owner took out
  of the Project stays out;
- when a Project is made from an app, the chats that already updated the app
  are filed under it (``file_app_chats``).

A chat already in a Project is never moved and deleted chats are skipped. An
app claimed by more than one live Project is left for the owner to file. A
confined Project is skipped too: its chats run in an agent room, and a chat
that was working on the app unconfined must not change what its agent can do
mid-conversation.
"""

from __future__ import annotations

from sqlalchemy.orm import Session

from app import models, project_agent_access
from app.project_templates import linked_app_id


def project_for_app(db: Session, app: models.App) -> models.Project | None:
  """The one live Project made from this app's source, unless it is confined."""
  owners = [
    project for project in db.query(models.Project).filter(
      models.Project.deleted_at.is_(None),
    ).all()
    if linked_app_id(project.template_snapshot_json or {}) == str(app.id)
  ]
  if len(owners) != 1 or project_agent_access.is_confined(db, owners[0]):
    return None
  return owners[0]


def _file(chat: models.Chat | None, project: models.Project) -> bool:
  if chat is None or chat.deleted_at is not None or chat.project_id is not None:
    return False
  chat.project_id = project.id
  return True


def file_chat(db: Session, chat_id: str, app: models.App) -> str | None:
  """File one chat under its app's Project; the Project id if it was filed.

  Runs inside the caller's transaction; the caller commits.
  """
  project = project_for_app(db, app)
  if project is None or not _file(db.get(models.Chat, str(chat_id)), project):
    return None
  return str(project.id)


def file_app_chats(db: Session, project: models.Project, app: models.App) -> list[str]:
  """File every unfiled chat that updated ``app`` under ``project``, the
  Project just made from it. Runs inside the caller's transaction; the
  filed chat ids."""
  owner = project_for_app(db, app)
  if owner is None or owner.id != project.id:
    return []
  touches = db.query(models.ChatAppArtifact.chat_id).filter(
    models.ChatAppArtifact.app_id == app.id,
  ).all()
  return [
    chat_id for (chat_id,) in touches
    if _file(db.get(models.Chat, chat_id), project)
  ]
