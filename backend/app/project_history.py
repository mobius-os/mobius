"""Every project keeps its own history by itself, as an app does.

An app's changes are committed to its local Git with each new live version
(``app_git``), nobody turns that on, and nothing leaves for GitHub until the
owner sends it, as one commit with its own description. A project gets the
same: Möbius records a version

- before an agent's turn, of what people changed since the last one, so the
  agent's own version holds only the agent's work;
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

An app's own project is not recorded; the app keeps its history.

In a shared (or once shared, ``project_agent_access.is_confined``) project
several people and agents work at the same time (``record_shared``). Its
change log says who wrote each file, so a version holds one person's or one
agent's files, never what someone else is in the middle of; a file more than
one of them changed since its last version is in one version credited to all
of them. A member's own agent's work is credited to that member, as in the
change log.

A member sees the versions made since they joined, no earlier one: when
someone joins, whatever is not kept yet becomes a version first, and theirs
start after it (``seen_from``). ``shared.json`` beside the repository holds
where each member's start, and who wrote what is not kept yet. Losing it only
starts them later.

``record``, ``record_shared`` and ``undo`` run under the project's source lock.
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
from collections import Counter
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import AsyncIterator

from app import app_git, file_checks, fs_locks, project_scan, project_versions, settled
from app.config import get_settings

log = logging.getLogger(__name__)

STORE_DIRNAME = "project-history"
QUIET_S = 60.0
# People who never pause that long still get a version this often.
MAX_WAIT_S = 600.0
ENABLED = os.environ.get("MOBIUS_TEST_RUNTIME") != "1"
TITLE_MAX = 120
PATCH_MAX_BYTES = 1024 * 1024
# A change to a text file no larger than this is sent with the whole file
# around it, so the page can open the unchanged lines too.
WHOLE_FILE_MAX_BYTES = 256 * 1024
FILES_LISTED = 200
OWNER = "owner"
_BRANCH = "refs/heads/main"
_VERSION_ID = re.compile(r"[0-9a-f]{40}")
# Git must keep every file byte for byte, whatever the project's own
# .gitattributes ask for (line endings, filters, keyword expansion). A
# repository's info/attributes wins over them.
_EXACT_BYTES = "* -text -eol -filter -ident -working-tree-encoding -export-subst\n"


class NoSuchVersion(LookupError):
  """The id names no version of this project."""


class ChangedSince(Exception):
  """Undoing a version would replace later work on the same lines.
  ``paths`` are those files, ``titles`` the later versions in the way."""

  def __init__(self, paths: list[str], titles: list[str]):
    super().__init__(", ".join(paths))
    self.paths, self.titles = paths, titles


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


# -- recording ----------------------------------------------------------------------

def record(project_id: str, root: Path, actor: Actor, *, title: str | None = None,
           undoes: str | None = None) -> str | None:
  """Keep a private project's files as a new version by ``actor`` and return
  its id, or None when nothing changed since the last one (or the disk is too
  full: the next version then holds these changes too)."""
  staged = _stage(project_id, root)
  if staged is None:
    return None
  _shared_file(project_id).unlink(missing_ok=True)
  repo, parent, tree = staged
  if parent is not None and tree == _git(repo, "rev-parse", f"{parent}^{{tree}}").strip():
    return None
  version = _commit(repo, parent, tree, [actor], title=title, undoes=undoes)
  app_git._run(repo, "gc", "--auto", "-q", check=False, timeout=300)
  return version


def _stage(project_id: str, root: Path) -> tuple[Path, str | None, str] | None:
  """The repository, its last version and the tree of the project's files
  now; None when there is nothing to keep yet or no room for it."""
  if not project_versions.room_to_copy(0):
    log.warning("not enough free space to record project %s", project_id)
    return None
  seen = project_scan.scan(root, cache=_cache(project_id))
  parent = _tip(repository(project_id))
  if parent is None and not seen.files:
    return None
  repo = _prepare(project_id, root)
  tracked = [path for path in _git(repo, "ls-files", "-z").split("\0") if path]
  gone = [path for path in tracked if seen.gone(path)]
  if gone:
    _git(repo, "update-index", "--force-remove", "-z", "--stdin", input=_listed(gone))
  _git(repo, "update-index", "--add", "--replace", "--remove", "-z", "--stdin", input=_listed(seen.files), timeout=300)
  return repo, parent, _git(repo, "write-tree").strip()


def _commit(repo: Path, parent: str | None, tree: str, actors: list[Actor], *, title: str | None = None,
            undoes: str | None = None) -> str:
  first, *others = [Actor(actor.key, _one_line(actor.name) or "Someone") for actor in actors]
  message = "\n".join([
    _one_line(title) or _describe(repo, parent, tree), "",
    f"Actor: {first.key}", f"Name: {first.name}", *(f"With: {other.key} {other.name}" for other in others),
    *([f"Undoes: {undoes}"] if undoes else []),
  ])
  version = _git(repo, "commit-tree", tree, *(["-p", parent] if parent else []), "-m", message).strip()
  _git(repo, "update-ref", _BRANCH, version, parent or "0" * 40)
  return version


# -- recording a shared project -----------------------------------------------------

@dataclass
class _Shared:
  """What a shared project's history remembers between versions."""
  cursor: int | None = None  # the change log is read up to here
  # Who wrote each file that no version holds yet.
  pending: dict[str, list[Actor]] = field(default_factory=dict)
  # Each member's versions come after this one ("": all of them).
  members: dict[str, str] = field(default_factory=dict)


