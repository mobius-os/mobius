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

- ``keep_original(project_id, target, ...)`` before replacing or deleting a file, and
  ``keep(project_id, content)`` (or ``keep_file`` after writing) for every
  revision a record names. Every revision a ``ProjectChange`` or clash
  names is therefore readable with ``read``, except a large original (below),
  which ``original_for`` finds from its change row for its grace.
- Blobs are written (fsynced, renamed, folder fsynced) before the record that
  names them commits, so a crash leaves at worst an orphan, never a record
  that points at nothing.

A file too large for a version (over ``MAX_VERSION_BYTES``; data folders
hold such files) is kept whole instead, just before a write replaces or
removes it (``keep_original``): the original file itself, in a folder of its
own under ``originals/`` (two files with the same bytes but their own modes
and times are two originals), linked when it can be (the write then renames
over it or removes it, so the link costs no space the file did not use) and
copied, mode and all, when it cannot. Such an original is a backup for
``UNREFERENCED_GRACE_S`` after it was kept, whatever records name it, not
history: it can be put back (``restore_original``). The change row of the
write names its revision as its ``base_revision``, and its transaction and
path name this file's own original among others with the same bytes
(``original_for``). A linked original is the file itself, so a process that
still holds the file open and writes to it after the change writes into the
backup; without it those writes would go to a file no name reaches.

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
import errno
import fcntl
import hashlib
import logging
import os
import shutil
import tempfile
import time
import zlib
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from app import storage_io, workspace_files
from app.config import get_settings

log = logging.getLogger(__name__)

STORE_DIRNAME = "project-versions"
LOCK_NAME = ".lock"
# Long enough that a version replaced without a record naming it (a direct
# write, a file that predates this store) is no longer the base of any edit
# still on its way.
UNREFERENCED_GRACE_S = 7 * 24 * 3600
SWEEP_INTERVAL_S = 6 * 3600
SWEEP_STARTUP_DELAY_S = 120
# Versions are bounded by what the file API accepts at all.
MAX_VERSION_BYTES = workspace_files.WRITE_MAX
# Larger files a write replaced or removed, kept whole (``keep_original``).
ORIGINALS_DIRNAME = "originals"
ORIGINAL_NAME = "file"


