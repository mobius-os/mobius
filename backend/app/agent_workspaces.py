"""Private workspaces for the agents of shared projects.

In a confined project (``project_agent_access``: shared, or shared before and
not yet trusted again) whose agents may change files, each agent chat works in
its own copy of the project, never in the project folder:

    <data>/agent-workspaces/<chat id>/project   the agent's files (its cwd)
    <data>/agent-workspaces/<chat id>/meta      what Möbius knows about it

Isolation is enforced by the kernel, not by convention: the chat runs in the
project's agent room (``project_agent_access``) with ``project`` as its only
writable files, so the project folder, the kept-versions store, ``meta`` and
every other workspace stay out of the agent's reach. A shared project's
agents cannot start helpers, so nothing else ever works in a workspace.

The project folder changes only through the gateway (``project_mutations``):

- ``step`` publishes the workspace's changes since their bases as one
  transaction (a changeset credited to the agent), then takes in what
  others changed for every file the agent has not changed itself. It runs
  after every tool call (Claude's hook in-process, Codex's hook script via
  ``/api/project-agent/<chat>/notes``) and at the start and end of each run.
- While a run is active, a watcher on the workspace publishes writes from
  processes that keep running between tool calls (``_follow_background_writes``).
  It only publishes: taking in waits for the next tool boundary, so it never
  changes a file under a running command.

Publishing is idempotent: each file's *base* is the version both sides last
agreed on (``meta/bases.json``); a file whose content the project already
holds lands as ``unchanged``. A crash between the gateway's commit and the
bases' update only makes the next step find the same content already there.
The gateway's own transaction recovery covers a crash inside a publication.

What a workspace publishes is exactly the set live copies sync
(``project_scan.included``: no dependencies, build output, version control,
credentials or saved data, and nothing the project's .gitignore excludes); everything else
in it (``.env`` edits, ``node_modules``, build output, logs) stays private
to the workspace. It starts as a copy of the whole project tree with its
own Git clone (copied, never hard-linked), so destructive Git in it touches
nobody else, and the project's own history is out of the room's reach.

Projects nobody else works on are left as they are: no workspace, no room.
A read-only room (a shared project on an app's source folder) needs none.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
import logging
import os
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import AsyncIterator

from app import line_merge, project_scan, project_versions, project_writes, settled, storage_io
from app.config import get_settings

log = logging.getLogger(__name__)

WORKSPACES_DIRNAME = "agent-workspaces"
# Seeding copies the whole tree except these (Git is cloned instead).
_NOT_COPIED = frozenset({".git", "artifacts"})
WATCH_QUIET_MS = 800
WATCH_BURST_MAX_MS = 3000


def workspaces_root() -> Path:
  return Path(get_settings().data_dir) / WORKSPACES_DIRNAME


def folder_for(chat_id: str) -> Path:
  """Where a chat's agent works in a shared project (see the module docstring)."""
  return workspaces_root() / chat_id / "project"


@dataclass
class Workspace:
  chat_id: str
  project_id: str
  root: Path          # the authoritative project folder
  folder: Path        # the agent's files
  meta: Path
  agent_name: str
  lock: asyncio.Lock = field(default_factory=asyncio.Lock)
  project_cache: project_scan.RevisionCache = field(default_factory=project_scan.RevisionCache)
  workspace_cache: project_scan.RevisionCache = field(default_factory=project_scan.RevisionCache)
  kept_newer: list = field(default_factory=list)  # set by the last publish
  held_deletions: list = field(default_factory=list)  # set by the last publish (mass removal)

  @property
  def actor_key(self) -> str:
    return f"agent:{self.chat_id}"


