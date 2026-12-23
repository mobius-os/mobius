"""Confined, bounded reads and revisioned writes shared by Project and
app-source workspaces.

The write side raises the HTTP contract directly (428 revision required, 409
revision conflict, 413 too large) because both routers serve the same client
save protocol; a router only supplies confinement, locking, and its own
bookkeeping around these helpers.
"""

from __future__ import annotations

import errno
import hashlib
import mimetypes
import os
import re
import stat
from collections import deque
from datetime import datetime
from pathlib import Path

from fastapi import HTTPException, Request

from app import storage_io
from app.path_utils import has_overlong_segment


READ_MAX = 10 * 1024 * 1024
WRITE_MAX = 10 * 1024 * 1024
WRITE_TOO_LARGE = "File is too large to save in this workspace."
REVISION_RE = re.compile(r"[0-9a-f]{64}")
LIST_LIMIT = 1000
# Directory contents are owner data and can be adversarially large.  Bound the
# number of filesystem entries one request will inspect as well as the number
# it returns; `truncated` tells the caller when either ceiling was reached.
LIST_SCAN_LIMIT = 10_000
# Git repositories may store their control data as either a directory or a
# gitfile (for example in linked worktrees and submodules). Workspaces expose
# source files, never repository metadata, so reserve the name independent of
# the on-disk entry type.
GIT_METADATA_NAMES = frozenset({".git"})
TEXT_MEDIA_TYPES = frozenset({
  "application/json",
  "application/javascript",
  "application/x-latex",
  "application/x-tex",
  "image/svg+xml",
})
TEXT_SUFFIXES = frozenset({
  ".bash", ".c", ".cc", ".conf", ".cpp", ".css", ".csv", ".env",
  ".go", ".h", ".hpp", ".htm", ".html", ".ini", ".java", ".js",
  ".json", ".jsx", ".log", ".md", ".mjs", ".py", ".rs", ".sh",
  ".sql", ".svg", ".tex", ".toml", ".ts", ".tsx", ".txt", ".xml",
  ".yaml", ".yml", ".jsonl",
})
# Text files known by their whole name (they have no suffix).
TEXT_NAMES = frozenset({".gitignore", ".gitattributes", ".editorconfig"})


class InvalidWorkspacePath(ValueError):
  """The requested relative path escaped or was malformed."""


class UnavailableWorkspacePath(PermissionError):
  """The path crosses a symlink or an intentionally hidden directory."""


def resolve_path(
  root: Path,
  path: str,
  *,
  hidden_dirs: frozenset[str] = frozenset(),
) -> Path:
  """Resolve one relative path without exposing links or hidden internals."""
  if "\x00" in (path or ""):
    raise InvalidWorkspacePath("Invalid path.")
  root = root.resolve()
  relative = Path((path or "").lstrip("/"))
  if relative.is_absolute() or any(part == ".." for part in relative.parts):
    raise InvalidWorkspacePath("Invalid path.")
  if has_overlong_segment(relative):
    raise InvalidWorkspacePath("A path name is too long.")
  if any(part in hidden_dirs for part in relative.parts):
    raise UnavailableWorkspacePath("Path is not available in this workspace.")
  candidate = root / relative
  cursor = root
  for part in relative.parts:
    cursor = cursor / part
    if cursor.is_symlink():
      raise UnavailableWorkspacePath(
        "Symbolic links are not available in this workspace.",
      )
  try:
    target = candidate.resolve()
    target.relative_to(root)
  except (OSError, RuntimeError, ValueError) as exc:
    raise InvalidWorkspacePath("Invalid path.") from exc
  return target


def _entry(root: Path, child: Path) -> dict | None:
  try:
    stat = child.stat()
  except OSError:
    return None
  directory = child.is_dir()
  return {
    "name": child.name,
    "path": child.relative_to(root).as_posix(),
    "type": "directory" if directory else "file",
    "size": 0 if directory else stat.st_size,
    "modified_at": datetime.fromtimestamp(stat.st_mtime).isoformat(),
    "mime_type": None if directory else mimetypes.guess_type(child.name)[0],
  }


