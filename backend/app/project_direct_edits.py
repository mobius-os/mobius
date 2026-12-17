"""Direct writes to a shared project's folder reach everyone working on it.

People and agents change a shared project through its write path: the file
routes, an agent publishing from its own copy (``agent_workspaces``).
Whatever else writes the folder directly is the owner's own terminal, editor
or script. ``supervise_shared_projects`` follows the folder of every project
somebody else works on (it has members): once a burst of file events has been
quiet for ``QUIET_MS`` it rescans and records each file that changed as the
owner's direct edit, keeping its version. Open views follow the change log,
so the edits reach them well under a second after they are written instead
of at the next full sweep. Where file events are unavailable it falls back
to rescanning every ``SCAN_S``, recording a change once it looked the same
on two scans in a row (a file being written settles first).

In a project nobody else works on, the owner's agent writes the folder
itself. While one of its runs is under way the same scan follows the folder
after each tool step and credits what it finds to that run
(``owner_agent_run``, at the end of this module).

A scan and its record happen under the project's source lock. Every other
writer writes and records its change under that same lock, so a scan never
mistakes their edits for direct ones: by the time it runs they are in the
change log, and only changes the log does not account for are recorded. A
move or a folder delete is recorded once, under the path it names, so the
log accounts for a path that is gone when its latest change moved it (or a
folder holding it) away or deleted a folder holding it, and for a file that
appeared when it was moved there with the content it had before.

What counts as the project's files is ``project_scan``'s rule, read afresh
each scan, the project's ``.gitignore`` included: a file that is ignored (or
grows past the size limit) simply stops being followed, and nothing it does
is recorded. Only a file the scan observed gone (``Scan.gone``) is recorded
as deleted: a missing or unreadable folder, or a file the scan could not
read, is unknown, never deleted. A partial scan (over the tracked-file cap)
records nothing, and says so once in the log.

The watch's memory of the files (``known``) moves on only for changes that
were recorded (or that the log already held), after they are committed, so
a failed record is retried rather than lost. A burst over
``MAX_CHANGES_PER_SCAN`` is recorded in successive scans straight away.

This is detection, not enforcement. A direct write that replaced the lines of
someone else's accepted edit is recorded as a clash (the person is told and
every version stays kept), but it is not prevented.

Cheap and bounded: one watch per shared project, of the project's files
(``project_scan.scan``), hashing only files whose size or modification time
changed. A project nobody else works on is scanned only while its owner's
agent runs there, and never on file events.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path

from sqlalchemy import func

from app import (
  edit_clashes, fs_locks, line_merge, models, project_git, project_history, project_scan, project_versions, settled,
)
from app.database import SessionLocal
from app.project_files import MOVED_OR_DELETED as _MOVED_OR_DELETED
from app.timeutil import now_naive_utc

log = logging.getLogger(__name__)

SCAN_S = 2.0
# A burst of file events is scanned once it has been quiet this long; a burst
# that keeps going is scanned at least every BURST_MAX_MS.
QUIET_MS = 100
BURST_MAX_MS = 1000
# How often the event watcher checks that it should stop.
WATCH_STOP_CHECK_MS = 300
MAX_CHANGES_PER_SCAN = 200
# A direct write is checked for a clash only when every version involved is
# at most this large; each one is kept as a file version.
CLASH_MAX_BYTES = 256 * 1024
SHARED_PROJECTS_CHECK_S = 60.0
# After a failed scan, how long the event watcher waits before trying again.
RETRY_S = SCAN_S

DIRECT_ACTOR = "owner"
DIRECT_NAME = "Owner (direct edit)"


@dataclass(frozen=True)
class _Author:
  """Who the edits a scan finds are credited to, and how they are recorded."""
  actor_key: str
  display_name: str
  origin: project_history.Origin = project_history.Origin()
  # False for an agent's step mid-run: it refreshes screens, and results
  # rebuild once the run ends (``append_project_change``).
  builds: bool = True


_DIRECT = _Author(DIRECT_ACTOR, DIRECT_NAME)


@dataclass
class _Watch:
  project_id: str
  root: Path
  cache: project_scan.RevisionCache = field(default_factory=project_scan.RevisionCache)
  # The project's files as last accounted for, and changes seen once.
  known: dict[str, str] = field(default_factory=dict)
  seen: dict[str, str | None] = field(default_factory=dict)
  # Changes found but not yet accounted for (a burst cut at the cap, or a
  # record that failed): scanned again without waiting for a file event.
  behind: bool = False
  retry_at: float = 0.0
  # Whether the last scan accounted for anything, so catching up stops
  # when a pass makes no progress.
  progressed: bool = False
  # Whether the last scan was partial, so that is logged once, not each scan.
  partial: bool = False
  # Whether ``known`` holds a usable scan yet. Until then the first usable
  # scan is the starting point: the files already there are nobody's edit.
  baseline: bool = False
  # The change log's latest row when that scan was taken. A row after it was
  # written since, so it may say more recently than ``known`` (which follows
  # the write paths only as scans account for them) what a file held.
  recorded_through: int = 0
  task: asyncio.Task | None = None
  # Followed for the owner's agent runs in a project nobody else works on
  # (``owner_agent_run``), not for a shared project: every edit is the
  # owner's (no clash to tell anyone of), and its Git is hers to read.
  solo: bool = False
  # Those runs, by chat: whom each one's edits are credited to; and whether
  # the first one's baseline is taken (or given up), for a run joining it.
  runs: dict[str, _Author] = field(default_factory=dict)
  started: asyncio.Event = field(default_factory=asyncio.Event)


_watches: dict[str, _Watch] = {}


@dataclass
class _Observed:
  """One usable scan of the project's files, and the rules it used."""
  files: dict[str, str]
  scan: project_scan.Scan
  rules: project_scan.IgnoreRules

  def gone(self, path: str) -> bool:
    """Observed deleted, not merely ignored now or too big to follow."""
    return (
      self.scan.gone(path) and path not in self.scan.oversized
      and project_scan.included(path, self.rules)
    )


