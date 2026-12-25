"""Rebuild a project's results by themselves when its files change.

A result (``project_builders``) that has been built before and whose source
has changed since that build is rebuilt once the project has been quiet for
``QUIET_S``, whoever changed it: the owner, a member, or an agent working
directly on the files. ``project_feed`` reports every committed change-log
row here (``source_changed``), so nobody has to press Rebuild and nobody has
to be looking.

A successful build records the fingerprint of the tree it read, so such a
result is rebuilt only when ``project_builders.is_out_of_date`` says the tree
moved past it; a change that touched nothing it reads (a rename back, an
agent turn that edited nothing) builds nothing. Any other result whose
source file is there (never built, failed, or built before fingerprints) is
built after each change, which may be the one that fixes it; so is every
result of a tree too large to fingerprint, whose freshness is unknown. Never in a
loop: only a change starts a round, and builds write only where fingerprints
do not look. An app's own project publishes through its app and is left
alone. Builds still run one at a time per project under the build
lock, and a build already running is waited for, then the result is checked
again, so an edit made during a build is never left behind.

A queued build never starts on an agent's half-done turn. An agent's workspace steps
publish its edits mid-turn into the same tree without asking for a build
(``agent_workspaces.step``), so a build someone else's save queued could
otherwise read the first of two edits that belong together. Such a turn
holds the project's builds (``hold``) from just before its first such
publish, and only its workspace session releases it (``settle``), after the
session's final publish lands: not the turn's ``agent_run_completed`` row,
which requests a build but lands before that publish, and not the provider's
teardown. A build that comes due while a turn holds waits and starts again
when the last hold goes. Every ``MAX_HOLD_S`` a hold is checked: one whose
workspace session is still open keeps holding, and one whose session is gone
without settling is released, so a lost hold cannot stop builds for good.
A build already running when a turn
begins is not stopped; the turn's settling looks at the results again.
(An agent editing the project folder
directly, ``project_watch``, works on a project nobody else writes to.)

Runs on the server's event loop only; ``ENABLED`` is off in the test runtime,
where tests drive it directly.
"""

from __future__ import annotations

import asyncio
import logging
import os

from app import project_builders

log = logging.getLogger(__name__)

QUIET_S = 3.0
MAX_HOLD_S = 300.0
ENABLED = os.environ.get("MOBIUS_TEST_RUNTIME") != "1"

_pending: dict[str, asyncio.TimerHandle] = {}
_running: dict[str, asyncio.Task] = {}
_again: set[str] = set()
# project id -> {agent turn ("agent:<chat id>") -> loop time its hold began}
_holds: dict[str, dict[str, float]] = {}
_deferred: set[str] = set()


def source_changed(project_id: str) -> None:
  """The project's files may have changed: rebuild its results once it is
  quiet. Called on the event loop (``project_feed``)."""
  if not ENABLED:
    return
  _schedule(str(project_id), QUIET_S)


def hold(project_id: str, turn: str) -> bool:
  """Agent turn ``turn`` is about to land edits that request no build: no
  build of the project starts until it settles. True when this began the
  hold (it was not holding already). On the event loop."""
  if not ENABLED:
    return False
  holds = _holds.setdefault(str(project_id), {})
  if turn in holds:
    return False
  holds[turn] = asyncio.get_running_loop().time()
  return True


def settle(project_id: str, turn: str) -> None:
  """Agent turn ``turn`` is done editing: a build it held back starts once
  no other turn holds. On the event loop."""
  if not ENABLED:
    return
  project_id = str(project_id)
  holds = _holds.get(project_id)
  if holds is None or holds.pop(turn, None) is None:
    return
  if not holds:
    _holds.pop(project_id, None)
    if project_id in _deferred:
      _schedule(project_id, QUIET_S)


def _schedule(project_id: str, delay: float) -> None:
  handle = _pending.pop(project_id, None)
  if handle is not None:
    handle.cancel()
  _pending[project_id] = asyncio.get_running_loop().call_later(delay, _start, project_id)