def list_entries(
  root: Path,
  directory: Path,
  *,
  path: str = "",
  recursive: bool = False,
  hidden_dirs: frozenset[str] = frozenset(),
  hidden_root_dirs: frozenset[str] = frozenset(),
  left_out: list[str] | None = None,
  looked_in: list[str] | None = None,
) -> dict:
  """List a directory in stable folder-first order with a shared hard cap.
  ``left_out``, when given, collects what the listing passed over without
  looking inside: each link, and each hidden name (a folder's with a
  trailing slash). ``looked_in`` collects the folders below ``directory`` it
  did look inside, whatever they hold. Both are as complete as the listing:
  whole unless truncated."""
  root = root.resolve()
  if not directory.exists():
    return {"path": path, "entries": [], "truncated": False}
  if not directory.is_dir():
    raise NotADirectoryError("Path is not a directory.")

  scanned = 0

  def children(folder: Path) -> tuple[list[Path], bool]:
    nonlocal scanned
    values: list[Path] = []
    hit_scan_limit = False
    try:
      for value in folder.iterdir():
        if scanned >= LIST_SCAN_LIMIT:
          hit_scan_limit = True
          break
        scanned += 1
        values.append(value)
      return sorted(
        values,
        key=lambda value: (not value.is_dir(), value.name.lower()),
      ), hit_scan_limit
    except OSError:
      return [], hit_scan_limit

  def excluded(child: Path) -> bool:
    if child.is_symlink():
      return True
    if child.name in hidden_dirs:
      return True
    return (
      child.is_dir()
      and child.name in hidden_root_dirs
      and child.parent.resolve() == root
    )

  def pass_over(child: Path) -> bool:
    if not excluded(child):
      return False
    if left_out is not None:
      folder = child.is_dir() and not child.is_symlink()
      left_out.append(child.relative_to(root).as_posix() + ("/" if folder else ""))
    return True

  entries: list[dict] = []
  truncated = False
  if recursive:
    queue = deque([directory])
    while queue and not truncated:
      folder = queue.popleft()
      folder_children, hit_scan_limit = children(folder)
      for child in folder_children:
        if pass_over(child):
          continue
        if child.is_dir():
          queue.append(child)
          if looked_in is not None:
            looked_in.append(child.relative_to(root).as_posix() + "/")
          continue
        if len(entries) >= LIST_LIMIT:
          truncated = True
          break
        row = _entry(root, child)
        if row is not None:
          entries.append(row)
      if hit_scan_limit:
        truncated = True
  else:
    folder_children, hit_scan_limit = children(directory)
    for child in folder_children:
      if pass_over(child):
        continue
      if len(entries) >= LIST_LIMIT:
        truncated = True
        break
      row = _entry(root, child)
      if row is not None:
        entries.append(row)
    truncated = truncated or hit_scan_limit
  return {"path": path, "entries": entries, "truncated": truncated}


# Told by this much of its start, a binary file is not read whole.
_SNIFF_BYTES = 8192


def _known_text(name: str, media_type: str) -> bool:
  return (
    media_type.startswith("text/")
    or media_type in TEXT_MEDIA_TYPES
    or os.path.splitext(name)[1].lower() in TEXT_SUFFIXES
    or name.lower() in TEXT_NAMES
  )


def _opens_as_text(name: str, media_type: str, content: bytes) -> bool:
  """Whether a file called ``name`` opens as text, by its name or by what it
  holds: one of no known kind with a NUL byte anywhere is binary. The one rule
  for opening a file and for searching inside it, so text that is found can
  be read: a ``Makefile`` and a notebook are text, and what has a viewer of
  its own (an image, a PDF) opens there."""
  return _known_text(name, media_type) or not (
    media_type.startswith(("image/", "audio/", "video/", "font/"))
    or media_type == "application/pdf" or b"\0" in content
  )


