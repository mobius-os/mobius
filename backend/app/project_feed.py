"""Wake everyone following a project the moment its change log moves.

The change log (``ProjectChange``) stays the only source of truth: a wake
says only "look again", and listeners read the log after their own cursor
(``routes.project_change_stream``). So a lost, duplicated or late wake can
never lose or reorder a change; at worst a listener looks a little later,
which its periodic safety check bounds.

Every committed change-log row wakes its project, whoever wrote it:
``append_project_change`` marks the session (``note_appended``) and the
session's after-commit hook delivers the wakes. A rolled-back row wakes
nobody. Wakes cross threads (writers often run in ``asyncio.to_thread``) by
scheduling onto the event loop that listeners use.

Cheap and bounded: one ``asyncio.Event`` per project that somebody is
following, replaced on each wake, and nothing at all for projects nobody
follows.
"""

from __future__ import annotations

import asyncio
import logging
import threading

from sqlalchemy import event
from sqlalchemy.orm import Session

log = logging.getLogger(__name__)

_SESSION_KEY = "mobius_project_changes"
_events: dict[str, asyncio.Event] = {}
_followers: dict[str, int] = {}
_wakes: dict[str, int] = {}  # wakes so far per followed project
_loop: asyncio.AbstractEventLoop | None = None
_lock = threading.Lock()


def note_appended(session: Session, project_id: str) -> None:
  """A change-log row for ``project_id`` was added in this session; wake
  its followers once the session commits."""
  session.info.setdefault(_SESSION_KEY, set()).add(str(project_id))


@event.listens_for(Session, "after_commit")
def _after_commit(session: Session) -> None:
  # The rows are committed by now: a failed wake must never surface as a
  # failed save, only as a follower that looks at its next safety check.
  for project_id in session.info.pop(_SESSION_KEY, ()):
    try:
      wake(project_id)
    except Exception:
      log.exception("could not wake followers of project %s", project_id)


@event.listens_for(Session, "after_rollback")
def _after_rollback(session: Session) -> None:
  session.info.pop(_SESSION_KEY, None)


def wake(project_id: str) -> None:
  """Tell every follower of the project to read its change log again. Safe
  from any thread (a failed wake only delays a follower)."""
  loop = _loop
  if loop is None or loop.is_closed():
    return
  if _on_loop(loop):
    _set(str(project_id))
  else:
    try:
      loop.call_soon_threadsafe(_set, str(project_id))
    except RuntimeError:
      pass  # the loop is shutting down


def _on_loop(loop: asyncio.AbstractEventLoop) -> bool:
  try:
    return asyncio.get_running_loop() is loop
  except RuntimeError:
    return False


def _set(project_id: str) -> None:
  # Counted as well as signalled: a follower busy when it came (not
  # waiting) still sees it at its next ``changed`` (``Follow.seen``).
  if project_id not in _followers:
    return
  _wakes[project_id] = _wakes.get(project_id, 0) + 1
  current = _events.get(project_id)
  if current is not None:
    _events[project_id] = asyncio.Event()
    current.set()


class Follow:
  """One follower of one project: ``await follow.changed(timeout)`` returns
  when the project's log may have moved, or after ``timeout`` seconds."""

  def __init__(self, project_id: str):
    global _loop
    self.project_id = str(project_id)
    _loop = asyncio.get_running_loop()
    with _lock:
      _followers[self.project_id] = _followers.get(self.project_id, 0) + 1
      _events.setdefault(self.project_id, asyncio.Event())
    self.seen = _wakes.get(self.project_id, 0)

  async def changed(self, timeout: float) -> bool:
    """True when the log may have moved since the last call (a wake that
    came while this follower was busy included), False after ``timeout``."""
    if _wakes.get(self.project_id, 0) != self.seen:
      self.seen = _wakes.get(self.project_id, 0)
      return True
    current = _events.setdefault(self.project_id, asyncio.Event())
    try:
      await asyncio.wait_for(current.wait(), timeout)
    except TimeoutError:
      return False
    self.seen = _wakes.get(self.project_id, 0)
    return True

  def close(self) -> None:
    with _lock:
      left = _followers.get(self.project_id, 1) - 1
      if left <= 0:
        _followers.pop(self.project_id, None)
        _events.pop(self.project_id, None)
        _wakes.pop(self.project_id, None)
      else:
        _followers[self.project_id] = left

  def __enter__(self) -> "Follow":
    return self

  def __exit__(self, *_exc) -> None:
    self.close()
