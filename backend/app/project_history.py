"""What a project's past holds for someone: each file's changes and the
versions they kept, read-only.

A save or delete keeps the version it replaced (``project_versions``) and
records a change row naming it (``ProjectChange.revision`` is what the file
became, ``base_revision`` what it was). This module lists those rows for a
file or a folder and hands back a version one of them names, so a person or
an agent can bring a deleted or earlier file back. Nothing here writes. The
past is as long as the change log (``project_activity``), whose rows are all
read at once: it holds at most ``PROJECT_CHANGE_LIMIT`` of them.

A move is one row, at the folder or file it names, so a file's own past goes
on under the names it had: ``_trail`` follows the moves back, and stops
where the older name belonged to another file.

Who sees what (``Reader``):

How far back. A project shared since may hold files its owner deleted before
sharing (a key, a private note), and sharing it never meant handing those
over. So the owner sees the whole past; a member, and the agent in a
member's own chat, only what happened since that member joined; and any
other agent whose run is confined to a shared project
(``agent_roles.AgentKey`` with ``project``) only what happened since anyone
first joined. A version is handed back only when a change row the reader
may see proves it was on disk then, at that path: the version a change
left (``revision``), or the one a write-path change replaced
(``base_revision`` of a row with a ``txn_id``). What decides is when the
row's writer began looking at the disk (``ProjectChange.seen_at``): what a
row from after the reader joined names was there after. A row without it,
from before it was recorded, is the owner's alone: it says when it was
added, not when its versions were there. The direct-edit watcher's rows name
as replaced only what it last saw (``project_direct_edits``), which may have
gone before the reader joined, so for anyone but the owner they prove only
what they left.

Which files. A confined agent works in a copy holding only the project's own
files (``project_scan.shared_with_agents``: no credentials, nothing
ignored). Its past is of those files only: a row naming any other path, on
either side of a move, is not there for it, and neither is a version such a
file held.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from app import models, project_scan, project_versions
from app.project_activity import project_change_view
from app.project_files import MOVED_OR_DELETED

PAGE = 100


@dataclass(frozen=True)
class Reader:
  """What one caller may see of a project's past (module docstring)."""
  since: datetime | None = None  # None: the whole past
  rules: project_scan.IgnoreRules | None = None  # set: only the project's own files

  def sees_path(self, path: str, *, folder: bool = False) -> bool:
    if self.rules is None:
      return True
    return project_scan.shared_with_agents(path, self.rules) and not (folder and self.rules.ignores(f"{path}/x"))

  def sees(self, row: models.ProjectChange) -> bool:
    if self.since is not None and (row.seen_at is None or row.seen_at < self.since):
      return False
    # A row naming no version may be a folder's, which a rule can ignore as one.
    folder = not (row.revision or row.base_revision)
    return all(self.sees_path(path, folder=folder) for path in (row.path, row.prior_path) if path)


def reader(
  db: Session, project: models.Project, root: Path, member_id: str | None, agent_key: Any = None,
) -> Reader:
  """The caller's ``Reader``. Raises ``OSError`` when a confined agent's
  rules cannot be read: which files it may see is then unknown."""
  confined = agent_key is not None and bool(getattr(agent_key, "project", None))
  rules = project_scan.IgnoreRules.for_root(root) if confined else None
  if member_id is None and confined:
    # A member's own chat sees what its member does.
    from app import project_guest_chats
    member = project_guest_chats.member_of(db, agent_key.chat) if agent_key.chat else None
    if member is None:
      first = db.query(func.min(models.ProjectMember.joined_at)).filter(
        models.ProjectMember.project_id == project.id,
      ).scalar()
      # A confined run with nobody ever joined cannot happen; see nothing then.
      return Reader(first or datetime.max, rules)
    member_id = str(member.id)
  if member_id is not None:
    member = db.get(models.ProjectMember, member_id)
    return Reader(member.joined_at if member is not None else datetime.max, rules)
  return Reader(None, rules)


def _rows(db: Session, project_id: str) -> list[models.ProjectChange]:
  """Every change to a file or folder the log still holds, newest first."""
  return db.query(models.ProjectChange).filter(
    models.ProjectChange.project_id == project_id,
    models.ProjectChange.kind.in_(("file_saved", *MOVED_OR_DELETED)),
  ).order_by(models.ProjectChange.id.desc()).all()


def _holds(folder: str | None, path: str | None) -> bool:
  """Whether ``path`` is ``folder`` or inside it, case and all."""
  return bool(folder) and bool(path) and (path == folder or path.startswith(f"{folder}/"))


