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
  an edit of a file someone removed brings it back (``applied``).

A change goes to its own path, unless the file it was made on was moved
since: then it follows the file (``project_files.follow``), even when a new
file has taken the old name. A strict change (below) is refused instead,
naming where the file went.

The whole changeset then lands as one transaction (``project_writes
.land_many``): every version kept first, then the files written and every
change row recorded with the transaction id in one commit. ``expected_revision`` is the
browser editor's strict check (the file must still be that revision, or the
save is refused for the editor to combine and retry), kept so editors can
show the combination before it lands.

A project member's changeset that adds content is held to the room members
are given (``refuse_member_growth``): it never takes the data volume into low
space nor grows the project past ``MEMBER_PROJECT_MAX_BYTES``.

Callers hold the project's source lock (``apply_changes``) or let
``apply_changeset`` take it.
"""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from dataclasses import dataclass, replace
from pathlib import Path

from app import file_checks, fs_locks, project_versions, project_writes, settled, workspace_files
from app.config import get_settings

APPLIED, MERGED, CLASH, UNCHANGED, KEPT, REFUSED = (
  "applied", "merged", "clash", "unchanged", "kept", "refused",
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


class MoveBlocked(Exception):
  """A change moves a file to a path another file holds: nothing of the
  changeset lands, so the writer decides (the name was taken meanwhile)."""

  def __init__(self, path: str):
    super().__init__(f"{path} is already taken")
    self.path = path


class AuthorMayNotWrite(Exception):
  """The changeset's author is a project member who may no longer edit it
  (demoted or removed since they began): nothing of it lands."""

  def __init__(self, actor_key: str):
    super().__init__(f"{actor_key} may no longer edit this project")
    self.actor_key = actor_key


class StorageRefused(Exception):
  """A project member's changeset would take more room than members are
  given (``refuse_member_growth``): nothing of it lands. ``code`` says which
  limit; the message says what to do about it."""

  def __init__(self, code: str, message: str):
    super().__init__(message)
    self.code, self.message = code, message


MIB = 1024 * 1024
GIB = 1024 * MIB
# The most a member's writes (theirs or their own assistant's) grow a project
# folder to. The owner and her agents are not held to it, so a project she
# filled herself still takes members' removals and same-size edits.
MEMBER_PROJECT_MAX_BYTES = 1 * GIB
# A folder's measured size is reused this long, plus what landed since, so a
# member typing in a large project does not walk its tree on every save.
_SIZE_REUSE_S = 30.0
_sizes: dict[str, tuple[float, int]] = {}  # project root -> (measured at, bytes)


def refuse_member_growth(root: Path, actor_key: str, *, written: int, growth: int) -> None:
  """Raise ``StorageRefused`` when a member's write of ``written`` new bytes,
  growing the project folder by ``growth``, would leave the data volume in
  low space (``resource_pressure.disk_has_room_for``) or grow the folder past
  ``MEMBER_PROJECT_MAX_BYTES``. Removals always pass, so members can make room."""
  if not actor_key.startswith("member:") or written <= 0:
    return
  from app import resource_pressure
  if not resource_pressure.disk_has_room_for(get_settings().data_dir, written):
    raise StorageRefused(
      "storage_low",
      "This Möbius is low on disk space, so it is not taking new content from collaborators. "
      "Ask the project owner to free some space, then try again.",
    )
  if growth > 0 and _folder_bytes(root) + growth > MEMBER_PROJECT_MAX_BYTES:
    limit = MEMBER_PROJECT_MAX_BYTES
    amount = f"{limit / GIB:g} GB" if limit >= GIB else f"{max(limit // MIB, 1)} MB"
    raise StorageRefused(
      "project_storage_limit",
      f"This project has reached its {amount} limit for collaborators. "
      "Remove files you no longer need, or ask the project owner to make room.",
    )


def _folder_bytes(root: Path) -> int:
  measured = _sizes.get(str(root))
  if measured is None or time.monotonic() - measured[0] > _SIZE_REUSE_S:
    measured = (time.monotonic(), workspace_files.tree_bytes(root))
    _sizes[str(root)] = measured
  return measured[1]


def _count_growth(root: Path, growth: int) -> None:
  if growth and str(root) in _sizes:
    at, size = _sizes[str(root)]
    _sizes[str(root)] = (at, size + growth)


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
  from app import edit_clashes
  txn_id = txn_id or str(uuid.uuid4())
  writes: list[project_writes.Write] = []
  plans: list[tuple[Change, str, bytes | None]] = []  # change, result, landed content
  moved: dict[int, str] = {}
  growth = 0  # what the writes add to the folder (negative: they free room)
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
    if moving and workspace_files.resolve_path(
      root, change.path, hidden_dirs=workspace_files.GIT_METADATA_NAMES,
    ).exists():
      raise MoveBlocked(change.path)
    current = workspace_files.file_revision(target)
    current_stat = os.lstat(target) if current is not None else None
    current_executable = current_stat is not None and bool(current_stat.st_mode & 0o111)
    current_size = current_stat.st_size if current_stat is not None else 0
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
        ))
        growth -= current_size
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
      executable=executable, clash=clash, moves_from=moving,
    ))
    growth += len(landed) - current_size
    plans.append((change, result, landed))
  refuse_member_growth(
    root, actor_key, written=sum(len(write.content) for write in writes if not write.deletes), growth=growth,
  )
  landed_list = project_writes.land_many(writes, txn_id, builds=builds) if writes else []
  _count_growth(root, growth)
  landed_writes = iter(landed_list)
  outcomes: list[Outcome] = []
  for change, result, content in plans:
    if result in (UNCHANGED, KEPT, REFUSED):
      target = workspace_files.resolve_path(root, change.path, hidden_dirs=workspace_files.GIT_METADATA_NAMES)
      outcomes.append(Outcome(change.path, result, workspace_files.file_revision(target), moved_from=moved.get(id(change))))
      continue
    done = next(landed_writes)
    outcomes.append(Outcome(
      change.path, result, done.revision,
      content=content if content is not None and content != change.content else None,
      change_id=done.change_id, clash_id=done.clash_id, moved_from=moved.get(id(change)),
      move_change_id=done.move_change_id,
    ))
  return txn_id, outcomes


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