@dataclass(frozen=True)
class StepReport:
  published: list = field(default_factory=list)   # project_mutations.Outcome
  incoming: list[str] = field(default_factory=list)
  waiting: list[str] = field(default_factory=list)  # changed on both sides; merged on the next publish
  # Written from an older version than the workspace held: others' newer
  # lines were kept (``_stale_bases``).
  kept_newer: list[str] = field(default_factory=list)
  # Removals held back because there were many at once (``_hold_mass_deletions``).
  held_deletions: list[str] = field(default_factory=list)

  def note(self) -> str | None:
    from app import project_mutations as pm
    parts = []
    merged = [o.path for o in self.published if o.result == pm.MERGED]
    clashed = [o.path for o in self.published if o.result == pm.CLASH]
    kept = [o.path for o in self.published if o.result == pm.KEPT]
    refused = [o.path for o in self.published if o.result == pm.REFUSED]
    if merged:
      parts.append(f"Combined with others' edits: {_names(merged)} (your workspace now has the combined text).")
    if clashed:
      parts.append(
        f"Same lines as someone else's edit: {_names(clashed)}. Yours stands and both versions are "
        "kept; the other person is told and can bring theirs back."
      )
    if kept:
      parts.append(f"Not removed, because someone edited them meanwhile: {_names(kept)}.")
    if refused:
      parts.append(f"Too large to publish: {_names(refused)}.")
    if self.kept_newer:
      parts.append(
        f"You wrote {_names(self.kept_newer)} from a version older than the one in your workspace; others' newer "
        "lines in it were kept alongside your changes. Read it again; if you meant to remove them, edit it again."
      )
    if self.held_deletions:
      parts.append(
        f"Not removed yet: {len(self.held_deletions)} files at once ({_names(self.held_deletions)}). "
        "Removing that many needs the owner's OK: call request_deletion_confirmation, then "
        "settle_deletions with its question_id after they answer. Everything else you changed was published."
      )
    if self.incoming:
      parts.append(f"Others changed, now updated in your workspace: {_names(self.incoming)}. Read them again before editing.")
    if self.waiting:
      parts.append(f"Changed both by you and by others: {_names(self.waiting)}; they are combined when your changes publish.")
    return " ".join(parts) or None


def _names(paths: list[str], limit: int = 10) -> str:
  shown = paths[:limit]
  return ", ".join(shown) + (f" and {len(paths) - limit} more" if len(paths) > limit else "")


_active: dict[str, Workspace] = {}


def active(chat_id: str) -> Workspace | None:
  """The workspace of a chat whose agent run is under way, if any."""
  return _active.get(chat_id)


def _shared_project(chat_id: str) -> tuple[str, Path, str] | None:
  """(project id, project folder, agent name) when this chat's agent works in
  a project's edit room (``project_agent_access.role_for``), else None."""
  from app import models, project_agent_access
  from app.database import SessionLocal
  from app.routes.projects import _project_root
  with SessionLocal() as db:
    chat = db.get(models.Chat, chat_id) if chat_id else None
    project = db.get(models.Project, chat.project_id) if chat is not None and chat.project_id else None
    if project is None or project.deleted_at is not None:
      return None
    role = project_agent_access.role_for(db, project)
    if role is None or role.spec.data != "write":
      return None
    return str(project.id), _project_root(project), chat.title or "Project agent"


def _publishes(path: str, rules: project_scan.IgnoreRules) -> bool:
  return project_scan.included(path, rules)


# -- seeding ----------------------------------------------------------------------

