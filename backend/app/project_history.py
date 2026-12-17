"""A project file's earlier versions, and the files deleted from a project.

Every accepted version of a project file is kept (``project_versions``), but
that store knows content only. Which file a version belonged to, who made
it, when, and how it ended are read back here from the records that name
it: the change log (``project_changes``) and same-lines clashes
(``project_edit_clashes``). Nothing new is recorded. Bringing a version
back is an ordinary save through the project's write path
(``routes.project_history``), so it is kept, attributed and checked like
any other edit.

What is listed, and for how long:

- A version is listed while a record names it. The change log keeps a
  project's latest ``project_activity.PROJECT_CHANGE_LIMIT`` changes, so on a
  busy project older versions leave the list as new changes arrive.
- A clash record lasts as long as its project, so both versions of a clash
  stay listed, and kept (``project_versions.referenced_revisions``), after
  the change log forgets them and after the note about it fades.
- A listed version the store no longer holds (a file too large to keep, or
  one kept before the store existed) is listed as not kept.
- A deleted file is listed while the change log still holds its deletion,
  or, for a file removed with its folder, its last save.

A project member sees only what was in the project while they were a member
(``since``, when they joined): a version the file still held then or made
since, and a file deleted since. What was removed before the project was
shared with them stays out of their reach, as it was before.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

from sqlalchemy.orm import Session

from app import models, workspace_files

EDITED, DELETED, CLASH = "edited", "deleted", "clash"
_KINDS = ("file_saved", "path_deleted", "path_moved")


@dataclass(frozen=True)
class Version:
  """One version a file held. ``actor_key`` and ``display_name`` are None
  for a version the change log never saw being made (it is known only as
  what a later change replaced). ``ended`` is None while the file still
  holds it."""
  revision: str
  path: str  # the file's name when it held this version
  actor_key: str | None
  display_name: str | None
  at: datetime | None
  ended: str | None = None  # EDITED, DELETED or CLASH
  ended_by: str | None = None
  ended_at: datetime | None = None


@dataclass(frozen=True)
class DeletedFile:
  path: str
  revision: str  # the version it held when it was deleted
  actor_key: str
  display_name: str
  at: datetime


def _within(path: str, folder: str | None) -> bool:
  return bool(folder) and (path == folder or path.startswith(folder + "/"))


def _changes(db: Session, project_id: str):
  """The change log's file rows, newest first."""
  return db.query(models.ProjectChange).filter(
    models.ProjectChange.project_id == project_id, models.ProjectChange.kind.in_(_KINDS),
  ).order_by(models.ProjectChange.id.desc())


def _file_rows(db: Session, project_id: str, path: str) -> list[tuple[models.ProjectChange, str]]:
  """The change rows about the file now at ``path``, oldest first, each with
  the file's name at the time: followed back through renames (of it or of a
  folder above it), and stopping where another file left that name."""
  found, name = [], path
  for row in _changes(db, project_id):
    if row.kind == "path_moved":
      if row.prior_path and _within(name, row.path):
        found.append((row, name))
        name = row.prior_path + name[len(row.path):]
      elif _within(name, row.prior_path):
        break  # before this, the name was another file's (moved away since)
    elif row.path == name or (row.kind == "path_deleted" and _within(name, row.path)):
      found.append((row, name))
  found.reverse()
  return found


def _end(versions: list[Version], how: str, by: str | None, at: datetime | None) -> None:
  if versions and versions[-1].ended is None:
    versions[-1] = replace(versions[-1], ended=how, ended_by=by, ended_at=at)


def file_versions(
  db: Session, project_id: str, path: str, current: str | None, since: datetime | None = None,
) -> list[Version]:
  """Every version of the file at ``path`` that a record still names,
  newest first. ``current`` is the file's revision now (None: no file).
  With ``since``, only versions the file held at or after that time."""
  versions: list[Version] = []
  names = {path}
  for row, name in _file_rows(db, project_id, path):
    names.add(name)
    if row.kind == "path_moved":
      continue  # a rename: the version goes on under the new name
    holding = versions[-1].revision if versions and versions[-1].ended is None else None
    if row.base_revision and row.base_revision != holding:
      # Made where the log did not see it (before it, or written directly):
      # known only as what this change replaced.
      _end(versions, EDITED, None, None)
      versions.append(Version(row.base_revision, name, None, None, None))
      holding = row.base_revision
    if row.kind == "file_saved" and row.revision == holding:
      continue
    _end(versions, DELETED if row.kind == "path_deleted" else EDITED, row.display_name, row.created_at)
    if row.kind == "file_saved" and row.revision:
      versions.append(Version(row.revision, name, row.actor_key, row.display_name, row.created_at))
  if versions and versions[-1].ended is None and versions[-1].revision != current:
    # Changed since in a way not recorded yet (a direct write the watcher
    # has still to see).
    _end(versions, DELETED if current is None else EDITED, None, None)
  # Newest first. Reversed before the (stable) sort, so a version known
  # only as what a change replaced stays below that change's own version.
  listed = sorted(reversed(_with_clashes(db, project_id, names, versions, current)), key=_when, reverse=True)
  return [version for version in listed if _held_since(version, since)]


