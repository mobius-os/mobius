"""Land a set of project file writes as one change: kept, written, recorded.

A write that lands as the newer edit of a clash (or brings a replaced edit
back) changes a file *and* records a change row, a clash, and the clash's
history. ``land_many`` does it in this order, under the caller's source lock:

1. Keep every version involved (``project_versions``): the one each file
   holds now, the one written, and a clash's base. A file too large to keep
   is linked aside instead (``project_versions.set_aside``), and a member's
   write may not replace one at all (``TooLargeToKeep``): this is checked on
   the version the write replaces, whatever the caller saw. Nothing has
   changed yet; a failure here changes nothing.
2. Write every file atomically (or remove or move it), then record every
   change row and clash in one database commit. A file removed (deleted, or
   a move's old path) is moved aside first (``project_versions.take_aside``)
   and must still be the version kept in step 1: a direct write since then
   is put back untouched and the changeset fails (``ChangedMeanwhile``). If
   a write or the commit fails, every file already written or removed gets
   its old version back, with the mode it had; an original that cannot be
   put back stays set aside, for the store's sweep to remove after
   ``project_versions.UNREFERENCED_GRACE_S``.
3. For a clash, tell the person whose edit was replaced.

A crash during step 2 can leave a file newer than the change log says.
Nothing is lost: every version involved was kept in step 1. A crash before
step 3 only loses the push of the note; the note itself is recorded.

Readers of several files that must not see half a changeset hold the
project's write lock (``consistent``) while they read; ``land_many`` holds it
while it writes and records.
"""

from __future__ import annotations

import logging
import os
import stat
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, TypeVar

from app import models, project_versions, storage_io, workspace_files
from app.database import SessionLocal
from app.timeutil import now_naive_utc

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class ClashSpec:
  """The clash a write lands as the newer edit of. ``older`` is who made the
  replaced edit: (actor, display name, when); the newer edit stays and that
  person gets the note (``edit_clashes``)."""
  older: tuple[str, str, datetime]
  base_revision: str | None


@dataclass(frozen=True)
class Write:
  project_id: str
  root: Path
  path: str
  content: bytes
  actor_key: str
  display_name: str
  opened_revision: str | None = None
  executable: bool = False
  clash: ClashSpec | None = None
  # A replaced edit brought back: its note ends (``restored``).
  restores_clash_id: str | None = None
  # Remove the file instead of writing ``content`` (which is then ignored).
  deletes: bool = False
  # Move the file from this path to ``path`` (and write ``content`` there),
  # in the same transaction as the rest.
  moves_from: str | None = None
  # Also holds a member's edits credited to ``actor_key`` (``Change``).
  with_member_edits: bool = False


@dataclass(frozen=True)
class Landed:
  change_id: int
  clash_id: str | None
  revision: str | None  # None: the file was removed
  replaced_revision: str | None
  # The move's own change row, when the write moved the file and changed it.
  move_change_id: int | None = None


def _target(root: Path, path: str) -> Path:
  return workspace_files.resolve_path(root, path, hidden_dirs=workspace_files.GIT_METADATA_NAMES)


class ChangedMeanwhile(RuntimeError):
  """A file changed between the caller's check and the write: only a
  process writing the folder directly (outside the source lock) can do that,
  and its edit is never written over unchecked."""


class TooLargeToKeep(Exception):
  """A member's write would replace or remove a file too large to keep a
  version of (``project_versions.MAX_VERSION_BYTES``; only a direct write
  makes one): nothing of it lands, since nothing a member does may be
  unrecoverable."""

  def __init__(self, path: str):
    super().__init__(
      f"{path} is too large to keep a copy of, so only the project owner can replace or delete it. "
      "Nothing was changed.",
    )
    self.path = path


def keeps_what_it_replaces(actor_key: str) -> bool:
  """Whether this author's writes may replace only versions that are kept: a
  member's. The owner and her agents may replace a file too large to keep,
  as from her own terminal."""
  return actor_key.startswith("member:")


_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def _lock(project_id: str) -> threading.Lock:
  with _locks_guard:
    return _locks.setdefault(str(project_id), threading.Lock())