class NoRoomToKeep(OSError):
  """Keeping a large original would need a copy that takes the data volume
  below its low-space line (``resource_pressure``)."""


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

  Idempotent: refresh a good copy's kept time; replace a damaged one. Raises
  ``OverflowError`` for content larger than the file API accepts and
  ``OSError`` when the store cannot be written; callers that keep before
  writing therefore fail before changing anything."""
  if len(content) > MAX_VERSION_BYTES:
    raise OverflowError("version is larger than a project file may be")
  revision = revision_of(content)
  blob = _blob_path(project_id, revision)
  with _project_lock(project_id, exclusive=False):
    # Merely finding the file does not mean a rollback can read it.
    if blob.is_file() and read(project_id, revision) is not None:
      os.utime(blob)
      return revision
    # atomic_write fsyncs the file before its rename; the folder fsync makes
    # the rename itself durable before the caller records the revision.
    storage_io.atomic_write(blob, zlib.compress(content, 6), mode=0o600)
    _fsync_dir(blob.parent)
  return revision


def kept_bytes_at_most(size: int) -> int:
  """The most keeping a version of ``size`` bytes writes: compression adds
  a few bytes to content it cannot shrink."""
  return size + size // 1024 + 64


def keeping_bytes(project_id: str, versions: dict[str, int]) -> int:
  """At most what keeping ``versions`` (revision -> size) adds to the
  volume: each one not kept yet, compressed at worst, and each store folder
  that keeping makes. A version kept already writes nothing."""
  needed = 0
  folders: set[Path] = set()
  for revision, size in versions.items():
    blob = _blob_path(project_id, revision)
    if blob.is_file():
      continue
    needed += storage_io.on_volume(kept_bytes_at_most(size))
    folders.update(storage_io.missing_parent_folders(blob))
  return needed + len(folders) * storage_io.BLOCK_BYTES


def keeps_file_of(size: int) -> bool:
  """Whether ``keep_file`` keeps a file of ``size`` bytes: only a process
  writing the folder directly can make one larger than any project version."""
  return size <= MAX_VERSION_BYTES


def _read_version(target: Path) -> tuple[str, bytes | None] | None:
  """The file's revision and content now (None for the content of one larger
  than any project version); None when there is no regular file there."""
  try:
    if target.is_symlink() or not target.is_file():
      return None
    size = target.stat().st_size
    if not keeps_file_of(size):
      revision = workspace_files.file_revision(target)
      return (revision, None) if revision is not None else None
    with target.open("rb") as source:
      # A direct writer can grow the file after the size check. Hash
      # the rest on the same handle without buffering the whole file.
      content = source.read(size + 1)
      if len(content) > size:
        extra = source.read(MAX_VERSION_BYTES - size)
        if len(content) + len(extra) > MAX_VERSION_BYTES:
          digest = hashlib.sha256(content)
          digest.update(extra)
          for chunk in iter(lambda: source.read(128 * 1024), b""):
            digest.update(chunk)
          return digest.hexdigest(), None
        content += extra
  except OSError:
    return None
  return revision_of(content), content


def keep_file(project_id: str, target: Path) -> str | None:
  """Keep the file's current content and return its revision; None when
  there is no regular file there. A file larger than any project version is
  not kept here (``keeps_file_of``; a write that replaces it keeps it whole
  first: ``keep_original``), but its revision is still returned so callers
  record the truth."""
  found = _read_version(target)
  if found is None:
    return None
  revision, content = found
  return revision if content is None else keep(project_id, content)


def _stored_size_limit(size: int) -> int:
  """The largest zlib stream ``keep`` can write for ``size`` input bytes
  (zlib's ``compressBound``)."""
  return size + (size >> 12) + (size >> 14) + (size >> 25) + 13


def _originals(project_id: str) -> Path:
  return _project_dir(project_id) / ORIGINALS_DIRNAME


def original_folders_bytes(project_id: str, count: int) -> int:
  """What the folders of ``count`` large originals put on the volume: each
  is kept in one of its own (``keep_original``)."""
  if not count:
    return 0
  # An original's folder and any above it that the first one makes.
  above = storage_io.missing_parent_folders(_originals(project_id) / "original")
  return (count + len(above)) * storage_io.BLOCK_BYTES


def _room_to_copy(size: int) -> bool:
  """Whether copying ``size`` bytes leaves the data volume above the line
  below which it counts as low on space (the line agent copies respect)."""
  from app.resource_pressure import disk_status
  status = disk_status(get_settings().data_dir)
  pressure = status["pressure"]
  if pressure.get("state") == "unknown":
    return True
  return int(status["facts"]["free_bytes"]) - size >= int(pressure["constrained_below_bytes"])


def room_to_copy(size: int) -> bool:
  """Whether keeping a large original of ``size`` bytes as a copy leaves
  the data volume above its low-space line (``keep_original``)."""
  return _room_to_copy(size)


def links_into_store(source: Path) -> bool:
  """Whether a large original of ``source`` is expected to be kept as a
  link (``keep_original``), which takes no new room: it is on the volume
  the store is on. Otherwise keeping it takes a copy of its full size."""
  folder = _store_root()
  while not folder.exists() and folder != folder.parent:
    folder = folder.parent
  try:
    return os.stat(source, follow_symlinks=False).st_dev == folder.stat().st_dev
  except OSError:
    return False


def _link_or_copy(source: Path, dest: Path, *, may_copy: bool = True) -> None:
  """``dest`` becomes ``source`` itself (a hard link) or, on another volume,
  a durable copy with its mode and times. ``may_copy=False``: only a link
  was planned, so a copy is refused (``NoRoomToKeep``)."""
  try:
    os.link(source, dest, follow_symlinks=False)
    return
  except OSError:
    pass
  if not may_copy:
    raise NoRoomToKeep("a link was planned, and a copy would take room nobody set aside")
  if not _room_to_copy(source.stat().st_size):
    raise NoRoomToKeep("not enough free space to keep a copy of the file")
  shutil.copy2(source, dest, follow_symlinks=False)
  fd = os.open(dest, os.O_RDONLY)
  try:
    os.fsync(fd)
  finally:
    os.close(fd)


@dataclass(frozen=True)
class Kept:
  """What ``keep_original`` kept of a file a write is about to replace or
  remove: its revision, and for a file too large for a version, the
  original itself (this file's own, whatever other files hold the same
  bytes), which ``restore_original`` or ``discard_original`` takes."""
  revision: str
  original: Path | None = None


def _change_key(txn_id: str, path: str) -> str:
  """What names a large original after the change row of its write: the
  row's transaction and path."""
  return hashlib.sha256(f"{txn_id}\0{path}".encode()).hexdigest()[:32]


def keep_original(
  project_id: str, target: Path, *, planned: str | None, txn_id: str, path: str, may_copy: bool = True,
) -> Kept | None:
  """Keep the file a write is about to replace or remove, whatever its
  size; None when there is no regular file there. ``txn_id`` and ``path``
  are what the write's change row records. ``planned`` is the revision the
  write was planned on: a file that holds another one now is not kept, and
  its revision says so (the write is not made, and room was set aside only
  for the planned one).

  A file within ``MAX_VERSION_BYTES`` is kept as a version (``keep_file``).
  A larger one is kept whole as ``originals/<revision>.<change>.<nonce>/file``
  (see the module docstring). Raises ``NoRoomToKeep`` when only a copy would do
  and there is no room for it (or, with ``may_copy=False``, whenever only a
  copy would do: a link was planned), and ``OSError`` when the store cannot
  be written: the caller has changed nothing yet."""
  try:
    if target.is_symlink() or not target.is_file():
      return None
    size = target.stat().st_size
  except OSError:
    return None
  if size <= MAX_VERSION_BYTES:
    found = _read_version(target)
    if found is None:
      return None
    revision, content = found
    if revision == planned and content is not None:
      keep(project_id, content)
    return Kept(revision)
  originals = _originals(project_id)
  with _project_lock(project_id, exclusive=False):
    originals.mkdir(exist_ok=True)
    # Kept in a folder of its own, renamed into place whole: the folder's
    # time is when the original was kept, whatever the file's own times.
    staging = Path(tempfile.mkdtemp(dir=originals, prefix=".keep-"))
    try:
      _link_or_copy(target, staging / ORIGINAL_NAME, may_copy=may_copy)
      revision = workspace_files.file_revision(staging / ORIGINAL_NAME)
      if revision is None:  # something other than a file was swapped in
        shutil.rmtree(staging)
        return None
      if revision != planned:
        shutil.rmtree(staging)
        return Kept(revision)
      kept = originals / f"{revision}.{_change_key(txn_id, path)}.{os.urandom(8).hex()}"
      os.rename(staging, kept)
    except BaseException:
      shutil.rmtree(staging, ignore_errors=True)
      raise
    _fsync_dir(originals)
  return Kept(revision, kept / ORIGINAL_NAME)


def originals_held(project_id: str) -> dict[str, int]:
  """Every large original the store holds for a project now, by the name of
  its folder, with what it takes on the volume (a link too: once the live
  file is replaced, the store is all that holds those bytes)."""
  held: dict[str, int] = {}
  for original in _originals(project_id).glob(f"[!.]*/{ORIGINAL_NAME}"):
    with contextlib.suppress(OSError):
      held[original.parent.name] = storage_io.on_volume(original.stat().st_size)
  return held


def original_for(project_id: str, *, txn_id: str | None, path: str | None, revision: str | None) -> Path | None:
  """The large original (``keep_original``) a change row names by its
  ``txn_id``, ``path`` and ``base_revision``, or None when none is kept (any
  more). Only a retry that reuses a transaction id for the same path and
  original keeps two; the later one is the one its row names."""
  if not (txn_id and path and revision and workspace_files.REVISION_RE.fullmatch(revision)):
    return None
  pattern = f"{revision}.{_change_key(txn_id, path)}.*/{ORIGINAL_NAME}"
  found = [kept for kept in _originals(project_id).glob(pattern) if kept.is_file()]
  return max(found, key=lambda kept: kept.parent.stat().st_mtime, default=None)


def restore_original(project_id: str, original: Path, target: Path) -> None:
  """Put a large original (``keep_original``) back at ``target``: its
  bytes, mode and times. On the store's volume the original itself
  moves back, so no file is left linked to it or to another; on another
  volume it is copied, and the backup stays as it is. Raises
  ``NoRoomToKeep`` when only a copy would do and there is no room for it,
  and ``OSError`` when it is not kept (any more). Callers hold the
  project's source lock."""
  with _project_lock(project_id, exclusive=False):
    try:
      os.replace(original, target)
    except OSError as exc:
      if exc.errno != errno.EXDEV:
        raise
      # A name the direct-edit watcher passes over, like any atomic write.
      temp = target.parent / f".{target.name[:200]}.{os.urandom(4).hex()}.tmp"
      _link_or_copy(original, temp)
      try:
        os.replace(temp, target)
      except BaseException:
        temp.unlink(missing_ok=True)
        raise
    else:
      with contextlib.suppress(OSError):
        original.parent.rmdir()
    _fsync_dir(target.parent)


def discard_original(project_id: str, original: Path) -> None:
  """Drop a large original whose write was never made: still linked to the
  live file, it would change with it."""
  with _project_lock(project_id, exclusive=False):
    shutil.rmtree(original.parent, ignore_errors=True)


def read(project_id: str, revision: str | None) -> bytes | None:
  """One kept version, or None when it was never kept (or no longer is).

  Both the stored bytes and their inflated content are bounded by what
  ``keep`` can have written, so a damaged blob costs at most one version's
  memory and reads as missing (and ``keep`` then replaces it)."""
  if not revision or not workspace_files.REVISION_RE.fullmatch(revision):
    return None
  stored_limit = _stored_size_limit(MAX_VERSION_BYTES)
  try:
    with _blob_path(project_id, revision).open("rb") as blob:
      stored = blob.read(stored_limit + 1)
    if len(stored) > stored_limit:
      return None
    inflate = zlib.decompressobj()
    content = inflate.decompress(stored, MAX_VERSION_BYTES + 1)
  except (OSError, zlib.error):
    return None
  if len(content) > MAX_VERSION_BYTES or not inflate.eof:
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


def _past_grace(project_dir: Path, cutoff: float) -> bool:
  """Only remove a deleted project after checking every kept file."""
  def unreadable(error: OSError) -> None:
    raise error

  for folder, _, names in os.walk(project_dir, onerror=unreadable):
    for name in names:
      if name != LOCK_NAME and (Path(folder) / name).stat().st_mtime >= cutoff:
        return False
  return True


def sweep(*, now: float | None = None) -> SweepResult:
  """Remove blobs no retained record names and nobody kept recently, and
  large originals kept longer ago than the grace."""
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
        try:
          if _past_grace(project_dir, cutoff):
            shutil.rmtree(project_dir)
            removed_projects += 1
        except OSError:
          log.warning("Could not sweep deleted project %s", project_id, exc_info=True)
        continue
      for blob in project_dir.glob("*/*"):
        if blob.parent.name == ORIGINALS_DIRNAME:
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
      originals = project_dir / ORIGINALS_DIRNAME
      for entry in originals.iterdir() if originals.is_dir() else ():
        # A backup for the grace, named or not; an interrupted keep's
        # staging folder goes after the same time.
        try:
          if entry.stat().st_mtime >= cutoff:
            kept += 1
            continue
        except OSError:
          continue
        shutil.rmtree(entry, ignore_errors=True)
        removed += 1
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
