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
import ctypes
import errno
import fcntl
import hashlib
import json
import logging
import os
import shutil
import stat
import tempfile
import time
import uuid
import zlib
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from app import storage_io, workspace_files
from app.config import get_settings
from app.path_utils import NAME_MAX_BYTES

log = logging.getLogger(__name__)

STORE_DIRNAME = "project-versions"
LOCK_NAME = ".lock"
ASIDE_DIRNAME = "aside"
# In an attempt's folder: the slots it holds beside their paths (``Attempt``).
BESIDE_RECORD = "beside.jsonl"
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
  there is no regular file there. A file larger than any project version is
  not kept here (a write that replaces it keeps it whole first:
  ``keep_original``), but its revision is still returned so callers record
  the truth."""
  try:
    if target.is_symlink() or not target.is_file():
      return None
    size = target.stat().st_size
    if size > MAX_VERSION_BYTES:
      return workspace_files.file_revision(target)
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
          return digest.hexdigest()
        content += extra
  except OSError:
    return None
  return keep(project_id, content)


class Attempt:
  """One write attempt's private folder beside the store
  (``ASIDE_DIRNAME/<random name>``). What the attempt takes from a project
  (a file it removes, or what its rollback must check before putting an
  original back) and the copies it may have to restore wait here until the
  attempt settles. Only this attempt adds to its folder or removes it
  (``discard``), so a later attempt of the same request can never discard
  what this one holds. A folder left behind, by a crash or because an
  original could not be put back, is removed by ``sweep``
  ``UNREFERENCED_GRACE_S`` after its last change.

  A project's files may be on another filesystem than the store, and a
  rename never crosses filesystems: what this attempt takes from there
  waits beside its own path instead (``_temp_beside``), and an original it
  puts back from the store goes over as a copy on the destination's
  filesystem (``_copy_beside``: a temp file this attempt creates itself),
  placed by the same no-replace step. A slot beside its path is recorded in
  the attempt's folder (``BESIDE_RECORD``: its name and the identity of what
  was moved there) before the move, so an attempt left behind still owns
  it: ``where`` names it, and ``sweep`` removes it with the attempt's
  folder, only while that name still holds what the attempt put there."""

  def __init__(self, project_id: str):
    self.folder = _project_dir(project_id) / ASIDE_DIRNAME / uuid.uuid4().hex
    self._count = 0
    self._beside: list[Path] = []  # slots on another filesystem, beside their path
    self._recorded: dict[Path, tuple[int, int]] = {}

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
    except OSError as exc:
      if exc.errno != errno.EXDEV:
        raise
      slot = _temp_beside(path)
      try:
        self._record_beside(slot, os.lstat(path))
        _rename_without_replacing(path, slot)
      except FileNotFoundError:
        return None
      self._beside.append(slot)
      moved = os.lstat(slot)
      if (moved.st_dev, moved.st_ino) != self._recorded[slot]:
        self._record_beside(slot, moved)  # swapped in between: what is there is what was taken
    return slot

  def _record_beside(self, slot: Path, found: os.stat_result) -> None:
    """Note, durably, that ``slot`` will hold the object ``found`` names."""
    self._recorded[slot] = (found.st_dev, found.st_ino)
    line = json.dumps({"slot": str(slot), "dev": found.st_dev, "ino": found.st_ino}) + "\n"
    fd = os.open(self.folder / BESIDE_RECORD, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
      os.write(fd, line.encode())
      os.fsync(fd)
    finally:
      os.close(fd)

  def write(self, content: bytes, mode: int) -> Path:
    slot = self._slot()
    storage_io.atomic_write(slot, content, mode=mode)
    return slot

  def put_back(self, slot: Path, path: Path) -> bool:
    """Move ``slot`` to ``path`` unless something is there now: it never
    replaces anything. False when ``path`` is taken (``slot`` stays). A
    slot on another filesystem than ``path`` (a file this attempt wrote, or
    a large original in the store) is copied to a temp file beside
    ``path`` first, and that copy is moved in by the same step; the slot
    stays where it is."""
    storage_io.make_parent_folders(path)
    try:
      _rename_without_replacing(slot, path)
    except FileExistsError:
      return False
    except OSError as exc:
      if exc.errno != errno.EXDEV:
        raise
      temp, made = _copy_beside(slot, path)
      try:
        _rename_without_replacing(temp, path)
      except FileExistsError:
        _remove_own(temp, made)
        return False
      except BaseException:
        _remove_own(temp, made)
        raise
      return True
    if slot in self._beside:
      self._beside.remove(slot)
    return True

  def drop(self, slot: Path) -> None:
    """Remove what this attempt took into ``slot``: it is no longer needed."""
    if slot.is_dir() and not slot.is_symlink():
      shutil.rmtree(slot, ignore_errors=True)
    else:
      with contextlib.suppress(OSError):
        slot.unlink()
    if slot in self._beside:
      self._beside.remove(slot)

  def where(self) -> str:
    """Where what this attempt still holds waits: its folder, and any
    slots beside their paths."""
    return ", ".join(str(place) for place in (self.folder, *self._beside))

  def discard(self) -> None:
    for slot in list(self._beside):
      self.drop(slot)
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


def _originals(project_id: str) -> Path:
  return _project_dir(project_id) / ORIGINALS_DIRNAME


def _room_to_copy(size: int) -> bool:
  """Whether copying ``size`` bytes leaves the data volume above the line
  below which it counts as low on space (the line agent copies respect)."""
  from app.resource_pressure import disk_status
  status = disk_status(get_settings().data_dir)
  pressure = status["pressure"]
  if pressure.get("state") == "unknown":
    return True
  return int(status["facts"]["free_bytes"]) - size >= int(pressure["constrained_below_bytes"])


def _link_or_copy(source: Path, dest: Path) -> None:
  """``dest`` becomes ``source`` itself (a hard link) or, on another volume,
  a durable copy with its mode and times."""
  try:
    os.link(source, dest, follow_symlinks=False)
    return
  except OSError:
    pass
  if not _room_to_copy(source.stat().st_size):
    raise NoRoomToKeep("not enough free space to keep a copy of the file")
  _copy_durably(source, dest)


def _copy_durably(source: Path, dest: Path) -> None:
  """``dest`` becomes a copy of ``source``, mode and times, on disk."""
  shutil.copy2(source, dest, follow_symlinks=False)
  fd = os.open(dest, os.O_RDONLY)
  try:
    os.fsync(fd)
  finally:
    os.close(fd)


def _temp_stem(path: Path) -> str:
  return os.fsencode(path.name)[:NAME_MAX_BYTES - 14].decode("utf-8", errors="ignore") or "file"


def _temp_beside(path: Path) -> Path:
  """A fresh name beside ``path``, so on its filesystem, shaped like an
  atomic write's temp file (``storage_io.is_atomic_write_temp_name``). Not
  reserved: only a no-replace rename may put something there."""
  return path.parent / f".{_temp_stem(path)}.{os.urandom(4).hex()}.tmp"


def _copy_beside(source: Path, path: Path) -> tuple[Path, tuple[int, int]]:
  """Copy ``source`` (bytes, mode and times, synced) into a temp file this
  call creates beside ``path``, on its filesystem: created exclusively, so
  never a file someone else holds, and written only through its own handle.
  Returns the temp file and its identity (``_remove_own``)."""
  fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{_temp_stem(path)}.", suffix=".tmp")
  temp = Path(name)
  made = os.fstat(fd)
  made_id = (made.st_dev, made.st_ino)
  try:
    with os.fdopen(fd, "wb") as out, open(source, "rb") as src:
      shutil.copyfileobj(src, out, 1024 * 1024)
      out.flush()
      found = os.fstat(src.fileno())
      os.fchmod(out.fileno(), found.st_mode & 0o7777)
      os.utime(out.fileno(), ns=(found.st_atime_ns, found.st_mtime_ns))
      os.fsync(out.fileno())
  except BaseException:
    _remove_own(temp, made_id)
    raise
  return temp, made_id


def _remove_own(path: Path, identity: tuple[int, int]) -> None:
  """Remove ``path`` only while it is still the file ``identity`` names."""
  with contextlib.suppress(OSError):
    found = os.lstat(path)
    if (found.st_dev, found.st_ino) == identity:
      path.unlink()


def _sweep_beside(attempt_folder: Path) -> None:
  """Remove the slots an attempt left beside their paths (``Attempt``):
  each only while its name still holds the object the attempt recorded."""
  owned: dict[str, tuple[int, int]] = {}
  try:
    lines = (attempt_folder / BESIDE_RECORD).read_text().splitlines()
  except OSError:
    return
  for line in lines:
    try:
      entry = json.loads(line)
      owned[str(entry["slot"])] = (int(entry["dev"]), int(entry["ino"]))
    except (ValueError, KeyError, TypeError):
      continue  # a line a crash cut short names nothing
  for slot, identity in owned.items():
    try:
      found = os.lstat(slot)
    except OSError:
      continue
    if (found.st_dev, found.st_ino) != identity:
      continue
    if stat.S_ISDIR(found.st_mode):
      shutil.rmtree(slot, ignore_errors=True)
    else:
      with contextlib.suppress(OSError):
        os.unlink(slot)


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


def keep_original(project_id: str, target: Path, *, txn_id: str, path: str) -> Kept | None:
  """Keep the file a write is about to replace or remove, whatever its
  size; None when there is no regular file there. ``txn_id`` and ``path``
  are what the write's change row records.

  A file within ``MAX_VERSION_BYTES`` is kept as a version (``keep_file``).
  A larger one is kept whole as ``originals/<revision>.<change>.<nonce>/file``
  (see the module docstring). Raises ``NoRoomToKeep`` when only a copy would do
  and there is no room for it, and ``OSError`` when the store cannot be
  written: the caller has changed nothing yet."""
  try:
    if target.is_symlink() or not target.is_file():
      return None
    size = target.stat().st_size
  except OSError:
    return None
  if size <= MAX_VERSION_BYTES:
    revision = keep_file(project_id, target)
    return Kept(revision) if revision is not None else None
  originals = _originals(project_id)
  with _project_lock(project_id, exclusive=False):
    originals.mkdir(exist_ok=True)
    # Kept in a folder of its own, renamed into place whole: the folder's
    # time is when the original was kept, whatever the file's own times.
    staging = Path(tempfile.mkdtemp(dir=originals, prefix=".keep-"))
    try:
      _link_or_copy(target, staging / ORIGINAL_NAME)
      revision = workspace_files.file_revision(staging / ORIGINAL_NAME)
      if revision is None:  # something other than a file was swapped in
        shutil.rmtree(staging)
        return None
      kept = originals / f"{revision}.{_change_key(txn_id, path)}.{os.urandom(8).hex()}"
      os.rename(staging, kept)
    except BaseException:
      shutil.rmtree(staging, ignore_errors=True)
      raise
    _fsync_dir(originals)
  return Kept(revision, kept / ORIGINAL_NAME)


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
      if not _room_to_copy(original.stat().st_size):
        raise NoRoomToKeep("not enough free space to put a copy of the file back")
      temp, made = _copy_beside(original, target)
      try:
        os.replace(temp, target)
      except BaseException:
        _remove_own(temp, made)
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
      for aside in (project_dir / ASIDE_DIRNAME).glob("*"):
        try:
          record = aside / BESIDE_RECORD
          changed = max(aside.stat().st_mtime, record.stat().st_mtime if record.exists() else 0.0)
          if changed < cutoff:
            _sweep_beside(aside)
            shutil.rmtree(aside, ignore_errors=True)
        except FileNotFoundError:
          continue  # its attempt settled and removed it meanwhile (``Attempt.discard``)
      for blob in project_dir.glob("*/*"):
        if blob.parent.name in (ASIDE_DIRNAME, ORIGINALS_DIRNAME):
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
