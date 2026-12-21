"""Which files of a project count as its files, and what each one holds now.

Every reader that looks at a project as a whole (today the file checks
after a combination, ``file_checks``) has to agree on which paths take
part. The rules:

- Only project files: Share a copy's exclusions (``project_copies.eligible``:
  version control, dependencies, build output, saved data, credentials),
  except the project's own ``.mobius/`` folder, which everyone working on
  the project reads and edits; symbolic links never; nothing over the file
  API's 10 MB write limit; and nothing the project's root ``.gitignore``
  excludes. A path that is (or becomes) excluded simply stops taking part;
  becoming excluded never deletes anything.
- A scan tracks at most ``MAX_TRACKED_FILES`` files. Beyond it the scan is
  partial (``complete`` is False), and a partial scan never implies that a
  file was deleted.
- A file or folder the scan could not read is unknown, never deleted
  (``Scan.gone``).
"""

from __future__ import annotations

import errno
import hashlib
import os
import re
from stat import S_ISREG
from dataclasses import dataclass
from pathlib import Path

from app import workspace_files
from app.routes import project_copies

# Project knowledge (memory, skills, references) is part of what a
# collaborator works with, unlike a copy handed to a stranger.
EXCLUDED = project_copies.EXCLUDED - {".mobius"}

MAX_FILE_BYTES = workspace_files.WRITE_MAX
MAX_TRACKED_FILES = 2000


@dataclass(frozen=True)
class Scan:
  """Path -> revision (sha256) of every included file under a root.

  ``oversized`` files exist but are not included; ``complete`` is False when
  the file cap cut the walk short; ``unread`` holds what the scan saw but
  could not read: a file it could not stat or hash, or a folder it could not
  list ("" for the root), which leaves every path under it unknown too.
  ``unread_folders`` are the unread paths that are (or, when not even their
  kind could be told, may be) folders, as the walk saw them. ``executable``
  holds the included files with an execute bit set.

  Only a successful observation of absence makes a file gone (``gone``):
  a file the scan could not look at is unknown, never deleted."""
  files: dict[str, str]
  oversized: frozenset[str]
  complete: bool
  unread: frozenset[str] = frozenset()
  unread_folders: frozenset[str] = frozenset()
  executable: frozenset[str] = frozenset()

  def unknown(self, path: str) -> bool:
    """Whether the scan could not look at ``path``: over the size limit,
    unreadable, or in a folder it could not list."""
    if path in self.oversized:
      return True
    parts = path.split("/")
    return any("/".join(parts[:depth]) in self.unread for depth in range(len(parts) + 1))

  def gone(self, path: str) -> bool:
    """Whether ``path`` is observed absent: the walk was complete, the file
    is not in it, and nothing kept the scan from seeing it."""
    return self.complete and path not in self.files and not self.unknown(path)


def revision_of(data: bytes) -> str:
  return hashlib.sha256(data).hexdigest()


class IgnoreRules:
  """The project's root ``.gitignore``, for the common pattern forms:
  comments, ``!`` negation, a trailing ``/`` for folders only, a leading or
  inner ``/`` anchoring to the root, and ``*``, ``?``, ``**`` wildcards.
  Nested ``.gitignore`` files are not read."""

  def __init__(self, text: str = ""):
    self._rules: list[tuple[re.Pattern[str], bool, bool]] = []
    for raw in text.splitlines():
      line = raw.rstrip()
      if not line or line.startswith("#"):
        continue
      negate = line.startswith("!")
      if negate:
        line = line[1:]
      line = line.replace("\\ ", " ")
      folder_only = line.endswith("/")
      # Only the trailing folder marker goes: a leading ``/`` still anchors.
      line = line.rstrip("/") if folder_only else line
      anchored = line.startswith("/") or "/" in line
      line = line.lstrip("/")
      if not line:
        continue
      self._rules.append((self._compile(line, anchored), negate, folder_only))

  @staticmethod
  def _compile(pattern: str, anchored: bool) -> re.Pattern[str]:
    out = []
    index = 0
    while index < len(pattern):
      char = pattern[index]
      if pattern.startswith("**/", index):
        out.append("(?:.*/)?")
        index += 3
        continue
      if pattern.startswith("**", index):
        out.append(".*")
        index += 2
        continue
      out.append("[^/]*" if char == "*" else "[^/]" if char == "?" else re.escape(char))
      index += 1
    body = "".join(out)
    return re.compile(("^" if anchored else "^(?:.*/)?") + body + "$")

  @classmethod
  def for_root(cls, root: Path) -> "IgnoreRules":
    """The root's rules; none when it has no ``.gitignore`` (or one that is
    a link or over 256 KB, which is never read). One that is there but cannot
    be read raises: no rules would make every file it ignores a project file
    for that scan, published and then kept."""
    target = root / ".gitignore"
    try:
      info = target.lstat()
    except OSError as error:
      if error.errno in (errno.ENOENT, errno.ENOTDIR):
        return cls()
      raise
    if not S_ISREG(info.st_mode) or info.st_size > 256 * 1024:
      return cls()
    return cls(target.read_text("utf-8", errors="replace"))

  def ignores(self, path: str, *, folder: bool = False) -> bool:
    """Whether a file or folder, or any of its parents, is ignored."""
    parts = path.split("/")
    for depth in range(1, len(parts) + 1):
      candidate = "/".join(parts[:depth])
      is_folder = folder or depth < len(parts)
      ignored = False
      for pattern, negate, folder_only in self._rules:
        if folder_only and not is_folder:
          continue
        if pattern.match(candidate):
          ignored = not negate
      if ignored:
        return True
    return False


