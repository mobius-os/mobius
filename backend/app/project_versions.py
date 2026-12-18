"""Every accepted version of a project file, kept where nothing else can lose it.

A shared project's files change under several writers at once (the owner,
members in the browser, the owner's agents). Git commits are made only when
someone presses Commit, so on their own they leave a window in which an
accepted edit exists only as the file on disk, and the next writer can
replace it. This store closes that window: **a version is kept here before
Möbius acknowledges it**, and every writer keeps the version it is about to
replace, so a replaced edit is never lost and two edits can always be
combined from their common base (``project_mutations``).

Contract for writers (callers hold the project's source lock):

- ``keep_file(project_id, target)`` before replacing or deleting a file, and
  ``keep(project_id, content)`` (or ``keep_file`` after writing) for every
  revision a record names. Every revision a ``ProjectChange`` or clash
  names is therefore readable with ``read``.
- Blobs are written (fsynced, renamed, folder fsynced) before the record that
  names them commits, so a crash leaves at worst an orphan, never a record
  that points at nothing.

Keys are the SHA-256 content revisions the file API already uses
(``workspace_files.file_revision``). The store lives outside every project
folder (``<data>/project-versions/<project id>/``), so Git maintenance,
history rewrites, or an agent's commands in the project cannot remove it.

Cleanup (``sweep``) is mark-and-sweep. A blob stays while any retained
record names it (``referenced_revisions``) and for ``UNREFERENCED_GRACE_S``
after it was last kept; keeping an existing blob again refreshes that time,
which covers the moment between keeping a version and committing the record
that names it. Keeping and sweeping a project exclude each other through an
advisory file lock on the project's store folder (``_project_lock``), which
holds across threads and processes: a sweep reads the references and removes
blobs while it holds the lock exclusively, so a writer's refresh or rewrite
of a blob happens wholly before or wholly after that sweep. Folders of
projects that no longer exist (deleted past recovery) are removed after the
same grace.
"""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import fcntl
import hashlib
import logging
import os
import shutil
import time
import uuid
import zlib
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from app import storage_io, workspace_files
from app.config import get_settings

log = logging.getLogger(__name__)

STORE_DIRNAME = "project-versions"
LOCK_NAME = ".lock"
ASIDE_DIRNAME = "aside"
# Long enough that a version replaced without a record naming it (a direct
# write, a file that predates this store) is no longer the base of any edit
# still on its way.
UNREFERENCED_GRACE_S = 7 * 24 * 3600
SWEEP_INTERVAL_S = 6 * 3600
SWEEP_STARTUP_DELAY_S = 120
# Versions are bounded by what the file API accepts at all.
MAX_VERSION_BYTES = workspace_files.WRITE_MAX


def _store_root() -> Path:
  return Path(get_settings().data_dir) / STORE_DIRNAME


def _project_dir(project_id: str) -> Path:
  name = str(project_id)
  if not name or "/" in name or name in (".", ".."):
    raise ValueError("invalid project id")
  return _store_root() / name


def _blob_path(project_id: str, revision: str) -> Path:
  return _project_dir(project_id) / revision[:2] / revision


def revision_of(content: bytes) -> str:
  return hashlib.sha256(content).hexdigest()


def _fsync_dir(folder: Path) -> None:
  fd = os.open(folder, os.O_RDONLY)
  try:
    os.fsync(fd)
  finally:
    os.close(fd)


