"""Every project keeps its own history by itself, as an app does.

An app's changes are committed to its local Git with each new live version
(``app_git``), nobody turns that on, and nothing leaves for GitHub until the
owner sends it, as one commit with its own description. A project gets the
same: Möbius records a version

- before an agent's turn, of what people changed since the last one, so the
  agent's own version holds only the agent's work;
- before files are deleted through Möbius, of what they hold then
  (``before_delete``), so undoing the delete brings all of it back;
- when the turn ends (``turn``), named by the agent (``name_turn``); and
- once people's own edits have been quiet for ``QUIET_S`` (``people_changed``).

The versions live in a Git repository of their own, beside the project's other
private state (``<data>/project-history/<id>.git``), not in the project's
``.git``. That keeps three things true without a rule for each: a repository
the owner imported or connected keeps exactly the branches and commits people
made in it, so Push and Pull see no automatic ones; an agent's copy of a
project, which clones its ``.git`` (``agent_workspaces``), never receives files
that were deleted from it; and no agent can write the repository Möbius's own
Git runs in. Git runs through ``app_git``, isolated from every enclosing
repository.

What a version holds is what counts as the project's files
(``project_scan``): no credentials, dependencies, ignored files or anything
over its size limit. A file a scan could not read keeps its last version.

A file can begin or stop being kept while nobody touched it: ``.gitignore``
changed, or it moved past a limit. That is no change to it, so the version it
falls in sets it aside (``Version.aside``) and undoing that version leaves it
alone. What the latest scan could not see is remembered for this (``_Seen``,
``seen.json``): a file counts as new only when that scan would have seen it.
Losing it only sets more aside.

A history over ``HISTORY_MAX_BYTES`` lets its oldest versions go (``_trim``).

An app's own project is not recorded; the app keeps its history.

The project's change log says who wrote which file through Möbius, so a
version holds one person's or one agent's files, never what someone else is
in the middle of; a file more than one of them changed since its last version
is in one version credited to all of them. A member's own agent's work is
credited to that member, as in the change log. In a shared (or once shared,
``project_agent_access.is_confined``) project agents write through Möbius
too. In a private one they write the folder directly, so what the log does
not account for is the work of the agent whose turn it is.

A member sees the versions made since they joined, no earlier one: when
someone joins, whatever is not kept yet becomes a version first, and theirs
start after it (``seen_from``). ``shared.json`` beside the repository holds
where each member's start, and what is known of the files not kept yet
(``_Work``). Losing it only starts them later.

``record``, ``before_delete`` and ``undo`` run under the project's source lock.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import logging
import os
import re
import shutil
import stat
from collections import Counter
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import AsyncIterator, Iterable

from app import app_git, file_checks, fs_locks, project_scan, project_versions, settled, storage_io
from app.config import get_settings

log = logging.getLogger(__name__)

STORE_DIRNAME = "project-history"
QUIET_S = 60.0
# People who never pause that long still get a version this often.
MAX_WAIT_S = 600.0
ENABLED = os.environ.get("MOBIUS_TEST_RUNTIME") != "1"
TITLE_MAX = 120
FIRST_TITLE = "The project so far"
PATCH_MAX_BYTES = 1024 * 1024
# A change to a text file no larger than this is sent with the whole file
# around it, so the page can open the unchanged lines too.
WHOLE_FILE_MAX_BYTES = 256 * 1024
FILES_LISTED = 200
# A history larger than this lets its older half go, unless that leaves fewer
# than ``VERSIONS_KEPT`` (each may hold large files).
HISTORY_MAX_BYTES = 256 * 1024 * 1024
VERSIONS_KEPT = 20
OWNER = "owner"
_BRANCH = "refs/heads/main"
_NO_FILE = "000000"  # the mode Git gives a file that is not there
_EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
_VERSION_ID = re.compile(r"[0-9a-f]{40}")
# Git must keep every file byte for byte, whatever the project's own
# .gitattributes ask for (line endings, filters, keyword expansion). A
# repository's info/attributes wins over them.
_EXACT_BYTES = "* -text -eol -filter -ident -working-tree-encoding -export-subst\n"


class NoSuchVersion(LookupError):
  """The id names no version of this project."""


class NoRoom(Exception):
  """Keeping the project's changes would take the disk below its low-space
  line."""


class ChangedSince(Exception):
  """Undoing a version would replace later work. ``paths`` are files changed
  on the same lines and ``titles`` the later versions that did; ``taken``
  maps a file to what now has its name, or that of a folder it was in."""

  def __init__(self, paths: list[str], titles: list[str], taken: dict[str, str]):
    super().__init__(", ".join([*paths, *taken]))
    self.paths, self.titles, self.taken = paths, titles, taken


@dataclass(frozen=True)
class Actor:
  """Who a version is by, as the project's change log names them: ``owner``,
  ``member:<id>``, or the owner's agent ``agent:<chat id>``."""
  key: str
  name: str

  @classmethod
  def agent(cls, chat_id: str, name: str) -> "Actor":
    return cls(f"agent:{chat_id}", name)

  @property
  def is_agent(self) -> bool:
    return self.key.startswith("agent:")


@dataclass(frozen=True)
class FileChange:
  path: str
  status: str  # added | modified | deleted
  additions: int | None  # None: not text
  deletions: int | None


@dataclass(frozen=True)
class Version:
  id: str
  title: str
  actor: Actor
  at: int  # seconds since the epoch
  files: tuple[FileChange, ...]
  first: bool  # what the project held when its history began
  undoes: str | None
  others: tuple[Actor, ...] = ()  # who else changed its files
  undone_by: str | None = None  # the version whose undoing it still stands
  # Files that began or stopped being kept with it, which is no change to them.
  aside: tuple[str, ...] = ()


# -- the repository ----------------------------------------------------------------

def _store_root() -> Path:
  return Path(get_settings().data_dir) / STORE_DIRNAME


def repository(project_id: str) -> Path:
  if not project_id or project_id in {".", ".."} or "/" in project_id:
    raise ValueError("invalid project id")
  return _store_root() / f"{project_id}.git"


def forget(project_id: str) -> None:
  """Remove a purged project's history."""
  repo = repository(project_id)
  if repo.is_dir():
    shutil.rmtree(repo)


