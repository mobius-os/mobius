"""Every private project keeps its own history by itself, as an app does.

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

A shared (or once shared, ``project_agent_access.is_confined``) project is not
recorded yet: its members may see only what was there while they were. An
app's own project is not either; the app keeps its history.

``record`` and ``undo`` run under the project's source lock.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import os
import re
import shutil
from dataclasses import dataclass, replace
from pathlib import Path
from typing import AsyncIterator

from app import app_git, file_checks, fs_locks, project_scan, project_versions, settled
from app.config import get_settings

log = logging.getLogger(__name__)

STORE_DIRNAME = "project-history"
QUIET_S = 60.0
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
  """Who a version is by: ``owner``, or the agent of ``chat_id``."""
  key: str
  name: str

  @classmethod
  def agent(cls, chat_id: str, name: str) -> "Actor":
    return cls(f"agent:{chat_id}", name)

  @property
  def chat_id(self) -> str | None:
    kind, _, chat = self.key.partition(":")
    return chat if kind == "agent" else None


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


def _git(repo: Path, *args: str, **options) -> str:
  return app_git._run(repo, *args, env={"GIT_LITERAL_PATHSPECS": "1"}, **options).stdout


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
  """Keep the project's files as a new version by ``actor`` and return its id,
  or None when nothing changed since the last one (or the disk is too full:
  the next version then holds these changes too)."""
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
  tree = _git(repo, "write-tree").strip()
  if parent is not None and tree == _git(repo, "rev-parse", f"{parent}^{{tree}}").strip():
    return None
  message = "\n".join([
    _one_line(title) or _describe(repo, parent, tree), "",
    f"Actor: {actor.key}", f"Name: {_one_line(actor.name) or 'Someone'}",
    *([f"Undoes: {undoes}"] if undoes else []),
  ])
  version = _git(repo, "commit-tree", tree, *(["-p", parent] if parent else []), "-m", message).strip()
  _git(repo, "update-ref", _BRANCH, version, parent or "0" * 40)
  app_git._run(repo, "gc", "--auto", "-q", check=False, timeout=300)
  return version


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
]) + "%x02"
_STATUS = {"A": "added", "D": "deleted"}


def versions(project_id: str, *, limit: int = 50, before: str | None = None) -> list[Version]:
  """The project's versions, newest first; ``before`` a known one for more."""
  repo = repository(project_id)
  tip = _tip(repo)
  if tip is None:
    return []
  start = f"{_known(repo, before)}^" if before else tip
  if before and app_git._run(repo, "rev-parse", "-q", "--verify", start, check=False, read_only=True).returncode:
    return []  # ``before`` is the first one
  out = _git(repo, "log", "-z", f"-n{limit}", f"--format={_FORMAT}", "--raw", "--numstat", "--no-renames", "--root",
             "--no-abbrev", start, "--", read_only=True)
  undone = _undone(repo, tip)
  return [replace(version, undone_by=undone.get(version.id)) for version in map(_parse, out.split("\x01")[1:])]


def _parse(entry: str) -> Version:
  *fields, changed = entry.split("\x02")
  version, parents, at, title, actor, name, undoes = fields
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
    files=tuple(FileChange(path, status, *counts.get(path, (None, None))) for path, status in statuses.items()),
  )


def version(project_id: str, version_id: str) -> Version:
  """One of the project's versions."""
  repo = repository(project_id)
  found = _version(repo, version_id)
  return replace(found, undone_by=_undone(repo, _tip(repo)).get(found.id))


def _undone(repo: Path, tip: str) -> dict[str, str]:
  """The versions whose undoing still stands, with what undid each: undoing an undo brings its
  version back."""
  out = _git(repo, "log", "--format=%H %(trailers:key=Undoes,valueonly,separator=%x20)", tip, "--", read_only=True)
  undone: dict[str, str] = {}
  for line in out.splitlines():  # newest first
    version, _, undoes = line.partition(" ")
    if undoes and version not in undone:
      undone.setdefault(undoes.strip(), version)
  return undone


def _known(repo: Path, version: str | None) -> str:
  if not version or not _VERSION_ID.fullmatch(version) or _tip(repo) is None or app_git._run(
    repo, "merge-base", "--is-ancestor", version, _BRANCH, check=False, read_only=True,
  ).returncode != 0:
    raise NoSuchVersion(version)
  return version


def file_diff(project_id: str, version: str, path: str) -> dict:
  """What a version did to one file, in the shape of the project's other
  diffs (``project_git.project_file_diff``). ``whole`` says the patch holds
  every line of the file, not only those near a change."""
  repo = repository(project_id)
  entry, = [_parse(part) for part in _git(
    repo, "log", "-z", "-n1", f"--format={_FORMAT}", "--raw", "--numstat", "--no-renames", "--root", "--no-abbrev",
    _known(repo, version), "--", path, read_only=True,
  ).split("\x01")[1:]]
  change = next((file for file in entry.files if file.path == path), None)
  if entry.id != version or change is None:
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


