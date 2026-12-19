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
project's source lock, reading it as the files stand: what a change adds is
charged before it lands and what it frees is given back once it has. A
change that fails part way keeps the charge on every file it left changed,
so no member's bytes go uncounted.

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
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from app import project_knowledge, project_versions, project_writes, storage_io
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


_LOW_ON_SPACE = (
  "This Möbius is low on disk space, so it is not taking new content from collaborators. "
  "Ask the project owner to free some space, then try again."
)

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
      raise StorageRefused("storage_low", _LOW_ON_SPACE)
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


def _serialized(counts: dict[str, int]) -> str:
  return json.dumps(counts, sort_keys=True)


def _store(project_id: str, counts: dict[str, int]) -> None:
  storage_io.atomic_write(_counts_path(project_id), _serialized(counts), mode=0o600)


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


def _counts_after(
  root: Path, actor_key: str, writes: tuple[project_writes.Write, ...], before: dict[str, int],
  size_of: Callable[[str], int] | None = None,
) -> dict[str, int]:
  """What members will have added to each file once ``writes`` land, from
  each file's size before they do (``size_of``; by default as it stands)."""
  size_of = size_of or (lambda path: _size(root, path))
  by_member = actor_key.startswith("member:")
  after = dict(before)
  # Sizes as the changeset leaves them, write by write: a later write to a
  # path this changeset already removed, moved or wrote replaces that, not
  # what the disk holds now.
  sizes: dict[str, int] = {}
  for write in writes:
    source = write.moves_from or write.path
    replaced = sizes[source] if source in sizes else size_of(source)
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


def _left_by_failure(
  root: Path, stored: dict[str, int], charged: dict[str, int], sizes_before: dict[str, int],
) -> dict[str, int]:
  """The counts once a changeset failed part way: a file it touched that is
  back at its old size counts as it did, and one it left changed (its put
  back failed too) keeps the charge. Only sizes decide a count."""
  kept = {
    path: charged.get(path, 0) if path in sizes_before and _size(root, path) != sizes_before[path]
    else stored.get(path, 0)
    for path in charged.keys() | stored.keys()
  }
  return {path: count for path, count in kept.items() if count > 0}


class Landed:
  """What landing tells ``counted`` once it has landed: ``left_out``, the
  writes (by their place in the changeset) it left out because there was
  no room to keep the large file each replaces or removes."""

  def __init__(self) -> None:
    self.left_out: frozenset[int] = frozenset()

  def report(self, results: list[Any]) -> list[Any]:
    """Note ``project_writes.land_many``'s results, and return them."""
    self.left_out = frozenset(index for index, result in enumerate(results) if result is None)
    return results


@contextlib.contextmanager
def counted(project_id: str, root: Path, actor_key: str, landing: project_writes.Landing) -> Iterator[Landed]:
  """Admit and count one planned changeset around its landing, under the
  project's source lock. A member's is refused (``StorageRefused``) when it
  would take what members added to the project past
  ``MEMBER_PROJECT_MAX_BYTES``, or when what its plan puts on the volume
  (``Landing.volume_bytes``, the large originals it copies included), with
  this count, would leave less than the reserve free (``reserved``). A
  removal always passes the limit, so members can make room, and past it so
  does an edit that adds nothing.

  Both limits apply to the writes the plan makes (``Landing.made``): a
  member's changeset is held to its plan (``project_writes``), so a write
  left out for want of room to keep its backup is left out before
  admission, and no room it would have freed is counted on. A backup that
  cannot be kept as planned when it lands refuses the whole changeset
  (``StorageRefused``) before any file changes.

  What it adds is stored before it lands, and what it frees only once it
  has, so a removal stores nothing first. Should it fail, every file it left
  as it was counts as before, and every file it left changed keeps the
  charge (``_left_by_failure``). Landing reports the writes it left out
  (``Landed.report``): what is stored then is what the rest added, as their
  files stood before."""
  by_member = actor_key.startswith("member:")
  writes = landing.writes
  stored = _stored(project_id)
  before = _as_files_stand(root, stored)
  after = _counts_after(root, actor_key, landing.made(), before)
  total = sum(after.values())
  if by_member and total > MEMBER_PROJECT_MAX_BYTES and total > sum(before.values()):
    limit = MEMBER_PROJECT_MAX_BYTES
    amount = f"{limit / GIB:g} GB" if limit >= GIB else f"{max(limit // MIB, 1)} MB"
    raise StorageRefused(
      "project_storage_limit",
      f"Collaborators have added {amount} to this project, the most they can. "
      "Remove files you no longer need, or ask the project owner to make room.",
    )
  charged = {path: max(after.get(path, 0), stored.get(path, 0)) for path in after.keys() | stored.keys()}
  # Every later store of this change holds no more than ``charged`` does.
  needed = 0
  if by_member:
    needed = landing.volume_bytes()
    if charged != stored:
      needed += storage_io.on_volume(len(_serialized(charged)))
  with reserved(actor_key, needed):
    sizes_before = {
      path: _size(root, path) for write in writes for path in (write.path, write.moves_from) if path is not None
    }
    if charged != stored:
      _store(project_id, charged)
    landed = Landed()
    try:
      yield landed
    except BaseException as exc:
      left = _left_by_failure(root, stored, charged, sizes_before)
      if left != charged:
        _give_back(project_id, left)
      if by_member and landing.held_to_plan and isinstance(exc, project_versions.NoRoomToKeep):
        raise StorageRefused("storage_low", _LOW_ON_SPACE) from exc
      raise
    if landed.left_out != landing.left_out:
      made = tuple(write for index, write in enumerate(writes) if index not in landed.left_out)
      after = _counts_after(root, actor_key, made, before, size_of=sizes_before.__getitem__)
    if after != charged:
      _give_back(project_id, after)


@contextlib.contextmanager
def moving(project_id: str, root: Path, source: str, dest: str) -> Iterator[None]:
  """Around moving a file or folder from ``source`` to ``dest`` (which does
  not exist yet), under the project's source lock: what members added to it
  is counted under both paths while it moves, then under ``dest`` only.
  Counts are read as the files stand first, so a count left by a file that
  was once at ``dest`` cannot take the moved file's place. Should the move
  fail part way, both stay: whichever path then holds the file keeps its
  count, and the other counts nothing."""
  stored = _stored(project_id)
  standing = _as_files_stand(root, stored)
  moved = {
    (dest + path[len(source):] if path == source or path.startswith(source + "/") else path): count
    for path, count in standing.items()
  }
  if moved == stored:
    yield
    return
  _store(project_id, {**standing, **moved})
  yield
  _give_back(project_id, moved)


def removed(project_id: str, root: Path, path: str) -> None:
  """After the folder at ``path`` was removed outside the write path (the
  folder delete route), under the project's source lock: what members
  added to every file it held is given back, so a file put at one of those
  paths later starts uncounted. A file the removal left keeps its count."""
  stored = _stored(project_id)
  left = {
    counted_path: count for counted_path, count in stored.items()
    if not (counted_path == path or counted_path.startswith(path + "/")) or _size(root, counted_path)
  }
  if left != stored:
    _give_back(project_id, left)