def _shared_file(project_id: str) -> Path:
  return repository(project_id) / "shared.json"


def _read_shared(project_id: str) -> _Shared:
  try:
    saved = json.loads(_shared_file(project_id).read_text(encoding="utf-8"))
    return _Shared(
      saved["cursor"], {path: [Actor(*by) for by in actors] for path, actors in saved["pending"].items()},
      saved["members"],
    )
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
    "pending": {path: [[actor.key, actor.name] for actor in actors] for path, actors in shared.pending.items()},
  }), encoding="utf-8")
  os.replace(temp, target)


def record_shared(project: "Recorded", *, turn_of: Actor | None = None, title: str | None = None,
                  busy: frozenset[str] = frozenset(), fallback: Actor | None = None, only: set[str] | None = None,
                  undoes: str | None = None) -> list[str]:
  """Keep what is not kept yet of a shared project, a version for each person
  or agent, and return the new versions' ids.

  With ``turn_of``, only what that one wrote (named ``title``); otherwise
  everyone's but those of ``busy`` (the actors whose agents are at work).
  ``only`` limits it to some files, whoever wrote them. A file nobody logged
  is by ``fallback``, or the owner. When someone joined since the last
  version, everything is kept first: their versions start after it."""
  staged = _stage(project.id, project.root)
  if staged is None and (_tip(repository(project.id)) or not project_versions.room_to_copy(0)):
    return []
  shared = _read_shared(project.id)
  repo, parent, tree = staged or (repository(project.id), None, None)
  changed = _changed(repo, parent, tree) if parent else {}
  writers, shared.cursor = _writers(project, shared, changed, fallback or project.owner)
  joined = [member for member in project.members if member not in shared.members] if only is None else []

  groups: list[tuple[list[Actor], list[str]]] = []
  left = {path: actors for path, actors in writers.items() if only is None or path in only}
  def take(actor: Actor) -> None:
    paths = [path for path, actors in left.items() if actor.key in {one.key for one in actors}]
    if paths:
      by = {actor.key: actor}
      for path in paths:
        for one in left.pop(path):
          by.setdefault(one.key, one)
      groups.append((list(by.values()), paths))

  if turn_of is not None:
    take(turn_of)
  if turn_of is None or joined:
    if not joined and only is None:
      left = {path: actors for path, actors in left.items() if not busy & {actor.key for actor in actors}}
    for actor in {actor.key: actor for actors in left.values() for actor in actors}.values():
      take(actor)

  made = []
  if parent is None and tree is not None:
    made.append(parent := _commit(repo, None, tree, [project.owner]))
  for actors, paths in groups:
    named = turn_of is not None and actors[0].key == turn_of.key
    parent = _commit(
      repo, parent, _tree_with(repo, parent, {path: changed[path] for path in paths}), actors,
      title=title if named else None, undoes=undoes if named else None,
    )
    made.append(parent)
    for path in paths:
      del writers[path]
  shared.pending = writers
  shared.members = {
    member: shared.members.get(member, parent or "") for member in project.members
    if member in shared.members or member in joined
  }
  _write_shared(project.id, shared)
  if made:
    app_git._run(repo, "gc", "--auto", "-q", check=False, timeout=300)
  return made


def _changed(repo: Path, parent: str, tree: str) -> dict[str, tuple[str, str]]:
  """Each file that differs from the last version: its mode and content now."""
  parts = _git(repo, "diff-tree", "-r", "-z", "--raw", "--no-renames", "--no-abbrev", parent, tree).split("\0")
  return {path: tuple(entry.split(" ")[1:4:2]) for entry, path in zip(parts[::2], parts[1::2])}