def _media_type(name: str) -> str:
  return mimetypes.guess_type(name)[0] or "application/octet-stream"


def _text_bytes(handle, name: str) -> bytes | None:
  """What ``handle`` holds, or ``None`` when it does not open as text: a
  binary file is told by its start, not read whole."""
  start = handle.read(_SNIFF_BYTES)
  media_type = _media_type(name)
  if not _opens_as_text(name, media_type, start):
    return None
  raw = start + handle.read(READ_MAX + 1 - len(start))
  if len(raw) > READ_MAX:
    raise OverflowError("File is too large to open in this workspace.")
  if not _opens_as_text(name, media_type, raw):
    return None
  try:
    raw.decode("utf-8")
  except UnicodeDecodeError:
    return None
  return raw


def read_text(name: str, folder: int) -> str | None:
  """The text of the plain file ``name`` in the open folder ``folder``, or
  ``None`` for anything that does not open as text here (``read_file``), or
  not at all."""
  try:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=folder)
  except OSError:
    return None
  try:
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_size > READ_MAX:
      return None
    with os.fdopen(fd, "rb", closefd=False) as handle:
      raw = _text_bytes(handle, name)
  except (OSError, OverflowError):
    return None
  finally:
    os.close(fd)
  return None if raw is None else raw.decode("utf-8")


def read_file(target: Path, path: str) -> tuple[dict | None, str]:
  """Return a UTF-8 payload when it opens as text, otherwise its media type:
  never JSON, which is how a caller's answer says it holds the payload."""
  if not target.is_file():
    raise FileNotFoundError(path)
  if target.stat().st_size > READ_MAX:
    raise OverflowError("File is too large to open in this workspace.")
  media_type = _media_type(target.name)
  with target.open("rb") as handle:
    raw = _text_bytes(handle, target.name)
  if raw is None:
    return None, "application/octet-stream" if media_type == "application/json" else media_type
  return {
    "path": path,
    "content": raw.decode("utf-8"),
    "mime_type": media_type,
    "revision": hashlib.sha256(raw).hexdigest(),
  }, media_type


# What an open of the final name may fail with when there is no plain file
# there: nothing at the name or a folder of it, a link (``O_NOFOLLOW``), or a
# socket. Every other failure (no permission, too many open files, I/O)
# says nothing about whether the file exists.
_NOT_A_FILE = frozenset({errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.ENXIO})


def _plain_file_at(target: Path) -> bool:
  """Whether a regular file stands at the name (never following a link);
  raises when even that cannot be told."""
  try:
    return stat.S_ISREG(os.lstat(target).st_mode)
  except OSError as error:
    if error.errno in _NOT_A_FILE:
      return False
    raise


def file_revision(target: Path) -> str | None:
  """Content identity for one regular file, or ``None`` when there is no
  plain file at the name. A file that is there but cannot be read raises
  ``OSError``: callers must never take "could not read" for "absent", which
  would turn an unreadable file into a deletion.

  The final name is opened without following a link and without blocking, so a
  link, FIFO or device swapped in at the path (an agent can do this in its own
  copy between a scan's lstat and here) yields ``None`` rather than being hashed
  through or waited on, and a file that vanishes reads as absent. Size is not
  judged here: the identity of a large regular file is still real, and this
  helper serves every caller (the project write path, the delete route and live
  copies, not only the copy's scan), so the scan applies its own size limit
  rather than this returning ``None`` for a large file. Only a plain file is
  read, in bounded chunks, so nothing unbounded is held."""
  try:
    fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
  except OSError as error:
    # A folder or device it may not open is still "no plain file here".
    if error.errno in _NOT_A_FILE or not _plain_file_at(target):
      return None
    raise
  # Confirm a plain file on the raw descriptor first: a link, FIFO, device or
  # directory at the name is not a tracked file, and opening a directory as a
  # stream would raise rather than return None.
  try:
    regular = stat.S_ISREG(os.fstat(fd).st_mode)
  except BaseException:
    os.close(fd)
    raise
  if not regular:
    os.close(fd)
    return None
  with os.fdopen(fd, "rb") as handle:  # fdopen now owns the fd and closes it
    digest = hashlib.sha256()
    for chunk in iter(lambda: handle.read(128 * 1024), b""):
      digest.update(chunk)
  return digest.hexdigest()