@contextlib.contextmanager
def _project_lock(project_id: str, *, exclusive: bool) -> Iterator[Path]:
  """Hold the project's store lock: shared for keeping, exclusive for
  sweeping. Yields the project's store folder."""
  folder = _project_dir(project_id)
  folder.mkdir(parents=True, exist_ok=True)
  fd = os.open(folder / LOCK_NAME, os.O_RDWR | os.O_CREAT, 0o600)
  try:
    fcntl.flock(fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
    yield folder
  finally:
    os.close(fd)  # closing releases the lock


def keep(project_id: str, content: bytes) -> str:
  """Keep one version durably and return its revision.

  Idempotent: an existing blob only has its kept time refreshed. Raises
  ``OverflowError`` for content larger than the file API accepts and
  ``OSError`` when the store cannot be written; callers that keep before
  writing therefore fail before changing anything."""
  if len(content) > MAX_VERSION_BYTES:
    raise OverflowError("version is larger than a project file may be")
  revision = revision_of(content)
  blob = _blob_path(project_id, revision)
  with _project_lock(project_id, exclusive=False):
    if blob.is_file():
      os.utime(blob)
      return revision
    # atomic_write fsyncs the file before its rename; the folder fsync makes
    # the rename itself durable before the caller records the revision.
    storage_io.atomic_write(blob, zlib.compress(content, 6), mode=0o600)
    _fsync_dir(blob.parent)
  return revision


def keep_file(project_id: str, target: Path) -> str | None:
  """Keep the file's current content and return its revision; None when
  there is no regular file there. A file larger than any project version
  (only a process writing the folder directly can make one) is not kept,
  but its revision is still returned so callers record the truth."""
  try:
    if target.is_symlink() or not target.is_file():
      return None
    if target.stat().st_size > MAX_VERSION_BYTES:
      return workspace_files.file_revision(target)
    content = target.read_bytes()
  except OSError:
    return None
  if len(content) > MAX_VERSION_BYTES:
    return revision_of(content)
  return keep(project_id, content)


def holds(project_id: str, revision: str) -> bool:
  """Whether this version is kept (a file too large to keep never is)."""
  return workspace_files.REVISION_RE.fullmatch(revision) is not None and _blob_path(project_id, revision).is_file()


class Attempt:
  """One write attempt's private folder beside the store
  (``ASIDE_DIRNAME/<random name>``). What the attempt takes from a project
  (a file it removes, or what its rollback must check before putting an
  original back) and the copies it may have to restore wait here until the
  attempt settles. Only this attempt adds to its folder or removes it
  (``discard``), so a later attempt of the same request can never discard
  what this one holds. A folder left behind, by a crash or because an
  original could not be put back, is removed by ``sweep``
  ``UNREFERENCED_GRACE_S`` after its last change."""

  def __init__(self, project_id: str):
    self.folder = _project_dir(project_id) / ASIDE_DIRNAME / uuid.uuid4().hex
    self._count = 0

  def _slot(self) -> Path:
    self.folder.mkdir(parents=True, exist_ok=True)
    self._count += 1
    return self.folder / str(self._count)

  def take(self, path: Path) -> Path | None:
    """Move whatever is at ``path`` (a file, a folder or a link) into this
    attempt; None when nothing is there. Raises ``OSError`` with ``path``
    untouched when it cannot be moved."""
    slot = self._slot()
    try:
      os.rename(path, slot)
    except FileNotFoundError:
      return None
    return slot

  def link(self, path: Path) -> Path:
    """A hard link to the file at ``path``: the original, bytes and mode,
    without copying it (a file too large to keep a version of)."""
    slot = self._slot()
    os.link(path, slot)
    return slot

  def write(self, content: bytes, mode: int) -> Path:
    slot = self._slot()
    storage_io.atomic_write(slot, content, mode=mode)
    return slot

  def put_back(self, slot: Path, path: Path) -> bool:
    """Move ``slot`` to ``path`` unless something is there now: it never
    replaces anything. False when ``path`` is taken (``slot`` stays)."""
    storage_io.make_parent_folders(path)
    try:
      _rename_without_replacing(slot, path)
    except FileExistsError:
      return False
    return True

  def discard(self) -> None:
    shutil.rmtree(self.folder, ignore_errors=True)


_RENAME_NOREPLACE = 1
_AT_FDCWD = -100


def _rename_without_replacing(source: Path, target: Path) -> None:
  """``rename`` that fails with ``FileExistsError`` instead of replacing
  what is at ``target`` (Linux ``renameat2`` with ``RENAME_NOREPLACE``): the
  check and the move are one step, so nothing created meanwhile is lost."""
  libc = ctypes.CDLL(None, use_errno=True)
  renameat2 = libc.renameat2
  renameat2.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
  renameat2.restype = ctypes.c_int
  if renameat2(_AT_FDCWD, os.fsencode(source), _AT_FDCWD, os.fsencode(target), _RENAME_NOREPLACE) != 0:
    error = ctypes.get_errno()
    raise OSError(error, os.strerror(error), str(target))


def read(project_id: str, revision: str | None) -> bytes | None:
  """One kept version, or None when it was never kept (or no longer is)."""
  if not revision or not workspace_files.REVISION_RE.fullmatch(revision):
    return None
  try:
    content = zlib.decompress(_blob_path(project_id, revision).read_bytes())
  except (OSError, zlib.error):
    return None
  # A damaged blob must never be served as the version it names.
  return content if revision_of(content) == revision else None


@dataclass(frozen=True)
class SweepResult:
  removed: int
  kept: int
  removed_projects: int


def referenced_revisions(db, project_id: str) -> set[str]:
  """Every revision a retained record of this project names: change rows
  (saved, replaced and typed-on revisions), clashes (all their versions,
  whatever their state), and co-editing sessions' checkpoints (a session is
  rebuilt from its last one)."""
  from app import models
  found: set[str | None] = set()
  for row in db.query(
    models.ProjectChange.revision, models.ProjectChange.base_revision,
    models.ProjectChange.opened_revision,
  ).filter(models.ProjectChange.project_id == project_id):
    found.update(row)
  clash = models.ProjectEditClash
  for row in db.query(clash.base_revision, clash.kept_revision, clash.replaced_revision).filter(
    clash.project_id == project_id,
  ):
    found.update(row)
  found.update(revision for (revision,) in db.query(models.TextSessionCheckpoint.revision).filter(
    models.TextSessionCheckpoint.project_id == project_id,
  ))
  return {revision for revision in found if revision}


def _remove(blob: Path) -> None:
  """Delete one unreferenced blob (a separate step so tests can interleave)."""
  blob.unlink()


def sweep(*, now: float | None = None) -> SweepResult:
  """Remove blobs no retained record names and nobody kept recently."""
  from app import models
  from app.database import SessionLocal

  root = _store_root()
  if not root.is_dir():
    return SweepResult(0, 0, 0)
  now = time.time() if now is None else now
  cutoff = now - UNREFERENCED_GRACE_S
  removed = kept = removed_projects = 0
  for project_dir in sorted(p for p in root.iterdir() if p.is_dir()):
    project_id = project_dir.name
    with _project_lock(project_id, exclusive=True):
      # References are read under the lock: a record committed after this
      # point names a blob that a writer kept (and so refreshed) after it.
      with SessionLocal() as db:
        exists = db.get(models.Project, project_id) is not None
        referenced = referenced_revisions(db, project_id) if exists else set()
      if not exists:
        blobs = [p for p in project_dir.rglob("*") if p.is_file() and p.name != LOCK_NAME]
        if max((p.stat().st_mtime for p in blobs), default=0.0) < cutoff:
          shutil.rmtree(project_dir, ignore_errors=True)
          removed_projects += 1
        continue
      for aside in (project_dir / ASIDE_DIRNAME).glob("*"):
        try:
          if aside.stat().st_mtime < cutoff:
            shutil.rmtree(aside, ignore_errors=True)
        except FileNotFoundError:
          continue  # its attempt settled and removed it meanwhile (``Attempt.discard``)
      for blob in project_dir.glob("*/*"):
        if blob.parent.name == ASIDE_DIRNAME:
          continue
        name = blob.name
        # An interrupted keep leaves only its temp file; it names nothing.
        temp = storage_io.is_atomic_write_temp_name(name)
        if name in referenced or not (temp or workspace_files.REVISION_RE.fullmatch(name)):
          kept += 1
          continue
        try:
          if blob.stat().st_mtime >= cutoff:
            kept += 1
            continue
          _remove(blob)
          removed += 1
        except OSError:
          continue
  return SweepResult(removed, kept, removed_projects)


async def supervise() -> None:
  """Sweep a while after boot, then every ``SWEEP_INTERVAL_S``. Each pass
  first writes accepted co-editing typing no session holds any more, so the
  file (and its kept version) has it, then prunes what nobody can need."""
  await asyncio.sleep(SWEEP_STARTUP_DELAY_S)
  while True:
    try:
      from app import text_sessions
      await text_sessions.recover_unsaved()
      await asyncio.to_thread(text_sessions.prune_history)
      result = await asyncio.to_thread(sweep)
      if result.removed or result.removed_projects:
        log.info("project versions swept: %s", result)
    except asyncio.CancelledError:
      raise
    except Exception:
      log.exception("project version sweep failed")
    await asyncio.sleep(SWEEP_INTERVAL_S)
