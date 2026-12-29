"""The one way to change a project's files: a changeset through here.

Every writer describes what it wants as ``Change`` entries, each naming the
version it started from (``base_revision``), and hands them over with who it
is: the browser editor's save, delete and move, or a multi-file changeset
(``routes.projects``). Each file is decided on its own, under the project's
source lock, by one rule:

- the file still holds the base: the change applies;
- it already holds the change: nothing to do (``unchanged``), which is what
  makes a repeated publication harmless;
- someone changed it since the base and the two edits touch different lines:
  they are combined line by line (``merged``), and the combination is what
  lands and what the caller gets back;
- they changed the same lines (or a version is not text): the change lands
  as the newer edit, both versions stay kept, and the person whose edit it
  replaced gets a note (``clash``, ``edit_clashes``);
- a removal of a file someone edited since leaves their edit (``kept``), and
  an edit of a file someone removed brings it back (``applied``);
- content larger than any version, alone or combined with what was added
  since, is not written (``refused``);
- a write that would lose what stands at its path is not made (``blocked``):
  a folder where the file goes, or a file where one of its folders goes;
- a file too large for a version is replaced or removed only once it is
  kept whole as a backup (``project_versions.keep_original``); when keeping
  it would take the disk below its low-space line, that change is not made
  (``no_room``) and the rest of the changeset still lands.

A folder delete (``remove_folder``) is a changeset of its files' removals,
so each is kept and recorded like a single delete.

A change goes to its own path, unless the file it was made on was moved
since: then it follows the file (``project_files.now_at``), even when a new
file has taken the old name. A strict change (below) is refused instead,
naming where the file went. A move of a file deleted since (even one whose
old name a new file took) brings it back at the new name, unless that name
is taken (``MoveBlocked``). Two changes that need the same name (a move's
old or new name, or a file where another puts a folder) land nothing
(``PathReused``): each was decided against the same files.

The whole changeset then lands as one transaction (``project_writes
.land_many``): every version kept first, then the files written and every
change row recorded with the transaction id in one commit. ``expected_revision`` is the
browser editor's strict check (the file must still be that revision, or the
save is refused for the editor to combine and retry), kept so editors can
show the combination before it lands.

A project member's changeset that adds content is held to the room members
are given (``project_member_storage``) before any of it lands.

Callers hold the project's source lock (``apply_changes``) or let
``apply_changeset`` take it.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import stat
import uuid
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

from sqlalchemy.orm import Session

from app import (
  file_checks, fs_locks, project_activity, project_versions, project_writes, settled, workspace_files,
)

log = logging.getLogger(__name__)

APPLIED, MERGED, CLASH, UNCHANGED, KEPT, REFUSED, BLOCKED, NO_ROOM = (
  "applied", "merged", "clash", "unchanged", "kept", "refused", "blocked", "no_room",
)
# The results that leave the file without the change.
NOT_MADE = frozenset({KEPT, REFUSED, BLOCKED, NO_ROOM})


class BaseMissing(Exception):
  """A change names a base version this server does not hold, so it cannot
  be combined with what changed since. The writer hands that version over
  (``PUT /api/projects/{id}/versions/{revision}``) and sends the change again.
  ``path`` is the one the change named, wherever its file is now."""

  def __init__(self, path: str, revision: str):
    super().__init__(f"{path}: base {revision} is not held here")
    self.path, self.revision = path, revision


class ExpectedRevisionChanged(Exception):
  """The strict check failed: the file is no longer the expected revision.
  ``moved_to`` is where the file it was made on is now, when it was moved."""

  def __init__(self, path: str, expected: str | None, current: str | None, moved_to: str | None = None):
    super().__init__(f"{path} changed")
    self.path, self.expected, self.current, self.moved_to = path, expected, current, moved_to


@dataclass(frozen=True)
class Change:
  path: str
  content: bytes | None  # None removes the file
  base_revision: str | None  # the version this change was made from; None: a new file
  # What the change was typed on when that is older than base_revision
  # (an editor that took others' edits in); recorded, and the merge base.
  opened_revision: str | None = None
  expected_revision: str | None = None
  check_expected: bool = False
  # The mode the file should have: executable or not. None keeps the file's
  # own (a new file is not executable). A requested mode is honored even
  # when the content is unchanged: a chmod is a change.
  executable: bool | None = None
  # Move the file from this path to ``path`` in the same transaction (with
  # ``content`` as its content there; ``base_revision`` names the version
  # it was made from, as for an edit).
  from_path: str | None = None
  # Everyone whose edits the content holds, where the changeset is credited to
  # one person alone (a co-editing checkpoint credits whoever typed most). A
  # commit names the members among them (``project_git.MemberEdit``), and the
  # app source it lands in waits for the owner's review (``app_source_review``).
  author_keys: tuple[str, ...] = ()


class MoveBlocked(Exception):
  """A change moves a file to a path another file holds: nothing of the
  changeset lands, so the writer decides (the name was taken meanwhile).
  ``source_gone``: the file being moved was also removed meanwhile, so
  there is no file left to move apart from the one at the name, and the
  change must not be retried as an edit of that one."""

  def __init__(self, path: str, *, source_gone: bool = False):
    super().__init__(f"{path} is already taken")
    self.path, self.source_gone = path, source_gone


class PathReused(Exception):
  """Two changes of one changeset need the same name: a move's old or new
  name that another change also writes (often one that followed a file
  moved meanwhile), or a file where another change puts a folder. Every
  change was planned against the same files, so nothing lands. Unlike a
  taken name (``MoveBlocked``), splitting a move into a removal and a new
  file does not help: the writer frees the name and sends its changes
  again."""

  def __init__(self, path: str):
    super().__init__(f"{path} is used by more than one change of the changeset")
    self.path = path


class AuthorMayNotWrite(Exception):
  """The changeset's author is a project member who may no longer edit it
  (demoted or removed since they began): nothing of it lands."""

  def __init__(self, actor_key: str):
    super().__init__(f"{actor_key} may no longer edit this project")
    self.actor_key = actor_key


class TooManyToKeep(Exception):
  """A member's folder delete holds more files than the change log can name
  (``MEMBER_FOLDER_DELETE_MAX``): nothing of the folder is removed."""

  def __init__(self, path: str, count: int):
    super().__init__(f"{path} holds {count} files")
    self.path, self.count = path, count


def _is_member(actor_key: str) -> bool:
  return actor_key.startswith("member:")


def may_still_write(project_id: str, actor_key: str) -> bool:
  """Whether the changeset's author may edit the project now. The owner and
  her agents always may; a member only while they still may write, read
  fresh, since a role can change while their edits are on the way."""
  if not actor_key.startswith("member:"):
    return True
  from app import models, project_guest_chats
  from app.database import SessionLocal
  with SessionLocal() as db:
    member = db.get(models.ProjectMember, actor_key.removeprefix("member:"))
    return (
      member is not None and str(member.project_id) == str(project_id)
      and project_guest_chats.may_write(member)
    )


@dataclass(frozen=True)
class Outcome:
  path: str
  result: str
  revision: str | None  # the file's revision now (None: absent)
  content: bytes | None = None  # what the file holds now, when it is not the change itself
  change_id: int | None = None
  moved_from: str | None = None  # the path the change named, when the file had moved
  # When the change also moved the file: the move's change row (published
  # before ``change_id``; the same row when only the name changed).
  move_change_id: int | None = None
  clash_id: str | None = None


def apply_changes(
  *, project_id: str, root: Path, changes: list[Change], actor_key: str, display_name: str,
  txn_id: str | None = None, builds: bool = True, check_names: bool = False, agents_turn: bool = False,
  recheck: Callable[[Session], None] | None = None,
) -> tuple[str, list[Outcome]]:
  """Decide and land one changeset (see the module docstring). The caller
  holds the project's source lock. Returns the transaction id and one
  outcome per change, in order. ``builds=False``: an agent's step mid-turn,
  whose results rebuild only when its turn ends (``project_writes.land_many``).
  ``check_names``: a person or another Möbius names the files, so names new
  to the project are held to its rules (``project_names``), each at the path
  its change really goes to and beside everything else the changeset adds.
  ``agents_turn``: what an agent's own copy publishes. Before anything is
  removed, the project's history keeps what it holds
  (``project_history.before_delete``). ``recheck``: see
  ``project_writes.land_many``."""
  from app import edit_clashes, project_history, project_member_storage
  txn_id = txn_id or str(uuid.uuid4())
  writes: list[project_writes.Write] = []
  plans: list[tuple[Change, str, bytes | None]] = []  # change, result, landed content
  moved: dict[int, str] = {}
  for change in changes:
    moving = None
    missing_source = False
    if change.from_path is not None:
      if change.content is None:
        raise ValueError("a move carries the file's content")
      # The file being moved, wherever it is now: it goes on from there.
      # One deleted since is missing, even when another file took its name.
      source = _now_at(project_id, root, replace(change, path=change.from_path))
      if source != change.path:
        if source is not None and _exists(root, source):
          moving = source
        else:
          missing_source = True
      change = replace(change, from_path=None)
    else:
      # The file the change was made on, wherever it is now. A strict change
      # never follows a move: its writer is told where the file went.
      # A file deleted since simply comes back at its own path.
      now_at = _now_at(project_id, root, change) or change.path
      if now_at != change.path and change.check_expected:
        current = workspace_files.file_revision(workspace_files.resolve_path(
          root, change.path, hidden_dirs=workspace_files.GIT_METADATA_NAMES,
        ))
        raise ExpectedRevisionChanged(change.path, change.expected_revision, current, moved_to=now_at)
      if now_at != change.path:
        original = change.path
        change = replace(change, path=now_at)
        moved[id(change)] = original
    target = workspace_files.resolve_path(root, moving or change.path, hidden_dirs=workspace_files.GIT_METADATA_NAMES)
    if change.content is not None and _would_lose(root, change.path):
      # Before a move's taken-name check: a move whose new name is a folder
      # is reported as one change, never split into a removal and a write.
      plans.append((change, BLOCKED, None))
      continue
    if moving and workspace_files.resolve_path(
      root, change.path, hidden_dirs=workspace_files.GIT_METADATA_NAMES,
    ).exists():
      raise MoveBlocked(change.path)
    current = workspace_files.file_revision(target)
    current_executable = current is not None and bool(os.lstat(target).st_mode & 0o111)
    executable = current_executable if change.executable is None else change.executable
    if change.check_expected and current != change.expected_revision:
      raise ExpectedRevisionChanged(change.path, change.expected_revision, current)
    base = change.opened_revision or change.base_revision
    if change.content is None:
      # A removal is never refused here: a file too large for a version is
      # kept whole first, and one there is no room to keep so is left out
      # by the write path (``no_room``).
      if current is None:
        plans.append((change, UNCHANGED, None))
      elif current in (change.base_revision, change.expected_revision) and change.base_revision is not None:
        writes.append(project_writes.Write(
          project_id=project_id, root=root, path=change.path, content=b"", deletes=True, replaces=current,
          actor_key=actor_key, display_name=display_name, opened_revision=change.opened_revision,
          author_keys=change.author_keys,
        ))
        plans.append((change, APPLIED, None))
      else:
        plans.append((change, KEPT, None))  # an edit made since stays
      continue
    if len(change.content) > project_versions.MAX_VERSION_BYTES:
      plans.append((change, REFUSED, None))
      continue
    revision = project_versions.revision_of(change.content)
    landed, result, clash = change.content, APPLIED, None
    if current == revision and not moving and executable == current_executable:
      plans.append((change, UNCHANGED, None))
      continue
    # A missing source can come back at a free name. Unless this was a
    # no-op retry above, a file or folder already there is not the one
    # being moved.
    if missing_source and _exists(root, change.path):
      raise MoveBlocked(change.path, source_gone=True)
    # The file moved on from what the change was made from (or both sides
    # created it): combine. A file removed since simply comes back.
    if current is not None and current != base and current != revision:
      ours = target.read_bytes()
      if base is None:
        theirs_base = b""
      elif base == revision:
        theirs_base = change.content  # only moved, or its mode changed
      else:
        theirs_base = project_versions.read(project_id, base)
        if theirs_base is None:
          raise BaseMissing(moved.get(id(change), change.path), base)
      # Combined line by line, and checked: a combination that breaks the
      # file where both edits alone did not is a clash too (``file_checks``).
      merged = file_checks.combine(change.path, theirs_base, ours, change.content)
      if merged is not None:
        if merged == ours and not moving and executable == current_executable:
          plans.append((change, UNCHANGED, None))
          continue
        if len(merged) > project_versions.MAX_VERSION_BYTES:
          # Combined with what was added since, it is larger than any
          # version: refused like content that is (``refused``).
          plans.append((change, REFUSED, None))
          continue
        landed, result = merged, (APPLIED if merged == change.content else MERGED)
      else:
        # The change lands as the newer edit. It is a clash when it replaces
        # someone else's edit (``edit_clashes.clash_for``): they get a note.
        clash = edit_clashes.clash_for(
          project_id, moving or change.path, current, ours, change.content, base, actor_key,
        )
        result = CLASH if clash is not None else APPLIED
    writes.append(project_writes.Write(
      project_id=project_id, root=root, path=change.path, content=landed, replaces=current,
      actor_key=actor_key, display_name=display_name, opened_revision=change.opened_revision,
      executable=executable, clash=clash, moves_from=moving, author_keys=change.author_keys,
    ))
    plans.append((change, result, landed))
  reused = _reused_path(writes)
  if reused is not None:
    raise PathReused(reused)
  if removed := {write.path for write in writes if write.deletes}:
    project_history.before_delete(project_id, removed, turn_of=actor_key if agents_turn else None)
  # Removals land first: one that followed a rename can remove the file
  # whose name another change writes.
  order = sorted(range(len(writes)), key=lambda index: not writes[index].deletes)
  landing = project_writes.plan([writes[index] for index in order])
  try:
    with project_member_storage.counted(project_id, root, actor_key, landing) as count:
      landed_by_write = dict(zip(order, count.report(project_writes.land_many(
        landing, txn_id, builds=builds, check_names=check_names, recheck=recheck,
      ))))
  except project_writes.DestinationTaken as taken:
    # Taken directly after the check above: the same answer, and the same
    # outcome (nothing of the changeset landed).
    raise MoveBlocked(taken.path) from None
  landed_writes = (landed_by_write[index] for index in range(len(writes)))
  outcomes: list[Outcome] = []
  for change, result, content in plans:
    if result in (UNCHANGED, KEPT, REFUSED, BLOCKED, NO_ROOM):
      target = workspace_files.resolve_path(root, change.path, hidden_dirs=workspace_files.GIT_METADATA_NAMES)
      outcomes.append(Outcome(change.path, result, workspace_files.file_revision(target), moved_from=moved.get(id(change))))
      continue
    done = next(landed_writes)
    if done is None:
      # No room to keep the large file it replaces or removes: not made.
      target = workspace_files.resolve_path(root, change.path, hidden_dirs=workspace_files.GIT_METADATA_NAMES)
      outcomes.append(Outcome(change.path, NO_ROOM, workspace_files.file_revision(target),
                              moved_from=moved.get(id(change))))
      continue
    outcomes.append(Outcome(
      change.path, result, done.revision,
      content=content if content is not None and content != change.content else None,
      change_id=done.change_id, clash_id=done.clash_id, moved_from=moved.get(id(change)),
      move_change_id=done.move_change_id,
    ))
  return txn_id, outcomes


# Dependency folders a package manager reinstalls: a folder delete removes
# them, and a folder inside one, without keeping a version of every file.
REINSTALLED_DIRS = frozenset({"node_modules", "__pycache__", ".venv", "venv"})
# The most files a member's folder delete removes. Each removal's change row
# names its kept version; past the change log's length (``project_activity``)
# the oldest rows, the folder's own among them, would be forgotten.
MEMBER_FOLDER_DELETE_MAX = project_activity.PROJECT_CHANGE_LIMIT // 2
# How many of the files a folder delete left its answer names.
REMAINING_SHOWN = 5


@dataclass(frozen=True)
class FolderRemoval:
  outcomes: list[Outcome]  # one per file removed through the write path (or found gone)
  # What the folder still holds, at most ``REMAINING_SHOWN`` paths; empty
  # when the folder is gone.
  remaining: list[str]
  # Paths of entries put in a disposable entry's place since the scan that
  # the delete took and could not put back: each is kept on the server
  # (``project_versions.Attempt``) for ``UNREFERENCED_GRACE_S``, never
  # discarded with what the delete was approved to remove.
  stranded: list[str]


# What a scan found at a path: (device, inode, file type). A removal acts
# only on that very object, never on one put in its place since.
Identity = tuple[int, int, int]


def _identity(path: Path) -> Identity | None:
  try:
    found = os.lstat(path)
  except FileNotFoundError:
    return None
  return found.st_dev, found.st_ino, stat.S_IFMT(found.st_mode)


@dataclass
class _FolderScan:
  files: list[Path]  # regular files: each removed through the write path
  # Removed as they are, each only while it is still the object scanned:
  # dependency and Git folders, links.
  disposable: list[tuple[Path, Identity]]
  folders: list[Path]  # every other folder, parents first: removed once empty


def _scan_folder(root: Path, folder: Path) -> _FolderScan:
  """Sort what a folder holds by how its delete treats it. A folder named as
  a reinstalled dependency folder, or inside one, is disposable whole. Each
  entry is sorted, and its identity taken, from one look at it: what it is
  then is what the delete was approved to remove. A dependency or Git
  folder is disposable only while it is a folder, and an entry that is no
  longer what its folder listed (a file put in a folder's place, or the
  other way round) stays untouched, so the delete reports it as remaining."""
  scan = _FolderScan([], [], [])

  if REINSTALLED_DIRS.intersection(folder.relative_to(root).parts):
    identity = _identity(folder)
    if identity is not None and identity[2] == stat.S_IFDIR:
      scan.disposable.append((folder, identity))
    return scan
  for at, dirs, files in os.walk(folder):
    scan.folders.append(Path(at))
    walked = []
    for name in dirs:
      entry = Path(at) / name
      identity = _identity(entry)
      kind = identity[2] if identity is not None else None
      if kind == stat.S_IFLNK or (
          kind == stat.S_IFDIR and (name in REINSTALLED_DIRS or name in workspace_files.GIT_METADATA_NAMES)):
        scan.disposable.append((entry, identity))
      elif kind == stat.S_IFDIR:
        walked.append(name)
    dirs[:] = walked
    for name in files:
      entry = Path(at) / name
      identity = _identity(entry)
      kind = identity[2] if identity is not None else None
      if kind == stat.S_IFREG and name not in workspace_files.GIT_METADATA_NAMES:
        scan.files.append(entry)
      elif kind is not None and kind != stat.S_IFDIR:
        # A link, Git's metadata file, or a socket or pipe: no content of its own.
        scan.disposable.append((entry, identity))
  return scan


def _remove_disposable(project_id: str, root: Path, entries: list[tuple[Path, Identity]]) -> list[Path]:
  """Remove the disposable entries a folder's scan found. Each is moved into
  a private attempt (``project_versions.Attempt``); from then on the attempt
  holds it, and settles it by an explicit outcome. The object scanned is
  owned and removed. Anything put in its place since goes back and stays
  (the folder delete then reports what remains); one that cannot go back,
  because something took the path again or the move failed, is stranded:
  it stays in the attempt, which is then never discarded whole. Returns the
  stranded entries' paths."""
  attempt = project_versions.Attempt(project_id, root)
  owned: list[Path] = []
  stranded: list[Path] = []
  for entry, identity in entries:
    try:
      taken = attempt.take(entry)
    except OSError:
      continue  # untouched: it stays, and is reported as what remains
    if taken is None:
      continue
    try:
      scanned = _identity(taken) == identity
    except OSError:
      scanned = False  # not known to be the object scanned: it goes back
    if scanned:
      owned.append(taken)
      continue
    try:
      returned = attempt.put_back(taken, entry)
    except OSError:
      returned = False
    if not returned:
      stranded.append(entry)
  if not stranded:
    attempt.discard()
    return []
  log.error("a folder delete could not put back %s; it stays in %s", stranded, attempt.where())
  for taken in owned:
    try:
      if taken.is_dir() and not taken.is_symlink():
        shutil.rmtree(taken)
      else:
        taken.unlink()
    except OSError:
      pass  # removed with the attempt's folder by the sweep
  return stranded


