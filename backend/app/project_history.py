"""A project's History: one list of changes, written as they land.

Every changeset that lands through the project's write path
(``project_writes.land_many``), every direct edit the owner makes in a shared
project's folder (``project_direct_edits``), and every rename or folder delete
(``routes.projects``) is recorded here, in the same database transaction as
its change-log rows. The change log (``project_activity``) keeps one row per
file write for live refresh and forgets its oldest past a short bound;
History keeps changes the way people think of them:

- one agent run is one entry, however many steps and files
  (``Origin.group_key``);
- one person's saves of one file are one entry while each comes within
  ``TYPING_GAP`` of the last and the whole stays within ``TYPING_SPAN``
  (typing is saved every few seconds);
- anything else (a multi-file save, a burst of direct edits, a rename, a
  delete, an undo) is one entry.

A changeset adds to an open entry only when it continues it: every file the
two share starts from the version the entry ended on, so an entry never takes
in somebody else's edit made in between. Nor does an entry grow past someone
joining the project, so a member, who sees only entries begun since they
joined (``visible``), never sees a version from before.

Each file goes from the version it held before the entry to the one after
(None: absent), following renames; a file the entry added and removed again
drops out. Both versions stay kept while the entry is (``project_versions
.referenced_revisions``). A project keeps its latest ``ENTRY_LIMIT`` entries.
"""

from __future__ import annotations

import difflib
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app import models, workspace_files

ENTRY_LIMIT = 2000
TYPING_GAP = timedelta(minutes=5)
TYPING_SPAN = timedelta(minutes=30)

ADDED, MODIFIED, DELETED, RENAMED = "added", "modified", "deleted", "renamed"

Entry, File = models.ProjectHistoryEntry, models.ProjectHistoryFile


@dataclass(frozen=True)
class Origin:
  """What a changeset is beyond who wrote it: ``agent_of``, the person whose
  agent made it ("owner" or "member:<id>"); ``group_key``, the agent run it
  belongs to; ``undo_of``, the entry it undoes."""
  agent_of: str | None = None
  group_key: str | None = None
  undo_of: int | None = None


@dataclass(frozen=True)
class FileChange:
  """One file a changeset changed (moved from ``prior_path``), and the
  change-log row that says so."""
  path: str
  before: str | None
  after: str | None
  change_id: int
  prior_path: str | None = None
  folder: bool = False


def record(
  db: Session, project_id: str, changes: list[FileChange], *,
  actor_key: str, display_name: str, at: datetime, origin: Origin = Origin(),
) -> int | None:
  """Add one changeset to the project's History; the caller commits.
  Returns its entry's id, or None when it leaves every file as it was."""
  if not changes:
    return None
  entry = _open_entry(db, project_id, changes, actor_key, display_name, origin, at)
  if entry is None:
    entry = Entry(
      project_id=project_id, actor_key=actor_key, display_name=display_name[:256],
      agent_of=origin.agent_of, group_key=origin.group_key, undo_of=origin.undo_of,
      first_at=at, last_at=at,
    )
    db.add(entry)
    db.flush()
    _retain(db, project_id)
  else:
    entry.last_at = at
    entry.display_name = _names(entry.display_name, display_name)
  rows = {row.path: row for row in db.query(File).filter(File.entry_id == entry.id)}
  for change in changes:
    source = change.prior_path or change.path
    row = rows.pop(source, None)
    # Moved onto a name whose file this entry removed: in the entry, that
    # name's file changed and the moved file is gone (one row per name).
    taken = rows.get(change.path) if change.prior_path else None
    if row is None:
      row = File(
        entry_id=entry.id, project_id=project_id, prior_path=None if taken else change.prior_path,
        before_revision=change.before, folder=change.folder,
      )
    if taken is not None:
      row.path, row.after_revision, row.change_id = source, None, change.change_id
      taken.after_revision, taken.change_id = change.after, change.change_id
      rows[source] = row
      continue
    row.path, row.after_revision, row.change_id = change.path, change.after, change.change_id
    rows[row.path] = row
  kept = False
  for row in rows.values():
    if _settle(row):
      db.add(row)
      kept = True
    elif row.id is not None:
      db.delete(row)
  if not kept:
    db.delete(entry)
    db.flush()
    return None
  db.flush()
  return entry.id


