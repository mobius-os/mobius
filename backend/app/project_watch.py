"""Tell everyone on a project the moment an agent changes its files.

A project chat's agent edits the project's files directly (its edit tools,
shell commands, any provider), so those edits bypass the file routes that
record each save. Without this they would show up only when its turn ends
(``agent_run_completed``). Instead, each tool step a project chat finishes
(``ChatEventSink``) asks for a look at the project once it has been quiet for
``QUIET_S``: if the files' fingerprint (``project_builders.source_fingerprint``,
paths, sizes and times only) moved since the last look, one change-log row
``agent_edited`` is recorded for the project. That row wakes every follower
(``project_feed``) and reaches the owner's screens as a file change; it never
rebuilds results, which wait for the turn's end (``agent_run_completed``).

A tool step's start takes the first look, so the first edit of a turn is
seen too. That look cannot hold the tool back: if a step finishes before any
look of the project sampled its files, they may already hold its edit, so the
next look records a change even with nothing to compare (``look``
``unbaselined``) rather than taking the edited files as its baseline. Cheap and bounded: nothing for chats outside a project, one pending
look per project, the projects of recently active chats, and only the last
fingerprint per project in memory.
"""

from __future__ import annotations

import asyncio
import functools
import logging

from app import project_builders

log = logging.getLogger(__name__)

QUIET_S = 1.0

_fingerprints: dict[str, str] = {}
_pending: dict[str, asyncio.TimerHandle] = {}
_looking: set[str] = set()
# Projects a tool step finished on before any look sampled their files.
_unbaselined: set[str] = set()


def tool_started(chat_id: str) -> None:
  """A tool step began in ``chat_id``: note the project's files as they are,
  if this turn has not yet."""
  project_id = _project_for(chat_id)
  if project_id is None or project_id in _fingerprints or project_id in _unbaselined:
    return
  _schedule(project_id, chat_id, delay=0)


def tool_finished(chat_id: str) -> None:
  """A tool step finished in ``chat_id``: look at its project once quiet."""
  project_id = _project_for(chat_id)
  if project_id is None:
    return
  if project_id not in _fingerprints:
    _unbaselined.add(project_id)
  _schedule(project_id, chat_id, delay=QUIET_S)


def _project_for(chat_id: str) -> str | None:
  try:
    return _chat_project(chat_id)
  except Exception:
    log.warning("could not read the project of chat %s", chat_id, exc_info=True)
    return None


@functools.lru_cache(maxsize=1024)
def _chat_project(chat_id: str) -> str | None:
  from app import models
  from app.database import SessionLocal
  with SessionLocal() as db:
    chat = db.get(models.Chat, chat_id)
    return str(chat.project_id) if chat and chat.project_id else None


def _schedule(project_id: str, chat_id: str, *, delay: float) -> None:
  try:
    loop = asyncio.get_running_loop()
  except RuntimeError:
    return
  handle = _pending.pop(project_id, None)
  if handle is not None:
    handle.cancel()
  _pending[project_id] = loop.call_later(delay, _start_look, project_id, chat_id)


def _start_look(project_id: str, chat_id: str) -> None:
  _pending.pop(project_id, None)
  if project_id in _looking:
    # The look under way may have missed this step: look again after it.
    _schedule(project_id, chat_id, delay=QUIET_S)
    return
  _looking.add(project_id)
  task = asyncio.ensure_future(_look(project_id, chat_id))
  task.add_done_callback(lambda _done: _looking.discard(project_id))


async def _look(project_id: str, chat_id: str) -> None:
  unbaselined = project_id in _unbaselined
  _unbaselined.discard(project_id)
  try:
    await asyncio.to_thread(look, project_id, chat_id, unbaselined=unbaselined)
  except Exception:
    if unbaselined:
      _unbaselined.add(project_id)
    log.warning("could not look at project %s", project_id, exc_info=True)


def look(project_id: str, chat_id: str, *, unbaselined: bool = False) -> bool:
  """Compare the project's files with the last look; record one change when
  they moved. True when a change was recorded. ``unbaselined``: a tool step
  finished before any look sampled the files, so whatever this look finds
  may already hold its edit; it records a change regardless."""
  from app import models
  from app.database import SessionLocal
  from app.project_activity import append_project_change
  from app.routes.projects import _project_root, _publish_project_change

  with SessionLocal() as db:
    project = db.get(models.Project, project_id)
    if project is None or project.deleted_at is not None:
      _fingerprints.pop(project_id, None)
      return False
    current = project_builders.source_fingerprint(_project_root(project))
    if current is None:
      return False
    before = _fingerprints.get(project_id)
    _fingerprints[project_id] = current
    if not unbaselined and (before is None or before == current):
      return False
    chat = db.get(models.Chat, chat_id)
    row = append_project_change(
      db, project_id=project_id, kind="agent_edited", path=None,
      actor_key=f"agent:{chat_id}",
      display_name=(chat.title if chat and chat.title else "Project agent"),
      builds=False,
    )
    db.commit()
    _publish_project_change(project_id, row)
    return True


def reset_for_tests() -> None:
  for handle in _pending.values():
    handle.cancel()
  _pending.clear()
  _chat_project.cache_clear()
  _fingerprints.clear()
  _looking.clear()
  _unbaselined.clear()