def remove_folder(
  *, project_id: str, root: Path, path: str, actor_key: str, display_name: str,
) -> FolderRemoval:
  """Delete a folder: every file in it removed as one changeset, so each is
  kept and recorded as a single delete is; then the disposable entries the
  scan found (``_FolderScan``), each only while it is the object scanned,
  and the folders left empty. Anything else stays, and so does the folder
  holding it (``FolderRemoval.remaining``): a file edited since the scan
  (``_remove_files``), anything added or put in an entry's place since, or
  an entry that could not be removed. Something put in a disposable entry's
  place that could not be put back is kept, never discarded, and named
  (``FolderRemoval.stranded``). A file too large for a version is kept
  whole first, and stays when there is no room to keep it so
  (``no_room``). A member's delete of a folder holding more than
  ``MEMBER_FOLDER_DELETE_MAX`` files (``TooManyToKeep``) removes nothing.
  The caller holds the project's source lock."""
  folder = workspace_files.resolve_path(root, path, hidden_dirs=workspace_files.GIT_METADATA_NAMES)
  scan = _scan_folder(root, folder)
  if _is_member(actor_key) and len(scan.files) > MEMBER_FOLDER_DELETE_MAX:
    raise TooManyToKeep(path, len(scan.files))
  changes: list[Change] = []
  for target in scan.files:
    file_path = target.relative_to(root).as_posix()
    revision = workspace_files.file_revision(target)
    # Strict: a file changed since this scan stops the changeset before
    # anything lands, and is then left out (below).
    changes.append(Change(
      path=file_path, content=None, base_revision=revision, expected_revision=revision, check_expected=True,
    ))
  outcomes = _remove_files(project_id, root, changes, actor_key, display_name)
  stranded = _remove_disposable(project_id, root, scan.disposable)
  for empty in reversed(scan.folders):
    try:
      empty.rmdir()
    except OSError:
      pass  # not empty: it stays, holding what it holds
  return FolderRemoval(
    outcomes, _remaining(root, folder), [entry.relative_to(root).as_posix() for entry in stranded],
  )


