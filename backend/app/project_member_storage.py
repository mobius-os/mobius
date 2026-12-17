"""The room a shared project's members are given on the owner's disk.

Members (the people the owner shares a project with, and their own
assistants) write onto her Möbius's disk. Two limits hold what they add; the
owner and her agents are held to neither:

- ``MEMBER_DISK_RESERVE_BYTES``: nothing a member adds may leave the data
  volume with less than this free (``reserved``). What a write needs is held
  from admission until it has landed, together with every other member write
  still landing, in any project, so concurrent writes cannot each pass on the
  same free space. A shared project's builds are held to the reserve too
  (``project_builders``): a member may have written what they build.
- ``MEMBER_PROJECT_MAX_BYTES``: what members have added to one project.

What members added is counted per file, beside the project's other private
state (``project_knowledge.state_dir``), outside the tree members can edit.
A member's write adds what it grows a file by, and a shrink takes it off, so
a member's edit of the owner's file counts only what they added. No file
counts for more than its size now: whoever removes or shrinks a file, by any
route, gives that room back. A move takes the count along. The write path
(``project_mutations.apply_changes``), "bring mine back"
(``edit_clashes.bring_back``) and the move route (``routes.projects``) keep
the count around the change itself (``counted``, ``moving``), under the
project's source lock: what a change adds is charged before it lands and
what it frees is given back once it has, so a change that fails part way
never leaves a member's bytes uncounted.

Not counted: build output, which every build replaces and members' results
bound (``project_builders.MEMBER_RESULTS_MAX``), and versions kept outside the
project (``project_versions``), which are swept after a week. Both are held
to the free-space reserve.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import shutil
import stat
import threading
from collections.abc import Callable, Iterator, Sequence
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


def room_above_reserve(*, disk_usage: Callable[[str | Path], Any] = shutil.disk_usage) -> int | None:
  """How many bytes may still be written before less than
  ``MEMBER_DISK_RESERVE_BYTES`` is free on the data volume (below zero when
  less already is); None when the volume cannot be measured."""
  try:
    free = disk_usage(get_settings().data_dir).free
  except OSError:
    return None
  return free - MEMBER_DISK_RESERVE_BYTES


def has_room_for(needed: int, *, disk_usage: Callable[[str | Path], Any] = shutil.disk_usage) -> bool:
  """Whether ``needed`` more bytes still leave the reserve free. A volume
  that cannot be measured counts as room: nothing is refused on a guess, and
  a write that truly does not fit still fails on its own."""
  room = room_above_reserve(disk_usage=disk_usage)
  return room is None or needed <= room


# Bytes admitted members' writes may still be putting on the volume (one
# server process writes every project).
_reserved = 0
_reserving = threading.Lock()


@contextlib.contextmanager
def reserved(actor_key: str, needed: int) -> Iterator[None]:
  """Hold ``needed`` bytes of the volume for a member's write while it
  lands. Refused (``StorageRefused``) when they, with every member write
  still landing, would leave less than the reserve free."""
  global _reserved
  if not actor_key.startswith("member:") or needed <= 0:
    yield
    return
  with _reserving:
    if not has_room_for(_reserved + needed):
      raise StorageRefused(
        "storage_low",
        "This Möbius is low on disk space, so it is not taking new content from collaborators. "
        "Ask the project owner to free some space, then try again.",
      )
    _reserved += needed
  try:
    yield
  finally:
    with _reserving:
      _reserved -= needed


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


def _give_back(project_id: str, counts: dict[str, int]) -> None:
  """Store counts no higher than the stored ones. A failure only leaves
  more counted than members hold, which removing files repairs (no file
  counts for more than its size), so it does not fail the change."""
  try:
    _store(project_id, counts)
  except OSError:
    log.warning("could not store what members added to project %s", project_id)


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


def _landing_bytes(root: Path, writes: Sequence[project_writes.Write]) -> int:
  """At most what landing ``writes`` puts on the volume before it frees
  anything: for each write, its version kept and the file written, and the
  version it replaces kept (``project_writes.land_many``). Removals free
  room, so members can always make some."""
  return sum(
    2 * len(write.content) + _size(root, write.moves_from or write.path)
    for write in writes if not write.deletes
  )


def _counts_after(
  root: Path, actor_key: str, writes: Sequence[project_writes.Write], before: dict[str, int],
) -> dict[str, int]:
  """What members will have added to each file once ``writes`` land."""
  by_member = actor_key.startswith("member:")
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
  return after


@contextlib.contextmanager
def counted(project_id: str, root: Path, actor_key: str, writes: Sequence[project_writes.Write]) -> Iterator[None]:
  """Admit and count one changeset around its landing, under the project's
  source lock. A member's is refused (``StorageRefused``) when it would
  leave less than the reserve free (``reserved``) or take what members
  added to the project past ``MEMBER_PROJECT_MAX_BYTES``. A removal always
  passes, so members can make room, and past the limit so does an edit that
  adds nothing. What it adds is stored before it lands, and what it frees
  only once it has: should it fail, every count stands as it was."""
  with reserved(actor_key, _landing_bytes(root, writes)):
    stored = _stored(project_id)
    before = _as_files_stand(root, stored)
    after = _counts_after(root, actor_key, writes, before)
    total = sum(after.values())
    if actor_key.startswith("member:") and total > MEMBER_PROJECT_MAX_BYTES and total > sum(before.values()):
      limit = MEMBER_PROJECT_MAX_BYTES
      amount = f"{limit / GIB:g} GB" if limit >= GIB else f"{max(limit // MIB, 1)} MB"
      raise StorageRefused(
        "project_storage_limit",
        f"Collaborators have added {amount} to this project, the most they can. "
        "Remove files you no longer need, or ask the project owner to make room.",
      )
    charged = {path: max(after.get(path, 0), stored.get(path, 0)) for path in after.keys() | stored.keys()}
    if charged != stored:
      _store(project_id, charged)
    try:
      yield
    except BaseException:
      if charged != stored:
        _give_back(project_id, stored)
      raise
    if after != charged:
      _give_back(project_id, after)


@contextlib.contextmanager
def moving(project_id: str, source: str, dest: str) -> Iterator[None]:
  """Around moving a file or folder from ``source`` to ``dest``: what
  members added to it is counted under both paths while it moves, then
  under ``dest`` only. Should the move fail part way, both stay: whichever
  path then holds the file keeps its count, and the other counts nothing."""
  stored = _stored(project_id)
  moved = {
    (dest + path[len(source):] if path == source or path.startswith(source + "/") else path): count
    for path, count in stored.items()
  }
  if moved == stored:
    yield
    return
  _store(project_id, {**stored, **moved})
  yield
  _give_back(project_id, moved)