T = TypeVar("T")


def consistent(project_id: str, read: Callable[[], T]) -> T:
  """Run ``read`` (which reads several of a project's files) so it sees no
  changeset in part."""
  with _lock(project_id):
    return read()


def land(write: Write) -> Landed:
  return land_many([write])[0]


def land_many(writes: list[Write], txn_id: str | None = None, *, builds: bool = True) -> list[Landed]:
  """One changeset of writes (and removals and moves) to one project's
  files (see the module docstring). All writes share one project and root.
  ``builds=False``: an agent's step mid-turn, which refreshes screens but
  leaves rebuilding results to the turn's end (``append_project_change``)."""
  if not writes:
    return []
  txn_id = txn_id or str(uuid.uuid4())
  project_id = writes[0].project_id
  targets = [_target(write.root, write.path) for write in writes]
  sources = [_target(write.root, write.moves_from) if write.moves_from else target
             for write, target in zip(writes, targets)]
  replaced = [workspace_files.file_revision(source) for source in sources]
  modes = [_mode(source) for source in sources]
  asides: list[Path | None] = [None] * len(writes)
  stranded = False
  try:
    for index, (write, source, before) in enumerate(zip(writes, sources, replaced)):
      if project_versions.keep_file(write.project_id, source) != before:
        raise ChangedMeanwhile(f"{write.path} changed while it was being saved")
      if before is not None and not project_versions.holds(write.project_id, before):
        if keeps_what_it_replaces(write.actor_key):
          raise TooLargeToKeep(write.path)
        if not _takes_away(write):
          asides[index] = project_versions.set_aside(write.project_id, source, txn_id, index)
      if not write.deletes:
        project_versions.keep(write.project_id, write.content)
    at = now_naive_utc()
    with _lock(project_id):
      written = 0
      try:
        for index, (write, target, source, before) in enumerate(zip(writes, targets, sources, replaced)):
          if _takes_away(write):
            # A direct write takes no lock: what is removed is what was
            # taken here, and it must be the version kept above.
            asides[index] = project_versions.take_aside(write.project_id, source, txn_id, index)
            written = index + 1
            if asides[index] is not None and workspace_files.file_revision(asides[index]) != before:
              raise ChangedMeanwhile(f"{write.path} changed while it was being {'deleted' if write.deletes else 'moved'}")
          if not write.deletes:
            storage_io.atomic_write(target, write.content, mode=0o755 if write.executable else 0o644)
          written = index + 1
        with SessionLocal() as db:
          recorded = [_record(db, write, before, txn_id, at, builds) for write, before in zip(writes, replaced)]
          db.commit()
      except BaseException:
        stranded = not _put_back(writes[:written], targets, sources, replaced, modes, asides)
        raise
  finally:
    if any(asides) and not stranded:
      project_versions.drop_aside(project_id, txn_id)
  return [_settle(write, before, at, landed) for write, before, landed in zip(writes, replaced, recorded)]


def _takes_away(write: Write) -> bool:
  """Whether the write removes the file at its source path (a delete, or a
  move's old path), rather than writing over it."""
  return write.deletes or write.moves_from is not None


def _mode(source: Path) -> int:
  """The permission bits of the regular file at ``source`` (0o644 when there is none)."""
  try:
    found = os.lstat(source)
  except OSError:
    return 0o644
  return stat.S_IMODE(found.st_mode) if stat.S_ISREG(found.st_mode) else 0o644


