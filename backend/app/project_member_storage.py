"""The room a shared project's members are given on the owner's disk.

Members (the people the owner shares a project with, and their own
assistants) write onto her Möbius's disk. Two limits hold what they add; the
owner and her agents are held to neither:

- ``MEMBER_DISK_RESERVE_BYTES``: nothing a member adds may leave the data
  volume with less than this free (``has_room_for``). A shared project's
  builds are held to it too (``project_builders``): a member may have written
  what they build.
- ``MEMBER_PROJECT_MAX_BYTES``: what members have added to one project.

What members added is counted per file, beside the project's other private
state (``project_knowledge.state_dir``), outside the tree members can edit.
A member's write adds what it grows a file by, and a shrink takes it off, so
a member's edit of the owner's file counts only what they added. No file
counts for more than its size now: whoever removes or shrinks a file, by any
route, gives that room back. A move takes the count along. The write path
(``project_mutations.apply_changes``), "bring mine back"
(``edit_clashes.bring_back``) and the move route (``routes.projects``) keep
the count, under the project's source lock.

Not counted: build output, which every build replaces and members' results
bound (``project_builders.MEMBER_RESULTS_MAX``), and versions kept outside the
project (``project_versions``), which are swept after a week. Both are held
to the free-space reserve.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import stat
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from app import project_knowledge, project_writes, storage_io
from app.config import get_settings
from app.resource_pressure import GIB, MIB

log = logging.getLogger(__name__)

# A fixed amount rather than the volume's constrained line (``resource_pressure``,
# a tenth of it): on a small, nearly full disk that line would turn members
# away long before space runs out.
MEMBER_DISK_RESERVE_BYTES = 256 * MIB
MEMBER_PROJECT_MAX_BYTES = 1 * GIB
_COUNTS_FILE = "member-bytes.json"


class StorageRefused(Exception):
  """A member's changeset would take more room than members are given:
  nothing of it lands. ``code`` says which limit; the message, what to do."""

  def __init__(self, code: str, message: str):
    super().__init__(message)
    self.code, self.message = code, message


def has_room_for(needed: int, *, disk_usage: Callable[[str | Path], Any] = shutil.disk_usage) -> bool:
  """Whether ``needed`` more bytes still leave ``MEMBER_DISK_RESERVE_BYTES``
  free on the data volume. A volume that cannot be measured counts as room:
  nothing is refused on a guess, and a write that truly does not fit still
  fails on its own."""
  try:
    free = disk_usage(get_settings().data_dir).free
  except OSError:
    return True
  return free - needed >= MEMBER_DISK_RESERVE_BYTES


def refuse_without_room(actor_key: str, needed: int) -> None:
  """Raise ``StorageRefused`` when a member's ``needed`` new bytes would
  leave less than the reserve free."""
  if actor_key.startswith("member:") and needed > 0 and not has_room_for(needed):
    raise StorageRefused(
      "storage_low",
      "This Möbius is low on disk space, so it is not taking new content from collaborators. "
      "Ask the project owner to free some space, then try again.",
    )


def _counts_path(project_id: str) -> Path:
  return project_knowledge.state_dir(Path(get_settings().data_dir), project_id) / _COUNTS_FILE


def _stored(project_id: str) -> dict[str, int]:
  try:
    value = json.loads(_counts_path(project_id).read_text(encoding="utf-8"))
  except FileNotFoundError:
    return {}
  except (OSError, ValueError):
    log.warning("could not read what members added to project %s; counting from nothing", project_id)
    return {}
  if not isinstance(value, dict):
    return {}
  return {path: count for path, count in value.items() if isinstance(count, int) and count > 0}


def _store(project_id: str, counts: dict[str, int]) -> None:
  storage_io.atomic_write(_counts_path(project_id), json.dumps(counts, sort_keys=True), mode=0o600)


def _size(root: Path, path: str) -> int:
  """The bytes of the regular file at ``path`` now; nothing else holds any."""
  try:
    found = os.lstat(root / path)
  except OSError:
    return 0
  return found.st_size if stat.S_ISREG(found.st_mode) else 0


def _as_files_stand(root: Path, stored: dict[str, int]) -> dict[str, int]:
  counts = {path: min(count, _size(root, path)) for path, count in stored.items()}
  return {path: count for path, count in counts.items() if count > 0}


def count_changeset(project_id: str, root: Path, actor_key: str, writes: Sequence[project_writes.Write]) -> None:
  """Count one changeset just before it lands, under the project's source
  lock. A member's is refused (``StorageRefused``) when it would leave less
  than the reserve free or take what members added to the project past
  ``MEMBER_PROJECT_MAX_BYTES``. A removal always passes, so members can make
  room, and past the limit so does an edit that adds nothing. Should the
  changeset then fail to land, still no file counts for more than it holds."""
  by_member = actor_key.startswith("member:")
  refuse_without_room(actor_key, sum(len(write.content) for write in writes if not write.deletes))
  stored = _stored(project_id)
  before = _as_files_stand(root, stored)
  after = dict(before)
  # Sizes as the changeset leaves them, write by write: a later write to a
  # path this changeset already removed, moved or wrote replaces that, not
  # what the disk holds now.
  sizes: dict[str, int] = {}
  for write in writes:
    source = write.moves_from or write.path
    replaced = sizes[source] if source in sizes else _size(root, source)
    had = min(after.pop(source, 0), replaced)
    sizes[source] = 0
    after.pop(write.path, None)
    if write.deletes:
      continue
    size = sizes[write.path] = len(write.content)
    # Only a member's growth adds; anyone's shrink can take members' bytes off.
    now = max(0, min(had + (size - replaced if by_member else 0), size))
    if now:
      after[write.path] = now
  total = sum(after.values())
  if by_member and total > MEMBER_PROJECT_MAX_BYTES and total > sum(before.values()):
    limit = MEMBER_PROJECT_MAX_BYTES
    amount = f"{limit / GIB:g} GB" if limit >= GIB else f"{max(limit // MIB, 1)} MB"
    raise StorageRefused(
      "project_storage_limit",
      f"Collaborators have added {amount} to this project, the most they can. "
      "Remove files you no longer need, or ask the project owner to make room.",
    )
  if after != stored:
    _store(project_id, after)


def follow_move(project_id: str, source: str, dest: str) -> None:
  """A file or folder moved from ``source`` to ``dest``: what members added
  to it moves along."""
  stored = _stored(project_id)
  moved = {
    (dest + path[len(source):] if path == source or path.startswith(source + "/") else path): count
    for path, count in stored.items()
  }
  if moved == stored:
    return
  try:
    _store(project_id, moved)
  except OSError:
    # The move stands; what members added to it no longer counts.
    log.warning("could not move what members added along with %s in project %s", source, project_id)