def _seed(ws: Workspace) -> None:
  """Create the workspace: its own Git clone (when the project has one),
  then a copy of the project's current files over it, and the bases."""
  ws.meta.mkdir(parents=True, exist_ok=True)
  if (ws.root / ".git").exists():
    # A local clone copies the objects and writes a fresh config, so nothing a
    # confined project's own settings name (hooks, filters, the file-system
    # monitor; project_git) runs here.
    subprocess.run(
      ["git", "clone", "--quiet", "--no-hardlinks", "--no-checkout", str(ws.root), str(ws.folder)],
      check=True, capture_output=True, timeout=300, stdin=subprocess.DEVNULL,
    )
    subprocess.run(["git", "-C", str(ws.folder), "reset", "--quiet"], check=False,
                   capture_output=True, timeout=120, stdin=subprocess.DEVNULL)
  else:
    ws.folder.mkdir(parents=True, exist_ok=True)
  for current, dirs, files in os.walk(ws.root, followlinks=False):
    relative = Path(current).relative_to(ws.root)
    if relative == Path("."):
      dirs[:] = [name for name in dirs if name not in _NOT_COPIED]
    linked_dirs = [name for name in dirs if (Path(current) / name).is_symlink()]
    dirs[:] = [name for name in dirs if name not in linked_dirs]
    for name in [*files, *linked_dirs]:
      source = Path(current) / name
      target = ws.folder / relative / name
      target.parent.mkdir(parents=True, exist_ok=True)
      if source.is_symlink():
        # Links stay links (node_modules/.bin needs them). One pointing into
        # the project folder is still read-only to the agent: the room
        # judges where a write lands, not the path it came through.
        if not os.path.lexists(target):
          os.symlink(os.readlink(source), target)
        continue
      shutil.copy2(source, target)  # a real copy: never a hard link
  _write_bases(ws, _agree_bases(ws))
  storage_io.atomic_write(_identity_path(ws), json.dumps({"project_id": ws.project_id}), mode=0o600)


def _agree_bases(ws: Workspace) -> dict[str, str]:
  """Bases for a freshly copied workspace: every published file as it is."""
  rules = project_scan.IgnoreRules.for_root(ws.root)
  files = project_scan.scan(ws.root, rules, ws.project_cache).files
  bases = {}
  for path, revision in files.items():
    if _publishes(path, rules) and project_versions.keep_file(ws.project_id, ws.root / path) == revision:
      bases[path] = revision
  return bases


def _bases_path(ws: Workspace) -> Path:
  return ws.meta / "bases.json"


def _read_bases(ws: Workspace) -> dict[str, str]:
  try:
    data = json.loads(_bases_path(ws).read_text())
    return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}
  except (OSError, ValueError):
    return {}


def _write_bases(ws: Workspace, bases: dict[str, str]) -> None:
  storage_io.atomic_write(_bases_path(ws), json.dumps(bases, sort_keys=True), mode=0o600)


def _meta_json(ws: Workspace, name: str) -> dict:
  try:
    data = json.loads((ws.meta / name).read_text())
    return data if isinstance(data, dict) else {}
  except (OSError, ValueError):
    return {}


def _write_meta_json(ws: Workspace, name: str, data: dict) -> None:
  storage_io.atomic_write(ws.meta / name, json.dumps(data, sort_keys=True), mode=0o600)


def note_read(chat_id: str, path: str) -> None:
  """The agent read (or edited in place) a file: what it writes next is made
  on the version it holds now, not on an older one it remembered."""
  ws = active(chat_id)
  if ws is None:
    return
  try:
    rel = Path(path).resolve().relative_to(ws.folder.resolve()).as_posix() if Path(path).is_absolute() else path
  except ValueError:
    return
  reads = _meta_json(ws, "reads.json")
  reads[rel] = time.time()
  _write_meta_json(ws, "reads.json", reads)


def _stale_bases(ws: Workspace, bases: dict[str, str], local: dict[str, str]) -> dict[str, str]:
  """Files the agent wrote from the version it had before others' newer
  edit was taken in (and has not read since): their writes are made on
  that older version, so the gateway keeps the newer lines (or, where both
  changed the same lines, keeps both versions as a clash). A file it read
  or edited in place after taking the newer version in is a deliberate
  change, published as made on it. Returns path -> the older base."""
  taken, reads = _meta_json(ws, "taken.json"), _meta_json(ws, "reads.json")
  stale: dict[str, str] = {}
  for path, record in taken.items():
    mine, base = local.get(path), bases.get(path)
    if mine is None or base is None or mine == base or not isinstance(record, dict):
      continue
    if reads.get(path, 0) >= record.get("at", 0):
      continue  # seen since: deliberate
    prior = record.get("prior")
    before = project_versions.read(ws.project_id, prior) if prior else None
    newer = project_versions.read(ws.project_id, base)
    try:
      written = (ws.folder / path).read_bytes()
    except OSError:
      continue
    if before is None or newer is None:
      continue
    if _undoes(before, newer, written):
      stale[path] = prior  # it undoes the newer edit it never saw
  return stale


