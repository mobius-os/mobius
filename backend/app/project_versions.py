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
import logging
import os
import shutil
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
# In a project's store folder: the write attempts on the store's volume (``Attempt``).
ASIDE_DIRNAME = "aside"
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


class Attempt:
  """One write attempt's private holding folder: what the attempt takes
  from a project (a file it removes, or what its rollback must check before
  putting an original back) and the copies it may have to restore wait
  there until the attempt settles.

  A thing is only ever moved within its own volume, by one rename, into a
  folder this attempt made beforehand (``_holding_area``): in the store
  when the file is on the store's volume, otherwise in a hidden folder
  (``HOLDING_DIRNAME``) at the top of the file's volume within the data
  folder, outside every project. So the attempt owns its folder before
  anything moves, and once a rename succeeds there is nothing left to
  record: what was moved is in the attempt's folder, and from then on only
  the attempt's explicit outcome (put it back, drop it, or leave it) settles
  it. Renaming or deleting project folders never reaches it. When the only
  such place would be inside the project (the project, or the folder
  holding the file, is a volume of its own), ``take`` refuses and nothing
  moves; a writer calls ``prepare`` for every path it will write or take
  before changing any, so what it publishes can always be taken back.

  Only this attempt adds to its folders or removes them (``discard``), so a
  later attempt of the same request can never discard what this one holds.
  A folder left behind, by a crash or because an original could not be put
  back, is removed by ``sweep`` ``UNREFERENCED_GRACE_S`` after the attempt
  began (its name says when); a removal that fails is tried again at the
  next sweep."""

  def __init__(self, project_id: str, root: Path):
    self.project_id = str(project_id)
    self.root = Path(root)
    self.name = f"{int(time.time())}-{uuid.uuid4().hex}"
    self._folders: dict[int, Path] = {}  # by volume (device): this attempt's folder there
    self._renames_from: set[Path] = set()  # folders a rename into those was made from (``prepare``)
    self._count = 0

  def _slot_on(self, device: int, folder: Path) -> Path:
    """A fresh name in this attempt's folder on ``device`` (``folder``, the
    one holding the path the slot is for, is on it). The attempt's folder
    is made, and checked to be on that volume, first."""
    held = self._held_on(device, folder)
    self._count += 1
    return held / str(self._count)

  def prepare(self, path: Path) -> None:
    """Make sure this attempt can take, and so undo, whatever it will put
    at ``path`` (or take from there), before anything changes: its folder
    on ``path``'s volume is made, and a rename from ``path``'s folder into
    it is made for real (``_try_rename``), so a boundary no device number
    shows (a bind mount of the same filesystem) is met here, not by a
    rollback. Raises ``OSError`` when there is no such place; the caller
    then changes nothing."""
    folder = path.parent
    while not folder.exists() and folder != folder.parent:
      folder = folder.parent  # a new file's folders are made under this one
    if folder in self._renames_from:
      return
    held = self._held_on(_device(folder), folder)
    _try_rename(folder, held)
    self._renames_from.add(folder)

  def _held_on(self, device: int, folder: Path) -> Path:
    held = self._folders.get(device)
    if held is None:
      area = _holding_area(self.project_id, folder, device, self.root)
      area.mkdir(parents=True, exist_ok=True)
      held = area / self.name
      held.mkdir(mode=0o700)
      if _device(held) != device:
        held.rmdir()
        raise OSError(errno.EXDEV, "no holding folder on the file's volume", str(folder))
      self._folders[device] = held
    return held

  def _slot_for(self, path: Path) -> Path:
    return self._slot_on(_device(path.parent), path.parent)

  def take(self, path: Path) -> Path | None:
    """Move whatever is at ``path`` (a file, a folder or a link) into this
    attempt; None when nothing is there. Raises ``OSError`` with ``path``
    untouched when it cannot be moved."""
    try:
      device = _device(path.parent)
    except FileNotFoundError:
      return None  # its folder is gone, and so is the path
    slot = self._slot_on(device, path.parent)
    try:
      os.rename(path, slot)  # within one volume: it moves, or nothing does
    except FileNotFoundError:
      return None
    return slot

  def write(self, content: bytes, mode: int, path: Path) -> Path:
    """A new file of ``content`` in this attempt, on ``path``'s volume, to
    be put back there (``put_back``)."""
    slot = self._slot_for(path)
    storage_io.atomic_write(slot, content, mode=mode)
    return slot

  def put_back(self, slot: Path, path: Path) -> bool:
    """Move ``slot`` to ``path`` unless something is there now: it never
    replaces anything. False when ``path`` is taken (``slot`` stays). A
    slot on another volume than ``path`` (a large original in the store)
    is first copied into this attempt's folder on ``path``'s volume, a file
    the copy creates itself, and that copy is moved in by the same step;
    the slot stays where it is."""
    storage_io.make_parent_folders(path)
    try:
      _rename_without_replacing(slot, path)
      return True
    except FileExistsError:
      return False
    except OSError as exc:
      if exc.errno != errno.EXDEV:
        raise
    copy = self._slot_for(path)
    _copy_new(slot, copy)
    try:
      _rename_without_replacing(copy, path)
    except FileExistsError:
      self.drop(copy)
      return False
    return True

  def drop(self, slot: Path) -> None:
    """Remove what this attempt took into ``slot``: it is no longer needed."""
    if slot.is_dir() and not slot.is_symlink():
      shutil.rmtree(slot, ignore_errors=True)
    else:
      with contextlib.suppress(OSError):
        slot.unlink()

  def where(self) -> str:
    """Where what this attempt still holds waits: its folders."""
    return ", ".join(str(folder) for folder in self._folders.values()) or "nowhere"

  def discard(self) -> None:
    for folder in self._folders.values():
      shutil.rmtree(folder, ignore_errors=True)  # what is left goes with the sweep


