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

A look taken while a tool runs is no baseline: the files may already hold
that tool's edit. So no look is taken at a tool's start, and the first look
at a project (nothing to compare with yet) records a change anyway: the first
edit of a turn is always seen, at the cost of at most one refresh-only row
per project after a restart. A look that cannot fingerprint the whole tree
(too many files, or one it cannot read) cannot rule out an edit either: it
records a change and keeps the last complete fingerprint as the baseline,
so the next complete look compares with that. The first complete look after
an incomplete one records a change even when the files match that baseline:
results read while the tree could not be scanned said their freshness was
unknown, and only a refresh lets screens learn that it is known again. Cheap
and bounded: nothing for chats outside a project, one pending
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
# Projects whose last recorded look could not fingerprint the whole tree.
_incomplete: set[str] = set()
_pending: dict[str, asyncio.TimerHandle] = {}
_looking: set[str] = set()


def tool_finished(chat_id: str) -> None:
  """A tool step finished in ``chat_id``: look at its project once quiet."""
  project_id = _project_for(chat_id)
  if project_id is not None:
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
  try:
    await asyncio.to_thread(look, project_id, chat_id)
  except Exception:
    log.warning("could not look at project %s", project_id, exc_info=True)


def look(project_id: str, chat_id: str) -> bool:
  """Compare the project's files with the last look; record one change when
  they moved, when there is no earlier look, when this look could not
  fingerprint them, or when it is the first complete look since one that
  could not: every look follows a tool step, whose edit may already be in the
  files. True when a change was recorded."""
  from app import models
  from app.database import SessionLocal
  from app.project_activity import append_project_change
  from app.routes.projects import _project_root, _publish_project_change

  with SessionLocal() as db:
    project = db.get(models.Project, project_id)
    if project is None or project.deleted_at is not None:
      _fingerprints.pop(project_id, None)
      _incomplete.discard(project_id)
      return False
    current = project_builders.source_fingerprint(_project_root(project))
    if (
      current is not None and project_id not in _incomplete
      and _fingerprints.get(project_id) == current
    ):
      return False
    chat = db.get(models.Chat, chat_id)
    row = append_project_change(
      db, project_id=project_id, kind="agent_edited", path=None,
      actor_key=f"agent:{chat_id}",
      display_name=(chat.title if chat and chat.title else "Project agent"),
      builds=False,
    )
    db.commit()
    # Only a durable change can serve as the next look’s baseline, and only
    # a complete look: an incomplete one keeps the last complete baseline and
    # leaves the recovery to be told by the next complete look.
    if current is None:
      _incomplete.add(project_id)
    else:
      _fingerprints[project_id] = current
      _incomplete.discard(project_id)
    _publish_project_change(project_id, row)
    return True


def reset_for_tests() -> None:
  for handle in _pending.values():
    handle.cancel()
  _pending.clear()
  _chat_project.cache_clear()
  _fingerprints.clear()
  _incomplete.clear()
  _looking.clear()
