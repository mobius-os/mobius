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
- a write that would lose what stands at its path is not made (``blocked``):
  a folder where the file goes, or a file where one of its folders goes;
- a file too large for a version is replaced or removed only once it is
  kept whole as a backup (``project_versions.keep_original``); when keeping
  it would take the disk below its low-space line, that change is not made
  (``no_room``) and the rest of the changeset still lands.

A change goes to its own path, unless the file it was made on was moved
since: then it follows the file (``project_files.follow``), even when a new
file has taken the old name. A strict change (below) is refused instead,
naming where the file went. Two changes that need the same name (a move's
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
import os
import uuid
from collections import Counter
from dataclasses import dataclass, replace
from pathlib import Path

from app import file_checks, fs_locks, project_versions, project_writes, settled, workspace_files

APPLIED, MERGED, CLASH, UNCHANGED, KEPT, REFUSED, BLOCKED, NO_ROOM = (
  "applied", "merged", "clash", "unchanged", "kept", "refused", "blocked", "no_room",
)


class BaseMissing(Exception):
  """A change names a base version this server does not hold, so it cannot
  be combined with what changed since. The writer hands that version over
  (``PUT /api/projects/{id}/versions/{revision}``) and sends the change again."""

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
  # The content also holds a project member's edits while the changeset is
  # credited to someone else (a co-editing checkpoint credits whoever typed
  # most): the app source it lands in waits for the owner's review all the
  # same (``app_source_review``).
  with_member_edits: bool = False


class MoveBlocked(Exception):
  """A change moves a file to a path another file holds: nothing of the
  changeset lands, so the writer decides (the name was taken meanwhile)."""

  def __init__(self, path: str):
    super().__init__(f"{path} is already taken")
    self.path = path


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


def _may_still_write(project_id: str, actor_key: str) -> bool:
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
  txn_id: str | None = None, builds: bool = True,
) -> tuple[str, list[Outcome]]:
  """Decide and land one changeset (see the module docstring). The caller
  holds the project's source lock. Returns the transaction id and one
  outcome per change, in order. ``builds=False``: an agent's step mid-turn,
  whose results rebuild only when its turn ends (``project_writes.land_many``)."""
  from app import edit_clashes, project_member_storage
  txn_id = txn_id or str(uuid.uuid4())
  writes: list[project_writes.Write] = []
  plans: list[tuple[Change, str, bytes | None]] = []  # change, result, landed content
  moved: dict[int, str] = {}
  for change in changes:
    moving = None
    if change.from_path is not None:
      if change.content is None:
        raise ValueError("a move carries the file's content")
      # The file being moved, wherever it is now: it goes on from there.
      source = _now_at(project_id, root, replace(change, path=change.from_path))
      if source != change.path and _exists(root, source):
        moving = source
      change = replace(change, from_path=None)
    else:
      # The file the change was made on, wherever it is now. A strict change
      # never follows a move: its writer is told where the file went.
      now_at = _now_at(project_id, root, change)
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
      if current is None:
        plans.append((change, UNCHANGED, None))
      elif current in (change.base_revision, change.expected_revision) and change.base_revision is not None:
        writes.append(project_writes.Write(
          project_id=project_id, root=root, path=change.path, content=b"", deletes=True,
          actor_key=actor_key, display_name=display_name, opened_revision=change.opened_revision,
          with_member_edits=change.with_member_edits,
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
    # The file moved on from what the change was made from (or both sides
    # created it): combine. A file removed since simply comes back.
    if current is not None and current != base and current != revision:
      ours = target.read_bytes()
      if base is None:
        theirs_base = b""
      else:
        theirs_base = project_versions.read(project_id, base)
        if theirs_base is None:
          raise BaseMissing(change.path, base)
      # Combined line by line, and checked: a combination that breaks the
      # file where both edits alone did not is a clash too (``file_checks``).
      merged = file_checks.combine(change.path, theirs_base, ours, change.content)
      if merged is not None:
        if merged == ours and not moving and executable == current_executable:
          plans.append((change, UNCHANGED, None))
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
      project_id=project_id, root=root, path=change.path, content=landed,
      actor_key=actor_key, display_name=display_name, opened_revision=change.opened_revision,
      executable=executable, clash=clash, moves_from=moving, with_member_edits=change.with_member_edits,
    ))
    plans.append((change, result, landed))
  reused = _reused_path(writes)
  if reused is not None:
    raise PathReused(reused)
  landing = project_writes.plan(writes)
  with project_member_storage.counted(project_id, root, actor_key, landing) as count:
    landed_list = count.report(project_writes.land_many(landing, txn_id, builds=builds))
  landed_writes = iter(landed_list)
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
  folder = root.resolve()
  for name in path.split("/")[:-1]:
    folder = folder / name
    if os.path.lexists(folder) and not folder.is_dir():
      return True
  return (folder / path.split("/")[-1]).is_dir()


def _exists(root: Path, path: str) -> bool:
  return workspace_files.resolve_path(root, path, hidden_dirs=workspace_files.GIT_METADATA_NAMES).exists()


def _now_at(project_id: str, root: Path, change: Change) -> str:
  """The path a change goes to: its own, unless the file it was made on has
  moved since (``project_files.follow``). Only asked when the path no longer
  holds the version the change was made on."""
  revisions = [change.base_revision, change.opened_revision, change.expected_revision]
  if not any(revisions):
    return change.path
  target = workspace_files.resolve_path(root, change.path, hidden_dirs=workspace_files.GIT_METADATA_NAMES)
  if target.exists() and workspace_files.file_revision(target) in revisions:
    return change.path
  from app import project_files
  from app.database import SessionLocal
  with SessionLocal() as db:
    moved = project_files.follow(db, project_id, change.path, revisions)
  return moved if moved and _exists(root, moved) else change.path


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
) -> tuple[str, list[Outcome]]:
  """``apply_changes`` under the project's source lock, once its author is
  confirmed to still be allowed to edit (``AuthorMayNotWrite``). A co-editing
  session checks each person's access as they type (``text_sessions``), so
  its checkpoints pass ``check_author=False``."""
  async with fs_locks.source_dir_lock(str(root)):
    if check_author and not await asyncio.to_thread(_may_still_write, project_id, actor_key):  # unsettled: read-only (the author's current write standing)
      raise AuthorMayNotWrite(actor_key)
    return await settled.run_settled(
      apply_changes, project_id=project_id, root=root, changes=changes,
      actor_key=actor_key, display_name=display_name, txn_id=txn_id, builds=builds,
    )
