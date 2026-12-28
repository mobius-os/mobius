"""Land a set of project file writes as one change: kept, written, recorded.

A write that lands as the newer edit of a clash (or brings a replaced edit
back) changes a file *and* records a change row, a clash, and the clash's
history. ``land_many`` does it in this order, under the caller's source lock:

1. Keep every version involved (``project_versions``): the one each file
   holds now (whole, when it is too large for a version: ``keep_original``),
   the one written, and a clash's base. Each write names the version its
   caller decided on (``Write.replaces``); the file must still be exactly
   that, or nothing lands (``ChangedMeanwhile``). A write whose large
   original there is no room to keep is left out of the changeset (its slot
   in the result is None); the rest goes on. Nothing has changed yet; a
   failure here changes nothing.
2. Write every file atomically (or remove or move it), then record every
   change row and clash in one database commit. A file removed (deleted, or
   a move's old path) is taken into the attempt (``project_versions.Attempt``:
   a private folder on the file's own volume, outside the project, made
   before anything moves), and only removed when what was taken is
   the regular file of the version decided on; anything else (an edit
   since, a folder or a link put there) goes back untouched and nothing
   lands (``ChangedMeanwhile``). A move's new file never takes a name a file
   was saved to directly meanwhile (``DestinationTaken``). Before anything
   changes, the attempt makes
   sure it could take back whatever it writes or removes
   (``Attempt.prepare``); where it could not, nothing lands. If a write or
   the commit fails, every
   mutation that landed is undone, newest first, and nothing is put back
   over something that took its place meanwhile; a large file goes back as
   its own original, and the originals of files that are as they were are
   dropped. When an original cannot go back so, the changeset fails as
   ``RollbackIncomplete``: that original stays kept (in the store, among the
   large originals, or in the attempt).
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
import stat
import threading
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, TypeVar

from sqlalchemy import text
from sqlalchemy.orm import Session

from app import models, project_names, project_versions, storage_io, workspace_files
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
  # The version the caller decided on at the path this write replaces or
  # removes (``moves_from`` for a move): the revision of the regular file
  # there, or None when there was none.
  replaces: str | None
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
  # Everyone whose edits it holds, beside ``actor_key`` (``Change``).
  author_keys: tuple[str, ...] = ()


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
  # Held to the plan, by the write's place in ``writes``: every large
  # original kept, with the bytes the store then holds for it; those kept as
  # copies, which put those bytes on the volume anew (the rest are links);
  # and the writes left out because there is no room for their copy.
  originals: dict[int, int] = field(default_factory=dict)
  copies: dict[int, int] = field(default_factory=dict)
  left_out: frozenset[int] = frozenset()

  def made(self) -> tuple[Write, ...]:
    """The writes landing makes, as planned."""
    return tuple(write for index, write in enumerate(self.writes) if index not in self.left_out)

  def volume_bytes(self) -> int:
    """At most what landing puts on the volume before it frees anything:
    the versions it keeps, the large originals it copies and the folder of
    each one kept, every file it writes in whole (a replaced file is freed
    only once the new one is in place), and the folders it makes."""
    if not self.writes:
      return 0
    return (
      project_versions.keeping_bytes(self.writes[0].project_id, self.kept)
      + sum(self.copies.values())
      + project_versions.original_folders_bytes(self.writes[0].project_id, len(self.originals))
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
  originals: dict[int, int] = {}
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
      elif held:
        if not project_versions.links_into_store(source):
          if not project_versions.room_to_copy(size):
            left_out.add(index)
            continue
          copies[index] = storage_io.on_volume(size)
        originals[index] = storage_io.on_volume(size)
    if not write.deletes:
      kept[project_versions.revision_of(write.content)] = len(write.content)
      folders.update(storage_io.missing_parent_folders(target))
  return Landing(
    tuple(writes), tuple(replaced), kept, frozenset(folders),
    held_to_plan=held, originals=originals, copies=copies, left_out=frozenset(left_out),
  )


class ChangedMeanwhile(RuntimeError):
  """A file changed between the caller's check and the write: only a
  process writing the folder directly (outside the source lock) can do that,
  and its edit is never written over unchecked."""


class DestinationTaken(ChangedMeanwhile):
  """A move's new path was taken directly after the caller checked it was
  free: nothing of the changeset landed, and the file saved there stays."""

  def __init__(self, path: str):
    super().__init__(f"{path} was created while a file was being moved there")
    self.path = path


class RollbackIncomplete(RuntimeError):
  """A changeset failed and could not be wholly undone: a file it had to put
  back did not go back. ``paths`` names every such file; ``taken_over`` those
  whose place something new took meanwhile (it stays), the rest could not be
  put back at all (no room, say). ``cause`` is why the changeset failed in
  the first place (a full disk still answers as one). Never started again:
  a retry would meet the paths as they are now and land over what is
  missing. Each original not put back stays kept: in the version store,
  among the large originals, or in the attempt's private folder outside the
  project (swept ``project_versions.UNREFERENCED_GRACE_S`` after the attempt
  began)."""

  def __init__(self, paths: list[str], *, taken_over: list[str] | None = None,
               cause: BaseException | None = None):
    super().__init__(f"could not put back {', '.join(paths)}")
    self.paths = paths
    self.taken_over = list(paths if taken_over is None else taken_over)
    self.cause = cause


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


def land_many(
  landing: Landing, txn_id: str | None = None, *, builds: bool = True, check_names: bool = False,
  recheck: Callable[[Session], None] | None = None,
) -> list[Landed | None]:
  """One planned changeset of writes (and removals and moves) to one
  project's files (see the module docstring). All writes share one project
  and root. Returns what each write landed as, in order; None for one left
  out because there is no room to keep the large file it replaces or
  removes: decided here, or, held to the plan, by the plan, when a backup
  that cannot be kept as planned raises ``NoRoomToKeep`` instead and
  nothing changes. ``builds=False``: an agent's step mid-turn, which refreshes
  screens but leaves rebuilding results to the turn's end
  (``append_project_change``). ``check_names``: the new names must be ones a
  project may be given (``project_names``), judged by the writes that go
  ahead: a removal left out frees no name. ``recheck`` raises when the writes
  may no longer land. It is asked just before the first, and no other database
  write comes between it and the changeset's commit."""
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
          write.project_id, source, planned=before, txn_id=txn_id, path=write.path, may_copy=may_copy,
        )
      except project_versions.NoRoomToKeep:
        if landing.held_to_plan:
          raise
        continue  # decided here, where the space is taken, not by an earlier estimate
      slots.append(index)
      kept.append(held)
      # The file still holds the version its caller decided on, which is the
      # version planned, so the room planned is the room taken.
      if (held.revision if held else None) != write.replaces or write.replaces != before:
        raise ChangedMeanwhile(f"{write.path} changed while it was being saved")
      if not write.deletes:
        project_versions.keep(write.project_id, write.content)
    if check_names:
      _require_new_names([writes[index] for index in slots])
  except BaseException:
    _discard_originals([writes[index] for index in slots], kept)
    raise
  landed = _land_kept([writes[index] for index in slots], kept, txn_id, builds, recheck)
  result: list[Landed | None] = [None] * len(writes)
  for index, done in zip(slots, landed):
    result[index] = done
  return result