def _writers(project: "Recorded", shared: _Shared, changed: dict, unlogged: Actor) -> tuple[dict[str, list[Actor]], int]:
  """Who wrote each changed file since its last version, and how far the
  change log was read for it."""
  from app import models
  from app.database import SessionLocal
  from app.project_activity import PROJECT_CHANGE_LIMIT
  from app.project_files import MOVED_OR_DELETED, _within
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
  writers = {path: {actor.key: actor for actor in shared.pending.get(path, ())} for path in changed}
  wrote: Counter[Actor] = Counter()
  for row in rows:
    actor = project.owner if row.actor_key == OWNER else Actor(row.actor_key, row.display_name)
    wrote[actor] += 1
    at = [path for path in (row.path, row.prior_path) if path]
    if row.kind in MOVED_OR_DELETED:  # of the file, or of a folder holding it
      at = [path for path in changed if any(_within(path, folder) for folder in at)]
    for path in at:
      if path in writers:
        writers[path].setdefault(actor.key, actor)
  if wrote and cut:
    # What the log dropped was this burst's.
    unlogged = wrote.most_common(1)[0][0]
  return {path: list(actors.values()) or [unlogged] for path, actors in writers.items()}, cursor


def _tree_with(repo: Path, parent: str, files: dict[str, tuple[str, str]]) -> str:
  """The last version's tree with only ``files`` as they are now."""
  index = repo / "partial.index"
  for name in (index, index.with_suffix(".index.lock")):
    name.unlink(missing_ok=True)
  env = {"GIT_INDEX_FILE": str(index)}
  try:
    _git(repo, "read-tree", parent, env=env)
    _git(repo, "update-index", "--replace", "-z", "--index-info", env=env, input="".join(
      f"{'0' if mode == '000000' else mode} {oid}\t{path}\0" for path, (mode, oid) in files.items()
    ))
    return _git(repo, "write-tree", env=env).strip()
  finally:
    index.unlink(missing_ok=True)


def seen_from(project_id: str, member_id: str) -> str | None:
  """The version after which a member's own start ("": all of them), or None
  while that is not settled (``admit``)."""
  return _read_shared(project_id).members.get(member_id)


def _listed(paths) -> str:
  return "".join(f"{path}\0" for path in paths)


def _one_line(text: str | None) -> str:
  line = " ".join("".join(char if char.isprintable() else " " for char in text or "").split())
  return line if len(line) <= TITLE_MAX else line[:TITLE_MAX - 1].rstrip() + "…"


def _describe(repo: Path, parent: str | None, tree: str) -> str:
  """What a version did, by its files, when nobody named it."""
  if parent is None:
    return "The project so far"
  parts = _git(repo, "diff-tree", "-r", "-z", "--name-status", "-M100%", parent, tree).split("\0")
  changes = []
  while len(parts) > 1:
    status = parts.pop(0)
    changes.append((status[0], [parts.pop(0) for _ in range(2 if status[0] == "R" else 1)]))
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
  *(f"%(trailers:key={key},valueonly,separator=%x20)" for key in ("Actor", "Name", "Undoes")),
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
  start = f"{sight.known(before)}^" if before else tip
  if before and app_git._run(repo, "rev-parse", "-q", "--verify", start, check=False, read_only=True).returncode:
    return []  # ``before`` is the first one
  out = _git(repo, "log", "-z", f"-n{limit}", f"--format={_FORMAT}", "--raw", "--numstat", "--no-renames", "--root",
             "--no-abbrev", start, *([f"^{since}"] if since else []), "--", read_only=True)
  return [sight.of(_parse(entry)) for entry in out.split("\x01")[1:]]


