"""Shared filesystem helpers for per-app and shared storage.

Lives apart from ``routes/storage.py`` so the installer (``install.py``) can
reuse the SAME atomic write the storage API uses when it seeds an app's initial
files — otherwise a seed would be written non-atomically and a concurrent read
could observe it torn.
"""

import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
from collections.abc import Callable
from pathlib import Path

from fastapi import HTTPException, Request

from app.path_utils import NAME_MAX_BYTES

# Hard cap on a single storage object — enforced on BOTH the PUT request body
# and the file served back. Möbius runs on a memory-tight host (recurring OOM),
# so an app writing or reading an unbounded blob would threaten the whole
# instance. 50 MB is far above any real per-key app payload (notes, reports,
# save files) while still bounding the blast radius.
MAX_STORAGE_BYTES = 50 * 1024 * 1024

# Global request-body backstop, enforced by main.py's middleware. Endpoints that
# read raw bodies stream-cap themselves (storage PUT 50 MB, icon 12 MB via
# read_capped_body), but FastAPI buffers the WHOLE body for Pydantic-parsed
# endpoints (e.g. a create with a huge jsx_source) before validation — an
# unbounded body there could OOM the memory-tight host (Codex review round-9 #4,
# round-10 #5). The cap sits ABOVE each route's per-file limit (including chat
# uploads at 50 MiB); several files sent together can still reach it, so
# /upload-limits reports it.
MAX_REQUEST_BODY_BYTES = 64 * 1024 * 1024

# Hard cap on the TOTAL on-disk bytes a single mini-app may store. The per-blob
# cap above bounds one object; this bounds the app's whole tree so one app
# (buggy or runaway) can't fill `/data` and take the disk-tight host down for
# every other app. Generous — a few hundred max-blobs — so no legitimate app
# (media library, save files, offline cache) hits it in normal use; it's a
# blast-radius bound, not a usage budget. Per the data-layer philosophy this is
# a backstop, not a wall: the owner's agent can raise it in code if a real app
# needs more headroom.
MAX_APP_STORAGE_BYTES = 1024 * 1024 * 1024

# ``tempfile.mkstemp`` uses eight characters from this alphabet for the random
# portion of names created by ``atomic_write``. Keep recognition beside the
# writer so readers can reserve only its exact crash-artifact namespace rather
# than broadly hiding dotfiles or every ``*.tmp`` owner path.
_ATOMIC_WRITE_TEMP_RE = re.compile(r"^\..+\.[a-z0-9_]{8}\.tmp$")


def is_atomic_write_temp_name(name: str) -> bool:
  """Whether ``name`` is an internal same-directory atomic-write artifact."""
  return _ATOMIC_WRITE_TEMP_RE.fullmatch(name) is not None


def rmtree_strict(path: Path) -> None:
  """Remove a directory tree and fail if any root entry survives.

  ``shutil.rmtree`` deliberately refuses a symlinked root while
  ``Path.exists`` follows it, so handle links separately and confirm with
  ``lexists``. Destructive app lifecycle and publication rollback both use
  this contract before reporting that owner data is gone.
  """
  if path.is_symlink():
    path.unlink()
    if os.path.lexists(path):
      raise OSError(f"failed to remove symlink {path}")
    return
  if not path.exists():
    return
  shutil.rmtree(path)
  if os.path.lexists(path):
    raise OSError(f"failed to remove {path}")


def file_version_token(
  file_path: Path, *, stat_result: os.stat_result | None = None,
) -> str:
  """Returns an opaque version token for a storage file.

  mtime_ns + size changes after atomic_write installs the new inode. A reader
  serving an opened file supplies its fstat result so its bytes and validator
  describe the same version even when the pathname is replaced concurrently.
  """
  st = stat_result if stat_result is not None else file_path.stat()
  return f'"{st.st_mtime_ns:x}-{st.st_size:x}"'


def etag_matches(token: str, if_match: str) -> bool:
  """Reports whether a client's If-Match refers to the version in `token`.

  A transcoding reverse proxy rewrites the ETag it forwards so the tag stays
  unique per content-encoding: Caddy's `encode` turns a strong `"<tok>"` into
  `"<tok>-gzip"` on a compressed read. A client echoing that suffixed tag back
  in If-Match would never strong-equal our un-suffixed version token, so every
  CAS write to a compressible file would 412 forever — strip a trailing
  `-<encoding>` suffix before comparing. Otherwise follow RFC 9110 §13.1.1:
  `*` matches any existing representation, a weak (`W/`) tag never
  strong-matches, and comma-separated candidates match if any one does.
  """
  value = if_match.strip()
  if value == "*":
    return True
  for raw in value.split(","):
    tag = raw.strip()
    if tag.startswith("W/"):
      continue
    for encoding in ("gzip", "br", "zstd", "deflate"):
      if tag.endswith(f'-{encoding}"'):
        tag = tag[: -(len(encoding) + 2)] + '"'
        break
    if tag == token:
      return True
  return False


