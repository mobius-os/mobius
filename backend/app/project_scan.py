"""Which files of a project count as its files, and what each one holds now.

Every reader that looks at a project as a whole (today the file checks
after a combination, ``file_checks``) has to agree on which paths take
part. The rules:

- Only project files: everything the people working on the project share,
  including its saved data, uploads, build output and its own ``.mobius/``
  folder, but never version control, dependencies and caches, credentials
  (``eligible``), or the managed ``artifacts/`` folder at the root; symbolic
  links never; nothing over the file API's 10 MB write limit; and nothing the
  project's root ``.gitignore`` excludes. Share a copy has its own, stricter
  rule for a snapshot handed to a stranger (``project_copies.eligible``). A
  path that is (or becomes) excluded simply stops taking part; becoming
  excluded never deletes anything.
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
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from app import workspace_files
from app.credential_files import is_credential_file
from app.project_git import PROJECT_VISIBILITY

# Folders never shared at any depth: version control, dependencies and caches,
# and credentials. Saved data, uploads, build output and chats are ordinary
# project files to the people working on it; a project keeps generated output
# out with its .gitignore.
TOOL_FOLDERS = frozenset({".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv"})
EXCLUDED = TOOL_FOLDERS | frozenset({
  ".ssh", ".aws", ".env", "credentials", "cli-auth", "app-secrets", ".vault",
})
# A .pem file can hold a private key.
CREDENTIAL_SUFFIXES = (".pem",)

# Why a path is never one of the project's files (``left_out``), as an agent
# that made one is told.
LOOKS_SECRET = "names like these hold keys or passwords"
MANAGED = "Möbius fills artifacts/ itself"
BAD_NAME = "names with : or \\ are not shared"
A_LINK = "links are not shared"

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
  holds the included files with an execute bit set; ``links`` the symbolic
  links passed over; ``left_out`` what it passed over for its name, a folder
  with a ``/`` at its end, with why (``left_out``), except tools' own folders.

  Only a successful observation of absence makes a file gone (``gone``):
  a file the scan could not look at is unknown, never deleted."""
  files: dict[str, str]
  oversized: frozenset[str]
  complete: bool
  unread: frozenset[str] = frozenset()
  unread_folders: frozenset[str] = frozenset()
  executable: frozenset[str] = frozenset()
  links: frozenset[str] = frozenset()
  left_out: dict[str, str] = field(default_factory=dict)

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
  Nested ``.gitignore`` files are not read.

  ``git_star_runs=False`` gives the matcher used before runs of stars were
  read as Git reads them (``_compile_before_git_star_runs``), for telling what
  an earlier workspace sharing rule kept private."""

  def __init__(self, text: str = "", *, git_star_runs: bool = True):
    compile_ = self._compile if git_star_runs else self._compile_before_git_star_runs
    # As read, so a later reader can judge paths as these rules did.
    self.text, self.git_star_runs = text, git_star_runs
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
      line = line.rstrip("/") if folder_only else line
      anchored = line.startswith("/") or "/" in line
      line = line.lstrip("/")
      if not line:
        continue
      self._rules.append((compile_(line, anchored), negate, folder_only))

  @staticmethod
  def _compile(pattern: str, anchored: bool) -> re.Pattern[str]:
    out = []
    index = 0
    # Git compares the literal text before the first wildcard on its own,
    # then matches the rest, so a star run can span folders from there too.
    literal = next((i for i, c in enumerate(pattern) if c in "*?[\\"), len(pattern))
    while index < len(pattern):
      char = pattern[index]
      if char == "*":
        start = index
        while index < len(pattern) and pattern[index] == "*":
          index += 1
        # Two or more stars span folders only in a path pattern, when they
        # start a component or the wildcard part and end the pattern or a
        # component: src/**, src/***/x, src/a** and src/a**/x. Elsewhere, as
        # in src/**.txt or src/a?**/x, they stay inside one folder.
        recursive = (anchored and index - start >= 2
                     and (start == literal or pattern[start - 1] == "/")
                     and (index == len(pattern) or pattern[index] == "/"))
        if recursive and index < len(pattern):
          out.append("(?:.*/)?")  # the slash, too: zero or more folders
          index += 1
        else:
          out.append(".*" if recursive else "[^/]*")
        continue
      out.append("[^/]" if char == "?" else re.escape(char))
      index += 1
    body = "".join(out)
    return re.compile(("^" if anchored else "^(?:.*/)?") + body + "$")

  @staticmethod
  def _compile_before_git_star_runs(pattern: str, anchored: bool) -> re.Pattern[str]:
    """The earlier reading: only an exact ``**/`` spanned folders, and any
    other ``**`` matched across them (``src/**.txt`` matched nested files)."""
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
  def for_root(cls, root: Path, *, git_star_runs: bool = True) -> "IgnoreRules":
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
    return cls(target.read_text("utf-8", errors="replace"), git_star_runs=git_star_runs)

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


def left_out(path: str) -> str | None:
  """Why a project-relative path is never one of the project's files
  (``.gitignore`` aside), or None when it may be."""
  rel = PurePosixPath(path)
  if (not path or len(path) > 2048 or path != rel.as_posix() or rel.is_absolute()
      or any(ord(char) < 32 or ord(char) == 127 or char in ":\\" for char in path)
      or any(part in {".", ".."} for part in rel.parts)):
    return BAD_NAME
  if PROJECT_VISIBILITY.hides(rel):
    return MANAGED
  for part in rel.parts:
    lower = part.lower()
    if lower in EXCLUDED or lower.startswith(".env.") or lower.endswith(CREDENTIAL_SUFFIXES):
      return LOOKS_SECRET
  return LOOKS_SECRET if is_credential_file(rel.name) else None


def eligible(path: str) -> bool:
  """Whether a project-relative path may ever be one of the project's files
  (``.gitignore`` aside)."""
  return left_out(path) is None


def included(path: str, rules: IgnoreRules) -> bool:
  """Whether a project-relative path is one of the project's files."""
  return eligible(path) and not rules.ignores(path)


def enters(folder: str, rules: IgnoreRules) -> bool:
  """Whether a project-relative folder may hold project files: one the rules
  ignore as a folder is pruned whole, while one ignored only by its contents
  (``assets/*`` beside ``!assets/logo.png``) is still entered."""
  return eligible(folder + "/x") and not rules.ignores(folder, folder=True)


class RevisionCache:
  """Remembers file revisions by identity and metadata so a scan rereads only what
  changed. One per root; bounded by the tracked-file cap."""

  def __init__(self):
    self._known: dict[str, tuple[tuple[int, ...], str]] = {}

  def revision(self, path: str, target: Path, stat: os.stat_result) -> str | None:
    # Copies can preserve both size and mtime. Detect replacements by
    # identity and in-place rewrites by the filesystem change time.
    key = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
    known = self._known.get(path)
    if known is not None and known[0] == key:
      return known[1]
    revision = workspace_files.file_revision(target)
    if revision is not None:
      self._known[path] = (key, revision)
    return revision

  def retain(self, paths) -> None:
    for path in set(self._known) - set(paths):
      self._known.pop(path, None)


def observe(root: Path, paths, rules: IgnoreRules, cache: RevisionCache | None = None) -> dict[str, str]:
  """The revisions of the given files, looked at one by one as a scan would
  see each (no link, nothing excluded or ignored at any level, nothing over
  the size limit), for at most ``MAX_TRACKED_FILES`` of them. A file not
  seen so is left out: unknown, never gone. For a reader that already
  follows these files when the walk stops at the cap before reaching them."""
  import stat as stat_mode
  found: dict[str, str] = {}
  for path in list(paths)[:MAX_TRACKED_FILES]:
    parts = path.split("/")
    folders = ["/".join(parts[:depth]) for depth in range(1, len(parts))]
    if not included(path, rules) or not all(enters(folder, rules) for folder in folders):
      continue  # the walk would not reach it (the same folder check as ``scan``)
    try:
      if not all(stat_mode.S_ISDIR(os.lstat(root / folder).st_mode) for folder in folders):
        continue  # a folder of it is a link (or not a folder now)
      info = os.lstat(root / path)
      if not stat_mode.S_ISREG(info.st_mode) or info.st_size > MAX_FILE_BYTES:
        continue
      revision = (cache.revision(path, root / path, info) if cache is not None
                  else workspace_files.file_revision(root / path))
    except OSError:
      continue
    if revision is not None:
      found[path] = revision
  return found


def over_file_cap(root: Path) -> bool:
  """Whether the project has more files than Möbius follows, so that some of
  what is added or changed in it may never reach everyone (``scan``). Counts
  names only."""
  found = 0
  try:
    rules = IgnoreRules.for_root(root)
  except OSError:
    return False
  for current, dirs, files in os.walk(root, followlinks=False):
    folder = Path(current).relative_to(root).as_posix()
    prefix = "" if folder == "." else f"{folder}/"
    dirs[:] = [name for name in dirs if enters(f"{prefix}{name}", rules)]
    found += sum(included(f"{prefix}{name}", rules) for name in files)
    if found > MAX_TRACKED_FILES:
      return True
  return False


def scan(root: Path, rules: IgnoreRules | None = None, cache: RevisionCache | None = None) -> Scan:
  """Every included file under ``root`` with its revision."""
  rules = rules if rules is not None else IgnoreRules.for_root(root)
  files: dict[str, str] = {}
  oversized: set[str] = set()
  unread: set[str] = set()
  unread_folders: set[str] = set()
  executable: set[str] = set()
  links: set[str] = set()
  passed_over: dict[str, str] = {}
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
          links.add(path)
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
        elif not rules.ignores(path, folder=True) and entry.name.lower() not in TOOL_FOLDERS:
          passed_over[f"{path}/"] = left_out(f"{path}/x")
        continue
      if not is_file or rules.ignores(path):
        continue
      why = left_out(path)
      if why is not None:
        if entry.name.lower() not in TOOL_FOLDERS:
          passed_over[path] = why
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
  # This is only a hash cache: eviction never means a file is gone.
  # Keep it bounded even when each partial walk sees different files.
  if cache is not None:
    cache.retain(files)
  return Scan(files, frozenset(oversized), complete, frozenset(unread), frozenset(unread_folders),
              frozenset(executable), frozenset(links), passed_over)