def _try_rename(folder: Path, held: Path) -> None:
  """Rename a new empty file from ``folder`` into ``held`` (an attempt's
  folder), and remove it: whether a rename between them works at all is
  only known by making one. Raises ``OSError`` when it does not; the file
  is removed either way. Named like an atomic write's temp file
  (``storage_io.is_atomic_write_temp_name``), which watchers pass over."""
  fd, name = tempfile.mkstemp(dir=folder, prefix=".attempt-check.", suffix=".tmp")
  os.close(fd)
  probe = Path(name)
  try:
    os.rename(probe, held / probe.name)
  except OSError as exc:
    with contextlib.suppress(OSError):
      probe.unlink()
    raise OSError(exc.errno, "no place outside the project that a rename from the file's folder reaches", str(folder)) from exc
  (held / probe.name).unlink()


# On a volume other than the store's: the folder, at the top of that volume
# within the data folder, that holds write attempts (``Attempt``).
HOLDING_DIRNAME = ".project-attempts"


def _device(path: Path) -> int:
  return os.stat(path).st_dev


def _volume_top(folder: Path, device: int) -> Path | None:
  """The topmost folder within the data folder, on the way to ``folder``,
  that is on ``device``; None when ``folder`` is outside the data folder."""
  data = Path(get_settings().data_dir).resolve()
  try:
    parts = Path(os.path.realpath(folder)).relative_to(data).parts
  except ValueError:
    return None
  for depth in range(len(parts) + 1):
    candidate = data.joinpath(*parts[:depth])
    if _device(candidate) == device:
      return candidate
  return None


def _holding_area(project_id: str, folder: Path, device: int, root: Path) -> Path:
  """Where a write attempt in ``project_id`` holds what it takes from
  ``folder`` (on ``device``): on that volume, outside every project. Raises
  ``OSError`` when there is no such place."""
  store = _project_dir(project_id)
  store.mkdir(parents=True, exist_ok=True)
  if _device(store) == device:
    return store / ASIDE_DIRNAME
  top = _volume_top(folder, device)
  project = Path(os.path.realpath(root))
  if top is None or top == project or project in top.parents:
    raise OSError(errno.EXDEV, "no place outside the project on the file's volume to hold it", str(folder))
  return top / HOLDING_DIRNAME / _project_dir(project_id).name