def eligible(path: str) -> bool:
  """Whether a project-relative path may ever be one of the project's files
  (``.gitignore`` aside)."""
  return project_copies.eligible(path, EXCLUDED)


def included(path: str, rules: IgnoreRules) -> bool:
  """Whether a project-relative path is one of the project's files."""
  return eligible(path) and not rules.ignores(path)


def enters(folder: str, rules: IgnoreRules) -> bool:
  """Whether a project-relative folder may hold project files: one the rules
  ignore as a folder is pruned whole, while one ignored only by its contents
  (``assets/*`` beside ``!assets/logo.png``) is still entered."""
  return eligible(folder + "/x") and not rules.ignores(folder, folder=True)


class RevisionCache:
  """Remembers file revisions by (size, mtime) so a scan rereads only what
  changed. One per root; bounded by the tracked-file cap."""

  def __init__(self):
    self._known: dict[str, tuple[int, int, str]] = {}

  def revision(self, path: str, target: Path, stat: os.stat_result) -> str | None:
    key = (stat.st_size, stat.st_mtime_ns)
    known = self._known.get(path)
    if known is not None and known[:2] == key:
      return known[2]
    revision = workspace_files.file_revision(target)
    if revision is not None:
      self._known[path] = (*key, revision)
    return revision

  def retain(self, paths) -> None:
    for path in set(self._known) - set(paths):
      self._known.pop(path, None)


def scan(root: Path, rules: IgnoreRules | None = None, cache: RevisionCache | None = None) -> Scan:
  """Every included file under ``root`` with its revision."""
  rules = rules if rules is not None else IgnoreRules.for_root(root)
  files: dict[str, str] = {}
  oversized: set[str] = set()
  unread: set[str] = set()
  unread_folders: set[str] = set()
  executable: set[str] = set()
  complete = True
  try:
    is_folder = root.is_dir()
  except OSError:
    is_folder = False
  if not is_folder:
    # A missing (or unreachable) root is not an observation that every file
    # is gone: nothing under it is known.
    return Scan({}, frozenset(), True, frozenset({""}), frozenset({""}))
  stack = [root]
  while stack and complete:
    folder = stack.pop()
    try:
      children = sorted(os.scandir(folder), key=lambda entry: entry.name)
    except OSError:
      relative = folder.relative_to(root).as_posix()
      relative = "" if relative == "." else relative
      unread.add(relative)  # everything under it is unknown
      unread_folders.add(relative)
      continue
    for entry in children:
      path = Path(entry.path).relative_to(root).as_posix()
      try:
        if entry.is_symlink():
          continue
        is_folder = entry.is_dir(follow_symlinks=False)
        is_file = not is_folder and entry.is_file(follow_symlinks=False)
      except OSError:
        unread.add(path)  # not even its kind is known: it may be a folder
        unread_folders.add(path)
        continue
      if is_folder:
        # Prune whole excluded folders (node_modules, .git, ignored builds).
        if enters(path, rules):
          stack.append(Path(entry.path))
        continue
      if not is_file or not included(path, rules):
        continue
      try:
        stat = entry.stat(follow_symlinks=False)
      except OSError:
        unread.add(path)
        continue
      if stat.st_size > MAX_FILE_BYTES:
        oversized.add(path)
        continue
      if len(files) >= MAX_TRACKED_FILES:
        complete = False
        break
      try:
        revision = (cache.revision(path, Path(entry.path), stat) if cache is not None
                    else workspace_files.file_revision(Path(entry.path)))
      except OSError:
        revision = None
      if revision is None:
        # Listed as a plain file but not hashable now (unreadable, vanished
        # or swapped for a link meanwhile): unknown this scan, never gone.
        unread.add(path)
      else:
        files[path] = revision
        if stat.st_mode & 0o111:
          executable.add(path)
  if cache is not None and complete:
    cache.retain(files)
  return Scan(files, frozenset(oversized), complete, frozenset(unread), frozenset(unread_folders),
              frozenset(executable))
