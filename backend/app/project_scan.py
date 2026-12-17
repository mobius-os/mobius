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
  file was deleted. A scan may also bound the files and folders it walks,
  excluded ones included (``max_entries``); past that it is partial too.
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
# The most files and folders, ignored ones included, a bounded scan looks
# at (``scan``'s ``max_entries``).
MAX_WALKED = 10 * MAX_TRACKED_FILES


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
    self.text = text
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
      line = line.strip("/") if folder_only else line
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

  def ignores(self, path: str) -> bool:
    """Whether ``path`` (a file) or any folder containing it is ignored."""
    parts = path.split("/")
    for depth in range(1, len(parts) + 1):
      candidate = "/".join(parts[:depth])
      is_folder = depth < len(parts)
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


class RevisionCache:
  """What scans of one root found, so the next does only the work that
  changed: each file's revision by (size, mtime), rereading only a file
  whose size or time moved, and whether each path the walk met takes part,
  judged again only for a new path or new rules. Bounded by the tracked-file
  cap and ``MAX_JUDGED``."""

  MAX_JUDGED = MAX_WALKED

  def __init__(self):
    self._known: dict[str, tuple[int, int, str]] = {}
    self._judged: dict[str, bool] = {}
    self._judged_by: str | None = None

  def revision(self, path: str, target: str, stat: os.stat_result) -> str | None:
    key = (stat.st_size, stat.st_mtime_ns)
    known = self._known.get(path)
    if known is not None and known[:2] == key:
      return known[2]
    revision = workspace_files.file_revision(Path(target))
    if revision is not None:
      self._known[path] = (*key, revision)
    return revision

  def retain(self, paths) -> None:
    for path in set(self._known) - set(paths):
      self._known.pop(path, None)

  def judgements(self, rules: IgnoreRules) -> dict[str, bool]:
    """Whether each path the last scan met takes part (a folder's key ends
    in "/"), when it used these rules; else nothing is known."""
    return self._judged if rules.text == self._judged_by else {}

  def judged(self, rules: IgnoreRules, judged: dict[str, bool]) -> None:
    """Remember what a scan judged: only the paths it met, so a path gone
    since is forgotten, and at most ``MAX_JUDGED`` of them (a followed
    folder full of files the rules leave out is judged anew each time)."""
    self._judged, self._judged_by = judged, rules.text


def scan(
  root: Path, rules: IgnoreRules | None = None, cache: RevisionCache | None = None, *,
  max_entries: int | None = None,
) -> Scan:
  """Every included file under ``root`` with its revision. With
  ``max_entries``, a walk that meets more files and folders than that
  (excluded ones too) is cut short, as at the tracked-file cap."""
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
  # Whether each path takes part, judged once per path while the rules stay
  # the same (``RevisionCache.judgements``).
  known = cache.judgements(rules) if cache is not None else {}
  judged: dict[str, bool] = {}
  walked = 0
  stack = [(os.fspath(root), "")]  # a folder, and its project-relative path
  while stack and complete:
    folder, relative = stack.pop()
    try:
      children = sorted(os.scandir(folder), key=lambda entry: entry.name)
    except OSError:
      unread.add(relative)  # everything under it is unknown
      unread_folders.add(relative)
      continue
    prefix = relative + "/" if relative else ""
    for entry in children:
      walked += 1
      if max_entries is not None and walked > max_entries:
        complete = False
        break
      path = prefix + entry.name
      try:
        if entry.is_symlink():
          continue
        is_folder = entry.is_dir(follow_symlinks=False)
        is_file = not is_folder and entry.is_file(follow_symlinks=False)
      except OSError:
        unread.add(path)  # not even its kind is known: it may be a folder
        unread_folders.add(path)
        continue
      if not is_folder and not is_file:
        continue
      key = path + "/" if is_folder else path
      takes_part = known.get(key)
      if takes_part is None:
        # A folder is followed unless excluded whole (node_modules, .git,
        # ignored builds).
        takes_part = included(path + "/x" if is_folder else path, rules)
      if len(judged) < RevisionCache.MAX_JUDGED:
        judged[key] = takes_part
      if is_folder:
        if takes_part:
          stack.append((entry.path, path))
        continue
      if not takes_part:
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
        revision = (cache.revision(path, entry.path, stat) if cache is not None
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
  if cache is not None:
    cache.judged(rules, judged)
    if complete:
      cache.retain(files)
  return Scan(files, frozenset(oversized), complete, frozenset(unread), frozenset(unread_folders),
              frozenset(executable))