# How many times a folder delete starts its changeset again after a file in
# it changed while it was landing, before it gives up with nothing removed.
FOLDER_DELETE_ATTEMPTS = 3


def _remove_files(
  project_id: str, root: Path, changes: list[Change], actor_key: str, display_name: str,
) -> list[Outcome]:
  """Land a folder's strict removals as one changeset. A file changed since
  the scan is left out, and stays. A file
  changed while the changeset lands (``project_writes.ChangedMeanwhile``,
  everything put back) is found by the next attempt. A changeset that could
  not be wholly put back (``project_writes.RollbackIncomplete``) is never
  started again."""
  attempts = 0
  while True:
    try:
      return apply_changes(
        project_id=project_id, root=root, changes=changes, actor_key=actor_key, display_name=display_name,
      )[1]
    except ExpectedRevisionChanged as exc:
      changes = [change for change in changes if change.path != exc.path]
    except project_writes.ChangedMeanwhile:
      attempts += 1
      if attempts >= FOLDER_DELETE_ATTEMPTS:
        raise


def _remaining(root: Path, folder: Path) -> list[str]:
  """Up to ``REMAINING_SHOWN`` files a folder still holds (else the folder
  itself); empty when it is gone."""
  if not folder.exists():
    return []
  found: list[str] = []
  for at, dirs, files in os.walk(folder):
    dirs.sort()
    found += [(Path(at) / name).relative_to(root).as_posix() for name in sorted(files)]
    if len(found) >= REMAINING_SHOWN:
      break
  return found[:REMAINING_SHOWN] or [folder.relative_to(root).as_posix()]