def parse_revision(value: str) -> str | None:
  """Normalize a client-sent revision (optionally ETag-quoted) or ``None``."""
  candidate = value.strip().strip('"').lower()
  return candidate if REVISION_RE.fullmatch(candidate) else None


def revision_required(path: str) -> HTTPException:
  """The 428 a save gets when it names no revision at all.

  A save must say which revision it replaces (or ``None`` for create-only);
  silently treating "unspecified" as "overwrite" is how drafts get lost.
  """
  return HTTPException(status_code=428, detail={
    "code": "file_revision_required",
    "message": "Open the latest file revision before saving.",
    "path": path,
  })


def require_revision(
  target: Path, path: str, expected_revision: str | None,
) -> None:
  """Compare-and-set guard: the file on disk must be the revision the client
  opened (``None`` meaning absent). Callers hold the workspace mutation lock so
  the check and the following write are one step."""
  current_revision = file_revision(target)
  if current_revision == expected_revision:
    return
  raise HTTPException(status_code=409, detail={
    "code": "file_revision_conflict",
    "message": "This file changed elsewhere. Your draft was not overwritten.",
    "path": path,
    "expected_revision": expected_revision,
    "current_revision": current_revision,
  })


def revision_precondition(request: Request) -> tuple[bool, str | None]:
  """Decode a raw-body save's revision headers as ``(named, expected)``.

  ``If-None-Match: *`` is create-only (expected ``None``); ``If-Match`` carries
  the revision being replaced. ``named`` is False when neither is present so
  the caller can decide between 428 and an owner force save.
  """
  if request.headers.get("if-none-match") == "*":
    return True, None
  if request.headers.get("if-match"):
    expected = parse_revision(request.headers["if-match"])
    if expected is None:
      raise HTTPException(400, "If-Match must contain a file revision.")
    return True, expected
  return False, None


def encoded_text(content: str) -> bytes:
  """UTF-8 bytes of a text save, bounded by ``WRITE_MAX`` (a request model's
  character limit under-counts multi-byte text)."""
  encoded = content.encode("utf-8")
  if len(encoded) > WRITE_MAX:
    raise HTTPException(413, WRITE_TOO_LARGE)
  return encoded


async def read_write_body(request: Request) -> bytes:
  """Buffer a raw-body save, refusing anything over ``WRITE_MAX``."""
  length = request.headers.get("content-length")
  if length:
    try:
      declared = int(length)
    except ValueError as exc:
      raise HTTPException(400, "Invalid Content-Length header.") from exc
    if declared < 0:
      raise HTTPException(400, "Invalid Content-Length header.")
  return await storage_io.read_capped_body(
    request, WRITE_MAX, too_large=WRITE_TOO_LARGE,
  )


def write_file(
  root: Path,
  target: Path,
  content: bytes,
  expected_revision: str | None,
  *,
  force: bool = False,
) -> dict:
  """Replace one confined file atomically after its revision check.

  ``target`` is already confined under ``root`` and the caller holds the
  workspace mutation lock. ``force`` skips the compare-and-set for owner
  automation that means to discard a concurrent revision.
  """
  path = target.relative_to(root).as_posix()
  if not force:
    require_revision(target, path, expected_revision)
  # A save replaces the file, so carry its permission bits (an executable
  # script, a private 0600 file) onto the new inode; new files stay 0644.
  try:
    mode = stat.S_IMODE(target.stat().st_mode)
  except OSError:
    mode = 0o644
  storage_io.atomic_write(target, content, mode=mode)
  return {
    "ok": True,
    "path": path,
    "revision": hashlib.sha256(content).hexdigest(),
  }