class ParentIsFile(NotADirectoryError):
  """A path cannot exist because one of its parents is a file.

  Raised before any folder is created, so a write or move beneath
  ``notes.json`` fails cleanly instead of as a ``mkdir`` error. ``main.py``
  answers it once for every route as ``400 parent_is_file``.
  """

  def __init__(self) -> None:
    super().__init__("A parent of this path is a file.")


def require_parent_folders(target: Path) -> None:
  """Raise ``ParentIsFile`` unless ``target``'s nearest existing ancestor is a folder."""
  for parent in target.parents:
    if parent.is_dir():
      return
    if os.path.lexists(parent):
      raise ParentIsFile()


def path_identity(path: Path) -> str:
  """An opaque name for the item at ``path`` as it is now: this file or
  folder, unchanged. A move confirmed after a question carries it back
  (``require_same_source``), so the confirmation moves only the item the
  person was asked about, as it was then.

  Its inode alone would not do: the filesystem gives a freed inode to a new
  file or folder, so a save that replaced the file, or a folder removed and
  made again, could come back with the same one. The change time (set by
  the system on every write, rename or new entry inside a folder, and never
  by a caller) tells them apart; an item changed in any way, even renamed
  away and back, asks again.
  """
  found = os.lstat(path)
  kind = stat.S_IFMT(found.st_mode)
  return hashlib.sha256(f"{found.st_dev}:{found.st_ino}:{kind}:{found.st_ctime_ns}".encode()).hexdigest()[:32]


class ParentFolderMissing(FileNotFoundError):
  """A move that may not create folders found ``target``'s folder missing.

  Move… offers folders from a list read earlier; one renamed or removed since
  must not be quietly recreated. ``main.py`` answers it once for every route
  as ``409 parent_folder_missing``, with ``source`` naming the item that was
  to move (``path_identity``), so the person can confirm creating the folder
  for that item.
  """

  def __init__(self, source: str | None = None) -> None:
    super().__init__("That folder is not there any more.")
    self.source = source


def require_existing_parent_folder(target: Path, *, source: Path | None = None) -> None:
  """Raise ``ParentFolderMissing`` unless ``target``'s parent folder exists."""
  require_parent_folders(target)
  if not target.parent.is_dir():
    raise ParentFolderMissing(path_identity(source) if source is not None else None)


class SourceChanged(FileNotFoundError):
  """A confirmed move found another item (or none) where it asked about one.

  ``main.py`` answers it as ``409 source_changed``; nothing has moved.
  """

  def __init__(self) -> None:
    super().__init__("That item changed while you were deciding, so nothing was moved. Start the move again.")


def require_same_source(source: Path, expected: str | None) -> None:
  """Raise ``SourceChanged`` unless ``source`` is still the item ``expected`` names.

  Called under the move's lock before anything is created or moved. With no
  ``expected`` (a move that asked nothing), any item at the path moves.
  """
  if expected is None:
    return
  try:
    current = path_identity(source)
  except OSError:
    current = None
  if current != expected:
    raise SourceChanged()


def make_parent_folders(target: Path) -> None:
  """Create ``target``'s missing parent folders, refusing a file in the way."""
  require_parent_folders(target)
  target.parent.mkdir(parents=True, exist_ok=True)


def missing_parent_folders(target: Path) -> list[Path]:
  """The folders ``make_parent_folders(target)`` would create."""
  missing = []
  for parent in target.parents:
    if os.path.lexists(parent):
      break
    missing.append(parent)
  return missing


# The volume gives every file and folder whole blocks.
BLOCK_BYTES = 4096


