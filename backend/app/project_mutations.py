"""The one way to change a project's files: a changeset through here.

Every writer describes what it wants as ``Change`` entries, each naming the
version it started from (``base_revision``), and hands them over with who it
is (today the browser editor's save, delete and move). Each file is decided
on its own, under the project's source lock, by one rule:

- the file still holds the base: the change applies;
- it already holds the change: nothing to do (``unchanged``), which is what
  makes a repeated publication harmless;
- someone changed it since the base and the two edits touch different lines:
  they are combined line by line (``merged``), and the combination is what
  lands and what the caller gets back;
- they changed the same lines (or a version is not text): the change lands
  as the newer edit, and both versions stay kept (``clash``);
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

Callers hold the project's source lock.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, replace
from pathlib import Path

from app import file_checks, project_versions, project_writes, workspace_files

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
  expected_revision: str | None = None
  check_expected: bool = False
  executable: bool = False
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


def apply_changes(
  *, project_id: str, root: Path, changes: list[Change], actor_key: str, display_name: str,
  txn_id: str | None = None,
) -> tuple[str, list[Outcome]]:
  """Decide and land one changeset (see the module docstring). The caller
  holds the project's source lock. Returns the transaction id and one
  outcome per change, in order."""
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
    if moving and workspace_files.resolve_path(
      root, change.path, hidden_dirs=workspace_files.GIT_METADATA_NAMES,
    ).exists():
      raise MoveBlocked(change.path)
    current = workspace_files.file_revision(target)
    if change.check_expected and current != change.expected_revision:
      raise ExpectedRevisionChanged(change.path, change.expected_revision, current)
    base = change.base_revision
    if change.content is None:
      if current is None:
        plans.append((change, UNCHANGED, None))
      elif current in (change.base_revision, change.expected_revision) and change.base_revision is not None:
        writes.append(project_writes.Write(
          project_id=project_id, root=root, path=change.path, content=b"", deletes=True,
          actor_key=actor_key, display_name=display_name,
        ))
        plans.append((change, APPLIED, None))
      else:
        plans.append((change, KEPT, None))  # an edit made since stays
      continue
    if len(change.content) > project_versions.MAX_VERSION_BYTES:
      plans.append((change, REFUSED, None))
      continue
    revision = project_versions.revision_of(change.content)
    if current == revision and not moving:
      plans.append((change, UNCHANGED, None))
      continue
    landed, result = change.content, APPLIED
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
      combination = file_checks.combine(change.path, theirs_base, ours, change.content, root=root)
      merged = combination.content
      if merged is not None:
        if merged == ours and not moving:
          plans.append((change, UNCHANGED, None))
          continue
        landed, result = merged, (APPLIED if merged == change.content else MERGED)
      else:
        # The change lands as the newer edit; the edit it replaces stays
        # kept (``project_versions``).
        result = CLASH
    writes.append(project_writes.Write(
      project_id=project_id, root=root, path=change.path, content=landed,
      actor_key=actor_key, display_name=display_name,
      executable=change.executable, moves_from=moving,
    ))
    plans.append((change, result, landed))
  landed_list = project_writes.land_many(writes, txn_id) if writes else []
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
      change_id=done.change_id, moved_from=moved.get(id(change)),
      move_change_id=done.move_change_id,
    ))
  return txn_id, outcomes


def _exists(root: Path, path: str) -> bool:
  return workspace_files.resolve_path(root, path, hidden_dirs=workspace_files.GIT_METADATA_NAMES).exists()


def _now_at(project_id: str, root: Path, change: Change) -> str:
  """The path a change goes to: its own, unless the file it was made on has
  moved since (``project_files.follow``). Only asked when the path no longer
  holds the version the change was made on."""
  revisions = [change.base_revision, change.expected_revision]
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