def _held_since(version: Version, since: datetime | None) -> bool:
  """Whether the file held this version at or after ``since``: it holds it
  still, or it was made or replaced since. A version whose end was not
  recorded counts only by when it was made."""
  if since is None or version.ended is None:
    return True
  return any(at is not None and at >= since for at in (version.at, version.ended_at))


def _with_clashes(
  db: Session, project_id: str, names: set[str], versions: list[Version], current: str | None,
) -> list[Version]:
  """Mark the versions a clash replaced, and list both versions of a clash
  the change log no longer names."""
  clash = models.ProjectEditClash
  rows = db.query(clash).filter(clash.project_id == project_id, clash.path.in_(names)).order_by(clash.created_at)
  for row in rows:
    pair = next((i for i in range(len(versions) - 1) if (
      versions[i].revision, versions[i + 1].revision) == (row.replaced_revision, row.kept_revision)), None)
    if pair is not None:
      versions[pair] = replace(versions[pair], ended=CLASH)
      continue
    listed = {version.revision for version in versions}
    if row.replaced_revision and row.replaced_revision not in listed:
      versions.append(Version(
        row.replaced_revision, row.path, row.replaced_actor, row.replaced_by, row.replaced_at,
        ended=CLASH, ended_by=row.kept_by, ended_at=row.kept_at,
      ))
    if row.kept_revision and row.kept_revision not in listed:
      versions.append(Version(
        row.kept_revision, row.path, row.kept_actor, row.kept_by, row.kept_at,
        ended=None if row.kept_revision == current else EDITED,
      ))
  return versions


def _when(version: Version) -> datetime:
  return version.at or version.ended_at or datetime.min


def deleted_files(db: Session, project_id: str, root: Path, since: datetime | None = None) -> list[DeletedFile]:
  """Files deleted from the project and not back since, newest first, each
  with the version it held. A file removed with its folder is listed with
  its last recorded save. A file moved away is not deleted, and neither is
  one at a name that holds a file again. With ``since``, only files
  deleted at or after that time."""
  found: list[DeletedFile] = []
  seen: set[str] = set()  # names whose latest change was read already
  removed_folders: list[models.ProjectChange] = []
  moved_away: list[str] = []
  for row in _changes(db, project_id):
    path = row.path or ""
    if row.kind == "path_moved":
      seen.add(path)
      moved_away.append(row.prior_path or "")
      continue
    if path in seen or any(_within(path, prior) for prior in moved_away):
      continue
    seen.add(path)
    if row.kind == "path_deleted" and row.base_revision:
      found.append(DeletedFile(path, row.base_revision, row.actor_key, row.display_name, row.created_at))
    elif row.kind == "path_deleted":
      removed_folders.append(row)  # a folder, or a file whose last version is unknown
    elif row.revision and (folder := next((f for f in removed_folders if _within(path, f.path)), None)):
      found.append(DeletedFile(path, row.revision, folder.actor_key, folder.display_name, folder.created_at))
  gone = [entry for entry in found if (since is None or entry.at >= since) and not _exists(root, entry.path)]
  return sorted(gone, key=lambda entry: entry.at, reverse=True)


def _exists(root: Path, path: str) -> bool:
  try:
    target = workspace_files.resolve_path(root, path, hidden_dirs=workspace_files.GIT_METADATA_NAMES)
  except (workspace_files.InvalidWorkspacePath, workspace_files.UnavailableWorkspacePath):
    return True  # not a name anyone can bring a file back to
  return target.exists() or target.is_symlink()


def is_version_of(
  db: Session, project_id: str, path: str, revision: str, current: str | None, since: datetime | None = None,
) -> bool:
  """Whether ``revision`` is listed among the file's versions (for whoever
  ``since`` stands for): only those are served or brought back for ``path``."""
  return any(version.revision == revision for version in file_versions(db, project_id, path, current, since))