def _prepare(project_id: str, root: Path) -> Path:
  repo = repository(project_id)
  if not (repo / "info" / "attributes").is_file():
    # Written last, so an interrupted creation is finished here.
    repo.mkdir(parents=True, exist_ok=True)
    os.chmod(_store_root(), 0o700)
    app_git._run(repo, "init", "-q", "--bare", "-b", "main", ".")
    for key, value in (("core.bare", "false"), ("core.autocrlf", "false"), ("gc.auto", "1000"),
                       ("gc.autoDetach", "false")):
      app_git._run(repo, "config", key, value)
    (repo / "info").mkdir(exist_ok=True)
    (repo / "info" / "attributes").write_text(_EXACT_BYTES, encoding="utf-8")
  worktree = str(root.resolve())
  if app_git._run(repo, "config", "--get", "core.worktree", check=False).stdout.rstrip("\n") != worktree:
    app_git._run(repo, "config", "core.worktree", worktree)
  # Only this process writes here, under the source lock: a lock file is left
  # over from one that was killed.
  for name in ("index.lock", f"{_BRANCH}.lock"):
    (repo / name).unlink(missing_ok=True)
  return repo


def _git(repo: Path, *args: str, env: dict[str, str] | None = None, **options) -> str:
  return app_git._run(repo, *args, env={"GIT_LITERAL_PATHSPECS": "1", **(env or {})}, **options).stdout


def _tip(repo: Path) -> str | None:
  if not repo.is_dir():
    return None
  found = app_git._run(repo, "rev-parse", "-q", "--verify", f"{_BRANCH}^{{commit}}", check=False, read_only=True)
  return found.stdout.strip() or None


@functools.lru_cache(maxsize=64)
def _cache(project_id: str) -> project_scan.RevisionCache:
  return project_scan.RevisionCache()


# -- what a scan saw -----------------------------------------------------------------

@dataclass(frozen=True)
class _Seen:
  """What the latest scan could not say about the project's files."""
  complete: bool = False  # whether it reached every file
  ignore: str = ""  # the ``.gitignore`` it went by
  # Files it passed over (too large, unreadable, a link) or did not reach, and
  # folders it could not list.
  unseen: frozenset[str] = frozenset()
  # Files found to begin or stop being kept that no version holds yet.
  aside: frozenset[str] = frozenset()
  # Whether it read runs of stars in ``ignore`` as Git does (``IgnoreRules``).
  git_star_runs: bool = False

  def missed(self, paths, kept: set[str]) -> set[str]:
    """Those of ``paths`` that scan may have missed; ``kept`` are the files
    versions already followed then."""
    rules = project_scan.IgnoreRules(self.ignore, git_star_runs=self.git_star_runs)
    def unseen(path: str) -> bool:
      parts = path.split("/")
      return any("/".join(parts[:depth]) in self.unseen for depth in range(len(parts) + 1))
    return {
      path for path in paths
      if unseen(path) or (path not in kept and (not self.complete or rules.ignores(path)))
    }


def _seen_file(project_id: str) -> Path:
  return repository(project_id) / "seen.json"


def _read_seen(project_id: str) -> _Seen:
  try:
    saved = json.loads(_seen_file(project_id).read_text(encoding="utf-8"))
    return _Seen(saved["complete"], saved["ignore"], frozenset(saved["unseen"]), frozenset(saved["aside"]),
                 saved.get("git_star_runs", False))  # one saved before this was noted read them the earlier way
  except (OSError, ValueError, KeyError, TypeError):
    return _Seen()


def _write_seen(project_id: str, seen: _Seen) -> None:
  storage_io.atomic_write(_seen_file(project_id), json.dumps({
    "complete": seen.complete, "ignore": seen.ignore, "unseen": sorted(seen.unseen), "aside": sorted(seen.aside),
    "git_star_runs": seen.git_star_runs,
  }))


def _absent(target: Path) -> bool:
  """Whether no file is there, looked at directly: a scan that stopped early
  says nothing about the files it did not reach."""
  try:
    return stat.S_ISDIR(os.lstat(target).st_mode)
  except (FileNotFoundError, NotADirectoryError):
    return True
  except OSError:
    return False


# -- recording ----------------------------------------------------------------------

@dataclass(frozen=True)
class _Staged:
  """The project's files as they are now, ready to become versions."""
  repo: Path
  parent: str | None  # the last version
  tree: str
  files: dict[str, str]  # path: content revision (``project_scan``)
  seen: _Seen


# Projects whose latest changes there was no room to keep.
_unsaved: set[str] = set()


def paused(project_id: str) -> bool:
  """Whether the project's changes are not being kept for want of room."""
  return project_id in _unsaved or not project_versions.room_to_copy(0)


def _nameable(found: project_scan.Scan) -> project_scan.Scan:
  """The scan without files whose names are not valid text (old archives hold
  some): neither Git here nor the page can be given one. They count as unread."""
  def is_text(path: str) -> bool:
    try:
      path.encode()
    except UnicodeEncodeError:
      return False
    return True
  unnameable = {path for path in found.files if not is_text(path)}
  return replace(
    found, files={path: revision for path, revision in found.files.items() if path not in unnameable},
    unread=found.unread | unnameable,
  ) if unnameable else found


def _stage(project_id: str, root: Path) -> _Staged | None:
  """None when there is nothing to keep yet. Raises ``NoRoom``: the next
  version then holds these changes too."""
  def room_for(size: int) -> None:
    if not project_versions.room_to_copy(size):
      _unsaved.add(project_id)
      raise NoRoom(project_id)
  room_for(0)
  rules = project_scan.IgnoreRules.for_root(root)
  found = _nameable(project_scan.scan(root, rules, cache=_cache(project_id)))
  parent = _tip(repository(project_id))
  if parent is None and "" in found.unread:
    _unsaved.discard(project_id)
    return None
  repo = _prepare(project_id, root)
  tracked = {path for path in _git(repo, "ls-files", "-z").split("\0") if path}
  reached = "" not in found.unread  # the project's folder itself could be listed
  absent = {path for path in tracked - found.files.keys() if reached and _absent(root / path)}
  stopped = {path for path in tracked - absent if found.gone(path)}
  last = _read_seen(project_id)
  began = last.missed(found.files, tracked) if parent else set()

  if parent:
    app_git._run(repo, "update-index", "-q", "--refresh", check=False, timeout=300)
    edited = {path for path in _git(repo, "diff-files", "-z", "--name-only").split("\0") if path in found.files}
  else:
    edited = set()
  size = 0
  for path in edited | (found.files.keys() - tracked):
    with contextlib.suppress(OSError):
      size += (root / path).lstat().st_size
  room_for(size)
  _unsaved.discard(project_id)

  # Written before the index moves on: cut short in between, the same files
  # are found again.
  left = tracked - absent - stopped - found.files.keys()
  seen = _Seen(
    found.complete, rules.text, found.oversized | found.unread | found.links | left, last.aside | began | stopped,
    rules.git_star_runs,
  )
  _write_seen(project_id, seen)
  if absent or stopped:
    _git(repo, "update-index", "--force-remove", "-z", "--stdin", input=_listed(absent | stopped))
  _git(repo, "update-index", "--add", "--replace", "--remove", "-z", "--stdin", input=_listed(found.files), timeout=300)
  return _Staged(repo, parent, _git(repo, "write-tree").strip(), found.files, seen)