def _require_new_names(writes: list[Write]) -> None:
  if writes:
    project_names.require_new_names(
      writes[0].root, [(write.path, write.moves_from) for write in writes if not write.deletes],
      frees=[write.moves_from or write.path for write in writes if _takes_away(write)],
    )


def _land_kept(writes: list[Write], kept: list[project_versions.Kept | None], txn_id: str,
               builds: bool, recheck: Callable[[Session], None] | None) -> list[Landed]:
  """Steps 2 and 3 for writes whose originals are kept (``kept``, in order)."""
  if not writes:
    return []
  project_id = writes[0].project_id
  targets = [_target(write.root, write.path) for write in writes]
  sources = [_source(write, target) for write, target in zip(writes, targets)]
  modes = [_mode(source) for source in sources]
  originals = [held.original if held else None for held in kept]
  # This attempt's own folder: a retry of the same request is another
  # attempt, and never discards what this one holds.
  attempt = project_versions.Attempt(project_id, writes[0].root)
  landed: list[_Mutation] = []
  at = now_naive_utc()
  with _lock(project_id), SessionLocal() as db:
    # Every path this changeset writes or takes from can be taken back
    # (``Attempt.prepare``), or it changes nothing.
    try:
      for write, target, source in zip(writes, targets, sources):
        if _takes_away(write):
          attempt.prepare(source)
        if not write.deletes:
          attempt.prepare(target)
    except BaseException:
      attempt.discard()
      _discard_originals(writes, kept)  # still linked to files nothing changed
      raise
    try:
      if recheck is not None:
        db.execute(text("BEGIN IMMEDIATE"))
        recheck(db)
      for index, (write, target, source) in enumerate(zip(writes, targets, sources)):
        if _takes_away(write):
          # A direct write takes no lock: what is removed is exactly what
          # was taken here, checked after taking it.
          taken = attempt.take(source)
          if taken is not None:
            landed.append(_Mutation(index, taken=taken))
          if (taken is None and write.moves_from) or (
              taken is not None and workspace_files.file_revision(taken) != write.replaces):
            raise ChangedMeanwhile(f"{write.path} changed while it was being {'deleted' if write.deletes else 'moved'}")
        if not write.deletes:
          mode = 0o755 if write.executable else 0o644
          if write.moves_from:
            written = _publish_new(write, target, mode, attempt)
          else:
            written = storage_io.atomic_write(target, write.content, mode=mode)
          landed.append(_Mutation(index, published=(written.st_dev, written.st_ino)))
      recorded = [_record(db, write, write.replaces, txn_id, at, builds) for write in writes]
      db.commit()
    except BaseException as failure:
      stranded = _undo(landed, writes, targets, sources, modes, originals, attempt)
      # A large original of a file that is as it was would stay linked to
      # it; one that could not go back is all that is left of its file.
      _discard_originals(
        [write for index, write in enumerate(writes) if index not in stranded],
        [held for index, held in enumerate(kept) if index not in stranded],
      )
      if stranded:
        log.error("a failed changeset in %s could not put back %s; what it holds stays in %s",
                  project_id, ", ".join(path for path, _ in stranded.values()), attempt.where())
        if not isinstance(failure, Exception):
          raise  # cancelled or exiting: what could not go back stays kept
        # The rollback's outcome, apart from why the changeset failed: an
        # undo that left any file out is never retried as if it were whole.
        raise RollbackIncomplete(
          [path for path, _ in stranded.values()],
          taken_over=[path for path, by_later_edit in stranded.values() if by_later_edit],
          cause=failure,
        ) from failure
      attempt.discard()
      raise
  attempt.discard()
  return [_settle(write, write.replaces, at, row) for write, row in zip(writes, recorded)]