def on_volume(size: int) -> int:
  """The room a file of ``size`` bytes takes on the volume."""
  return -(-size // BLOCK_BYTES) * BLOCK_BYTES


def atomic_write(
  file_path: Path, content: str | bytes, *, mode: int = 0o644,
) -> os.stat_result:
  """Writes content to file_path atomically — no torn or interleaved reads.

  A reader (or the listing-based completion poll a mini-app runs after a job)
  must never observe a half-written file, and two concurrent writers to the
  same path must not interleave bytes into one corrupt file. Write the full
  body to a uniquely-named temp file in the SAME directory, fsync it, then
  ``os.replace()`` onto the target — a same-filesystem rename is atomic on
  POSIX, so a reader sees either the old file or the new one, never a
  truncation. A crash mid-write leaves only the temp file; the target is never
  partial. Returns the written file's ``stat``, taken before it was renamed
  into place: its device and inode name the very file published, whatever
  is at ``file_path`` by the time the caller looks.
  """
  make_parent_folders(file_path)
  data = content.encode("utf-8") if isinstance(content, str) else content
  # Unique temp name (mkstemp) so concurrent writers to the same path don't
  # collide on the temp file itself. mkstemp creates 0600, so private callers
  # never expose a secret before replacement; callers that need world-readable
  # output keep the 0644 default.
  # Reserve two dots, eight random characters and '.tmp' within NAME_MAX.
  # Truncation affects only the disposable name, never the owner's target.
  # Drop a partial UTF-8 character rather than emitting a broken temp name.
  temp_stem = os.fsencode(file_path.name)[:NAME_MAX_BYTES - 14].decode(
    "utf-8", errors="ignore",
  ) or "write"
  fd, tmp = tempfile.mkstemp(
    dir=file_path.parent, prefix=f".{temp_stem}.", suffix=".tmp"
  )
  try:
    with os.fdopen(fd, "wb") as f:
      f.write(data)
      f.flush()
      os.fsync(f.fileno())
      written = os.fstat(f.fileno())
    os.chmod(tmp, mode)
    os.replace(tmp, file_path)
  except BaseException:
    try:
      os.unlink(tmp)
    except OSError:
      pass
    raise
  return written


async def read_capped_body(
  request: Request,
  cap: int = MAX_STORAGE_BYTES,
  *,
  too_large: str = "Request body too large.",
  admit_growth: Callable[[int], None] | None = None,
) -> bytes:
  """Reads a request body, refusing once it crosses `cap` bytes.

  A declared Content-Length over the cap is rejected before a byte is read;
  then the body is streamed chunk-by-chunk and aborted the instant the running
  total exceeds the cap. So a runaway (or lying-Content-Length) upload can't
  buffer an unbounded body into memory and OOM the tight host (Codex review
  round-8 #3, round-9 #4). Shared by the storage PUT, the icon upload, and
  workspace file saves — any route that reads a raw body should use this
  instead of `request.body()`.

  ``admit_growth(total)`` runs before the buffer grows to ``total`` received
  bytes and may raise to refuse that growth. It sees only bytes actually
  received, never the declared length, and its charge for ``total`` must
  also cover the buffer's growth slack and the final immutable copy.
  """
  cl = request.headers.get("content-length")
  if cl is not None:
    try:
      declared = int(cl)
    except ValueError:
      declared = None
    if declared is not None and declared > cap:
      raise HTTPException(status_code=413, detail=too_large)
  body = bytearray()
  async for chunk in request.stream():
    if not chunk:
      continue
    if len(body) + len(chunk) > cap:
      raise HTTPException(status_code=413, detail=too_large)
    if admit_growth is not None:
      admit_growth(len(body) + len(chunk))
    body.extend(chunk)
  return bytes(body)


def app_dir_usage(app_dir: Path) -> int:
  """Returns the total bytes of regular files under an app's storage tree.

  Walks `app_dir` once, summing the size of every regular file (symlinks are
  not followed — they're rejected at write time and never counted, so the
  number reflects only bytes this app actually owns). A missing tree is 0
  (a fresh app that has written nothing). This is the live usage the per-app
  quota is checked against; it intentionally re-walks rather than caching a
  counter, so it can never drift out of sync with the filesystem the agent or
  a sibling process can also mutate.
  """
  total = 0
  for root, _dirs, files in os.walk(app_dir):
    for name in files:
      try:
        st = os.lstat(os.path.join(root, name))
      except OSError:
        continue
      # Count only regular, non-symlink files. lstat doesn't follow links, so
      # a symlink's own (tiny) entry is what `st` describes; S_ISREG filters
      # it out and avoids ever attributing a link target's size to this app.
      if stat.S_ISREG(st.st_mode):
        total += st.st_size
  return total


# Content-Type sidecars live in a meta tree PARALLEL to the storage tree, never
# inside it — so a `<path>.json` of stored MIME can't leak into an app's own
# listing or be edited/served as if it were app data. The layout mirrors the
# storage path: `<data_dir>/.storage-meta/apps/<id>/<path>.json`, with bounded
# hashed basenames only when appending '.json' would exceed NAME_MAX.
_META_DIRNAME = ".storage-meta"


def _meta_path(data_dir: str, scope_rel: Path, rel: str) -> Path:
  """The sidecar path for a stored file.

  `scope_rel` is the storage scope relative to data_dir (e.g. `apps/7` or
  `shared`); `rel` is the file's path within that scope. The sidecar is the
  same relative path under the parallel meta root, with `.json` appended.
  Preserve that layout for existing owner metadata. A valid file basename
  may leave no room for the suffix; only those names use a SHA-256 basename
  prefixed by `:mime-` in the SAME mirrored parent. The colon is outside
  the storage API's path alphabet, so neither an owner file's sidecar nor
  an owner folder's mirrored subtree can alias it. Folder moves/deletes work on
  the mirrored subtree without a second metadata root or index.
  """
  relative = Path(rel)
  name = relative.name + ".json"
  if len(os.fsencode(name)) > NAME_MAX_BYTES:
    name = ":mime-" + hashlib.sha256(os.fsencode(relative.name)).hexdigest()
  return Path(data_dir) / _META_DIRNAME / scope_rel / relative.parent / name


def write_content_type(
  data_dir: str, scope_rel: Path, rel: str, content_type: str | None
) -> None:
  """Records (or clears) the served Content-Type for a stored file.

  Written on every PUT so a COLD read (cache miss / fresh device) of an
  extensionless or custom-MIME blob can serve the type the app declared,
  instead of the server's filename guess. A None/blank type clears any prior
  sidecar — a later read then falls back to the extension guess, which is the
  right behavior for a plain text/JSON write that carried no explicit type.
  Best-effort: a sidecar write failure must never fail the data write it
  annotates (the bytes are the source of truth; the MIME is a hint).
  """
  meta = _meta_path(data_dir, scope_rel, rel)
  if not content_type:
    try:
      meta.unlink()
    except OSError:
      pass
    return
  try:
    atomic_write(meta, json.dumps({"content_type": content_type}))
  except OSError:
    pass


def read_content_type(data_dir: str, scope_rel: Path, rel: str) -> str | None:
  """Returns the stored Content-Type for a file, or None if no sidecar.

  A missing or unparseable sidecar yields None so the caller falls back to
  the extension guess — the sidecar is an override, never a hard dependency.
  """
  meta = _meta_path(data_dir, scope_rel, rel)
  try:
    data = json.loads(meta.read_text(encoding="utf-8"))
  except (OSError, ValueError):
    return None
  ct = data.get("content_type") if isinstance(data, dict) else None
  return ct if isinstance(ct, str) and ct else None


def delete_content_type(data_dir: str, scope_rel: Path, rel: str) -> None:
  """Removes a file's sidecar, leaving no stale stored MIME behind.

  Called when the file is deleted so a later write to the SAME path with a
  different type isn't shadowed by the old sidecar. Best-effort — a missing
  sidecar is fine (a file written without an explicit type never had one).
  """
  meta = _meta_path(data_dir, scope_rel, rel)
  try:
    meta.unlink()
  except OSError:
    pass


def delete_content_type_tree(data_dir: str, scope_rel: Path, rel: str) -> None:
  """Removes the sidecar subtree mirroring a deleted storage FOLDER.

  A recursive folder delete must drop every sidecar under it, for the same
  reason a single delete drops its one sidecar — otherwise a later file at a
  path inside the recreated folder would be shadowed by a stale stored MIME.
  The meta tree mirrors the storage path, so the folder's sidecars live at
  `<meta>/<scope>/<rel>` (a directory, no `.json` suffix). Best-effort.
  """
  meta_dir = Path(data_dir) / _META_DIRNAME / scope_rel / rel
  try:
    shutil.rmtree(meta_dir)
  except OSError:
    pass


def move_content_type(
  data_dir: str, scope_rel: Path, src_rel: str, dst_rel: str
) -> None:
  """Moves a sidecar (or sidecar subtree) alongside a storage move/rename.

  Keeps the stored MIME attached to the bytes after a move: the file's
  sidecar follows to the new path so a cold read still serves the right
  type, and the old path is left with no stale sidecar to shadow a future
  write. Handles both a single file's sidecar (`<src>.json` → `<dst>.json`)
  and a folder's sidecar subtree (`<src>/` → `<dst>/`). Best-effort — the
  bytes already moved, the MIME hint must not be able to fail the move.
  """
  meta_root = Path(data_dir) / _META_DIRNAME / scope_rel
  pairs = (
    (_meta_path(data_dir, scope_rel, src_rel),
     _meta_path(data_dir, scope_rel, dst_rel)),
    (meta_root / src_rel, meta_root / dst_rel),
  )
  for src, dst in pairs:
    if not src.exists():
      continue
    try:
      dst.parent.mkdir(parents=True, exist_ok=True)
      # The data move already 409s on an existing destination (routes/storage),
      # so the meta tree should be clear too — but the meta tree is DERIVED and
      # can hold a stale sidecar dir the data side never knew about. shutil.move
      # of a dir ONTO an existing dir NESTS it (`dst/<src-name>/...`) instead of
      # renaming, which orphans every moved sidecar one level too deep and
      # silently drops the moved blobs back to extension-guess MIME. The source
      # is authoritative, so replace a stale dest subtree rather than nest into
      # it. (A file dest is overwritten by shutil.move already — only the dir
      # case nests.)
      if dst.is_dir() and not dst.is_symlink():
        shutil.rmtree(dst, ignore_errors=True)
      shutil.move(str(src), str(dst))
    except OSError:
      pass