def _parse(entry: str) -> Version:
  *fields, changed = entry.split("\x02")
  version, parents, at, title, actor, name, undoes, others = fields
  statuses, counts = {}, {}
  parts = iter(changed.strip("\n").split("\0"))
  for part in parts:
    part = part.lstrip("\n")
    if part.startswith(":"):
      statuses[next(parts)] = _STATUS.get(part.rsplit(" ", 1)[1], "modified")
    elif part.count("\t") >= 2:
      added, removed, path = part.split("\t", 2)
      counts[path] = (int(added), int(removed)) if added != "-" else (None, None)
  return Version(
    id=version, title=title, actor=Actor(actor.strip(), name.strip()), at=int(at), first=not parents,
    undoes=undoes.strip() or None,
    others=tuple(Actor(*other.strip().split(" ", 1)) for other in others.split("\x03") if other.strip()),
    files=tuple(FileChange(path, status, *counts.get(path, (None, None))) for path, status in statuses.items()),
  )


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
    if _tip(repo) is not None:
      out = _git(repo, "log", "--format=%H %(trailers:key=Undoes,valueonly,separator=%x20)", _BRANCH, "--",
                 read_only=True)
      for line in out.splitlines():  # newest first
        version, _, undoes = line.partition(" ")
        self._all.add(version)
        if undoes := undoes.strip():
          self._undoes[version] = undoes
          if version not in self._undone:
            self._undone.setdefault(undoes, version)
    self._seen = set(_git(repo, "rev-list", _BRANCH, f"^{since}", "--", read_only=True).split()) if since else self._all

  def known(self, version: str | None) -> str:
    if version not in self._seen:
      raise NoSuchVersion(version)
    return version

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
  entries = [_parse(part) for part in _git(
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
  """One file as a version holds it; ``content`` None when it holds none."""
  content: bytes | None
  executable: bool = False


def _held(repo: Path, commit: str, path: str) -> _Held:
  listed = _git(repo, "ls-tree", "-z", commit, "--", path, read_only=True).rstrip("\0")
  if not listed:
    return _Held(None)
  mode, _kind, oid = listed.split("\t", 1)[0].split(" ")
  return _Held(app_git._run(repo, "cat-file", "blob", oid, text=False, read_only=True).stdout, mode == "100755")


def undo(project: "Recorded", version_id: str, actor: Actor, *, since: str | None = None) -> tuple[str | None, list]:
  """Take one version's changes back, all of its files or none, leaving
  everything later in place, and record that as a version of its own. Undoing
  that one puts the changes back. Returns the new version and what landed
  (``project_mutations.Outcome``).

  Raises ``ChangedSince`` when later work replaced the same lines."""
  from app import project_mutations
  project_id, root, repo = project.id, project.root, repository(project.id)
  sight = _Sight(repo, since)
  version = _version(repo, sight.known(version_id))
  if version.first:
    raise NoSuchVersion(version_id)
  # What is not kept yet stays its own version: of the agent at work, if one is.
  paths = {file.path for file in version.files}
  if project.shared:
    record_shared(project, only=paths)
  else:
    working = next(iter(_working.get(project_id, {}).values()), None)
    record(project_id, root, working.actor if working else actor)
  changes, clashes = [], []
  for file in version.files:
    before, after = _held(repo, f"{version.id}^", file.path), _held(repo, version.id, file.path)
    now = _now(root, file.path)
    if now is None:
      clashes.append(file.path)
      continue
    wanted = _without(file.path, before, after, now)
    if wanted is None:
      clashes.append(file.path)
    elif wanted != now:
      changes.append(project_mutations.Change(
        path=file.path, content=wanted.content,
        base_revision=project_versions.keep(project_id, now.content) if now.content is not None else None,
        executable=wanted.executable if wanted.content is not None else None,
      ))
  if clashes:
    titles = (_in_the_way(repo, version.id, path, _Sight(repo, since)) for path in clashes)
    raise ChangedSince(clashes, list(dict.fromkeys(filter(None, titles))))
  outcomes = project_mutations.apply_changes(
    project_id=project_id, root=root, changes=changes, actor_key=actor.key, display_name=actor.name,
  )[1] if changes else []
  if version.undoes:
    title = f"Put back: {_version(repo, version.undoes).title}"
  else:
    title = f"Undid: {version.title}"
  if project.shared:
    made = record_shared(project, turn_of=actor, only=paths, title=title, undoes=version.id)
    return (made[0] if made else None), outcomes
  return record(project_id, root, actor, title=title, undoes=version.id), outcomes


def _version(repo: Path, version_id: str) -> Version:
  return _parse(_git(
    repo, "log", "-z", "-n1", f"--format={_FORMAT}", "--raw", "--numstat", "--no-renames", "--root", "--no-abbrev",
    version_id, "--", read_only=True,
  ).split("\x01")[1])


def _now(root: Path, path: str) -> _Held | None:
  """The project's file now; None when what is there is no plain file."""
  target = root / path
  try:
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
      if project.shared:
        # Shared in the middle of a turn that began when it was private:
        # nothing logged what that agent wrote.
        fallback = fallback or next((turn.actor for turn in working if not turn.shared), None)
        made = await settled.run_settled(
          record_shared, project, turn_of=turn_of, title=title, fallback=fallback,
          busy=frozenset(turn.actor.key for turn in working),
        )
      elif turn_of is None and working:
        return  # the turn's end records it
      else:
        made = await settled.run_settled(record, project.id, project.root, turn_of or project.owner, title=title)
    if made:
      announce(project.id)
  except Exception:
    log.exception("could not record a version of project %s", project.id)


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