def _contains(lines: list[bytes], block: list[bytes]) -> bool:
  size = len(block)
  return any(lines[start:start + size] == block for start in range(len(lines) - size + 1))


def _undoes(before: bytes, newer: bytes, written: bytes) -> bool:
  """Whether ``written`` takes back any part of the change from ``before``
  to ``newer``: a line that change wrote is not in it unchanged, or a block
  it removed is there again where it was (with its neighbouring lines). A
  write that keeps every part of the newer change was made on it, whatever
  else it changed."""
  import difflib
  old, new, mine = before.splitlines(True), newer.splitlines(True), written.splitlines(True)
  kept: set[int] = set()
  for tag, j1, j2, _k1, _k2 in difflib.SequenceMatcher(None, new, mine, autojunk=False).get_opcodes():
    if tag == "equal":
      kept.update(range(j1, j2))
  for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
    if tag == "equal":
      continue
    if j2 > j1:
      if not kept.issuperset(range(j1, j2)):
        return True
    elif _contains(mine, old[max(i1 - 1, 0):i2 + 1]):
      return True
  return False


async def prepare(chat_id: str) -> Workspace | None:
  """The chat's workspace, created on first use; None for a project nobody
  else works on (or a chat that is not a project's agent)."""
  found = await asyncio.to_thread(_shared_project, chat_id)
  if found is None:
    return None
  project_id, root, name = found
  base = workspaces_root() / chat_id
  ws = Workspace(chat_id, project_id, root.resolve(), folder_for(chat_id), base / "meta", name)
  if not ws.folder.exists() or _recorded_project(ws) != project_id:
    # New, or left from something else under this id: start it afresh.
    await asyncio.to_thread(_reset, ws)
    await asyncio.to_thread(_seed, ws)
  return ws


def _identity_path(ws: Workspace) -> Path:
  return ws.meta / "workspace.json"


def _recorded_project(ws: Workspace) -> str | None:
  try:
    return json.loads(_identity_path(ws).read_text()).get("project_id")
  except (OSError, ValueError, AttributeError):
    return None


def _reset(ws: Workspace) -> None:
  shutil.rmtree(ws.folder.parent, ignore_errors=True)


# -- one step: publish, then take in ------------------------------------------------

def _scan_published(folder: Path, rules: project_scan.IgnoreRules, cache) -> dict[str, str]:
  return {path: rev for path, rev in project_scan.scan(folder, rules, cache).files.items() if _publishes(path, rules)}


async def publish(ws: Workspace) -> list:
  """Publish the workspace's changes since their bases as one changeset:
  edits, new files, removals and renames (a file gone from one path with
  the same or a similar text at a new one moves, with its edits) all land together or not at all."""
  from app import project_mutations as pm
  rules = project_scan.IgnoreRules.for_root(ws.root)
  bases = await asyncio.to_thread(_read_bases, ws)
  local = await asyncio.to_thread(_scan_published, ws.folder, rules, ws.workspace_cache)
  stale = await asyncio.to_thread(_stale_bases, ws, bases, local)
  gone = {path: base for path, base in bases.items() if path not in local}
  new = {path: revision for path, revision in local.items() if path not in bases}
  renames = dict(await asyncio.to_thread(_rename_pairs, ws, gone, new)) if gone and new else {}
  try:
    return await _publish_changes(ws, pm, bases, local, stale, renames)
  except pm.MoveBlocked:
    # The new name is taken in the project meanwhile: the old file goes and
    # the new one comes as separate changes (combined with the one there).
    return await _publish_changes(ws, pm, bases, local, stale, {})