def _reused_path(writes: list[project_writes.Write]) -> str | None:
  """A name two of ``writes`` need (``PathReused``), or None. Every write was
  planned against the same files: a move must own both of its names, even
  when another change followed an earlier rename onto one, and no file may
  stand where another write puts a folder."""
  moves = [write for write in writes if write.moves_from]
  uses = Counter(write.path for write in writes)
  uses.update(move.moves_from for move in moves)
  for move in moves:
    for path in (move.moves_from, move.path):
      if uses[path] > 1:
        return path
  files = {write.path for write in writes if not write.deletes}
  for path in sorted(files):
    parts = path.split("/")
    for depth in range(1, len(parts)):
      folder = "/".join(parts[:depth])
      if folder in files:
        return folder
  return None


def _would_lose(root: Path, path: str) -> bool:
  """Whether writing a file at ``path`` would lose what stands there (see
  ``BLOCKED``)."""
  return in_the_way(root, path) is not None


def in_the_way(root: Path, path: str) -> str | None:
  """What stands where a file at ``path`` goes: a file or a link in place of
  one of its folders, or a folder at the path itself."""
  folder, parts = root.resolve(), path.split("/")
  for depth, name in enumerate(parts[:-1], 1):
    folder = folder / name
    if folder.is_symlink() or (os.path.lexists(folder) and not folder.is_dir()):
      return "/".join(parts[:depth])
  return path if (folder / parts[-1]).is_dir() else None