def _commit(repo: Path, parent: str | None, tree: str, actors: list[Actor], *, title: str | None = None,
            undoes: str | None = None, aside: set[str] | frozenset[str] = frozenset()) -> str:
  first, *others = [Actor(actor.key, _one_line(actor.name) or "Someone") for actor in actors]
  message = "\n".join([
    _one_line(title) or _describe(repo, parent, tree, aside), "",
    f"Actor: {first.key}", f"Name: {first.name}", *(f"With: {other.key} {other.name}" for other in others),
    *([f"Undoes: {undoes}"] if undoes else []), *([f"Aside: {len(aside)}"] if aside else []),
  ])
  version = _git(repo, "commit-tree", tree, *(["-p", parent] if parent else []), "-m", message).strip()
  if aside:
    # Beside the repository's objects: there can be thousands of names.
    storage_io.atomic_write(_aside_file(repo, version), json.dumps(sorted(aside)))
  _git(repo, "update-ref", _BRANCH, version, parent or "0" * 40)
  return version


def _aside_file(repo: Path, version: str) -> Path:
  return repo / "aside" / f"{version}.json"


def _tidy(repo: Path) -> None:
  """After new versions: Git's own upkeep, and a bound on the history."""
  app_git._run(repo, "gc", "--auto", "-q", check=False, timeout=300)
  size = _size(repo)
  if size > HISTORY_MAX_BYTES and project_versions.room_to_copy(size):  # Git packs what stays anew first
    _trim(repo)


def _size(repo: Path) -> int:
  counts = dict(line.split(": ", 1) for line in _git(repo, "count-objects", "-v", read_only=True).splitlines())
  return (int(counts["size"]) + int(counts["size-pack"])) * 1024


