"""Land a set of project file writes as one change: kept, written, recorded.

A write that lands as the newer edit of a clash (or brings a replaced edit
back) changes a file *and* records a change row, a clash, and the clash's
history. ``land_many`` does it in this order, under the caller's source lock:

1. Keep every version involved (``project_versions``): the one each file
   holds now (whole, when it is too large for a version: ``keep_original``),
   the one written, and a clash's base. Nothing has changed yet; a failure
   here changes nothing. A write whose large original there is no room to
   keep is left out of the changeset (its slot in the result is None); the
   rest goes on.
2. Write every file atomically (or remove or move it), then record every
   change row and clash in one database commit. If a write or the commit
   fails, every file already written gets its kept version back, and a
   large original kept for a write never made is dropped.
3. For a clash, tell the person whose edit was replaced.

What landing does is planned first (``plan``): the version each file holds
now, every version step 1 keeps and every file and folder step 2 makes. The
plan is what admission reserves room for (``project_member_storage``), and
landing checks that each file still holds the version planned, so the room
reserved is the room landing takes. A large original is kept as a link to
the file it replaces, which takes no new room; where only a copy would do,
``keep_original`` decides at that moment whether there is room for it.

A member's changeset is held to its plan (``Landing.held_to_plan``), since
admission counts what it adds and frees: the plan decides how each large
original is kept (a link, or a copy whose size it counts) and leaves out
a write whose copy there is no room for. Landing then makes exactly the
writes planned, or none: a backup that cannot be kept as planned refuses
the whole changeset before any file changes, rather than leaving out a
write whose room admission already counted on.

A crash during step 2 can leave a file newer than the change log says.
Nothing is lost: every version involved was kept in step 1. A crash before
step 3 only loses the push of the note; the note itself is recorded.

Readers of several files that must not see half a changeset hold the
project's write lock (``consistent``) while they read; ``land_many`` holds it
while it writes and records.
"""

from __future__ import annotations

import logging
import os
import tempfile
import threading
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, TypeVar

from app import models, project_versions, storage_io, workspace_files
from app.database import SessionLocal
from app.timeutil import now_naive_utc

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class ClashSpec:
  """The clash a write lands as the newer edit of. ``older`` is who made the
  replaced edit: (actor, display name, when); the newer edit stays and that
  person gets the note (``edit_clashes``)."""
  older: tuple[str, str, datetime]
  base_revision: str | None


@dataclass(frozen=True)
class Write:
  project_id: str
  root: Path
  path: str
  content: bytes
  actor_key: str
  display_name: str
  opened_revision: str | None = None
  executable: bool = False
  clash: ClashSpec | None = None
  # A replaced edit brought back: its note ends (``restored``).
  restores_clash_id: str | None = None
  # Remove the file instead of writing ``content`` (which is then ignored).
  deletes: bool = False
  # Move the file from this path to ``path`` (and write ``content`` there),
  # in the same transaction as the rest.
  moves_from: str | None = None
  # Also holds a member's edits credited to ``actor_key`` (``Change``).
  with_member_edits: bool = False


@dataclass(frozen=True)
class Landed:
  change_id: int
  clash_id: str | None
  revision: str | None  # None: the file was removed
  replaced_revision: str | None
  # The move's own change row, when the write moved the file and changed it.
  move_change_id: int | None = None


def _target(root: Path, path: str) -> Path:
  return workspace_files.resolve_path(root, path, hidden_dirs=workspace_files.GIT_METADATA_NAMES)


def _source(write: Write, target: Path) -> Path:
  """The file a write replaces: a move's old path, otherwise its own."""
  return _target(write.root, write.moves_from) if write.moves_from else target