async def _publish_changes(ws, pm, bases, local, stale, renames: dict[str, str]) -> list:
  moved_to = set(renames.values())
  changes, sent = [], {}
  for path in sorted(set(local) | set(bases)):
    mine, base = local.get(path), bases.get(path)
    if mine == base or path in moved_to:
      continue
    dest = renames.get(path)
    source, path = (path, dest) if dest else (None, path)
    if dest:
      mine = local[dest]
    if mine is None:
      changes.append(pm.Change(path=path, content=None, base_revision=base))
      continue
    try:
      content = (ws.folder / path).read_bytes()
    except OSError:
      continue
    if project_versions.revision_of(content) != mine:
      continue  # still being written; the next step sees it settled
    executable = os.access(ws.folder / path, os.X_OK)
    made_on = source or path
    changes.append(pm.Change(path=path, content=content, base_revision=stale.get(made_on, base),
                             executable=executable, from_path=source))
    sent[path] = mine
  changes, ws.held_deletions = _hold_mass_deletions(ws, changes, len(bases))
  if not changes:
    return []
  _txn, outcomes = await pm.apply_changeset(
    project_id=ws.project_id, root=ws.root, changes=changes,
    actor_key=ws.actor_key, display_name=ws.agent_name,
  )
  sources = {dest: source for source, dest in renames.items()}
  for outcome in outcomes:
    if outcome.path in sources and outcome.result in (pm.APPLIED, pm.MERGED, pm.CLASH, pm.UNCHANGED):
      # Moved in the project as here: the old name is gone.
      bases.pop(sources[outcome.path], None)
    if outcome.moved_from and outcome.moved_from in sent:
      # Written to a file renamed since: it landed on the renamed file; this
      # workspace follows the rename.
      old, new = ws.folder / outcome.moved_from, ws.folder / outcome.path
      if old.exists() and not new.exists():
        new.parent.mkdir(parents=True, exist_ok=True)
        os.replace(old, new)
      sent[outcome.path] = sent.pop(outcome.moved_from)
      bases.pop(outcome.moved_from, None)
    if outcome.result in (pm.APPLIED, pm.MERGED, pm.CLASH, pm.UNCHANGED):
      # What this workspace sent is now part of the project; a combined
      # result reaches the workspace when it next takes in.
      if outcome.path in sent:
        bases[outcome.path] = sent[outcome.path]
      else:
        bases.pop(outcome.path, None)
    elif outcome.result == pm.KEPT:
      bases.pop(outcome.path, None)  # their edit stands; taking in brings it back
  await asyncio.to_thread(_write_bases, ws, bases)
  if sent:
    # Published: the next write of these files is made on what they hold now.
    taken = _meta_json(ws, "taken.json")
    for path in list(sent) + list(renames):
      taken.pop(path, None)
    _write_meta_json(ws, "taken.json", taken)
  ws.kept_newer = [outcome.path for outcome in outcomes
                   if outcome.path in stale or outcome.moved_from in stale or sources.get(outcome.path) in stale]
  return outcomes


RENAME_SIMILARITY = 0.5

# One publish removing at least MASS_DELETE_MIN files that are at least
# MASS_DELETE_SHARE of the project, or MASS_DELETE_COUNT files whatever the
# share, waits for the owner: an honest `rm -rf` in the wrong folder, or a
# hidden instruction, should not empty a shared project in one step. (Every
# removed version stays in project_versions either way.)
MASS_DELETE_MIN = 5
MASS_DELETE_SHARE = 0.25
MASS_DELETE_COUNT = 20


def deletion_digest(paths) -> str:
  import hashlib
  return hashlib.sha256("\n".join(sorted(paths)).encode()).hexdigest()