def _scan(watch: _Watch) -> _Observed | None:
  """The project's files now, or None when this scan says nothing about
  deletions: the folder is missing or unreadable, or the scan is partial."""
  try:
    rules = project_scan.IgnoreRules.for_root(watch.root)
  except OSError:
    return None  # an unreadable .gitignore: which files count is unknown
  # A project nobody else works on is scanned after every tool step of its
  # agent, so its walk is bounded too: past it, the scan is partial.
  result = project_scan.scan(
    watch.root, rules, watch.cache, max_entries=project_scan.MAX_WALKED if watch.solo else None,
  )
  if "" in result.unread:
    return None  # the folder itself is missing or unreadable: nothing is known
  if not result.complete:
    if not watch.partial:
      log.warning(
        "project %s has over %s files%s; its direct edits are not recorded until it has fewer",
        watch.project_id, project_scan.MAX_TRACKED_FILES,
        f" (or {project_scan.MAX_WALKED} files and folders, ignored ones included)" if watch.solo else "",
      )
    watch.partial = True
    return None
  watch.partial = False
  return _Observed(result.files, result, rules)


def _ancestry(path: str) -> list[str]:
  """``path`` and every folder holding it: ``a/b/c`` -> ``a``, ``a/b``, ``a/b/c``."""
  parts = path.split("/")
  return ["/".join(parts[:depth]) for depth in range(1, len(parts) + 1)]


# How many moves back a file is followed before the log is taken to say nothing.
_MAX_MOVES_FOLLOWED = 64