def _put_back(
  writes: list[Write], targets: list[Path], sources: list[Path], replaced: list[str | None],
  modes: list[int], asides: list[Path | None],
) -> bool:
  """A changeset failed part way: every file it wrote or removed gets its
  old version back, from where it was set aside (the very file, with its
  mode) or from the store (with its old mode), and a moved file its old
  path. A file taken away goes back only to a free name. False when an
  original set aside could not be put back: it stays where it was set aside
  (``project_versions.set_aside``), named in the log."""
  every = True
  for write, target, source, before, mode, aside in zip(writes, targets, sources, replaced, modes, asides):
    try:
      if write.moves_from or (before is None and not write.deletes):
        target.unlink(missing_ok=True)
      if aside is not None and _takes_away(write):
        if os.path.lexists(source):
          raise FileExistsError(f"{source} is taken")
        storage_io.make_parent_folders(source)
        os.rename(aside, source)
      elif aside is not None:
        os.replace(aside, source)
      elif before is not None and not _takes_away(write):
        content = project_versions.read(write.project_id, before)
        if content is None:
          log.warning("could not put back %s in %s: its old version is not kept", write.path, write.project_id)
          continue
        storage_io.atomic_write(source, content, mode=mode)
    except OSError:
      if aside is None:
        log.exception("could not put back %s in %s", write.path, write.project_id)
      else:
        every = False
        log.exception("could not put back %s in %s; its original is kept at %s", write.path, write.project_id, aside)
  return every


def _record(db, write: Write, before: str | None, txn_id: str, at: datetime, builds: bool) -> Landed:
  """The change row(s), any clash, and any settled note for one write (the
  caller commits)."""
  from app import edit_clashes
  from app.project_activity import append_project_change

  new_revision = None if write.deletes else project_versions.revision_of(write.content)
  change = move_change = None
  if write.moves_from:
    # The move first (the file keeps its history), then its new content.
    change = move_change = append_project_change(
      db, project_id=write.project_id, kind="path_moved", path=write.path, prior_path=write.moves_from,
      revision=before, txn_id=txn_id, actor_key=write.actor_key, display_name=write.display_name,
      builds=builds, with_member_edits=write.with_member_edits,
    )
  if not write.moves_from or new_revision != before:
    change = append_project_change(
      db, project_id=write.project_id, kind="path_deleted" if write.deletes else "file_saved", path=write.path,
      revision=new_revision, base_revision=before, opened_revision=write.opened_revision, txn_id=txn_id,
      actor_key=write.actor_key, display_name=write.display_name, builds=builds,
      with_member_edits=write.with_member_edits,
    )
  clash_id = None
  if write.clash is not None:
    edits = _clash_edits(write, before, at)
    if edits is not None and edits[0].actor != edits[1].actor:
      row = edit_clashes.clash_row(
        project_id=write.project_id, path=write.path, base_revision=write.clash.base_revision,
        older=edits[0], newer=edits[1], txn_id=txn_id,
      )
      db.add(row)
      db.flush()
      clash_id = row.id
  if write.restores_clash_id:
    note = db.get(models.ProjectEditClash, write.restores_clash_id)
    if note is not None and note.state == edit_clashes.REPLACED:
      note.state, note.resolved_at = edit_clashes.RESTORED, now_naive_utc()
  project = db.get(models.Project, write.project_id)
  if project is not None:
    project.updated_at = now_naive_utc()
  db.flush()
  return Landed(change.id, clash_id, new_revision, before,
                move_change.id if move_change is not None and move_change is not change else None)


def _settle(write: Write, before: str | None, at: datetime, landed: Landed) -> Landed:
  """Step 3: an already decided note tells the person whose edit it
  replaced. (Both edits of any clash are kept in ``project_versions``; none
  is committed for anyone.)"""
  from app import edit_clashes
  if not landed.clash_id:
    return landed
  try:
    with SessionLocal() as db:
      clash = db.get(models.ProjectEditClash, landed.clash_id)
      if clash is not None and clash.state == edit_clashes.REPLACED:
        edit_clashes.tell_replaced_person(db, clash)
  except Exception:
    log.exception("could not finish the clash of %s in %s", write.path, write.project_id)
  return landed


def _clash_edits(write: Write, before: str | None, at: datetime):
  """(older, newer) ``edit_clashes.Edit`` for a write's clash, from the kept
  versions; None when the replaced version is not held."""
  from app import edit_clashes
  older_content = project_versions.read(write.project_id, before)
  newer_content = b"" if write.deletes else write.content
  if older_content is None:
    return None
  actor, by, older_at = write.clash.older
  return (
    edit_clashes.Edit(actor, by, older_at, older_content),
    edit_clashes.Edit(edit_clashes.person_actor(write.actor_key), write.display_name, at, newer_content),
  )
