"""Land a set of project file writes as one change: kept, written, recorded.

``land_many`` does it in this order, under the caller's source lock:

1. Keep every version involved (``project_versions``): the one each file
   holds now and the one written. Nothing has changed yet; a failure here
   changes nothing.
2. Write every file atomically (or remove or move it), then record every
   change row in one database commit. If a write or the commit fails, every
   file already written gets its kept version back.

A crash during step 2 can leave a file newer than the change log says.
Nothing is lost: every version involved was kept in step 1.

Readers of several files that must not see half a changeset hold the
project's write lock (``consistent``) while they read; ``land_many`` holds it
while it writes and records.
"""

from __future__ import annotations

import logging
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
class Write:
  project_id: str
  root: Path
  path: str
  content: bytes
  actor_key: str
  display_name: str
  executable: bool = False
  # Remove the file instead of writing ``content`` (which is then ignored).
  deletes: bool = False
  # Move the file from this path to ``path`` (and write ``content`` there),
  # in the same transaction as the rest.
  moves_from: str | None = None


@dataclass(frozen=True)
class Landed:
  change_id: int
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


def land_many(writes: list[Write], txn_id: str | None = None) -> list[Landed]:
  """One changeset of writes (and removals and moves) to one project's
  files (see the module docstring). All writes share one project and root."""
  if not writes:
    return []
  txn_id = txn_id or str(uuid.uuid4())
  project_id = writes[0].project_id
  targets = [_target(write.root, write.path) for write in writes]
  sources = [_target(write.root, write.moves_from) if write.moves_from else target
             for write, target in zip(writes, targets)]
  replaced = [workspace_files.file_revision(source) for source in sources]
  for write, source, before in zip(writes, sources, replaced):
    if project_versions.keep_file(write.project_id, source) != before:
      raise ChangedMeanwhile(f"{write.path} changed while it was being saved")
    if not write.deletes:
      project_versions.keep(write.project_id, write.content)
  with _lock(project_id):
    written = 0
    try:
      for write, target, source in zip(writes, targets, sources):
        _expose(write, target, source)
        written += 1
      with SessionLocal() as db:
        recorded = [_record(db, write, before, txn_id) for write, before in zip(writes, replaced)]
        db.commit()
    except BaseException:
      _put_back(writes[:written], targets, sources, replaced)
      raise
  return recorded


def _expose(write: Write, target: Path, source: Path) -> None:
  if write.deletes:
    target.unlink(missing_ok=True)
    return
  storage_io.atomic_write(target, write.content, mode=0o755 if write.executable else 0o644)
  if write.moves_from:
    source.unlink(missing_ok=True)


def _put_back(writes: list[Write], targets: list[Path], sources: list[Path], replaced: list[str | None]) -> None:
  """A changeset failed part way: every file it wrote gets its kept
  version back (and a moved file its old path)."""
  for write, target, source, before in zip(writes, targets, sources, replaced):
    try:
      if write.moves_from or before is None:
        target.unlink(missing_ok=True)
      if before is not None:
        content = project_versions.read(write.project_id, before)
        if content is None:
          log.warning("could not put back %s in %s: its old version is not kept", write.path, write.project_id)
          continue
        storage_io.atomic_write(source, content, mode=0o755 if write.executable else 0o644)
    except OSError:
      log.exception("could not put back %s in %s", write.path, write.project_id)


def _record(db, write: Write, before: str | None, txn_id: str) -> Landed:
  """The change row(s) for one write (the caller commits)."""
  from app.project_activity import append_project_change

  new_revision = None if write.deletes else project_versions.revision_of(write.content)
  change = move_change = None
  if write.moves_from:
    # The move first (the file keeps its history), then its new content.
    change = move_change = append_project_change(
      db, project_id=write.project_id, kind="path_moved", path=write.path, prior_path=write.moves_from,
      revision=before, txn_id=txn_id, actor_key=write.actor_key, display_name=write.display_name,
    )
  if not write.moves_from or new_revision != before:
    change = append_project_change(
      db, project_id=write.project_id, kind="path_deleted" if write.deletes else "file_saved", path=write.path,
      revision=new_revision, base_revision=before, txn_id=txn_id,
      actor_key=write.actor_key, display_name=write.display_name,
    )
  project = db.get(models.Project, write.project_id)
  if project is not None:
    project.updated_at = now_naive_utc()
  db.flush()
  return Landed(change.id, new_revision, before,
                move_change.id if move_change is not None and move_change is not change else None)