def _settle(row: models.ProjectHistoryFile) -> bool:
  """Name what the entry did to the file, from what it held before and
  after; False when it ends as it began."""
  if row.folder:
    row.status = RENAMED if row.prior_path else DELETED
    return True
  if row.after_revision is None:
    if row.before_revision is None:
      return False  # added, then removed again
    if row.prior_path:
      row.path, row.prior_path = row.prior_path, None  # removed from where it was
    row.status = DELETED
  elif row.before_revision is None:
    row.prior_path, row.status = None, ADDED
  elif row.prior_path and row.prior_path != row.path:
    row.status = RENAMED
  elif row.before_revision == row.after_revision:
    return False
  else:
    row.prior_path, row.status = None, MODIFIED
  return True


def _names(recorded: str, more: str) -> str:
  """Everyone named in either (co-edited typing names all its typists)."""
  names = recorded.split(", ")
  names += [name for name in more.split(", ") if name not in names]
  return ", ".join(names)[:256]


def _open_entry(
  db: Session, project_id: str, changes: list[FileChange], actor_key: str, display_name: str, origin: Origin,
  at: datetime,
) -> models.ProjectHistoryEntry | None:
  """The entry this changeset continues, if any (see the module docstring)."""
  if origin.undo_of is not None:
    return None
  if origin.group_key is not None:
    entry = db.query(Entry).filter(
      Entry.project_id == project_id, Entry.group_key == origin.group_key,
    ).order_by(Entry.id.desc()).first()
  elif len(changes) == 1 and not changes[0].folder and not changes[0].prior_path and changes[0].after:
    entry = _typing_entry(db, project_id, changes[0].path, actor_key, display_name, origin, at)
  else:
    return None
  if entry is None or not _continues(db, entry, changes):
    return None
  joined = db.query(models.ProjectMember.id).filter(
    models.ProjectMember.project_id == project_id, models.ProjectMember.joined_at > entry.first_at,
  ).first()
  return None if joined is not None else entry


def _typing_entry(
  db: Session, project_id: str, path: str, actor_key: str, display_name: str, origin: Origin, at: datetime,
) -> models.ProjectHistoryEntry | None:
  """The same person's recent entry for this one file, when it is still the
  latest change to it. A save that names nobody the entry names (the
  owner's direct edit after her typing in the browser) is not hers there."""
  latest = db.query(File).filter(File.project_id == project_id, File.path == path).order_by(
    File.change_id.desc(),
  ).first()
  if latest is None or latest.status not in (ADDED, MODIFIED):
    return None
  entry = db.get(Entry, latest.entry_id)
  if entry is None or (entry.actor_key, entry.agent_of, entry.group_key, entry.undo_of) != (
    actor_key, origin.agent_of, None, None,
  ):
    return None
  if at - entry.last_at > TYPING_GAP or at - entry.first_at > TYPING_SPAN:
    return None
  if not set(entry.display_name.split(", ")) & set(display_name.split(", ")):
    return None
  return entry if db.query(File.id).filter(File.entry_id == entry.id).count() == 1 else None


def _continues(db: Session, entry: models.ProjectHistoryEntry, changes: list[FileChange]) -> bool:
  """Whether every file the changeset shares with the entry starts where
  the entry left it: a file it changes from the version the entry ended
  on, and a name it moves a file onto absent as the entry left it."""
  ended = dict(db.query(File.path, File.after_revision).filter(File.entry_id == entry.id))
  for change in changes:
    source = change.prior_path or change.path
    if source in ended and ended[source] != change.before:
      return False
    if change.prior_path and ended.get(change.path) is not None:
      return False
  return True