@dataclass(frozen=True)
class _Name:
  """A name the file or folder had, and the rows from when it had it."""
  path: str
  first: int = 0
  before: int | None = None  # the move that took it away; None for the name asked for

  def names(self, row: models.ProjectChange) -> bool:
    """Whether ``row`` changed what was at this name then: the file, anything
    in the folder, or a folder holding it that moved or was deleted."""
    if row.id < self.first or (self.before is not None and row.id >= self.before):
      return False
    if not self.path or _holds(self.path, row.path) or _holds(self.path, row.prior_path):
      return True
    return row.kind in MOVED_OR_DELETED and (_holds(row.path, self.path) or _holds(row.prior_path, self.path))


def _moved_here(row: models.ProjectChange, path: str) -> bool:
  return row.kind == "path_moved" and bool(row.prior_path) and _holds(row.path, path)


def _earlier_name(
  rows: list[models.ProjectChange], path: str, before: int,
) -> tuple[_Name, models.ProjectChange | None]:
  """What a file moved away from ``path`` by change ``before`` did under that
  name, and the move that had brought it there, if one did. Where the name
  was deleted or moved away first, its earlier rows are another file's."""
  for row in rows:
    if row.id >= before:
      continue
    if _moved_here(row, path):
      return _Name(path, row.id, before), row
    if row.kind in MOVED_OR_DELETED and (_holds(row.path, path) or _holds(row.prior_path, path)):
      return _Name(path, row.id + 1, before), None
  return _Name(path, 0, before), None


def _trail(rows: list[models.ProjectChange], path: str) -> list[_Name]:
  """``path`` over the whole log, then each earlier name of whatever was
  moved there."""
  names, followed = [_Name(path)], set()
  if not path:
    return names
  for row in rows:
    came, at = (row if _moved_here(row, path) else None), path
    while came is not None and (came.id, at) not in followed:
      followed.add((came.id, at))
      at = came.prior_path + at[len(came.path):]
      name, came = _earlier_name(rows, at, came.id)
      names.append(name)
  return names


class _Past:
  """The changes to one file or folder that one reader may see."""

  def __init__(self, db: Session, project_id: str, path: str, reader: Reader):
    rows = _rows(db, project_id)
    self._reader = reader
    # A changeset can move a file and edit it: what the edit replaced was
    # still at the old name.
    self._came_from = {
      (row.txn_id, row.path): row.prior_path
      for row in rows if row.kind == "path_moved" and row.txn_id
    }
    self.trail = _trail(rows, path)
    self.rows = [
      row for row in rows if reader.sees(row) and any(name.names(row) for name in self.trail)
    ]

  def replaced(self, row: models.ProjectChange) -> str | None:
    """The version a change replaced, when it proves that version was on
    disk for this reader, as one of its files (module docstring)."""
    if row.base_revision is None or (self._reader.since is not None and row.txn_id is None):
      return None
    source = self._came_from.get((row.txn_id, row.path)) if row.txn_id else None
    return row.base_revision if source is None or self._reader.sees_path(source) else None


def changes(
  db: Session, project_id: str, path: str, reader: Reader, before: int | None = None,
) -> dict[str, Any]:
  """The changes at a file, or to anything in a folder, newest first: at most
  PAGE, with the cursor for the next older page (None at the end). Each
  carries ``base_revision``, the version it replaced, which a deleted file's
  row names as the version to bring back. A file renamed since keeps its
  earlier changes, each under the ``path`` it had then."""
  past = _Past(db, project_id, path, reader)
  rows = [row for row in past.rows if before is None or row.id < before]
  page = rows[:PAGE]
  return {
    "changes": [{**project_change_view(row), "base_revision": past.replaced(row)} for row in page],
    "before": page[-1].id if len(rows) > PAGE else None,
  }


def version(db: Session, project_id: str, path: str, revision: str, reader: Reader) -> bytes | None:
  """The kept bytes of ``revision`` when a change this reader may see names
  it for the file at ``path``, now or under an earlier name, else None (never
  named there, too early, or not kept: a file too large for a version is kept
  only as a whole-file backup)."""
  past = _Past(db, project_id, path, reader)
  named = any(
    revision in (row.revision, past.replaced(row))
    and any(name.names(row) and name.path in (row.path, row.prior_path) for name in past.trail)
    for row in past.rows
  )
  return project_versions.read(project_id, revision) if named else None
