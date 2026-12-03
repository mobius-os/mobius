"""Direct writes to a shared project's folder reach everyone working on it.

People and agents change a shared project through its write path: the file
routes, an agent publishing from its own copy (``agent_workspaces``), a live
copy's sync. Whatever else writes the folder directly is the owner's own
terminal, editor or script. ``supervise_shared_projects`` follows the folder
of every project somebody else works on (it has members, or it is this
Möbius's live copy of a shared project): once a burst of file events has been
quiet for ``QUIET_MS`` it rescans and records each file that changed as the
owner's direct edit, keeping its version. Open views and live copies follow
the change log, so the edits reach them well under a second after they are
written instead of at the next full sweep. Where file events are unavailable
it falls back to rescanning every ``SCAN_S``, recording a change once it
looked the same on two scans in a row (a file being written settles first).

A scan and its record happen under the project's source lock. Every other
writer writes and records its change under that same lock, so a scan never
mistakes their edits for direct ones: by the time it runs they are in the
change log, and only revisions the log does not hold are recorded.

This is detection, not enforcement. A direct write that replaced the lines of
someone else's accepted edit is recorded as a clash (the person is told and
every version stays kept), but it is not prevented.

Cheap and bounded: one watch per shared project, of the files a live copy
carries (``project_scan.scan``), hashing only files whose size or
modification time changed. Projects nobody else works on are never watched.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path

from app import edit_clashes, fs_locks, line_merge, models, project_scan, project_versions, settled
from app.database import SessionLocal

log = logging.getLogger(__name__)

SCAN_S = 2.0
# A burst of file events is scanned once it has been quiet this long; a burst
# that keeps going is scanned at least every BURST_MAX_MS.
QUIET_MS = 100
BURST_MAX_MS = 1000
# How often the event watcher checks that it should stop.
WATCH_STOP_CHECK_MS = 300
MAX_CHANGES_PER_SCAN = 200
SHARED_PROJECTS_CHECK_S = 60.0
# The owner's .gitignore is not applied: collaborators' views and copies
# filter by their own rules.
_NO_IGNORES = project_scan.IgnoreRules()

DIRECT_ACTOR = "owner"
DIRECT_NAME = "Owner (direct edit)"


@dataclass
class _Watch:
  project_id: str
  root: Path
  live_copy: bool
  cache: project_scan.RevisionCache = field(default_factory=project_scan.RevisionCache)
  # The project's files as last accounted for, and changes seen once.
  known: dict[str, str] = field(default_factory=dict)
  seen: dict[str, str | None] = field(default_factory=dict)
  task: asyncio.Task | None = None


_watches: dict[str, _Watch] = {}


def _scan(watch: _Watch) -> dict[str, str] | None:
  result = project_scan.scan(watch.root, _NO_IGNORES, watch.cache)
  return result.files if result.complete else None


def _latest(db, project_id: str, path: str) -> models.ProjectChange | None:
  return db.query(models.ProjectChange).filter(
    models.ProjectChange.project_id == project_id, models.ProjectChange.path == path,
  ).order_by(models.ProjectChange.id.desc()).first()


def _agreed_versions(project_id: str) -> dict[str, str]:
  from app import live_copy_sync
  return live_copy_sync._bases(project_id)


def _record(
  watch: _Watch, changes: dict[str, str | None], prior: dict[str, str | None],
) -> list[int]:
  """Record the direct edits the change log does not already hold, keeping
  each version, and any edit of someone else's they replaced; returns the
  recorded change ids. The caller holds the project's source lock."""
  from app.project_activity import append_project_change
  clashes: list[dict] = []
  # On a live copy the sync writes what it pulls, then records the version
  # both sides agreed on at once and the pulled change at the end of its
  # pass: a file at its agreed version (or gone with none) is the sync's.
  agreed = _agreed_versions(watch.project_id) if watch.live_copy else None
  with SessionLocal() as db:
    rows = []
    for path, revision in sorted(changes.items()):
      if agreed is not None and agreed.get(path) == revision:
        continue
      previous = _latest(db, watch.project_id, path)
      if previous is not None and (
        (revision is None and previous.kind == "path_deleted")
        or (revision is not None and previous.revision == revision)
      ):
        continue  # a write path already recorded it
      if revision is not None:
        # What the file holds now is the truth; keep exactly that.
        revision = project_versions.keep_file(watch.project_id, watch.root / path)
        if revision is None:
          continue  # gone again already: the next scan records that
      row = append_project_change(
        db, project_id=watch.project_id,
        kind="path_deleted" if revision is None else "file_saved", path=path,
        revision=revision, base_revision=prior.get(path),
        actor_key=DIRECT_ACTOR, display_name=DIRECT_NAME,
      )
      rows.append(row)
      clash = _replaced_edit(db, watch, path, previous, revision) if revision is not None else None
      if clash is not None and watch.live_copy:
        # On a live copy the replaced edit is someone's on the shared
        # project, which records clashes: the upload says what this write
        # was based on (``live_copy_sync._local_edit_origin``).
        row.opened_revision = previous.base_revision
      elif clash is not None:
        clashes.append(clash)
    db.commit()
    ids = [row.id for row in rows]
  for clash in clashes:
    edit_clashes.record_clash(**clash)
  return ids


