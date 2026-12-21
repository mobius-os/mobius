"""What a project's past holds for someone: each file's changes and the
versions they kept, read-only.

Every save and delete keeps the version it replaced (``project_versions``)
and records a change row naming it (``ProjectChange.revision`` is what the
file became, ``base_revision`` what it was). This module lists those rows
for a file or a folder and hands back a version one of them names, so a
person or an agent can bring a deleted or earlier file back by writing it
again through the project's write path, like any other edit. Nothing here
writes.

Who sees how far back: a project shared since may hold files its owner
deleted before sharing (a key, a private note), and sharing it never meant
handing those over. So the owner sees the whole past; a member, and the
agent in a member's own chat, only what happened since that member joined;
and any other agent whose run is confined to a shared project
(``agent_roles.AgentKey`` with ``project``) only what happened since anyone
first joined. A version is handed back only when a change row the reader
may see names it at that path.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import func, or_, true
from sqlalchemy.orm import Session

from app import models, project_versions
from app.project_activity import project_change_view

PAGE = 100


def visible_since(
  db: Session, project: models.Project, member_id: str | None, agent_key: Any = None,
) -> datetime | None:
  """The earliest change this reader may see, or None for the whole past."""
  if member_id is None and agent_key is not None and getattr(agent_key, "project", None):
    # A member's own chat sees what its member does.
    from app import project_guest_chats
    member = project_guest_chats.member_of(db, agent_key.chat) if agent_key.chat else None
    if member is None:
      first = db.query(func.min(models.ProjectMember.joined_at)).filter(
        models.ProjectMember.project_id == project.id,
      ).scalar()
      # A confined run with nobody ever joined cannot happen; see nothing then.
      return first or datetime.max
    member_id = str(member.id)
  if member_id is not None:
    member = db.get(models.ProjectMember, member_id)
    return member.joined_at if member is not None else datetime.max
  return None


def _under(path: str):
  """Rows at ``path`` or anywhere inside it as a folder ('' is everything)."""
  if not path:
    return true()
  inside = path.rstrip("/") + "/"
  escaped = inside.replace("\\", "\\\\").replace("%", r"\%").replace("_", r"\_")
  # A move out of the folder names it as its prior path.
  return or_(*(
    clause
    for column in (models.ProjectChange.path, models.ProjectChange.prior_path)
    for clause in (column == path, column.like(f"{escaped}%", escape="\\"))
  ))


def changes(
  db: Session, project_id: str, path: str, since: datetime | None, before: int | None = None,
) -> dict[str, Any]:
  """The changes at a file, or to anything in a folder, newest first: at most
  PAGE, with the cursor for the next older page (None at the end). Each
  carries ``base_revision``, the version it replaced, which a deleted file's
  row names as the version to bring back."""
  query = db.query(models.ProjectChange).filter(
    models.ProjectChange.project_id == project_id,
    models.ProjectChange.kind.in_(("file_saved", "path_deleted", "path_moved")),
    _under(path),
  )
  if since is not None:
    query = query.filter(models.ProjectChange.created_at >= since)
  if before is not None:
    query = query.filter(models.ProjectChange.id < before)
  rows = query.order_by(models.ProjectChange.id.desc()).limit(PAGE + 1).all()
  more = len(rows) > PAGE
  rows = rows[:PAGE]
  return {
    "changes": [{**project_change_view(row), "base_revision": row.base_revision} for row in rows],
    "before": rows[-1].id if more else None,
  }


def version(
  db: Session, project_id: str, path: str, revision: str, since: datetime | None,
) -> bytes | None:
  """The kept bytes of ``revision`` when a change at ``path`` this reader may
  see names it, else None (never named there, too early, or not kept: a file
  too large for a version is kept only as a whole-file backup)."""
  query = db.query(models.ProjectChange.id).filter(
    models.ProjectChange.project_id == project_id,
    or_(models.ProjectChange.path == path, models.ProjectChange.prior_path == path),
    or_(models.ProjectChange.revision == revision, models.ProjectChange.base_revision == revision),
  )
  if since is not None:
    query = query.filter(models.ProjectChange.created_at >= since)
  if query.first() is None:
    return None
  return project_versions.read(project_id, revision)