def _recorded(db, project_id: str, path: str) -> models.ProjectChange | None:
  """The latest change row saying what ``path`` holds, following moves back
  to where the file was (moved here itself or with a folder): what the write
  paths last recorded for this file, wherever it was then. Any row that is
  not a ``file_saved`` means the log holds no content for it (it was deleted
  or moved away since), as does None."""
  before: int | None = None
  for _ in range(_MAX_MOVES_FOLLOWED):
    ancestry = _ancestry(path)
    query = db.query(models.ProjectChange).filter(
      models.ProjectChange.project_id == project_id,
      (models.ProjectChange.path == path)
      | (models.ProjectChange.path.in_(ancestry) & models.ProjectChange.kind.in_(_MOVED_OR_DELETED))
      | (models.ProjectChange.prior_path.in_(ancestry) & (models.ProjectChange.kind == "path_moved")),
    )
    if before is not None:
      query = query.filter(models.ProjectChange.id < before)
    row = query.order_by(models.ProjectChange.id.desc()).first()
    if row is None or row.kind != "path_moved" or row.path not in ancestry or not row.prior_path:
      return row
    path, before = row.prior_path + path[len(row.path):], row.id
  return None


def _last_change_id(project_id: str) -> int:
  with SessionLocal() as db:
    return db.query(func.max(models.ProjectChange.id)).filter(
      models.ProjectChange.project_id == project_id,
    ).scalar() or 0


def _held_before(watch: _Watch, path: str, previous: models.ProjectChange | None) -> str | None:
  """What ``path`` held just before the direct edit found now: as the
  last scan saw it, unless a write path changed it since the baseline (and
  maybe since that scan): then as that write left it. History's entry
  starts there, so undoing the edit never takes back someone's save that
  landed in between."""
  if previous is None or previous.id <= watch.recorded_through:
    return watch.known.get(path)
  if previous.kind == "file_saved":
    return previous.revision
  return None if previous.kind in _MOVED_OR_DELETED else watch.known.get(path)


def _accounted(db, watch: _Watch, path: str, revision: str | None) -> bool:
  """Whether the change log already holds this change to ``path`` (now at
  ``revision``, or gone when None), including a move or a folder delete
  recorded under another path."""
  ancestry = _ancestry(path)
  latest = db.query(models.ProjectChange).filter(
    models.ProjectChange.project_id == watch.project_id,
    models.ProjectChange.path.in_(ancestry) | models.ProjectChange.prior_path.in_(ancestry),
  ).order_by(models.ProjectChange.id.desc()).first()
  if latest is None:
    return False
  if revision is None:
    # Gone: deleted, a folder holding it deleted, or moved (with a folder) away.
    return (
      (latest.kind == "path_deleted" and latest.path in ancestry)
      or (latest.kind == "path_moved" and latest.prior_path in ancestry)
    )
  if latest.path == path and latest.revision == revision:
    return True
  if latest.kind == "path_moved" and latest.path in ancestry and latest.prior_path:
    # Moved here (with a folder): the content it had at its old path, as
    # this watch last saw it there or as a write path recorded it (a file
    # written there since the last scan, then moved before it).
    if watch.known.get(latest.prior_path + path[len(latest.path):]) == revision:
      return True
    recorded = _recorded(db, watch.project_id, path)
    return recorded is not None and recorded.kind == "file_saved" and recorded.revision == revision
  return False


def _record(
  watch: _Watch, changes: dict[str, str | None], author: _Author,
) -> tuple[list[int], dict[str, str | None], list[tuple[str, str]]]:
  """Record the direct edits the change log does not already account for,
  keeping each version, and any edit of someone else's they replaced.
  Returns the recorded change ids; every change now accounted for (at the
  revision it was accounted at), for the caller to remember once this
  returns; and, in a solo project, each recorded file whose version from
  before the store does not hold, with that revision. The edits of one scan
  are one change in History. The caller holds the project's source lock."""
  from app.project_activity import append_project_change
  clashes: list[dict] = []
  handled: dict[str, str | None] = {}
  unkept: list[tuple[str, str]] = []
  with SessionLocal() as db:
    rows = []
    history: list[project_history.FileChange] = []
    for path, revision in sorted(changes.items()):
      if _accounted(db, watch, path, revision):
        handled[path] = revision
        continue  # a write path already recorded it
      # The edit this write may replace, followed through any move.
      previous = _recorded(db, watch.project_id, path)
      if revision is not None:
        # What the file holds now is the truth; keep exactly that.
        revision = project_versions.keep_file(watch.project_id, watch.root / path)
        if revision is None:
          continue  # gone again already: the next scan records that
      handled[path] = revision
      row = append_project_change(
        db, project_id=watch.project_id,
        kind="path_deleted" if revision is None else "file_saved", path=path,
        revision=revision, base_revision=watch.known.get(path),
        actor_key=author.actor_key, display_name=author.display_name, builds=author.builds,
      )
      rows.append(row)
      before = _held_before(watch, path, previous)
      history.append(project_history.FileChange(path=path, before=before, after=revision, change_id=row.id))
      if watch.solo:
        if before is not None and not project_versions.holds(watch.project_id, before):
          unkept.append((path, before))
        continue
      clash = _replaced_edit(db, watch, path, previous, revision) if revision is not None else None
      if clash is not None:
        clashes.append(clash)
    project_history.record(
      db, watch.project_id, history, actor_key=author.actor_key, display_name=author.display_name,
      at=now_naive_utc(), origin=author.origin,
    )
    db.commit()
    ids = [row.id for row in rows]
  for clash in clashes:
    edit_clashes.record_clash(**clash)
  return ids, handled, unkept