def _retain(db: Session, project_id: str) -> None:
  cutoff = db.query(Entry.id).filter(Entry.project_id == project_id).order_by(
    Entry.id.desc(),
  ).offset(ENTRY_LIMIT - 1).limit(1).scalar()
  if cutoff is not None:
    db.query(File).filter(File.project_id == project_id, File.entry_id < cutoff).delete(synchronize_session=False)
    db.query(Entry).filter(Entry.project_id == project_id, Entry.id < cutoff).delete(synchronize_session=False)


def _within(path: str, folder: str | None) -> bool:
  return bool(folder) and (path == folder or path.startswith(folder + "/"))


def files_in(db: Session, project_id: str, root: Path, folder: str) -> list[tuple[str, str]]:
  """The files History last saw in ``folder`` that still hold the version
  it saw, each with that version: what deleting the folder now removes, as
  far as History knows. (A file changed since without a record, say before
  the project was shared, is left out rather than listed with an older
  version.)"""
  prefix = folder + "/"
  rows = db.query(File.path, File.prior_path, File.status, File.after_revision, File.folder).filter(
    File.project_id == project_id,
    or_(func.substr(File.path, 1, len(prefix)) == prefix, func.substr(File.prior_path, 1, len(prefix)) == prefix),
  ).order_by(File.change_id.desc())
  seen: set[str] = set()
  gone: list[str] = []  # folders in it renamed away or deleted since the rows below
  found: dict[str, str] = {}
  for path, prior_path, status, after, folder_row in rows:
    if folder_row:
      gone.append(prior_path if status == RENAMED else path)
      continue
    if prior_path and _within(prior_path, folder):
      seen.add(prior_path)  # moved away from there
    if path in seen or not _within(path, folder) or any(_within(path, name) for name in gone):
      continue
    seen.add(path)
    if after is not None and _holds(root, path, after):
      found[path] = after
  return sorted(found.items())


def _holds(root: Path, path: str, revision: str) -> bool:
  try:
    target = workspace_files.resolve_path(root, path, hidden_dirs=workspace_files.GIT_METADATA_NAMES)
    return workspace_files.file_revision(target) == revision
  except (OSError, workspace_files.InvalidWorkspacePath):
    return False


# -- reading History ---------------------------------------------------------------

def visible(db: Session, project_id: str, since: datetime | None):
  """The entries someone sees: all of them, or with ``since`` (a member's
  joining) only those begun since. Newest first."""
  query = db.query(Entry).filter(Entry.project_id == project_id)
  if since is not None:
    query = query.filter(Entry.first_at >= since)
  return query.order_by(Entry.last_at.desc(), Entry.id.desc())


def touching(db: Session, project_id: str, path: str) -> set[int]:
  """The entries that changed the file now at ``path``, followed back
  through renames (of it or of a folder holding it) to where another file
  left that name."""
  windows: list[tuple[str, int | None, int | None]] = []  # name, from and to change id
  name: str | None = path
  upper = None
  for row in db.query(File.path, File.prior_path, File.folder, File.change_id).filter(
    File.project_id == project_id, File.status == RENAMED,
  ).order_by(File.change_id.desc()):
    if row.path == name or (row.folder and _within(name, row.path)):
      windows.append((name, row.change_id, upper))
      name, upper = row.prior_path + name[len(row.path):], row.change_id - 1
    elif row.prior_path == name or (row.folder and _within(name, row.prior_path)):
      windows.append((name, row.change_id + 1, upper))  # before, the name was another file's
      name = None
      break
  if name is not None:
    windows.append((name, None, upper))
  found = set()
  for row in db.query(File.entry_id, File.path, File.folder, File.change_id).filter(
    File.project_id == project_id, or_(File.path.in_({window[0] for window in windows}), File.folder.is_(True)),
  ):
    for name, lower, upper in windows:
      if (lower is None or row.change_id >= lower) and (upper is None or row.change_id <= upper) and (
        row.path == name or (row.folder and _within(name, row.path))
      ):
        found.add(row.entry_id)
        break
  return found


def files_of(db: Session, entry_ids) -> dict[int, list[models.ProjectHistoryFile]]:
  """Each entry's files, by path."""
  found: dict[int, list] = {}
  for row in db.query(File).filter(File.entry_id.in_(list(entry_ids))).order_by(File.path):
    found.setdefault(row.entry_id, []).append(row)
  return found