def _replaced_edit(
  db, watch: _Watch, path: str, previous: models.ProjectChange | None, written_revision: str,
) -> dict | None:
  """``record_clash`` arguments when a direct write dropped lines of the edit
  someone else saved before it, else None.

  The write is checked against what that edit changed (from the version it
  replaced to the version it saved): when combining the two line by line
  does not give the written file, the write went over the edit, typically
  from a read made before it landed. The written file stays as the newer
  edit. Undecidable cases record nothing; every version involved stays kept."""
  if previous is None or previous.kind != "file_saved" or not previous.revision:
    return None
  if previous.revision == written_revision:
    return None
  older_actor, older_by, older_at = edit_clashes.replaced_person(watch.project_id, path, previous.revision)
  if older_actor == DIRECT_ACTOR:
    return None  # the owner's own edit (her agents act for her)
  versions = [
    project_versions.read(watch.project_id, revision)
    for revision in (previous.base_revision, previous.revision, written_revision)
  ]
  if any(version is None for version in versions):
    return None
  base, replaced, written = versions
  from app.live_copy_sync import CLASH_MAX_BYTES
  if max(len(base), len(replaced), len(written)) > CLASH_MAX_BYTES:
    return None
  if _keeps_edit(base, replaced, written):
    return None
  actor, by, at = edit_clashes.last_edit(db, watch.project_id, path, None)
  return {
    "project_id": watch.project_id, "root": watch.root, "path": path, "base": base,
    "older": edit_clashes.Edit(older_actor, older_by, older_at, replaced),
    "newer": edit_clashes.Edit(actor, by, at, written),
  }


def _keeps_edit(base: bytes, edited: bytes, written: bytes) -> bool:
  """Whether a write keeps the edit that took ``base`` to ``edited``: it
  combines with the edit as written, or (when it was made on top of the edit
  and changed a line beside it, which a line merge reads as the same lines)
  every line the edit wrote is still there."""
  if line_merge.merge_lines(base, edited, written) == written:
    return True
  if not (line_merge.is_text(edited) and line_merge.is_text(written)):
    return False
  b, e, w = (text.splitlines(keepends=True) for text in (base, edited, written))
  added = {
    line for tag, _i1, _i2, j1, j2 in SequenceMatcher(None, b, e, autojunk=False).get_opcodes()
    if tag in ("replace", "insert") for line in range(j1, j2)
  }
  kept = {
    line for tag, i1, i2, _j1, _j2 in SequenceMatcher(None, e, w, autojunk=False).get_opcodes()
    if tag == "equal" for line in range(i1, i2)
  }
  return bool(added) and added <= kept


async def scan_once(watch: _Watch, *, quiet: bool = False) -> int:
  """Record the settled direct edits since the last scan; returns how many.

  ``quiet`` means the files just went quiet after a burst of file events, so
  every change found is settled; otherwise a change must look the same on two
  scans in a row."""
  async with fs_locks.source_dir_lock(str(watch.root)):
    files = await settled.run_settled(_scan, watch)
    if files is None:
      return 0  # a partial scan never implies a deletion
    current: dict[str, str | None] = {
      path: revision for path, revision in files.items() if watch.known.get(path) != revision
    }
    current.update({path: None for path in watch.known if path not in files})
    ready = current if quiet else {
      path: revision for path, revision in current.items() if watch.seen.get(path, "") == revision
    }
    watch.seen = {path: revision for path, revision in current.items() if path not in ready}
    if not ready:
      return 0
    batch = dict(sorted(ready.items())[:MAX_CHANGES_PER_SCAN])
    prior = {path: watch.known.get(path) for path in batch}
    for path, revision in batch.items():
      if revision is None:
        watch.known.pop(path, None)
      else:
        watch.known[path] = revision
    ids = await settled.run_settled(_record, watch, batch, prior)
  if ids and watch.live_copy:
    from app import live_copy_sync
    live_copy_sync.nudge(watch.project_id)
  return len(ids)