@dataclass(frozen=True)
class _Mutation:
  """One change a landing attempt made to the project's folder: what it
  took from the write's source path (``taken``, now in the attempt's
  folder), or else the file it wrote at the write's path (``published``:
  that file's device and inode)."""
  index: int
  taken: Path | None = None
  published: tuple[int, int] | None = None


def _publish_new(write: Write, target: Path, mode: int, attempt: project_versions.Attempt) -> os.stat_result:
  """Put a move's new file at ``target`` in one step that never replaces
  anything (``DestinationTaken``). It waits in the attempt's folder until
  then, so the project never shows it under another name."""
  storage_io.make_parent_folders(target)
  made = attempt.write(write.content, mode, target)
  written = os.lstat(made)
  if not attempt.put_back(made, target):
    raise DestinationTaken(write.path)
  return written


def _takes_away(write: Write) -> bool:
  """Whether the write removes the file at its source path (a delete, or a
  move's old path), rather than writing over it."""
  return write.deletes or write.moves_from is not None


def _mode(source: Path) -> int:
  """The permission bits of the regular file at ``source`` (0o644 when there is none)."""
  try:
    found = os.lstat(source)
  except OSError:
    return 0o644
  return stat.S_IMODE(found.st_mode) if stat.S_ISREG(found.st_mode) else 0o644