@dataclass(frozen=True)
class Landing:
  """One changeset as ``land_many`` lands it, planned before anything is
  kept or written (``plan``)."""
  writes: tuple[Write, ...]
  # The version each write's file (a move's old path) holds now.
  replaced: tuple[str | None, ...]
  # Every version step 1 keeps, revision -> size: each file's current one
  # (an empty file's too) and each one written.
  kept: dict[str, int]
  # The folders step 2 makes for new paths.
  folders: frozenset[Path]
  # Held to this plan (a member's changeset; see the module docstring).
  held_to_plan: bool = False
  # Held to the plan: the large originals kept as copies, by the write's
  # place in ``writes``, with what each copy puts on the volume (the rest
  # are links), and the writes left out because there is no room for theirs.
  copies: dict[int, int] = field(default_factory=dict)
  left_out: frozenset[int] = frozenset()

  def made(self) -> tuple[Write, ...]:
    """The writes landing makes, as planned."""
    return tuple(write for index, write in enumerate(self.writes) if index not in self.left_out)

  def volume_bytes(self) -> int:
    """At most what landing puts on the volume before it frees anything:
    the versions it keeps, the large originals it copies, every file it
    writes in whole (a replaced file is freed only once the new one is in
    place), and the folders it makes."""
    if not self.writes:
      return 0
    return (
      project_versions.keeping_bytes(self.writes[0].project_id, self.kept)
      + sum(self.copies.values())
      + sum(storage_io.on_volume(len(write.content)) for write in self.made() if not write.deletes)
      + len(self.folders) * storage_io.BLOCK_BYTES
    )


def plan(writes: Sequence[Write]) -> Landing:
  """Plan landing ``writes`` (one project's changeset) as they stand now.
  A member's is held to the plan (see the module docstring)."""
  held = any(write.actor_key.startswith("member:") for write in writes)
  replaced: list[str | None] = []
  kept: dict[str, int] = {}
  folders: set[Path] = set()
  copies: dict[int, int] = {}
  left_out: set[int] = set()
  for index, write in enumerate(writes):
    target = _target(write.root, write.path)
    source = _source(write, target)
    before = workspace_files.file_revision(source)
    replaced.append(before)
    if before is not None:
      try:
        size = os.lstat(source).st_size
      except FileNotFoundError:
        size = 0  # removed directly meanwhile: landing refuses (``ChangedMeanwhile``)
      if project_versions.keeps_file_of(size):
        kept[before] = size
      elif held and not project_versions.links_into_store(source):
        if not project_versions.room_to_copy(size):
          left_out.add(index)
          continue
        copies[index] = storage_io.on_volume(size)
    if not write.deletes:
      kept[project_versions.revision_of(write.content)] = len(write.content)
      folders.update(storage_io.missing_parent_folders(target))
  return Landing(
    tuple(writes), tuple(replaced), kept, frozenset(folders),
    held_to_plan=held, copies=copies, left_out=frozenset(left_out),
  )


class ChangedMeanwhile(RuntimeError):
  """A file changed between the caller's check and the write: only a
  process writing the folder directly (outside the source lock) can do that,
  and its edit is never written over unchecked."""


_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def _lock(project_id: str) -> threading.Lock:
  with _locks_guard:
    return _locks.setdefault(str(project_id), threading.Lock())


T = TypeVar("T")


def consistent(project_id: str, read: Callable[[], T]) -> T:
  """Run ``read`` (which reads several of a project's files) so it sees no
  changeset in part."""
  with _lock(project_id):
    return read()


def land_many(landing: Landing, txn_id: str | None = None, *, builds: bool = True) -> list[Landed | None]:
  """One planned changeset of writes (and removals and moves) to one
  project's files (see the module docstring). All writes share one project
  and root. Returns what each write landed as, in order; None for one left
  out because there is no room to keep the large file it replaces or
  removes: decided here, or, held to the plan, by the plan, when a backup
  that cannot be kept as planned raises ``NoRoomToKeep`` instead and
  nothing changes. ``builds=False``: an agent's step mid-turn, which refreshes
  screens but leaves rebuilding results to the turn's end
  (``append_project_change``)."""
  writes, replaced = list(landing.writes), list(landing.replaced)
  txn_id = txn_id or str(uuid.uuid4())
  slots: list[int] = []  # the writes that go ahead, by their place in ``writes``
  kept: list[project_versions.Kept | None] = []
  try:
    for index, (write, before) in enumerate(zip(writes, replaced)):
      if index in landing.left_out:
        continue
      source = _source(write, _target(write.root, write.path))
      # Held to the plan, a large original is copied only where the plan
      # counted the copy.
      may_copy = not landing.held_to_plan or index in landing.copies
      try:
        held = project_versions.keep_original(
          write.project_id, source, txn_id=txn_id, path=write.path, may_copy=may_copy,
        )
      except project_versions.NoRoomToKeep:
        if landing.held_to_plan:
          raise
        continue  # decided here, where the space is taken, not by an earlier estimate
      slots.append(index)
      kept.append(held)
      # The file still holds the version planned, so the room planned is the room taken.
      if (held.revision if held else None) != before:
        raise ChangedMeanwhile(f"{write.path} changed while it was being saved")
      if not write.deletes:
        project_versions.keep(write.project_id, write.content)
  except BaseException:
    _discard_originals([writes[index] for index in slots], kept)
    raise
  landed = _land_kept([writes[index] for index in slots], kept, txn_id, builds)
  result: list[Landed | None] = [None] * len(writes)
  for index, done in zip(slots, landed):
    result[index] = done
  return result