def _held(project_id: str) -> bool:
  """Whether an unsettled agent turn holds the project's builds; if so the
  build is deferred, and looked at again when the last hold settles or the
  oldest one lapses."""
  holds = _holds.get(project_id)
  if not holds:
    _deferred.discard(project_id)
    return False
  now = asyncio.get_running_loop().time()
  for turn, since in list(holds.items()):
    if now - since < MAX_HOLD_S:
      continue
    if _turn_running(turn):
      # Still publishing: its sources are not settled, however long it takes.
      holds[turn] = now
      continue
    log.warning("agent turn %s's session ended without settling project %s; releasing its hold", turn, project_id)
    del holds[turn]
  if not holds:
    _holds.pop(project_id, None)
    _deferred.discard(project_id)
    return False
  _deferred.add(project_id)
  if project_id not in _pending:
    _schedule(project_id, max(MAX_HOLD_S - (now - min(holds.values())), 0.0))
  return True


def _turn_running(turn: str) -> bool:
  """Whether the workspace session behind ``turn`` ("agent:<chat id>") is
  still open: it holds until its final publish, whatever its provider does."""
  from app import agent_workspaces
  chat_id = turn.removeprefix("agent:")
  return chat_id != turn and agent_workspaces.session_open(chat_id)


def _start(project_id: str) -> None:
  _pending.pop(project_id, None)
  if _held(project_id):
    return
  running = _running.get(project_id)
  if running is not None and not running.done():
    # Looked at again as soon as the current round finishes.
    _again.add(project_id)
    return
  task = asyncio.create_task(rebuild_stale(project_id))
  _running[project_id] = task

  def _reap(finished: asyncio.Task) -> None:
    if _running.get(project_id) is finished:
      _running.pop(project_id, None)

  task.add_done_callback(_reap)


async def rebuild_stale(project_id: str) -> list[str]:
  """Rebuild every out-of-date result of the project, one at a time, until
  none is left; returns the ids it built."""
  built: list[str] = []
  try:
    while True:
      _again.discard(project_id)
      ids, live = await asyncio.to_thread(_results, project_id)
      if live:
        # Someone's build is running: let it finish, then look again.
        await asyncio.wait(live)
        continue
      stale = [artifact_id for artifact_id, out_of_date in ids if out_of_date]
      for artifact_id in stale:
        if _held(project_id):
          # An agent turn began editing meanwhile: the rest wait for it.
          return built
        task = project_builders.start_build(project_id, artifact_id)
        # Waiting never cancels the build itself.
        await asyncio.wait({task})
        built.append(artifact_id)
      if project_id not in _again:
        return built
  except asyncio.CancelledError:
    raise
  except Exception:
    log.exception("could not rebuild the results of project %s", project_id)
  return built


def _results(project_id: str) -> tuple[list[tuple[str, bool]], set[asyncio.Task]]:
  """(id, out of date) for each result of the project that builds from a
  source file it has, and the builds now running for the project."""
  from fastapi import HTTPException

  from app import models
  from app.database import SessionLocal
  from app.project_templates import linked_app_id
  from app.routes.projects import _project_root

  with SessionLocal() as db:
    project = db.get(models.Project, project_id)
    # An app's own project publishes through its app, not through builds.
    if (
      project is None or project.deleted_at is not None
      or linked_app_id(project.template_snapshot_json)
    ):
      return [], set()
    entries = project_builders.read_artifacts(project)
    live = {
      task for entry in entries
      if (task := project_builders.live_task(project_id, entry["id"])) is not None
    }
    if live or not entries:
      return [], live
    try:
      root = _project_root(project)
    except HTTPException:
      return [], set()
    results = [
      (entry, project_builders.effective_status(project_id, entry)) for entry in entries
      if project_builders.resolve_artifact_type(project, str(entry.get("builder"))) is not None
      and _source_present(root, entry.get("source"))
    ]
  if not results:
    return [], set()
  current = project_builders.source_fingerprint(root)
  # Only a successful build records what it read; anything else (never
  # built, failed, or built before fingerprints) is built after a change.
  # A tree too large to fingerprint (``current`` None) cannot show a result
  # current, so each change rebuilds it, as a save always did.
  return [
    (entry["id"], not (
      status == "ok"
      and current is not None
      and isinstance(entry.get("built_fingerprint"), str)
      and not project_builders.is_out_of_date(entry, current)
    ))
    for entry, status in results
  ], set()


def _source_present(root, source) -> bool:
  if not isinstance(source, str) or not source:
    return False
  try:
    path = (root / source).resolve()
    return path.is_relative_to(root) and path.is_file()
  except (OSError, ValueError, RuntimeError):
    # A bad path or link loop affects only this result, not its siblings.
    return False


def reset_for_tests() -> None:
  for handle in _pending.values():
    handle.cancel()
  _pending.clear()
  _running.clear()
  _again.clear()
  _holds.clear()
  _deferred.clear()