def _attempt_began(folder: Path) -> float:
  """When the attempt that made ``folder`` began: its name says
  (``Attempt``); for any other name, the folder's last change."""
  began, _, _ = folder.name.partition("-")
  return float(began) if began.isdigit() else folder.lstat().st_mtime


def _sweep_attempts(area: Path, cutoff: float) -> None:
  """Remove the attempt folders in ``area`` begun before ``cutoff``. One
  that cannot be removed now (wholly) stays, and the next sweep tries
  again."""
  try:
    folders = list(area.iterdir())
  except FileNotFoundError:
    return
  for folder in folders:
    try:
      if _attempt_began(folder) < cutoff:
        shutil.rmtree(folder)
    except FileNotFoundError:
      continue  # its attempt settled and removed it meanwhile (``Attempt.discard``)
    except OSError:
      log.warning("Could not remove the write attempt %s; the next sweep tries again", folder, exc_info=True)


def _holding_tops(db) -> set[Path]:
  """The tops of every volume, other than the store's, where an attempt
  may hold something (``_holding_area``): the data folder's and every
  project's."""
  from app import models
  data = Path(get_settings().data_dir).resolve()
  try:
    store = _device(_store_root())
  except OSError:
    return set()
  tops: set[Path] = set()
  for folder in (data, *(data / root_path for (root_path,) in db.query(models.Project.root_path))):
    try:
      device = _device(folder)
      top = _volume_top(folder, device)
    except OSError:
      continue
    if top is not None and device != store:
      tops.add(top)
  return tops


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


def _copy_through(fd: int, source: Path) -> None:
  """Copy ``source`` (bytes, mode and times, synced) into the new file
  open as ``fd``, only through that handle; closes ``fd``."""
  with os.fdopen(fd, "wb") as out, open(source, "rb") as src:
    shutil.copyfileobj(src, out, 1024 * 1024)
    out.flush()
    found = os.fstat(src.fileno())
    os.fchmod(out.fileno(), found.st_mode & 0o7777)
    os.utime(out.fileno(), ns=(found.st_atime_ns, found.st_mtime_ns))
    os.fsync(out.fileno())


def _copy_new(source: Path, dest: Path) -> None:
  """Copy ``source`` to ``dest``, a file this call creates (in an
  attempt's own folder)."""
  fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
  try:
    _copy_through(fd, source)
  except BaseException:
    with contextlib.suppress(OSError):
      dest.unlink()
    raise


def _copy_beside(source: Path, path: Path) -> tuple[Path, tuple[int, int]]:
  """Copy ``source`` into a temp file this call creates beside ``path``, on
  its filesystem, to replace it at once (as ``storage_io.atomic_write``
  does): created exclusively, so never a file someone else holds. Returns
  the temp file and its identity (``_remove_own``)."""
  fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{_temp_stem(path)}.", suffix=".tmp")
  temp = Path(name)
  made = os.fstat(fd)
  made_id = (made.st_dev, made.st_ino)
  try:
    _copy_through(fd, source)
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
      _sweep_attempts(project_dir / ASIDE_DIRNAME, cutoff)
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
  _sweep_holdings(cutoff)
  return SweepResult(removed, kept, removed_projects)


def _sweep_holdings(cutoff: float) -> None:
  """Remove the write attempts held on volumes other than the store's
  (``_holding_area``) begun before ``cutoff``, every project's, and the
  folders of projects that no longer exist once they are empty."""
  from app import models
  from app.database import SessionLocal

  with SessionLocal() as db:
    tops = _holding_tops(db)
    existing = {str(project_id) for (project_id,) in db.query(models.Project.id)}
  for top in tops:
    try:
      projects = list((top / HOLDING_DIRNAME).iterdir())
    except OSError:
      continue
    for project in projects:
      _sweep_attempts(project, cutoff)
      if project.name not in existing:
        with contextlib.suppress(OSError):
          project.rmdir()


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