def _land_kept(writes: list[Write], kept: list[project_versions.Kept | None], txn_id: str,
               builds: bool) -> list[Landed]:
  """Steps 2 and 3 for writes whose originals are kept (``kept``, in order)."""
  if not writes:
    return []
  project_id = writes[0].project_id
  targets = [_target(write.root, write.path) for write in writes]
  sources = [_source(write, target) for write, target in zip(writes, targets)]
  replaced = [held.revision if held else None for held in kept]
  at = now_naive_utc()
  with _lock(project_id):
    written = 0
    try:
      for write, target, source, before in zip(writes, targets, sources, replaced):
        _expose(write, target, source, before)
        written += 1
      with SessionLocal() as db:
        recorded = [_record(db, write, before, txn_id, at, builds) for write, before in zip(writes, replaced)]
        db.commit()
    except BaseException:
      _put_back(writes[:written], targets, sources, kept)
      # The write that failed may have replaced its file already: its
      # original stays kept. Those never begun drop theirs.
      _discard_originals(writes[written + 1:], kept[written + 1:])
      raise
  return [_settle(write, before, at, landed) for write, before, landed in zip(writes, replaced, recorded)]


def _discard_originals(writes: list[Write], kept: list[project_versions.Kept | None]) -> None:
  for write, held in zip(writes, kept):
    if held is not None and held.original is not None:
      project_versions.discard_original(write.project_id, held.original)


def _expose(write: Write, target: Path, source: Path, before: str | None) -> None:
  """Land one write. A failure leaves the files as they were (the caller
  puts back only the writes that completed)."""
  if write.deletes:
    target.unlink(missing_ok=True)
    return
  mode = 0o755 if write.executable else 0o644
  if not write.moves_from:
    storage_io.atomic_write(target, write.content, mode=mode)
    return
  # A move: the new file stays private until its source is gone, and then
  # takes the destination only if it is still free. A file saved there
  # directly meanwhile is never written over or removed.
  staged = _stage(target, write.content, mode)
  try:
    source.unlink(missing_ok=True)
    try:
      os.link(staged, target)
    except BaseException as exc:
      # The source is gone and the destination is not ours: put the source back.
      content = project_versions.read(write.project_id, before) if before is not None else None
      try:
        if content is not None:
          storage_io.atomic_write(source, content, mode=mode)
        elif before is not None:
          log.warning("could not put back %s in %s: its old version is not kept", write.moves_from, write.project_id)
      except OSError:
        log.exception("could not put back %s in %s", write.moves_from, write.project_id)
      if isinstance(exc, FileExistsError):
        raise ChangedMeanwhile(f"{write.path} was created while {write.moves_from} was being moved there") from exc
      raise
  finally:
    staged.unlink(missing_ok=True)


def _stage(target: Path, content: bytes, mode: int) -> Path:
  """``content`` in a private file beside ``target``, written through."""
  storage_io.make_parent_folders(target)
  fd, name = tempfile.mkstemp(dir=target.parent, prefix=".move-", suffix=".tmp")
  staged = Path(name)
  try:
    with os.fdopen(fd, "wb") as f:
      f.write(content)
      f.flush()
      os.fsync(f.fileno())
    os.chmod(staged, mode)
  except BaseException:
    staged.unlink(missing_ok=True)
    raise
  return staged


