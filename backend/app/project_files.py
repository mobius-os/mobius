"""Where a file is now, read from the project change log.

A write names a path and the version it was made from. When nothing is at
that path any more, the change log says whether the file was moved since
(``path_moved`` rows, of the file or of a folder above it), and the write
follows it (``follow``): an edit or a delete made before a rename lands on
the renamed file, even after several renames. A file deleted since simply
comes back at the path the write names.

No separate record is kept: the change log is the only one, and every
writer already appends to it.
"""

from __future__ import annotations

from sqlalchemy.orm import Session

from app import models

MOVED_OR_DELETED = ("path_moved", "path_deleted")


def _within(path: str, folder: str) -> bool:
  return path == folder or path.startswith(folder + "/")


def _last_seen(db: Session, project_id: str, path: str, revisions: list[str | None]) -> int:
  """The change-log row after which the file a write meant was at ``path``:
  the latest row that put one of the write's revisions there, else the
  latest row about that path at all, else the start of the log (a file the
  project started with)."""
  revisions = [revision for revision in revisions if revision]
  query = db.query(models.ProjectChange.id).filter(
    models.ProjectChange.project_id == project_id, models.ProjectChange.path == path,
  )
  if revisions:
    found = query.filter(models.ProjectChange.revision.in_(revisions)).order_by(
      models.ProjectChange.id.desc()).limit(1).scalar()
    if found is not None:
      return found
  return query.order_by(models.ProjectChange.id.desc()).limit(1).scalar() or 0


def now_at(db: Session, project_id: str, path: str, revisions: list[str | None] = ()) -> str | None:
  """Where the file last known at ``path`` (holding one of ``revisions``)
  is now, after every move since: its path (``path`` itself when it was not
  moved, or the log does not know the path), or None when it was deleted
  since, even if another file has taken its name or its new name after."""
  since = _last_seen(db, project_id, path, list(revisions))
  current = path
  rows = db.query(models.ProjectChange.kind, models.ProjectChange.path, models.ProjectChange.prior_path).filter(
    models.ProjectChange.project_id == project_id, models.ProjectChange.id > since,
    models.ProjectChange.kind.in_(MOVED_OR_DELETED),
  ).order_by(models.ProjectChange.id)
  for kind, row_path, prior in rows:
    if kind == "path_deleted" and row_path and _within(current, row_path):
      return None
    if kind == "path_moved" and prior and _within(current, prior):
      current = row_path + current[len(prior):]
  return current


def follow(db: Session, project_id: str, path: str, revisions: list[str | None] = ()) -> str | None:
  """Where the file last known at ``path`` (holding one of ``revisions``)
  is now, after every move since: a different path, or None when it was
  not moved (or was deleted, or the log does not know the path)."""
  current = now_at(db, project_id, path, revisions)
  return current if current is not None and current != path else None