def _hold_mass_deletions(ws: Workspace, changes: list, tracked: int) -> tuple[list, list[str]]:
  """``changes`` without removals that need the owner's OK, and those held
  paths. An owner-confirmed set (``confirm_deletions``) goes through once."""
  removals = sorted(c.path for c in changes if c.content is None and not c.from_path)
  many = len(removals) >= MASS_DELETE_COUNT or (
    len(removals) >= MASS_DELETE_MIN and len(removals) >= MASS_DELETE_SHARE * max(tracked, 1)
  )
  if not many:
    if _meta_json(ws, "held-deletions.json"):
      _write_meta_json(ws, "held-deletions.json", {})
    return changes, []
  confirmed = _meta_json(ws, "confirmed-deletions.json")
  if set(removals) <= set(confirmed.get("paths") or []):
    _write_meta_json(ws, "confirmed-deletions.json", {})
    _write_meta_json(ws, "held-deletions.json", {})
    return changes, []
  _write_meta_json(ws, "held-deletions.json", {"paths": removals, "digest": deletion_digest(removals)})
  held = set(removals)
  return [c for c in changes if c.path not in held or c.content is not None], removals


def held_deletions(ws: Workspace) -> list[str]:
  return list(_meta_json(ws, "held-deletions.json").get("paths") or [])


def confirm_deletions(ws: Workspace, paths: list[str]) -> None:
  """The owner said yes: the next publish removes exactly these."""
  _write_meta_json(ws, "confirmed-deletions.json", {"paths": sorted(paths)})


def restore_held_deletions(ws: Workspace, paths: list[str]) -> list[str]:
  """The owner said keep them: put each back in the workspace as the version
  it was based on. Returns the paths restored."""
  bases = _read_bases(ws)
  restored = []
  for path in paths:
    revision = bases.get(path)
    content = project_versions.read(ws.project_id, revision) if revision else None
    if content is None:
      continue
    target = ws.folder / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content)
    restored.append(path)
  _write_meta_json(ws, "held-deletions.json", {})
  return restored


def _rename_pairs(ws: Workspace, gone: dict[str, str], new: dict[str, str]) -> list[tuple[str, str]]:
  """Which new files are renamed ones: the same text, else the most similar
  (at least ``RENAME_SIMILARITY`` of their lines, as git's rename detection
  does), each file used once."""
  import difflib
  pairs: list[tuple[str, str]] = []
  by_revision: dict[str, list[str]] = {}
  for path, revision in new.items():
    by_revision.setdefault(revision, []).append(path)
  left_gone, left_new = dict(gone), dict(new)
  for old, revision in sorted(gone.items()):
    exact = [path for path in by_revision.get(revision, []) if path in left_new]
    if len(exact) == 1:
      pairs.append((old, exact[0]))
      left_gone.pop(old)
      left_new.pop(exact[0])
  scored = []
  for old, revision in left_gone.items():
    before = project_versions.read(ws.project_id, revision)
    if before is None or not line_merge.is_text(before):
      continue
    for path in left_new:
      try:
        after = (ws.folder / path).read_bytes()
      except OSError:
        continue
      if not line_merge.is_text(after):
        continue
      ratio = difflib.SequenceMatcher(None, before.splitlines(), after.splitlines(), autojunk=False).ratio()
      if ratio >= RENAME_SIMILARITY:
        scored.append((ratio, old, path))
  for _ratio, old, path in sorted(scored, reverse=True):
    if old in left_gone and path in left_new:
      pairs.append((old, path))
      left_gone.pop(old)
      left_new.pop(path)
  return pairs