async def _scan_logged(watch: _Watch, *, quiet: bool) -> None:
  try:
    await scan_once(watch, quiet=quiet)
  except asyncio.CancelledError:
    raise
  except Exception:
    log.exception("could not scan project %s for direct edits", watch.project_id)


async def _follow_file_events(watch: _Watch) -> None:
  """Scan after each quiet burst of file events in the project folder.

  The folder is only watched once the first wait begins; its first empty
  wait triggers one scan, so an edit made before the watch was in place is
  not missed."""
  import watchfiles
  stop = asyncio.Event()
  caught_up = False
  try:
    async for events in watchfiles.awatch(
      watch.root, stop_event=stop, debounce=BURST_MAX_MS, step=QUIET_MS,
      rust_timeout=WATCH_STOP_CHECK_MS, yield_on_timeout=True,
    ):
      if events or not caught_up:
        caught_up = True
        await _scan_logged(watch, quiet=True)
  finally:
    stop.set()


async def _keep_scanning(watch: _Watch) -> None:
  try:
    await _follow_file_events(watch)
    return
  except asyncio.CancelledError:
    raise
  except Exception:
    log.warning("no file events for project %s; rescanning every %ss instead",
                watch.project_id, SCAN_S, exc_info=True)
  while True:
    await asyncio.sleep(SCAN_S)
    await _scan_logged(watch, quiet=False)


async def watch_project(project_id: str, root: Path, is_copy: bool) -> _Watch:
  """Start following one shared project's folder."""
  watch = _watches[project_id] = _Watch(project_id, root, is_copy)
  watch.known = dict(await asyncio.to_thread(_scan, watch) or {})
  watch.task = asyncio.get_running_loop().create_task(
    _keep_scanning(watch), name=f"project-direct-edits-{project_id}",
  )
  return watch


async def unwatch_project(project_id: str) -> None:
  watch = _watches.pop(project_id, None)
  if watch is not None and watch.task is not None:
    watch.task.cancel()
    await asyncio.gather(watch.task, return_exceptions=True)


def _shared_projects() -> dict[str, tuple[Path, bool]]:
  """Every live project somebody else works on: id -> (root, is a live copy)."""
  from app.routes.projects import _project_root
  with SessionLocal() as db:
    member_ids = {pid for (pid,) in db.query(models.ProjectMember.project_id).filter(
      models.ProjectMember.revoked_at.is_(None),
    ).distinct()}
    copy_ids = {pid for (pid,) in db.query(models.ProjectLiveCopy.project_id)}
    found = {}
    for project in db.query(models.Project).filter(
      models.Project.id.in_(member_ids | copy_ids), models.Project.deleted_at.is_(None),
    ):
      try:
        found[str(project.id)] = (_project_root(project), str(project.id) in copy_ids)
      except Exception:
        # A project whose folder is unusable has nothing to watch; checked
        # again every SHARED_PROJECTS_CHECK_S, so it is not logged each time.
        log.debug("project %s has no usable folder", project.id, exc_info=True)
    return found


async def supervise_shared_projects() -> None:
  """Watch the folder of every shared project for as long as it is shared."""
  while True:
    try:
      wanted = await asyncio.to_thread(_shared_projects)
      for project_id, (root, is_copy) in wanted.items():
        if project_id not in _watches:
          await watch_project(project_id, root, is_copy)
      for project_id in [project_id for project_id in _watches if project_id not in wanted]:
        await unwatch_project(project_id)
    except asyncio.CancelledError:
      raise
    except Exception:
      log.exception("could not follow shared projects")
    await asyncio.sleep(SHARED_PROJECTS_CHECK_S)
