"""Wake everyone following a project the moment it changes.

The change log (``ProjectChange``) stays the only source of truth for files:
a wake says only "look again", and listeners read the log after their own
cursor (``routes.project_change_stream``). So a lost, duplicated or late wake
can never lose or reorder a change; at worst a listener looks a little later,
which its periodic safety check bounds.

Every committed change-log row wakes its project, whoever wrote it:
``append_project_change`` marks the session (``note_appended``) and the
session's after-commit hook delivers the wakes. A rolled-back row wakes
nobody. Wakes cross threads (writers often run in ``asyncio.to_thread``) by
scheduling onto the server's event loop (``bind_loop`` at startup).

Not everything people see in a project is a file. ``touch`` names what else
changed (``TOPICS``: its chats, its people, its results) so the project's
screens can read those again at once. A touch is a hint like a wake; it
reaches only followers that asked for topics, and the owner's own screens
through the system broadcast.

A committed change also tells ``project_autobuild`` so the project's results
rebuild by themselves; an agent's edits mid-turn (its workspace's steps,
``project_watch``) only wake screens, and its results rebuild once at the
turn's end (``append_project_change`` ``builds``).

Cheap and bounded: one ``asyncio.Event`` per follower, and nothing at all for
projects nobody follows.
"""

from __future__ import annotations

import asyncio
import logging
import threading

from sqlalchemy import event
from sqlalchemy.orm import Session

log = logging.getLogger(__name__)

_SESSION_KEY = "mobius_project_changes"
_REBUILD_KEY = "mobius_project_rebuilds"
# What a touch may name, besides the change log itself.
TOPICS = frozenset({"chats", "members", "results"})
_followers: dict[str, set["Follow"]] = {}
_loop: asyncio.AbstractEventLoop | None = None
_lock = threading.Lock()


def bind_loop(loop: asyncio.AbstractEventLoop) -> None:
  """The event loop wakes are delivered on; set once the server runs."""
  global _loop
  _loop = loop


def note_appended(
  session: Session, project_id: str, *, rebuild: bool = True, actor_key: str | None = None,
) -> None:
  """A change-log row for ``project_id`` by ``actor_key`` was added in this
  session; wake its followers once the session commits, and rebuild its
  results unless ``rebuild`` is False (an agent still mid-turn: its results
  rebuild when the turn ends, not on each half-done step). A rebuilding row
  settles its actor's turn (``project_autobuild.source_changed``)."""
  session.info.setdefault(_SESSION_KEY, set()).add(str(project_id))
  if rebuild:
    actors = session.info.setdefault(_REBUILD_KEY, {}).setdefault(str(project_id), set())
    if actor_key:
      actors.add(actor_key)


@event.listens_for(Session, "after_commit")
def _after_commit(session: Session) -> None:
  # The rows are committed by now: a failed wake must never surface as a
  # failed save, only as a follower that looks at its next safety check.
  rebuilds = session.info.pop(_REBUILD_KEY, {})
  for project_id in session.info.pop(_SESSION_KEY, ()):
    try:
      wake(project_id)
    except Exception:
      log.exception("could not wake followers of project %s", project_id)
    if project_id not in rebuilds:
      continue
    try:
      if rebuilds[project_id]:
        _deliver(_turns_settled, str(project_id), frozenset(rebuilds[project_id]))
      _deliver(_source_changed, str(project_id))
    except Exception:
      log.exception("could not schedule the rebuild of project %s", project_id)


@event.listens_for(Session, "after_rollback")
def _after_rollback(session: Session) -> None:
  session.info.pop(_SESSION_KEY, None)
  session.info.pop(_REBUILD_KEY, None)


def wake(project_id: str) -> None:
  """Tell every follower of the project to read its change log again. Safe
  from any thread (a failed wake only delays a follower)."""
  _deliver(_set, str(project_id), frozenset())


def touch(project_id: str, *topics: str) -> None:
  """Tell everyone looking at the project that its ``topics`` changed. Safe
  from any thread; never raises into the change it reports."""
  named = frozenset(topic for topic in topics if topic in TOPICS)
  if not named:
    return
  try:
    _deliver(_set, str(project_id), named)
    from app.broadcast import get_system_broadcast
    get_system_broadcast().publish({
      "type": "project_touched", "projectId": str(project_id), "topics": sorted(named),
    })
  except Exception:
    log.warning("could not report a change to project %s", project_id, exc_info=True)


def _deliver(callback, *args) -> None:
  loop = _loop
  if loop is None or loop.is_closed():
    return
  if _on_loop(loop):
    callback(*args)
  else:
    try:
      loop.call_soon_threadsafe(callback, *args)
    except RuntimeError:
      pass  # the loop is shutting down


def _source_changed(project_id: str) -> None:
  from app import project_autobuild
  project_autobuild.source_changed(project_id)


def _turns_settled(project_id: str, actor_keys: frozenset[str]) -> None:
  from app import project_autobuild
  for actor_key in actor_keys:
    project_autobuild.settle(project_id, actor_key)


def _on_loop(loop: asyncio.AbstractEventLoop) -> bool:
  try:
    return asyncio.get_running_loop() is loop
  except RuntimeError:
    return False


def _set(project_id: str, topics: frozenset[str]) -> None:
  for follower in tuple(_followers.get(project_id, ())):
    follower._wake(topics)


class Follow:
  """One follower of one project: ``await follow.changed(timeout)`` returns
  when the project may have changed, or after ``timeout`` seconds. With
  ``topics=True`` touches wake it too, and ``take_topics`` says which."""

  def __init__(self, project_id: str, *, topics: bool = False):
    global _loop
    self.project_id = str(project_id)
    self.wants_topics = topics
    self._event = asyncio.Event()
    self._topics: set[str] = set()
    _loop = asyncio.get_running_loop()
    with _lock:
      _followers.setdefault(self.project_id, set()).add(self)

  def _wake(self, topics: frozenset[str]) -> None:
    if topics:
      if not self.wants_topics:
        return
      self._topics |= topics
    # Stays set while this follower is busy, so it sees the wake at its
    # next ``changed``.
    self._event.set()

  async def changed(self, timeout: float) -> bool:
    """True when the project may have changed since the last call (a wake
    that came while this follower was busy included), False after
    ``timeout``."""
    if not self._event.is_set():
      try:
        await asyncio.wait_for(self._event.wait(), timeout)
      except TimeoutError:
        return False
    self._event.clear()
    return True

  def take_topics(self) -> list[str]:
    """What touches named since the last call, once."""
    taken, self._topics = sorted(self._topics), set()
    return taken

  def close(self) -> None:
    with _lock:
      followers = _followers.get(self.project_id)
      if followers is not None:
        followers.discard(self)
        if not followers:
          _followers.pop(self.project_id, None)

  def __enter__(self) -> "Follow":
    return self

  def __exit__(self, *_exc) -> None:
    self.close()