def _put_back(writes: list[Write], targets: list[Path], sources: list[Path],
              kept: list[project_versions.Kept | None]) -> None:
  """A changeset failed part way: every file it wrote gets its kept
  version back (and a moved file its old path); a large file its own
  original, exactly."""
  for write, target, source, held in zip(writes, targets, sources, kept):
    try:
      if write.moves_from or held is None:
        target.unlink(missing_ok=True)
      if held is not None and held.original is not None:
        project_versions.restore_original(write.project_id, held.original, source)
      elif held is not None:
        content = project_versions.read(write.project_id, held.revision)
        if content is None:
          log.warning("could not put back %s in %s: its old version is not kept", write.path, write.project_id)
          continue
        storage_io.atomic_write(source, content, mode=0o755 if write.executable else 0o644)
    except OSError:
      log.exception("could not put back %s in %s", write.path, write.project_id)


def _record(db, write: Write, before: str | None, txn_id: str, at: datetime, builds: bool) -> Landed:
  """The change row(s), any clash, and any settled note for one write (the
  caller commits)."""
  from app import edit_clashes
  from app.project_activity import append_project_change

  new_revision = None if write.deletes else project_versions.revision_of(write.content)
  change = move_change = None
  if write.moves_from:
    # The move first (the file keeps its history), then its new content.
    change = move_change = append_project_change(
      db, project_id=write.project_id, kind="path_moved", path=write.path, prior_path=write.moves_from,
      revision=before, txn_id=txn_id, actor_key=write.actor_key, display_name=write.display_name,
      builds=builds, with_member_edits=write.with_member_edits,
    )
  if not write.moves_from or new_revision != before:
    change = append_project_change(
      db, project_id=write.project_id, kind="path_deleted" if write.deletes else "file_saved", path=write.path,
      revision=new_revision, base_revision=before, opened_revision=write.opened_revision, txn_id=txn_id,
      actor_key=write.actor_key, display_name=write.display_name, builds=builds,
      with_member_edits=write.with_member_edits,
    )
  clash_id = None
  if write.clash is not None:
    edits = _clash_edits(write, before, at)
    if edits is not None and edits[0].actor != edits[1].actor:
      row = edit_clashes.clash_row(
        project_id=write.project_id, path=write.path, base_revision=write.clash.base_revision,
        older=edits[0], newer=edits[1], txn_id=txn_id,
      )
      db.add(row)
      db.flush()
      clash_id = row.id
  if write.restores_clash_id:
    note = db.get(models.ProjectEditClash, write.restores_clash_id)
    if note is not None and note.state == edit_clashes.REPLACED:
      note.state, note.resolved_at = edit_clashes.RESTORED, now_naive_utc()
  project = db.get(models.Project, write.project_id)
  if project is not None:
    project.updated_at = now_naive_utc()
  db.flush()
  return Landed(change.id, clash_id, new_revision, before,
                move_change.id if move_change is not None and move_change is not change else None)


def _settle(write: Write, before: str | None, at: datetime, landed: Landed) -> Landed:
  """Step 3: an already decided note tells the person whose edit it
  replaced. (Both edits of any clash are kept in ``project_versions``; none
  is committed for anyone.)"""
  from app import edit_clashes
  if not landed.clash_id:
    return landed
  try:
    with SessionLocal() as db:
      clash = db.get(models.ProjectEditClash, landed.clash_id)
      if clash is not None and clash.state == edit_clashes.REPLACED:
        edit_clashes.tell_replaced_person(db, clash)
  except Exception:
    log.exception("could not finish the clash of %s in %s", write.path, write.project_id)
  return landed


def _clash_edits(write: Write, before: str | None, at: datetime):
  """(older, newer) ``edit_clashes.Edit`` for a write's clash, from the kept
  versions; None when the replaced version is not held."""
  from app import edit_clashes
  older_content = project_versions.read(write.project_id, before)
  newer_content = b"" if write.deletes else write.content
  if older_content is None:
    return None
  actor, by, older_at = write.clash.older
  return (
    edit_clashes.Edit(actor, by, older_at, older_content),
    edit_clashes.Edit(edit_clashes.person_actor(write.actor_key), write.display_name, at, newer_content),
  )