def _take_in(ws: Workspace) -> tuple[list[str], list[str]]:
  """Bring others' changes into every file this workspace has not changed."""
  rules = project_scan.IgnoreRules.for_root(ws.root)
  bases = _read_bases(ws)

  def read_project() -> tuple[dict[str, str], dict[str, tuple[bytes, bool]]]:
    """The project's files and every changed one's content, never part of
    a changeset (``project_writes.consistent``)."""
    found = _scan_published(ws.root, rules, ws.project_cache)
    contents = {}
    for path, revision in found.items():
      if revision != bases.get(path):
        try:
          contents[path] = ((ws.root / path).read_bytes(), os.access(ws.root / path, os.X_OK))
        except OSError:
          continue
    return found, contents

  project, contents = project_writes.consistent(ws.project_id, read_project)
  local = _scan_published(ws.folder, rules, ws.workspace_cache)
  incoming, waiting = [], []
  for path in sorted(set(project) | set(bases)):
    theirs, base, mine = project.get(path), bases.get(path), local.get(path)
    if theirs == base:
      continue
    if mine == theirs:
      bases[path] = theirs
      if theirs is None:
        bases.pop(path, None)
      continue
    if mine != base:
      waiting.append(path)
      continue
    target = ws.folder / path
    if theirs is None:
      target.unlink(missing_ok=True)
      bases.pop(path, None)
    else:
      content, executable = contents.get(path, (b"", False))
      if project_versions.revision_of(content) != theirs:
        continue  # changing right now; the next step takes it in
      project_versions.keep(ws.project_id, content)
      storage_io.atomic_write(target, content, mode=0o755 if executable else 0o644)
      if base is not None:
        # What the agent may still be working from: the version before this one.
        taken = _meta_json(ws, "taken.json")
        previous = taken.get(path) if isinstance(taken.get(path), dict) else None
        taken[path] = {"prior": (previous or {}).get("prior", base), "at": time.time()}
        _write_meta_json(ws, "taken.json", taken)
      bases[path] = theirs
    incoming.append(path)
  _write_bases(ws, bases)
  return incoming, waiting


async def step(ws: Workspace, *, take_in: bool = True) -> StepReport:
  """Publish, then (between tool calls) take in. Serialized per workspace."""
  async with ws.lock:
    ws.kept_newer = []
    published = await publish(ws)
    kept_newer, held = list(ws.kept_newer), list(ws.held_deletions)
    incoming, waiting = (await settled.run_settled(_take_in, ws)) if take_in else ([], [])
  return StepReport(published, incoming, waiting, kept_newer, held)


async def step_note(chat_id: str) -> str | None:
  """For a tool hook: run the chat's workspace step and say what changed."""
  ws = active(chat_id)
  if ws is None:
    return None
  try:
    report = await step(ws)
  except Exception:
    log.exception("workspace step failed for chat %s", chat_id)
    return "Your latest changes could not be published yet; they will be on your next step."
  return report.note()


# -- a run's session ----------------------------------------------------------------

async def _follow_background_writes(ws: Workspace) -> None:
  """Publish writes made between tool calls (a process that keeps running)."""
  import watchfiles
  stop = asyncio.Event()

  def relevant(_change, path: str) -> bool:
    return "/.git/" not in path and not path.endswith("/.git")

  async for _events in watchfiles.awatch(
    ws.folder, stop_event=stop, watch_filter=relevant,
    debounce=WATCH_BURST_MAX_MS, step=WATCH_QUIET_MS,
  ):
    try:
      await step(ws, take_in=False)
    except Exception:
      log.exception("background publish failed for chat %s", ws.chat_id)


@contextlib.asynccontextmanager
async def session(chat_id: str) -> AsyncIterator[Workspace | None]:
  """Around one agent run: prepare the workspace (or nothing for a project
  only the owner works on), take in what changed since the last run, follow
  background writes, and publish what is left at the end. A shared project
  whose workspace cannot be prepared fails the run rather than letting the
  agent work in the project folder."""
  ws = await prepare(chat_id)
  if ws is None:
    yield None
    return
  _active[chat_id] = ws
  watcher = asyncio.create_task(_follow_background_writes(ws), name=f"workspace-{chat_id}")
  try:
    await step(ws)
    yield ws
  finally:
    watcher.cancel()
    await asyncio.gather(watcher, return_exceptions=True)
    try:
      await step(ws, take_in=False)
    except Exception:
      log.exception("final publish failed for chat %s", chat_id)
    _active.pop(chat_id, None)