def _keep_committed(watch: _Watch, versions: list[tuple[str, str]]) -> None:
  """Keep each file's version from before where the project's last commit
  holds exactly that (as it does for most files an agent edits), so undoing
  the change can put it back. Any other stays unkept: undo names it and
  leaves it as it is."""
  committed = project_git.committed_files(
    watch.root, [path for path, _revision in versions], project_versions.MAX_VERSION_BYTES,
  )
  for path, revision in versions:
    content = committed.get(path)
    if content is not None and project_versions.revision_of(content) == revision:
      project_versions.keep(watch.project_id, content)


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
  older_actor, older_by, older_at = edit_clashes.replaced_person(watch.project_id, previous.path, previous.revision)
  if older_actor == DIRECT_ACTOR:
    return None  # the owner's own edit (her agents act for her)
  versions = [
    project_versions.read(watch.project_id, revision)
    for revision in (previous.base_revision, previous.revision, written_revision)
  ]
  if any(version is None for version in versions):
    return None
  base, replaced, written = versions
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


async def scan_once(watch: _Watch, *, quiet: bool = False, author: _Author = _DIRECT) -> int:
  """Record the settled direct edits since the last scan, credited to
  ``author``; returns how many.

  ``quiet`` means the files just went quiet after a burst of file events, so
  every change found is settled; otherwise a change must look the same on two
  scans in a row."""
  watch.progressed = False
  unkept: list[tuple[str, str]] = []
  async with fs_locks.source_dir_lock(str(watch.root)):
    observed = await settled.run_settled(_scan, watch)
    if observed is None:
      watch.behind = False
      return 0  # nothing is known, so nothing is recorded (least of all a deletion)
    files = observed.files
    if not watch.baseline:
      # Under the source lock: no write lands between the scan and this.
      watch.recorded_through = await settled.run_settled(_last_change_id, watch.project_id)
      watch.known, watch.baseline = dict(files), True
      watch.behind = False
      return 0
    current: dict[str, str | None] = {
      path: revision for path, revision in files.items() if watch.known.get(path) != revision
    }
    for path in [path for path in watch.known if path not in files]:
      if observed.gone(path):
        current[path] = None
      elif not observed.scan.unknown(path):
        watch.known.pop(path, None)  # no longer a project file: followed no more
    ready = current if quiet else {
      path: revision for path, revision in current.items() if watch.seen.get(path, "") == revision
    }
    # Until accounted for, every change counts as seen: a cut or failed
    # batch is ready on the next scan.
    watch.seen = dict(current)
    if not ready:
      watch.behind = False
      return 0
    # Files present before files gone: a move cut at the cap has its new
    # paths accounted for while ``known`` still holds the old ones.
    batch = dict(sorted(ready.items(), key=lambda item: (item[1] is None, item[0]))[:MAX_CHANGES_PER_SCAN])
    watch.behind = True
    ids, handled, unkept = await settled.run_settled(_record, watch, batch, author)
    for path, revision in handled.items():
      watch.seen.pop(path, None)
      if revision is None:
        watch.known.pop(path, None)
      else:
        watch.known[path] = revision
    watch.progressed = bool(handled)
    watch.behind = len(ready) > len(handled)
  if ids:
    # The owner's open views follow these broadcasts.
    from app.routes.projects import _publish_change_rows
    with SessionLocal() as db:
      _publish_change_rows(db, watch.project_id, ids)
  if unkept:
    # Off the source lock: Git is read once the edits are recorded.
    await settled.run_settled(_keep_committed, watch, unkept)
  return len(ids)