def undo(project_id: str, root: Path, version_id: str, actor: Actor) -> tuple[str | None, list]:
  """Take one version's changes back, all of its files or none, leaving
  everything later in place, and record that as a version of its own. Undoing
  that one puts the changes back. Returns the new version and what landed
  (``project_mutations.Outcome``).

  Raises ``ChangedSince`` when later work replaced the same lines."""
  from app import project_mutations
  repo = repository(project_id)
  version = _version(repo, version_id)
  if version.first:
    raise NoSuchVersion(version_id)
  record(project_id, root, actor)  # what is not kept yet stays its own version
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
    titles = (_in_the_way(repo, version.id, path) for path in clashes)
    raise ChangedSince(clashes, list(dict.fromkeys(filter(None, titles))))
  outcomes = project_mutations.apply_changes(
    project_id=project_id, root=root, changes=changes, actor_key=actor.key, display_name=actor.name,
  )[1] if changes else []
  if version.undoes:
    title = f"Put back: {_version(repo, version.undoes).title}"
  else:
    title = f"Undid: {version.title}"
  return record(project_id, root, actor, title=title, undoes=version.id), outcomes


def _version(repo: Path, version_id: str) -> Version:
  return _parse(_git(
    repo, "log", "-z", "-n1", f"--format={_FORMAT}", "--raw", "--numstat", "--no-renames", "--root", "--no-abbrev",
    _known(repo, version_id), "--", read_only=True,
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


def _in_the_way(repo: Path, version_id: str, path: str) -> str | None:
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
      found = title
  return found


# -- when versions are recorded -----------------------------------------------------

# Agents at work in a project: its people's quiet time waits for them, since
# the files may hold half an agent's change.
_working: dict[str, int] = {}
_titles: dict[str, str] = {}
_pending: dict[str, asyncio.TimerHandle] = {}


def name_turn(chat_id: str, title: str) -> None:
  """The agent's own words for what its running turn changed; the last wins."""
  _titles[chat_id] = title


def _recorded(db, project) -> bool:
  from app import project_agent_access
  from app.project_templates import linked_app_id
  return (project is not None and project.deleted_at is None and linked_app_id(project.template_snapshot_json) is None
          and not project_agent_access.is_confined(db, project))


@dataclass(frozen=True)
class Recorded:
  id: str
  root: Path
  owner: Actor


def recorded_project(project_id: str) -> Recorded | None:
  """The project when Möbius keeps its history (see the module docstring)."""
  from app import models
  from app.database import SessionLocal
  from app.routes.projects import _project_root
  with SessionLocal() as db:
    project = db.get(models.Project, project_id)
    if not _recorded(db, project):
      return None
    owner = db.query(models.Owner).first()
    return Recorded(str(project.id), _project_root(project), Actor(OWNER, (owner and owner.username) or "Owner"))


def _of_chat(chat_id: str) -> tuple[Recorded, str] | None:
  from app import models
  from app.database import SessionLocal
  with SessionLocal() as db:
    chat = db.get(models.Chat, chat_id)
    if chat is None or not chat.project_id:
      return None
    project_id = str(chat.project_id)
  project = recorded_project(project_id)
  return (project, chat_id) if project is not None else None


def _chat_title(chat_id: str) -> str:
  from app import models
  from app.database import SessionLocal
  with SessionLocal() as db:
    chat = db.get(models.Chat, chat_id)
    return (chat.title if chat else None) or "Project agent"


async def _record_logged(project: Recorded, actor: Actor, title: str | None = None) -> None:
  """Record, and never let a failure reach the agent's turn: the next
  version then holds these changes too."""
  try:
    async with fs_locks.source_dir_lock(str(project.root)):
      version = await settled.run_settled(record, project.id, project.root, actor, title=title)
    if version is not None:
      announce(project.id)
  except Exception:
    log.exception("could not record a version of project %s", project.id)


def announce(project_id: str) -> None:
  from app.broadcast import get_system_broadcast
  get_system_broadcast().publish({"type": "project_history_changed", "projectId": str(project_id)})


@contextlib.asynccontextmanager
async def turn(chat_id: str) -> AsyncIterator[None]:
  """Around one agent run: what people changed before it is a version of
  theirs, and what the run changed one of the agent's."""
  found = None
  try:
    found = await asyncio.to_thread(_of_chat, chat_id)
  except Exception:
    log.exception("could not read the project of chat %s", chat_id)
  if found is None:
    yield
    return
  project, _chat = found
  if not _working.get(project.id):
    await _record_logged(project, project.owner)
  _titles.pop(chat_id, None)
  _working[project.id] = _working.get(project.id, 0) + 1
  try:
    yield
  finally:
    _working[project.id] -= 1
    if not _working[project.id]:
      del _working[project.id]
    title = _titles.pop(chat_id, None)
    await _record_logged(project, Actor.agent(chat_id, await asyncio.to_thread(_chat_title, chat_id)), title)


def people_changed(project_id: str) -> None:
  """The project's files may have changed through Möbius: record a version
  once it is quiet. On the event loop (``project_feed``)."""
  if not ENABLED:
    return
  handle = _pending.pop(project_id, None)
  if handle is not None:
    handle.cancel()
  _pending[project_id] = asyncio.get_running_loop().call_later(QUIET_S, _start, project_id)


def _start(project_id: str) -> None:
  _pending.pop(project_id, None)
  if not _working.get(project_id):  # else the turn's end records it
    _tasks.add(task := asyncio.ensure_future(_record_quiet(project_id)))
    task.add_done_callback(_tasks.discard)


_tasks: set[asyncio.Task] = set()


async def _record_quiet(project_id: str) -> None:
  try:
    project = await asyncio.to_thread(recorded_project, project_id)
  except Exception:
    log.exception("could not read project %s", project_id)
    return
  if project is not None:
    await _record_logged(project, project.owner)