def _discard_originals(writes: list[Write], kept: list[project_versions.Kept | None]) -> None:
  for write, held in zip(writes, kept):
    if held is not None and held.original is not None:
      project_versions.discard_original(write.project_id, held.original)


def _undo(
  landed: list[_Mutation], writes: list[Write], targets: list[Path], sources: list[Path], modes: list[int],
  originals: list[Path | None], attempt: project_versions.Attempt,
) -> dict[int, str]:
  """Undo what a failed attempt changed, newest first, never replacing
  anything that took a path's place meanwhile. Returns the writes (by
  their place) whose original could not be put back: its path, and
  whether that is because something took the path's place meanwhile
  (rather than the put back failing, for room say, or no copy of the
  original being left)."""
  stranded: dict[int, tuple[str, bool]] = {}
  for mutation in reversed(landed):
    write = writes[mutation.index]
    try:
      if mutation.taken is not None:
        restored = attempt.put_back(mutation.taken, sources[mutation.index])
      else:
        restored = _unwrite(
          write, targets[mutation.index], modes[mutation.index], originals[mutation.index], mutation.published,
          attempt,
        )
    except OSError:
      log.exception("could not put back %s in %s", write.path, write.project_id)
      restored = None
    if not restored:
      path = write.moves_from if mutation.taken is not None and write.moves_from else write.path
      stranded[mutation.index] = (path, restored is False)
  return stranded


def _unwrite(
  write: Write, target: Path, mode: int, original: Path | None, published: tuple[int, int] | None,
  attempt: project_versions.Attempt,
) -> bool:
  """Take back the file a failed attempt published at ``target`` (that very
  file, by device and inode, never another with the same bytes, and still
  holding the bytes it wrote, never one edited in place since) and put back
  what it replaced. Anything else there now (a direct edit since) goes
  back and stands. True only when the path is as it was before the attempt:
  its original back, or none to put back. False when something else holds
  the path, so the original cannot go back over it; None when no copy of
  the original is left. The original is made ready before the published
  file is touched, so when it cannot be (none left, or no room for it:
  ``OSError``) the published file stays where it is rather than leaving
  the path empty. An original not put back stays kept, in the store or
  among the large originals (``original``, which goes back itself), and the
  caller keeps it."""
  replaced = None if write.moves_from else write.replaces
  if replaced is not None and original is None:
    content = project_versions.read(write.project_id, replaced)
    if content is None:
      return None
    original = attempt.write(content, mode, target)
  here = attempt.take(target)
  if here is not None:
    found = os.lstat(here)
    if (found.st_dev, found.st_ino) != published or not stat.S_ISREG(found.st_mode) or (
        workspace_files.file_revision(here) != project_versions.revision_of(write.content)):
      # A later edit (a file put in its place, or this one written in
      # place): it stands, and the original cannot go back over it.
      back = attempt.put_back(here, target)
      return back and (write.moves_from is not None or write.replaces is None)
    attempt.drop(here)  # the file this attempt published: kept as a version
  if replaced is None:
    return True
  return attempt.put_back(original, target)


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
      builds=builds, author_keys=write.author_keys,
    )
  if not write.moves_from or new_revision != before:
    change = append_project_change(
      db, project_id=write.project_id, kind="path_deleted" if write.deletes else "file_saved", path=write.path,
      revision=new_revision, base_revision=before, opened_revision=write.opened_revision, txn_id=txn_id,
      actor_key=write.actor_key, display_name=write.display_name, builds=builds,
      author_keys=write.author_keys,
    )
  clash_id = None
  if write.clash is not None:
    edits = _clash_edits(db, write, before, at)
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


def _clash_edits(db, write: Write, before: str | None, at: datetime):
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
    edit_clashes.Edit(
      edit_clashes.person_actor(write.actor_key),
      edit_clashes.shown_name(db, write.actor_key, write.display_name), at, newer_content,
    ),
  )