def _trim(repo: Path) -> None:
  """Let the older half of the versions go. The oldest one left becomes what
  the project held when its history begins; each one left keeps its id."""
  versions = _git(repo, "rev-list", _BRANCH, "--", read_only=True).split()
  kept = versions[:len(versions) // 2]
  if len(kept) < VERSIONS_KEPT:
    return
  storage_io.atomic_write(repo / "shallow", f"{kept[-1]}\n")
  _git(repo, "reflog", "expire", "--expire=now", "--all")
  app_git._run(repo, "gc", "--prune=now", "-q", check=False, timeout=600)
  for saved in (repo / "aside").glob("*.json"):
    if saved.stem not in kept[:-1]:
      saved.unlink(missing_ok=True)


_UNKNOWN = "?"
_KEPT = "git:"


@dataclass(eq=False)
class _Work:
  """One file since the last version, wherever it was moved: who changed it,
  what it should hold by the change log, and the names it was moved away
  from. What it holds is a content revision, the last version's own (``_KEPT``
  and its Git id), None for no file, or ``_UNKNOWN``."""
  by: dict[str, Actor]
  holds: str | None
  came_from: set[str] = field(default_factory=set)


@dataclass
class _Shared:
  """Whose work the project's next versions hold, and who may see which."""
  cursor: int | None = None  # the change log is read up to here
  # What the log said, up to there, of each file that no version holds yet.
  pending: dict[str, _Work] = field(default_factory=dict)
  # Each member's versions come after this one ("": all of them).
  members: dict[str, str] = field(default_factory=dict)


def _shared_file(project_id: str) -> Path:
  return repository(project_id) / "shared.json"


def _read_shared(project_id: str) -> _Shared:
  try:
    saved = json.loads(_shared_file(project_id).read_text(encoding="utf-8"))
    holds, came_from = saved.get("holds", {}), saved.get("came_from", {})  # older files have neither
    return _Shared(saved["cursor"], {
      path: _Work({key: Actor(key, name) for key, name in by}, holds.get(path, _UNKNOWN), set(came_from.get(path, ())))
      for path, by in saved["pending"].items()
    }, saved["members"])
  except (OSError, ValueError, KeyError, TypeError):
    return _Shared()


def _write_shared(project_id: str, shared: _Shared) -> None:
  target = _shared_file(project_id)
  if not target.parent.is_dir():
    target.parent.mkdir(parents=True)
    os.chmod(_store_root(), 0o700)
  temp = target.with_suffix(".tmp")
  temp.write_text(json.dumps({
    "cursor": shared.cursor, "members": shared.members,
    "pending": {path: [[actor.key, actor.name] for actor in work.by.values()] for path, work in shared.pending.items()},
    "holds": {path: work.holds for path, work in shared.pending.items()},
    "came_from": {path: sorted(work.came_from) for path, work in shared.pending.items() if work.came_from},
  }), encoding="utf-8")
  os.replace(temp, target)


def record(project: "Recorded", *, turn_of: Actor | None = None, title: str | None = None,
           busy: frozenset[str] = frozenset(), fallback: Actor | None = None, only: set[str] | None = None,
           apart_from: str | None = None, undoes: str | None = None) -> list[str]:
  """Keep what is not kept yet of the project, a version for each person or
  agent, and return the new versions' ids.

  With ``turn_of``, what that one wrote is named ``title``. In a shared
  project it is then the only one: others may be in the middle of theirs. In
  a private one only people's work is logged, and it is never half done.
  Without it, everyone's but those of ``busy`` (the actors whose agents are at
  work). ``only`` limits it to some files, whoever wrote them, except those
  that ``apart_from`` alone did. A file nobody logged is by ``fallback``, or the
  owner. When someone joined since the last version, everything is kept first:
  their versions start after it."""
  staged = _stage(project.id, project.root)
  if staged is None and _tip(repository(project.id)):
    return []
  shared = _read_shared(project.id)
  repo, parent, tree = (staged.repo, staged.parent, staged.tree) if staged else (repository(project.id), None, None)
  changed = _changed(repo, parent, tree) if parent else {}
  aside = staged.seen.aside & changed.keys() if staged else frozenset()
  works, shared.cursor = _works(project, shared, staged, changed, fallback or project.owner)
  if aside and ".gitignore" in works:
    # Who changed the rules also decided what they take in or leave out.
    for path in aside:
      works[path].by = works[".gitignore"].by
    if only is not None and ".gitignore" in only:
      only = only | aside
  if only is not None:
    # One version holds the whole move: the file, and each name it left that
    # nothing else has now.
    for path, work in works.items():
      move = {path, *(name for name in work.came_from & changed.keys() if changed[name][0] == _NO_FILE)}
      if move & only:
        only = only | move
  joined = [member for member in project.members if member not in shared.members] if only is None else []

  groups: list[tuple[list[Actor], list[str]]] = []
  left = {
    path: work.by for path, work in works.items()
    if only is None or (path in only and work.by.keys() != {apart_from})
  }
  def take(actor: Actor) -> None:
    paths = [path for path, by in left.items() if actor.key in by]
    if paths:
      together = {actor.key: actor}
      for path in paths:
        for key, one in left.pop(path).items():
          together.setdefault(key, one)
      groups.append((list(together.values()), paths))

  if turn_of is not None:
    take(turn_of)
  if turn_of is None or joined or not project.shared:
    if not joined and only is None:
      left = {path: by for path, by in left.items() if not busy & by.keys()}
    for actor in {key: actor for by in left.values() for key, actor in by.items()}.values():
      take(actor)

  made = []
  if parent is None and tree is not None:
    parent = _commit(repo, None, tree, [project.owner])
    if staged.files:  # else only a start for the versions after it (``_Sight``)
      made.append(parent)
  for actors, paths in groups:
    named = turn_of is not None and actors[0].key == turn_of.key
    parent = _commit(
      repo, parent, _tree_with(repo, parent, {path: changed[path] for path in paths}), actors,
      title=title if named else None, undoes=undoes if named else None, aside=aside.intersection(paths),
    )
    made.append(parent)
    for path in paths:
      del works[path]
  shared.pending = works
  shared.members = {
    member: shared.members.get(member, parent or "") for member in project.members
    if member in shared.members or member in joined
  }
  _write_shared(project.id, shared)
  if staged and staged.seen.aside != (waiting := aside & works.keys()):
    _write_seen(project.id, replace(staged.seen, aside=waiting))
  if made:
    _tidy(repo)
  return made


def _changed(repo: Path, parent: str, tree: str) -> dict[str, tuple[str, str]]:
  """Each file that differs from the last version: its mode and content now."""
  parts = _git(repo, "diff-tree", "-r", "-z", "--raw", "--no-renames", "--no-abbrev", parent, tree).split("\0")
  return {path: tuple(entry.split(" ")[1:4:2]) for entry, path in zip(parts[::2], parts[1::2])}


def _works(project: "Recorded", shared: _Shared, staged: _Staged | None, changed: dict,
           unlogged: Actor) -> tuple[dict[str, _Work], int]:
  """What is known of each changed file since its last version, and how far
  the change log was read for it."""
  from app import models
  from app.database import SessionLocal
  from app.project_activity import PROJECT_CHANGE_LIMIT
  log_of = models.ProjectChange.project_id == project.id
  with SessionLocal() as db:
    rows = db.query(models.ProjectChange).filter(
      log_of, models.ProjectChange.id > shared.cursor, models.ProjectChange.path.isnot(None),
    ).order_by(models.ProjectChange.id).all() if shared.cursor is not None else []
    cursor = db.query(models.ProjectChange.id).filter(log_of).order_by(
      models.ProjectChange.id.desc()).limit(1).scalar() or 0
    # The log keeps only its latest rows: whether it dropped some unread ones.
    cut = db.query(models.ProjectChange.id).filter(log_of).count() >= PROJECT_CHANGE_LIMIT and (
      not shared.cursor or db.get(models.ProjectChange, shared.cursor) is None)
  wrote = Counter(_by(project, row) for row in rows)
  if project.shared and wrote and cut:
    # What the log dropped was this burst's.
    unlogged = wrote.most_common(1)[0][0]
  if not changed:
    return {}, cursor
  works = _follow(project, shared, staged, rows, changed, unlogged if unlogged.is_agent and not project.shared else None)
  for work in works.values():
    work.by = work.by or {unlogged.key: unlogged}
  return works, cursor


def _by(project: "Recorded", row) -> Actor:
  return project.owner if row.actor_key == OWNER else Actor(row.actor_key, row.display_name)


def _follow(project: "Recorded", shared: _Shared, staged: _Staged, rows: list, changed: dict,
            agent: Actor | None) -> dict[str, _Work]:
  """The work on each changed file, following the change log from the last
  version. A moved file takes its writers along, and its old name shares them,
  so that one version holds the whole move. With ``agent``, one that writes the
  folder directly, a file that holds something else than the log says is also
  its work."""
  from app.project_files import _within
  kept = {}
  for entry in filter(None, _git(staged.repo, "ls-tree", "-r", "-z", staged.parent).split("\0")):
    mode_kind_oid, path = entry.split("\t", 1)
    kept[path] = _KEPT + mode_kind_oid.split(" ")[2]
  works: dict[str, _Work] = {}
  into: list[tuple[str, Actor]] = []  # where something was moved, and by whom

  def work(path: str) -> _Work:
    if path not in works:
      works[path] = shared.pending.get(path) or _Work({}, kept.get(path))
    return works[path]

  def files_in(folder: str) -> list[str]:  # or the file itself
    return [path for path in {*works, *kept, *shared.pending} if _within(path, folder) and work(path).holds is not None]

  for row in rows:
    actor = _by(project, row)
    if row.kind == "path_moved" and row.prior_path:
      into.append((row.path, actor))
      for path in files_in(row.prior_path):
        moved, to = works[path], row.path + path[len(row.prior_path):]
        was = work(to)  # deleted before, for its name to be free
        if agent and was.holds not in (_UNKNOWN, None):
          was.by.setdefault(agent.key, agent)
        moved.by = {**moved.by, **was.by, actor.key: actor}
        moved.came_from |= {path} | was.came_from
        works[path], works[to] = _Work({actor.key: actor}, None), moved
    elif row.kind == "path_deleted":
      for path in files_in(row.path):
        works[path].by.setdefault(actor.key, actor)
        works[path].holds = None
    elif row.kind == "file_saved":
      saved = work(row.path)
      if agent and not _was(staged.repo, saved.holds, row.base_revision):
        saved.by.setdefault(agent.key, agent)
      saved.by.setdefault(actor.key, actor)
      saved.holds = row.revision

  for path in changed:
    if work(path).holds is None:
      # The log never saw this file: it may have come along with its folder.
      works[path].by.update((actor.key, actor) for folder, actor in into if _within(path, folder))
  if agent:
    for path, now in works.items():
      if path not in staged.files and not _absent(project.root / path):
        continue  # there, but not kept: what it holds is not known
      _mode, oid = changed.get(path, ("", None))
      content = staged.files.get(path)
      if now.holds is not None and now.holds.startswith(_KEPT):
        content = _KEPT + oid if oid else kept.get(path)
      if now.holds not in (_UNKNOWN, content):
        now.by.setdefault(agent.key, agent)
  by = {path: dict(works[path].by) for path in changed}
  for moved in works.values():
    for name in moved.came_from & by.keys():
      by[name].update(moved.by)
  return {path: replace(works[path], by=by[path]) for path in changed}


def _was(repo: Path, holds: str | None, revision: str | None) -> bool:
  """Whether a save that replaced ``revision`` found what the log said."""
  if holds is not None and holds.startswith(_KEPT):
    kept = app_git._run(repo, "cat-file", "blob", holds.removeprefix(_KEPT), text=False, check=False, read_only=True)
    # Its version may have been let go meanwhile (``_trim``).
    holds = _UNKNOWN if kept.returncode else project_scan.revision_of(kept.stdout)
  return holds in (_UNKNOWN, revision)


def _tree_with(repo: Path, parent: str, files: dict[str, tuple[str, str]]) -> str:
  """The last version's tree with only ``files`` as they are now."""
  index = repo / "partial.index"
  for name in (index, index.with_suffix(".index.lock")):
    name.unlink(missing_ok=True)
  env = {"GIT_INDEX_FILE": str(index)}
  try:
    _git(repo, "read-tree", parent, env=env)
    _git(repo, "update-index", "--replace", "-z", "--index-info", env=env, input="".join(
      f"{'0' if mode == _NO_FILE else mode} {oid}\t{path}\0" for path, (mode, oid) in files.items()
    ))
    return _git(repo, "write-tree", env=env).strip()
  finally:
    index.unlink(missing_ok=True)


def seen_from(project_id: str, member_id: str) -> str | None:
  """The version after which a member's own start ("": all of them), or None
  while that is not settled (``admit``)."""
  return _read_shared(project_id).members.get(member_id)


def files_since(project_id: str, since: str) -> frozenset[tuple[str, str]]:
  """Every file the project held from ``since`` (``seen_from``) on, as its path
  and Git's id for its content: what a member may have seen. Both, since what a
  file was called, or which one held a text, can be what was taken out."""
  repo = repository(project_id)
  if (tip := _tip(repo)) is None:
    return frozenset()
  start = _Sight(repo, since).since
  files = set()
  for entry in filter(None, _git(repo, "ls-tree", "-r", "-z", start or tip, read_only=True).split("\0")):
    about, path = entry.split("\t", 1)
    files.add((path, about.split()[2]))
  later = iter(_git(repo, "log", "-z", "--format=", "--raw", "--no-renames", "--no-abbrev", "--root",
                    tip, *([f"^{start}"] if start else []), "--", read_only=True).split("\0"))
  for about in later:
    if about := about.strip():  # nothing stands between two versions
      files.add((next(later), about.split(" ", 4)[3]))
  return frozenset(files)


def _listed(paths) -> str:
  return "".join(f"{path}\0" for path in paths)


def _one_line(text: str | None) -> str:
  line = " ".join("".join(char if char.isprintable() else " " for char in text or "").split())
  return line if len(line) <= TITLE_MAX else line[:TITLE_MAX - 1].rstrip() + "…"


def _describe(repo: Path, parent: str | None, tree: str, aside: set[str] | frozenset[str]) -> str:
  """What a version did, by its files, when nobody named it."""
  if parent is None:
    return FIRST_TITLE
  parts = _git(repo, "diff-tree", "-r", "-z", "--name-status", "-M100%", parent, tree).split("\0")
  changes = []
  while len(parts) > 1:
    status = parts.pop(0)
    changes.append((status[0], [parts.pop(0) for _ in range(2 if status[0] == "R" else 1)]))
  if not (changes := [change for change in changes if not aside.issuperset(change[1])]):
    name, *more = sorted(aside)
    return _one_line(f"Changed which files are kept: {f'{len(aside)} files' if more else name}")
  verbs = {"A": "Added", "D": "Deleted", "R": "Renamed"}
  if len(changes) == 1:
    (status, names), = changes
    return _one_line(f"{verbs.get(status, 'Edited')} {' to '.join(names)}")
  kinds = {status for status, _names in changes}
  verb = verbs.get(kinds.pop(), "Edited") if len(kinds) == 1 else "Edited"
  return f"{verb} {len(changes)} files"


# -- reading ------------------------------------------------------------------------

_FORMAT = "%x01" + "%x02".join([
  "%H", "%P", "%ct", "%s",
  *(f"%(trailers:key={key},valueonly,separator=%x20)" for key in ("Actor", "Name", "Undoes", "Aside")),
  "%(trailers:key=With,valueonly,separator=%x03)",
]) + "%x02"
_STATUS = {"A": "added", "D": "deleted"}


def versions(project_id: str, *, limit: int = 50, before: str | None = None, since: str | None = None) -> list[Version]:
  """The project's versions, newest first; ``before`` a known one for more.
  ``since`` (``seen_from``): only those a member may see."""
  repo = repository(project_id)
  tip = _tip(repo)
  if tip is None:
    return []
  sight = _Sight(repo, since)
  since = sight.since
  start = f"{sight.known(before)}^" if before else tip
  if before and app_git._run(repo, "rev-parse", "-q", "--verify", start, check=False, read_only=True).returncode:
    return []  # ``before`` is the first one
  out = _git(repo, "log", "-z", f"-n{limit}", f"--format={_FORMAT}", "--raw", "--numstat", "--no-renames", "--root",
             "--no-abbrev", start, *([f"^{since}"] if since else []), "--", read_only=True)
  return [sight.of(_parse(repo, entry)) for entry in out.split("\x01")[1:]]


def _parse(repo: Path, entry: str) -> Version:
  *fields, changed = entry.split("\x02")
  version, parents, at, title, actor, name, undoes, set_aside, others = fields
  statuses, counts = {}, {}
  parts = iter(changed.strip("\n").split("\0"))
  for part in parts:
    part = part.lstrip("\n")
    if part.startswith(":"):
      statuses[next(parts)] = _STATUS.get(part.rsplit(" ", 1)[1], "modified")
    elif part.count("\t") >= 2:
      added, removed, path = part.split("\t", 2)
      counts[path] = (int(added), int(removed)) if added != "-" else (None, None)
  first = not parents
  aside = json.loads(_aside_file(repo, version).read_text(encoding="utf-8")) if set_aside.strip() and not first else []
  return Version(
    id=version, title=FIRST_TITLE if first else title, actor=Actor(actor.strip(), name.strip()), at=int(at),
    first=first, undoes=undoes.strip() or None,
    others=tuple(Actor(*other.strip().split(" ", 1)) for other in others.split("\x03") if other.strip()),
    files=tuple(FileChange(path, status, *counts.get(path, (None, None))) for path, status in statuses.items()
                if path not in aside),
    aside=tuple(aside),
  )


def ever_held(project_id: str, paths: Iterable[str]) -> set[str]:
  """Which of these files any version holds, so that undoing one could bring
  an earlier text of it back."""
  repo = repository(project_id)
  if not (wanted := sorted(set(paths))) or (tip := _tip(repo)) is None:
    return set()
  changed = _git(repo, "log", "-z", "--format=", "--name-only", "--no-renames", tip, "--", *wanted, read_only=True)
  return set(wanted).intersection(changed.split("\0"))


def version(project_id: str, version_id: str, *, since: str | None = None) -> Version:
  """One of the project's versions."""
  repo = repository(project_id)
  sight = _Sight(repo, since)
  return sight.of(_version(repo, sight.known(version_id)))


class _Sight:
  """Which versions a reader may see, all of them or a member's own
  (``since``), and which have been undone."""

  def __init__(self, repo: Path, since: str | None = None):
    self._undoes: dict[str, str] = {}  # version: the one it undid
    # The versions whose undoing still stands, with what undid each: undoing
    # an undo brings its version back.
    self._undone: dict[str, str] = {}
    self._all: set[str] = set()
    start = None  # the version of a project that was still empty: nobody's work
    if _tip(repo) is not None:
      out = _git(repo, "log", "--format=%H %T %(trailers:key=Undoes,valueonly,separator=%x20)", _BRANCH, "--",
                 read_only=True)
      for line in out.splitlines():  # newest first
        version, tree, undoes = line.split(" ", 2)
        self._all.add(version)
        start = version if tree == _EMPTY_TREE else None
        if undoes := undoes.strip():
          self._undoes[version] = undoes
          if version not in self._undone:
            self._undone.setdefault(undoes, version)
    # A member's start can be older than every version left.
    self.since = since if since in self._all else start
    self._seen = self._all
    if self.since:
      self._seen = set(_git(repo, "rev-list", _BRANCH, f"^{self.since}", "--", read_only=True).split())

  def known(self, version: str | None) -> str:
    if version not in self._seen:
      raise NoSuchVersion(version)
    return version

  def __contains__(self, version: str | None) -> bool:
    return version in self._all

  def title(self, version: str, title: str) -> str:
    """An undo is titled after the version it undid: not to someone who may
    not see that one."""
    undone = version
    while undone := self._undoes.get(undone):
      if undone not in self._seen:
        return f"{title.partition(':')[0]} an earlier change"
    return title

  def of(self, version: Version) -> Version:
    return replace(
      version, title=self.title(version.id, version.title), undone_by=self._undone.get(version.id),
      undoes=version.undoes if version.undoes in self._seen else None,
    )


def file_diff(project_id: str, version: str, path: str, *, since: str | None = None) -> dict:
  """What a version did to one file, in the shape of the project's other
  diffs (``project_git.project_file_diff``). ``whole`` says the patch holds
  every line of the file, not only those near a change."""
  repo = repository(project_id)
  # Of a file this version did not change, the newest older version that did.
  entries = [_parse(repo, part) for part in _git(
    repo, "log", "-z", "-n1", f"--format={_FORMAT}", "--raw", "--numstat", "--no-renames", "--root", "--no-abbrev",
    _Sight(repo, since).known(version), "--", path, read_only=True,
  ).split("\x01")[1:]]
  change = next((file for entry in entries if entry.id == version for file in entry.files if file.path == path), None)
  if change is None:
    raise NoSuchVersion(path)
  def patch_with(context: int) -> bytes:
    return app_git._run(
      repo, "diff-tree", "-p", f"-U{context}", "--no-commit-id", "--no-color", "--no-ext-diff", "--no-renames", "--root",
      version, "--", path, env={"GIT_LITERAL_PATHSPECS": "1"}, text=False, read_only=True,
    ).stdout

  binary = change.additions is None
  patch = b"" if binary else patch_with(1_000_000)
  whole = not binary and len(patch) <= WHOLE_FILE_MAX_BYTES
  if not binary and not whole:
    patch = patch_with(3)
  return {
    "available": True, "status": change.status, "binary": binary,
    "patch": patch[:PATCH_MAX_BYTES].decode("utf-8", "replace"), "whole": whole,
    "additions": change.additions or 0, "deletions": change.deletions or 0, "changed_lines": [],
    "truncated": len(patch) > PATCH_MAX_BYTES,
  }


# -- undoing ------------------------------------------------------------------------

@dataclass(frozen=True)
class _Held:
  """One file as a version holds it; ``content`` None when it holds none
  there, or a folder."""
  content: bytes | None
  executable: bool = False


def _held(repo: Path, commit: str, path: str) -> _Held:
  listed = _git(repo, "ls-tree", "-z", commit, "--", path, read_only=True).rstrip("\0")
  if not listed:
    return _Held(None)
  mode, kind, oid = listed.split("\t", 1)[0].split(" ")
  if kind != "blob":
    return _Held(None)
  return _Held(app_git._run(repo, "cat-file", "blob", oid, text=False, read_only=True).stdout, mode == "100755")


@dataclass(frozen=True)
class Undone:
  version: str | None  # the undo's own; None when nothing was left to undo, or room to keep it ran out meanwhile
  outcomes: list  # what landed (``project_mutations.Outcome``)
  missed: tuple[str, ...] = ()  # files that could not be taken back after all


def undo(project: "Recorded", version_id: str, actor: Actor, *, since: str | None = None) -> Undone:
  """Take one version's changes back, all of its files or none, leaving
  everything later in place, and record that as a version of its own. Undoing
  that one puts the changes back.

  Raises ``AuthorMayNotWrite`` when ``actor`` may no longer edit the project,
  ``ChangedSince`` when later work is in the way, and ``NoRoom`` when
  there is no room to keep the undo. Only what goes wrong while the files are written
  leaves some of them out (``Undone.missed``); the version then does not count
  as undone."""
  from app import project_mutations
  project_id, root, repo = project.id, project.root, repository(project.id)
  if not project_mutations.may_still_write(project_id, actor.key):
    raise project_mutations.AuthorMayNotWrite(actor.key)  # removed while this waited for the lock
  sight = _Sight(repo, since)
  version = _version(repo, sight.known(version_id))
  if version.first or not version.files:
    raise NoSuchVersion(version_id)
  # What is not kept yet stays its own version: of the agent at work, if one is.
  paths = {file.path for file in version.files}
  working = next(iter(_working.get(project_id, {}).values()), None)
  unlogged = working.actor if working and not project.shared else None
  record(project, only=paths, fallback=unlogged)
  changes, clashes, taken = [], [], {}
  for file in version.files:
    before, after = _held(repo, f"{version.id}^", file.path), _held(repo, version.id, file.path)
    now = _now(root, file.path)
    if now is None:
      taken[file.path] = file.path
      continue
    wanted = _without(file.path, before, after, now)
    if wanted is None or len(wanted.content or b"") > project_versions.MAX_VERSION_BYTES:
      clashes.append(file.path)
    elif wanted != now:
      if wanted.content is not None and (blocker := project_mutations.in_the_way(root, file.path)):
        taken[file.path] = blocker
        continue
      changes.append(project_mutations.Change(
        path=file.path, content=wanted.content,
        base_revision=project_versions.keep(project_id, now.content) if now.content is not None else None,
        executable=wanted.executable if wanted.content is not None else None,
      ))
  if clashes or taken:
    titles = (_in_the_way(repo, version.id, path, sight) for path in clashes)
    raise ChangedSince(clashes, list(dict.fromkeys(filter(None, titles))), taken)
  # Each file is written, and kept as part of the undo's version.
  if not project_versions.room_to_copy(2 * sum(len(change.content or b"") for change in changes)):
    raise NoRoom(project_id)
  outcomes = project_mutations.apply_changes(
    project_id=project_id, root=root, changes=changes, actor_key=actor.key, display_name=actor.name,
  )[1] if changes else []
  missed = tuple(outcome.path for outcome in outcomes if outcome.result in project_mutations.NOT_MADE)
  original = version.undoes if version.undoes in sight else None
  title = f"Put back: {_version(repo, original).title}" if original else f"Undid: {version.title}"
  if missed:
    title = f"Partly {title[0].lower()}{title[1:]}"
  try:
    made = record(
      project, turn_of=actor, fallback=unlogged, only=paths, title=title, undoes=None if missed else version.id,
    )
  except NoRoom:
    made = []  # the files are undone all the same; the next version holds it
  return Undone(made[0] if made else None, outcomes, missed)


def _version(repo: Path, version_id: str) -> Version:
  return _parse(repo, _git(
    repo, "log", "-z", "-n1", f"--format={_FORMAT}", "--raw", "--numstat", "--no-renames", "--root", "--no-abbrev",
    version_id, "--", read_only=True,
  ).split("\x01")[1])


def _now(root: Path, path: str) -> _Held | None:
  """The project's file now; None when what is there is no plain file."""
  target = root / path
  try:
    if any((root / folder).is_symlink() for folder in Path(path).parents[:-1]):
      return _Held(None)  # the folder is gone; what the link leads to is no project file
    if target.is_symlink() or not target.is_file():
      return None if os.path.lexists(target) else _Held(None)
    return _Held(target.read_bytes(), bool(target.stat().st_mode & 0o111))
  except (FileNotFoundError, NotADirectoryError):
    return _Held(None)


def _without(path: str, before: _Held, after: _Held, now: _Held) -> _Held | None:
  """``now`` with the step from ``before`` to ``after`` taken back; None when
  later work is on the same lines."""
  if now == after:
    return before
  if now == before:
    return now
  if None in (before.content, after.content, now.content):
    return None
  content = file_checks.combine(path, after.content, now.content, before.content)
  if content is None:
    return None
  return _Held(content, before.executable if now.executable == after.executable else now.executable)


def _in_the_way(repo: Path, version_id: str, path: str, sight: _Sight) -> str | None:
  """The later version that put its work on the same lines of ``path``: the
  one from which on taking ``version_id`` back stopped being possible."""
  before, after = _held(repo, f"{version_id}^", path), _held(repo, version_id, path)
  found = None
  out = _git(repo, "log", "-z", "--reverse", "--format=%H %s", f"{version_id}..{_BRANCH}", "--", path, read_only=True)
  for line in filter(None, out.split("\0")):
    later, _, title = line.partition(" ")
    if _without(path, before, after, _held(repo, later, path)) is not None:
      found = None
    elif path in _version(repo, later).aside:
      continue  # it only stopped keeping the file
    elif found is None:
      found = sight.title(later, title)
  return found


# -- when versions are recorded -----------------------------------------------------

@dataclass(frozen=True)
class _Turn:
  actor: Actor
  shared: bool  # whether the project was when it began


# The agent turns under way in each project, by chat. In a private one people's
# quiet time waits for them, since the files may hold half an agent's change.
_working: dict[str, dict[str, _Turn]] = {}
_titles: dict[str, str] = {}
_pending: dict[str, asyncio.TimerHandle] = {}
_waiting_since: dict[str, float] = {}


def name_turn(chat_id: str, title: str) -> None:
  """The agent's own words for what its running turn changed; the last wins."""
  _titles[chat_id] = title


@dataclass(frozen=True)
class Recorded:
  id: str
  root: Path
  owner: Actor
  shared: bool = False  # or once shared (``project_agent_access.is_confined``)
  members: tuple[str, ...] = ()  # the people in it now, besides the owner


def keeps(project) -> bool:
  """Whether Möbius keeps this project's history (see the module docstring)."""
  from app.project_templates import linked_app_id
  return project.deleted_at is None and linked_app_id(project.template_snapshot_json) is None


def recorded_project(project_id: str) -> Recorded | None:
  """The project when Möbius keeps its history (``keeps``)."""
  from app import models, project_agent_access
  from app.database import SessionLocal
  from app.routes.projects import _project_root
  with SessionLocal() as db:
    project = db.get(models.Project, project_id)
    if project is None or not keeps(project):
      return None
    owner = db.query(models.Owner).first()
    return Recorded(
      str(project.id), _project_root(project), Actor(OWNER, (owner and owner.username) or "Owner"),
      project_agent_access.is_confined(db, project),
      tuple(member for (member,) in db.query(models.ProjectMember.id).filter(
        models.ProjectMember.project_id == project.id, models.ProjectMember.revoked_at.is_(None),
      )),
    )


def _of_chat(chat_id: str) -> tuple[Recorded, Actor] | None:
  """A chat's project, and who its agent's work is credited to there."""
  from app import models, project_guest_chats
  from app.database import SessionLocal
  with SessionLocal() as db:
    chat = db.get(models.Chat, chat_id)
    if chat is None or not chat.project_id:
      return None
    project_id = str(chat.project_id)
    member = project_guest_chats.member_of(db, chat_id)
    actor = (
      Actor(f"member:{member.id}", str(member.display_name)) if member is not None
      else Actor.agent(chat_id, chat.title or "Project agent")
    )
  project = recorded_project(project_id)
  return (project, actor) if project is not None else None


async def _record(project: Recorded, *, turn_of: Actor | None = None, title: str | None = None,
                  fallback: Actor | None = None) -> None:
  """Record what an agent's turn (``turn_of``) or people changed, and never
  let a failure reach the turn: the next version then holds it too."""
  try:
    async with fs_locks.source_dir_lock(str(project.root)):
      # Read under the lock: a turn counts as under way until its own version
      # is made, so nobody else's takes its work.
      working = list(_working.get(project.id, {}).values())
      if not project.shared and turn_of is None and working:
        return  # the turn's end records it
      # Nothing logged what an agent wrote in a private project, or in one
      # shared in the middle of its turn.
      fallback = fallback or next((turn.actor for turn in working if not turn.shared), None)
      was_paused = project.id in _unsaved
      try:
        made = await settled.run_settled(
          record, project, turn_of=turn_of, title=title, fallback=fallback,
          busy=frozenset(turn.actor.key for turn in working) if project.shared else frozenset(),
        )
      except NoRoom:
        log.warning("not enough free space to record project %s", project.id)
        made = []
    if made or was_paused != (project.id in _unsaved):
      announce(project.id)
  except Exception:
    log.exception("could not record a version of project %s", project.id)


def before_delete(project_id: str, paths: set[str], *, turn_of: str | None = None) -> None:
  """Keep what the files at ``paths`` hold now, whoever wrote them and however
  recently: ``project_mutations.apply_changes`` removes them next. With
  ``turn_of``, the agent whose turn removes them, what it alone wrote stays
  part of that turn's version. Never stops the delete: without room, that
  keeps its own copy or is refused."""
  try:
    if (project := recorded_project(project_id)) is None:
      return
    # In a private project nothing logged what the agent at work wrote (``undo``).
    working = next(iter(_working.get(project.id, {}).values()), None)
    fallback = working.actor if working and not project.shared else None
    if record(project, only=paths, apart_from=turn_of, fallback=fallback):
      announce(project.id)
  except NoRoom:
    log.warning("not enough free space to record project %s", project_id)
  except Exception:
    log.exception("could not record a version of project %s", project_id)


async def catch_up(project: Recorded) -> None:
  """Record what there was no room for, once there is: freeing space is no
  change to the project, so nothing else would."""
  if project.id in _unsaved and await asyncio.to_thread(project_versions.room_to_copy, 0):
    await _record(project)


def announce(project_id: str) -> None:
  """Tell everyone looking at the project that it has a new version."""
  from app import project_feed
  project_feed.touch(project_id, "history")


async def _found(read, *args):
  try:
    return await asyncio.to_thread(read, *args)
  except Exception:
    log.exception("could not read the project to record (%s)", args)
    return None


@contextlib.asynccontextmanager
async def turn(chat_id: str) -> AsyncIterator[None]:
  """Around one agent run and its workspace's last publish: what people
  changed before it is a version of theirs, and what the run changed one of
  the agent's."""
  found = await _found(_of_chat, chat_id)
  if found is None:
    yield
    return
  project, actor = found
  await _record(project)
  _titles.pop(chat_id, None)
  began = _Turn(actor, project.shared)
  _working.setdefault(project.id, {})[chat_id] = began
  try:
    yield
  finally:
    try:
      title = _titles.pop(chat_id, None)
      # Read again: it may have been shared, or the chat renamed, meanwhile.
      if (now := await _found(_of_chat, chat_id)) is not None:
        await _record(now[0], turn_of=now[1], title=title, fallback=None if began.shared else now[1])
    finally:
      turns = _working.get(project.id, {})
      if turns.get(chat_id) is began:
        del turns[chat_id]
      if not turns:
        _working.pop(project.id, None)


def people_changed(project_id: str) -> None:
  """The project's files may have changed through Möbius: record a version
  once it is quiet. On the event loop (``project_feed``)."""
  if not ENABLED:
    return
  loop = asyncio.get_running_loop()
  if (handle := _pending.pop(project_id, None)) is not None:
    handle.cancel()
  waited = loop.time() - _waiting_since.setdefault(project_id, loop.time())
  _pending[project_id] = loop.call_later(max(0.0, min(QUIET_S, MAX_WAIT_S - waited)), _start, project_id)


def members_changed(project_id: str) -> None:
  """Someone joined or left: a new member's versions start here."""
  if ENABLED:
    _start(project_id)


def _start(project_id: str) -> None:
  _waiting_since.pop(project_id, None)
  if (handle := _pending.pop(project_id, None)) is not None:
    handle.cancel()
  _tasks.add(task := asyncio.ensure_future(_record_now(project_id)))
  task.add_done_callback(_tasks.discard)


_tasks: set[asyncio.Task] = set()


async def _record_now(project_id: str) -> None:
  if (project := await _found(recorded_project, project_id)) is not None:
    await _record(project)


async def admit(project_id: str, member_id: str) -> str | None:
  """Where a member's versions start (``seen_from``), settled now if joining
  did not get to it."""
  since = await asyncio.to_thread(seen_from, project_id, member_id)
  if since is None:
    await _record_now(project_id)
    since = await asyncio.to_thread(seen_from, project_id, member_id)
  return since