async def _scan_logged(watch: _Watch, *, quiet: bool, author: _Author = _DIRECT) -> None:
  """Scan until the watch has caught up or a pass makes no progress; a scan
  that fails is tried again after ``RETRY_S``."""
  try:
    while True:
      await scan_once(watch, quiet=quiet, author=author)
      if not watch.behind or not watch.progressed:
        return
  except asyncio.CancelledError:
    raise
  except Exception:
    watch.behind = True
    watch.retry_at = asyncio.get_running_loop().time() + RETRY_S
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
      retry = watch.behind and asyncio.get_running_loop().time() >= watch.retry_at
      if events or not caught_up or retry:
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


def take_baseline(watch: _Watch) -> None:
  """Start from the files there now, when a usable scan shows them; else
  the first usable scan does."""
  # Before the scan: a write landing between the two is then in both.
  through = _last_change_id(watch.project_id)
  observed = _scan(watch)
  if observed is not None:
    watch.known, watch.baseline, watch.recorded_through = dict(observed.files), True, through


async def watch_project(project_id: str, root: Path) -> _Watch:
  """Start following one shared project's folder."""
  watch = _watches[project_id] = _Watch(project_id, root)
  await asyncio.to_thread(take_baseline, watch)
  watch.task = asyncio.get_running_loop().create_task(
    _keep_scanning(watch), name=f"project-direct-edits-{project_id}",
  )
  return watch


async def unwatch_project(project_id: str) -> None:
  watch = _watches.pop(project_id, None)
  if watch is not None and watch.task is not None:
    watch.task.cancel()
    await asyncio.gather(watch.task, return_exceptions=True)


def _shared_projects() -> dict[str, Path]:
  """Every live project somebody else works on: id -> its folder."""
  from app.routes.projects import _project_root
  with SessionLocal() as db:
    member_ids = {pid for (pid,) in db.query(models.ProjectMember.project_id).filter(
      models.ProjectMember.revoked_at.is_(None),
    ).distinct()}
    found = {}
    for project in db.query(models.Project).filter(
      models.Project.id.in_(member_ids), models.Project.deleted_at.is_(None),
    ):
      try:
        found[str(project.id)] = _project_root(project)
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
      for project_id, root in wanted.items():
        if project_id not in _watches:
          await watch_project(project_id, root)
      for project_id in [project_id for project_id in _watches if project_id not in wanted]:
        await unwatch_project(project_id)
    except asyncio.CancelledError:
      raise
    except Exception:
      log.exception("could not follow shared projects")
    await asyncio.sleep(SHARED_PROJECTS_CHECK_S)


# -- the owner's agent in a project nobody else works on ---------------------------
#
# There her agent writes the project's folder itself (only a shared project's
# agents work in a copy, ``agent_workspaces``), so while one of its runs is
# under way the same watch follows the folder, with no file events: a baseline
# when the run starts, a scan after each of its tool steps (``agent_step``,
# from ``project_watch``) and a last one when it ends. What they find, less what
# the change log already accounts for (her saves in the browser meanwhile), is
# credited to that run, one History entry per run. Nothing is copied up front:
# the version a file held before the run is kept only where the project's last
# commit holds it (``_keep_committed``). Measured limits, by design:
#
# - her own editor's or terminal's writes during a run are credited to the run;
# - runs of two chats at once in one project share the watch, and a scan
#   credits what it finds to the chat whose step asked for it (the run that ends
#   for the last scan), so an edit can land in the other run's entry;
# - a process the run leaves behind that writes after its last scan is not
#   recorded, nor is anything over the scan's file cap (``project_scan``).

