"""The one way to change a project's files: a changeset through here.

Every writer describes what it wants as ``Change`` entries, each naming the
version it started from (``base_revision``), and hands them over with who it
is (today the browser editor's save and a file delete). Each file is decided
on its own, under the project's source lock:

- a strict change (``check_expected``, the browser editor's save) lands only
  while the file is still ``expected_revision``; otherwise nothing of the
  changeset lands and the writer is told what the file is now, and where it
  went when it was renamed since (``project_files.follow``);
- a change whose content the file already holds does nothing
  (``unchanged``), which makes a repeated change harmless;
- otherwise the change lands, and the version it replaced stays kept
  (``project_versions``).

The whole changeset then lands as one transaction (``project_writes
.land_many``): every version kept first, then the files written and every
change row recorded in one commit.

Callers hold the project's source lock.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from app import project_versions, project_writes, workspace_files

APPLIED, UNCHANGED, REFUSED = "applied", "unchanged", "refused"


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


@dataclass(frozen=True)
class Outcome:
  path: str
  result: str
  revision: str | None  # the file's revision now (None: absent)
  change_id: int | None = None


def apply_changes(
  *, project_id: str, root: Path, changes: list[Change], actor_key: str, display_name: str,
) -> list[Outcome]:
  """Decide and land one changeset (see the module docstring). The caller
  holds the project's source lock. Returns one outcome per change, in
  order."""
  writes: list[project_writes.Write] = []
  plans: list[tuple[Change, str]] = []
  for change in changes:
    target = _target(root, change.path)
    current = workspace_files.file_revision(target)
    if change.check_expected and current != change.expected_revision:
      raise ExpectedRevisionChanged(
        change.path, change.expected_revision, current, moved_to=_moved_to(project_id, root, change),
      )
    if change.content is None:
      if current is None:
        plans.append((change, UNCHANGED))
        continue
      writes.append(project_writes.Write(
        project_id=project_id, root=root, path=change.path, content=b"", deletes=True,
        actor_key=actor_key, display_name=display_name,
      ))
      plans.append((change, APPLIED))
      continue
    if len(change.content) > project_versions.MAX_VERSION_BYTES:
      plans.append((change, REFUSED))
      continue
    if current == project_versions.revision_of(change.content):
      plans.append((change, UNCHANGED))
      continue
    writes.append(project_writes.Write(
      project_id=project_id, root=root, path=change.path, content=change.content,
      actor_key=actor_key, display_name=display_name, executable=change.executable,
    ))
    plans.append((change, APPLIED))
  landed = iter(project_writes.land_many(writes) if writes else [])
  outcomes: list[Outcome] = []
  for change, result in plans:
    if result != APPLIED:
      outcomes.append(Outcome(change.path, result, workspace_files.file_revision(_target(root, change.path))))
      continue
    done = next(landed)
    outcomes.append(Outcome(change.path, result, done.revision, change_id=done.change_id))
  return outcomes


def _target(root: Path, path: str) -> Path:
  return workspace_files.resolve_path(root, path, hidden_dirs=workspace_files.GIT_METADATA_NAMES)


def _moved_to(project_id: str, root: Path, change: Change) -> str | None:
  """Where the file a strict change was made on is now, when it was renamed
  since (``project_files.follow``)."""
  revisions = [change.base_revision, change.expected_revision]
  if not any(revisions):
    return None
  from app import project_files
  from app.database import SessionLocal
  with SessionLocal() as db:
    moved = project_files.follow(db, project_id, change.path, revisions)
  return moved if moved and _target(root, moved).exists() else None