def changed_since(
  db: Session, entry: models.ProjectHistoryEntry, files: list[models.ProjectHistoryFile],
) -> dict[int, models.ProjectHistoryEntry]:
  """For each of the entry's files changed again since (edited, renamed,
  removed, brought back, or its folder renamed or deleted): the latest
  entry that did it, by file row id."""
  if not files:
    return {}
  names = {row.path for row in files} | {row.prior_path for row in files if row.prior_path}
  later = db.query(File.entry_id, File.path, File.prior_path, File.folder, File.change_id).filter(
    File.project_id == entry.project_id, File.entry_id != entry.id,
    File.change_id > min(row.change_id for row in files),
    or_(File.path.in_(names), File.prior_path.in_(names), File.folder.is_(True)),
  ).order_by(File.change_id.desc()).all()
  by_file: dict[int, int] = {}
  for row in files:
    mine = {row.path, row.prior_path} - {None}
    for other in later:
      if other.change_id <= row.change_id:
        break
      if other.path in mine or other.prior_path in mine or (other.folder and any(
        _within(name, other.path) or _within(name, other.prior_path) for name in mine
      )):
        by_file[row.id] = other.entry_id
        break
  entries = {e.id: e for e in db.query(Entry).filter(Entry.id.in_(set(by_file.values())))}
  return {file_id: entries[entry_id] for file_id, entry_id in by_file.items() if entry_id in entries}


# -- a change's diff ---------------------------------------------------------------

def _git_path(name: str) -> str:
  """A path as Git writes it in a diff header: quoted, with octal escapes,
  when it holds anything but plain printable ASCII."""
  raw = name.encode("utf-8")
  if all(0x20 <= byte < 0x7F and byte not in (0x22, 0x5C) for byte in raw):
    return name
  return '"' + "".join(
    chr(byte) if 0x20 <= byte < 0x7F and byte not in (0x22, 0x5C)
    else "\\" + chr(byte) if byte in (0x22, 0x5C) else f"\\{byte:03o}"
    for byte in raw
  ) + '"'


def _text(content: bytes | None) -> list[str] | None:
  if content is None:
    return []
  if b"\0" in content:
    return None
  try:
    return content.decode("utf-8").splitlines()
  except UnicodeDecodeError:
    return None


def file_patch(row: models.ProjectHistoryFile, before: bytes | None, after: bytes | None, limit: int) -> dict:
  """The file's change as a unified diff with Git's headers (what the
  Changes diff shows), cut at ``limit`` bytes. ``before``/``after`` are its
  content on each side (None: absent)."""
  old_lines, new_lines = _text(before), _text(after)
  if old_lines is None or new_lines is None:
    return {"patch": "", "additions": 0, "deletions": 0, "binary": True, "truncated": False}
  old_name, new_name = row.prior_path or row.path, row.path
  header = [f"diff --git {_git_path('a/' + old_name)} {_git_path('b/' + new_name)}"]
  if row.status == ADDED:
    header.append("new file mode 100644")
  elif row.status == DELETED:
    header.append("deleted file mode 100644")
  elif row.status == RENAMED:
    header += [f"rename from {_git_path(old_name)}", f"rename to {_git_path(new_name)}"]
  body = list(difflib.unified_diff(old_lines, new_lines, lineterm="", n=3))[2:]
  if body:
    header += [
      "--- " + ("/dev/null" if before is None else _git_path("a/" + old_name)),
      "+++ " + ("/dev/null" if after is None else _git_path("b/" + new_name)),
    ]
  lines, size, truncated = [], 0, False
  for line in header + body:
    size += len(line.encode("utf-8")) + 1
    if size > limit:
      truncated = True
      break
    lines.append(line)
  shown = lines[len(header):]
  return {
    "patch": "".join(line + "\n" for line in lines),
    "additions": sum(1 for line in shown if line.startswith("+")),
    "deletions": sum(1 for line in shown if line.startswith("-")),
    "binary": False,
    "truncated": truncated,
  }