# Projects whose file revisions are remembered between runs, so a run's
# baseline rereads only what changed since the last.
AGENT_CACHES = 8

_agent_watches: dict[str, _Watch] = {}
_agent_caches: OrderedDict[str, project_scan.RevisionCache] = OrderedDict()


def _solo_project(chat_id: str) -> tuple[str, Path, str] | None:
  """(project id, folder, agent name) when ``chat_id`` is an agent's chat in
  a project nobody else works on, whose agents run unconfined
  (``project_agent_access.role_for``); else None."""
  from app import project_agent_access
  from app.routes.projects import _project_root
  with SessionLocal() as db:
    chat = db.get(models.Chat, chat_id) if chat_id else None
    project = db.get(models.Project, chat.project_id) if chat is not None and chat.project_id else None
    if project is None or project.deleted_at is not None or project_agent_access.role_for(db, project) is not None:
      return None
    return str(project.id), _project_root(project), chat.title or "Project agent"


@contextlib.asynccontextmanager
async def owner_agent_run(chat_id: str):
  """Around one agent run: in a project nobody else works on, record its
  edits to the folder in History as they happen (see above). Following the
  folder never fails the run: a watch that cannot start records nothing."""
  watch, starts = None, False
  try:
    found = await asyncio.to_thread(_solo_project, chat_id)
  except Exception:
    found = None
    log.warning("could not tell whether chat %s works in a project alone", chat_id, exc_info=True)
  if found is not None:
    project_id, root, name = found
    author = _Author(
      f"agent:{chat_id}", name, builds=False,
      origin=project_history.Origin(agent_of="owner", group_key=f"run:{chat_id}:{uuid.uuid4().hex}"),
    )
    watch = _agent_watches.get(project_id)
    starts = watch is None
    if starts:
      watch = _agent_watches[project_id] = _Watch(
        project_id, root, _agent_caches.pop(project_id, None) or project_scan.RevisionCache(), solo=True,
      )
    watch.runs[chat_id] = author  # a run joining one under way shares its baseline
  try:
    if starts:
      await _start(watch)
    elif watch is not None:
      await watch.started.wait()  # its agent edits nothing before the baseline
    yield
  finally:
    if watch is not None:
      await _leave(watch, chat_id, author)


async def _start(watch: _Watch) -> None:
  """Take the run's baseline before the agent can edit anything: an edit
  made first would be taken for how the files were. Under the source lock,
  as every scan is, so another run's step waits for it."""
  try:
    async with fs_locks.source_dir_lock(str(watch.root)):
      await settled.run_settled(take_baseline, watch)
  except Exception:
    log.warning("could not start following project %s; its first usable scan starts it",
                watch.project_id, exc_info=True)
  finally:
    watch.started.set()


async def _leave(watch: _Watch, chat_id: str, author: _Author) -> None:
  # The run's last edits, and what its tools left running wrote meanwhile;
  # the run's results rebuild on them.
  try:
    await _scan_logged(watch, quiet=True, author=dataclasses.replace(author, builds=True))
  finally:
    # Even when the run is cancelled again meanwhile: a watch left behind
    # would credit edits made between runs to the next one.
    if watch.runs.get(chat_id) is author:
      del watch.runs[chat_id]
    if not watch.runs and _agent_watches.get(watch.project_id) is watch:
      del _agent_watches[watch.project_id]
      _agent_caches[watch.project_id] = watch.cache
      while len(_agent_caches) > AGENT_CACHES:
        _agent_caches.popitem(last=False)


async def agent_step(project_id: str, chat_id: str) -> bool:
  """After a tool step in ``chat_id``: record what its run changed in the
  project's folder. False when no complete scan follows the project for
  that chat (no run of it is followed, or the project is over the file cap),
  so the caller only tells screens that something changed."""
  watch = _agent_watches.get(project_id)
  author = watch.runs.get(chat_id) if watch is not None else None
  if author is None:
    return False
  await _scan_logged(watch, quiet=True, author=author)
  return watch.baseline and not watch.partial