def _exists(root: Path, path: str) -> bool:
  return workspace_files.resolve_path(root, path, hidden_dirs=workspace_files.GIT_METADATA_NAMES).exists()


def _now_at(project_id: str, root: Path, change: Change) -> str | None:
  """The path a change goes to: its own, unless the file it was made on has
  moved since (``project_files.now_at``), or None when that file was deleted
  since (another file may hold its name now). Only asked when the path no
  longer holds the version the change was made on."""
  revisions = [change.base_revision, change.opened_revision, change.expected_revision]
  if not any(revisions):
    return change.path
  target = workspace_files.resolve_path(root, change.path, hidden_dirs=workspace_files.GIT_METADATA_NAMES)
  if target.exists() and workspace_files.file_revision(target) in revisions:
    return change.path
  from app import project_files
  from app.database import SessionLocal
  with SessionLocal() as db:
    now = project_files.now_at(db, project_id, change.path, revisions)
  if now is None:
    return None
  return now if _exists(root, now) else change.path


def already_landed(
  *, project_id: str, path: str, actor_key: str, txn_id: str, base_revision: str | None, revision: str,
) -> bool:
  """Whether this exact save of the file now at ``path`` landed before: its
  answer was lost, and its writer sends it again. The log names every save's
  transaction, so whoever changed the file since keeps their edit, which
  comparing the texts alone could not tell from a newer one. The caller
  holds the project's source lock."""
  from app import models, project_files
  from app.database import SessionLocal
  with SessionLocal() as db:
    saves = db.query(models.ProjectChange).filter(
      models.ProjectChange.txn_id == txn_id, models.ProjectChange.project_id == project_id,
      models.ProjectChange.actor_key == actor_key, models.ProjectChange.kind == "file_saved",
      models.ProjectChange.base_revision == base_revision,
    )
    return any(
      # A save typed on an older version lands combined with what came since.
      (save.revision == revision or save.opened_revision not in (None, save.base_revision))
      and (project_files.follow(db, project_id, save.path, [save.revision]) or save.path) == path
      for save in saves
    )


async def apply_changeset(
  *, project_id: str, root: Path, changes: list[Change], actor_key: str, display_name: str,
  txn_id: str | None = None, check_author: bool = True, builds: bool = True,
  check_names: bool = False, agents_turn: bool = False, recheck: Callable[[Session], None] | None = None,
) -> tuple[str, list[Outcome]]:
  """``apply_changes`` under the project's source lock, once its author is
  confirmed to still be allowed to edit (``AuthorMayNotWrite``). A co-editing
  session checks each person's access as they type (``text_sessions``), so
  its checkpoints pass ``check_author=False``."""
  async with fs_locks.source_dir_lock(str(root)):
    if check_author and not await asyncio.to_thread(may_still_write, project_id, actor_key):  # unsettled: read-only (the author's current write standing)
      raise AuthorMayNotWrite(actor_key)
    return await settled.run_settled(
      apply_changes, project_id=project_id, root=root, changes=changes,
      actor_key=actor_key, display_name=display_name, txn_id=txn_id, builds=builds,
      check_names=check_names, agents_turn=agents_turn, recheck=recheck,
    )
