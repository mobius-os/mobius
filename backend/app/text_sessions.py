"""Co-editing: several people typing in one text file at the same time.

While somebody has a text file of a shared project open in the browser, this
server holds one session for it: the authoritative text and a version
number. Browsers edit through CodeMirror's collaboration protocol
(``@codemirror/collab``): each sends its changes on top of the version it
has; the session accepts them only on top of the current version (a browser
that is behind pulls the newer changes and rebases its own), gives them the
next versions, stores them, and only then confirms and sends them to every
open editor. One session per file exists, on the server that holds the
project.

Durability: an accepted change is committed to the database
(``TextSessionUpdate``) before anyone is told it was accepted, so it survives
a crash or restart. The file itself is written through the project's write
path (``project_mutations``) as a *checkpoint*: shortly after typing pauses
(``CHECKPOINT_QUIET_S``), at the latest every ``CHECKPOINT_MAX_S``, when
someone else takes a turn after a pause (``TURN_GAP_S``: people taking turns
are credited one checkpoint each), and when the session closes. People
typing at the same moment share one checkpoint credited to all of them by
name (its actor is whoever typed most).

Each checkpoint names the revision the session last wrote, so it never
overwrites newer work: an agent's edit or an ordinary save that landed since
is combined with the session's typing by the write path (or recorded as a
clash with both versions kept, as for every other writer), and the session
continues from the text that landed. Changes from elsewhere arrive through
the project's change log (``project_feed``): the session takes the file's
new text in as a change of its own and sends it to the open editors. A file
renamed or moved takes its session along; a deleted one ends it.

Line breaks: editors hold lines joined by "\\n". A file using one other style
("\\r\\n" or "\\r") is held that way and written back in its own style; a file
mixing styles is held exactly as it is (``to_session``).

A checkpoint too large for the write path (the typing, combined with what
was added to the file directly since, would be larger than any version) leaves
the file as it stands: the typing is kept as an edit that file replaced, and each person
who typed it gets the usual note, from which it can be brought back
(``edit_clashes.record_unwritten``). The session then ends, since the file is
no longer one to edit together.

A checkpoint the room members are given refuses
(``project_member_storage``: a member's typing it will not take as it
stands; its routes say why), or that the write path cannot make yet
(``_NOT_MADE``), leaves the session held (``_hold``): the
typing stays stored and pending, never marked as written, and is tried again
every ``CHECKPOINT_MAX_S`` and by recovery. Its editors are told and stop
editing together; each keeps its own typing on top as an unsaved draft
until the held typing is in the file (liveDocument.js, projectTextSave.js),
so none of it is saved as anyone else's edit. No new typing is stored until
a checkpoint lands. The hold is not stored: a session reopened on pending typing
checkpoints it before anyone can type (``join``), which holds it again if
it is still refused.

After a restart a session is rebuilt from its last checkpoint and the
changes stored after it, then checkpointed again. Stored changes are kept
(``UPDATE_LOG_KEEP``) so an editor that was disconnected can catch up; one
that fell further behind gets the whole text again and re-applies its own
unconfirmed typing (``reset``).

Presence: each open editor is listed to the others by name with its cursor
and selection (``peers``). A cursor arrives at the version its editor had
and is kept at the session's current version, carried through every change
after it, so others see it where it belongs while everyone types.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from sqlalchemy import func

from app import line_merge, models, project_feed, project_versions, project_writes, settled, workspace_files
from app.database import SessionLocal
from app.timeutil import now_naive_utc

log = logging.getLogger(__name__)

CHECKPOINT_QUIET_S = 1.0
CHECKPOINT_MAX_S = 5.0
UNLOAD_IDLE_S = 60.0
TURN_GAP_S = 1.0
UPDATE_LOG_KEEP = 2000
HISTORY_KEEP_S = 24 * 3600
MAX_SESSION_BYTES = 2 * 1024 * 1024
# An editor this far behind on what it has been sent (it stopped reading: a
# sleeping phone, a stalled network) is disconnected; it reconnects and
# catches up from its version, keeping its own unconfirmed typing.
LISTENER_MAX_MESSAGES = 1000
LISTENER_MAX_BYTES = 8 * 1024 * 1024
# Close codes for an editor whose session went away. It reconnects after
# the first two; after the third (the file was deleted) it stops.
CLOSE_BEHIND = 4408
CLOSE_SESSION_ENDED = 4409
CLOSE_DELETED = 4410


# -- CodeMirror change sets (UTF-16 positions, "\n" lines) -------------------------

def _units(text: str) -> bytes:
  return text.encode("utf-16-le")


def apply_changes(text: str, changes: list) -> str:
  """Apply one ``ChangeSet.toJSON()`` to ``text``. Raises ValueError when it
  does not fit the text (a client on another version)."""
  source = _units(text)
  out = bytearray()
  at = 0
  for part in changes:
    if isinstance(part, int) and part >= 0:
      out += source[at:at + 2 * part]
      at += 2 * part
    elif isinstance(part, list) and part and isinstance(part[0], int) and part[0] >= 0 \
        and all(isinstance(line, str) for line in part[1:]):
      at += 2 * part[0]
      if len(part) > 1:
        out += _units("\n".join(part[1:]))
    else:
      raise ValueError("not a change set")
    if at > len(source):
      raise ValueError("change set longer than the document")
  if at != len(source):
    raise ValueError("change set does not cover the document")
  return out.decode("utf-16-le")


def changes_between(old: str, new: str) -> list:
  """A ``ChangeSet`` (JSON) turning ``old`` into ``new``: one replacement of
  the span between their common start and end."""
  a, b = _units(old), _units(new)
  start = 0
  while start + 2 <= min(len(a), len(b)) and a[start:start + 2] == b[start:start + 2]:
    start += 2
  end = 0
  while end + 2 <= min(len(a), len(b)) - start and a[len(a) - end - 2:len(a) - end] == b[len(b) - end - 2:len(b) - end]:
    end += 2
  # Never split a surrogate pair (one character such as an emoji).
  if start and 0xD800 <= int.from_bytes(a[start - 2:start], "little") <= 0xDBFF:
    start -= 2
  if end and 0xDC00 <= int.from_bytes(a[len(a) - end:len(a) - end + 2], "little") <= 0xDFFF:
    end -= 2
  removed = (len(a) - start - end) // 2
  inserted = b[start:len(b) - end].decode("utf-16-le")
  parts: list = []
  if start:
    parts.append(start // 2)
  if removed or inserted:
    parts.append([removed, *inserted.split("\n")] if inserted else [removed])
  if end:
    parts.append(end // 2)
  return parts


def inserted_units(changes) -> int | None:
  """How much text (UTF-16 units) a change set (JSON) inserts, or None when
  it is not one an editor makes: positions that are not non-negative whole
  numbers, insertions that are not strings, or half of a character."""
  if not isinstance(changes, list):
    return None
  inserted = 0
  for part in changes:
    if type(part) is int:
      if part < 0:
        return None
      continue
    if not (isinstance(part, list) and part and type(part[0]) is int and part[0] >= 0
            and all(isinstance(line, str) for line in part[1:])):
      return None
    for line in part[1:]:
      try:
        line.encode("utf-8")
      except UnicodeEncodeError:
        return None
      inserted += len(line.encode("utf-16-le")) // 2
  return inserted


LINE_BREAKS = {"lf": "\n", "crlf": "\r\n", "cr": "\r"}


def line_break(text: str) -> str:
  """A text's one line-break style (``lf``, ``crlf``, ``cr``), or
  ``mixed`` when it uses several. Text without line breaks counts as lf."""
  crlf = text.count("\r\n")
  cr, lf = text.count("\r") - crlf, text.count("\n") - crlf
  styles = [name for name, count in (("crlf", crlf), ("cr", cr), ("lf", lf)) if count]
  return "mixed" if len(styles) > 1 else (styles[0] if styles else "lf")


def to_session(text: str) -> tuple[str, str]:
  """A file's text as a session (and CodeMirror) holds it, and its style:
  lines joined by "\\n". A file mixing styles is held exactly as it is (its
  "\\r" are characters then), never normalized."""
  style = line_break(text)
  if style in ("lf", "mixed"):
    return text, style
  return text.replace(LINE_BREAKS[style], "\n"), style


def to_file(text: str, style: str) -> str:
  """A session's text as the file holds it, in the file's own style."""
  return text.replace("\n", LINE_BREAKS[style]) if style in ("crlf", "cr") else text


# -- sessions -------------------------------------------------------------------------

@dataclass
class Session:
  project_id: str
  root: Path
  path: str
  text: str
  version: int
  checkpoint_revision: str | None
  checkpoint_version: int
  log_from: int  # versions after this one are in ``recent`` or the database
  line_break: str = "lf"  # the file's own style (``line_break``); checkpoints keep it
  recent: list = field(default_factory=list)  # (version, client_id, changes)
  listeners: set = field(default_factory=set)  # a Listener per open editor
  lock: asyncio.Lock = field(default_factory=asyncio.Lock)
  # Who typed since the checkpoint, in order: actor key -> [name, changes].
  authors: dict = field(default_factory=dict)
  dirty_since: float | None = None
  last_change: float = 0.0
  idle_since: float | None = None
  feed_cursor: int = 0
  own_changes: set = field(default_factory=set)  # change-log ids of its checkpoints
  closed: bool = False  # unloaded or failed: open editors must reconnect
  client_actors: dict = field(default_factory=dict)  # editor label -> its person
  task: asyncio.Task | None = None
  # The ``held`` message while the write path refuses the session's text
  # (``_hold``); None once a checkpoint lands.
  held: dict | None = None

  @property
  def key(self) -> tuple[str, str]:
    return (self.project_id, self.path)


class SessionUnavailable(Exception):
  """This file cannot be co-edited (not text, too large, gone)."""


def held_now(project_id: str, path: str) -> dict | None:
  """Whether typing people shared on this file is held, not yet written:
  the ``held`` message of its open session while the write path refuses
  that session's text (``_hold``), or, with no session open, typing stored
  after its last checkpoint (a held session unloaded, or one recovery could
  not write yet: ``recover_unsaved``). None when nothing is. What an editor
  that stopped editing together goes by to keep its own typing unsaved,
  whichever view it shows (``routes.projects.read_project_file``). A
  session's ``held`` is replaced whole, so it is read without its lock."""
  session = _sessions.get((project_id, path))
  if session is not None and not session.closed:
    return dict(session.held) if session.held is not None else None
  with SessionLocal() as db:
    checkpoint = db.get(models.TextSessionCheckpoint, (project_id, path))
    typed = db.query(models.TextSessionUpdate.version).filter(
      models.TextSessionUpdate.project_id == project_id,
      models.TextSessionUpdate.path == path,
      models.TextSessionUpdate.version > (checkpoint.version if checkpoint is not None else 0),
      models.TextSessionUpdate.actor_key != "system",
    ).limit(1).first()
  return {"type": "held", "code": "unwritten"} if typed is not None else None


class SessionClosed(Exception):
  """The session was unloaded or failed: reconnect to its successor."""


_listener_ids = itertools.count(1)


@dataclass(eq=False)
class Listener:
  """One open editor: who it is, its cursor (``anchor``, ``head`` at the
  session's version, or None), and what it has yet to be sent, within a
  budget."""
  actor: str = ""
  name: str = ""
  id: int = field(default_factory=lambda: next(_listener_ids))
  selection: tuple[int, int] | None = None
  queue: asyncio.Queue = field(default_factory=asyncio.Queue)
  queued_bytes: int = 0
  ended: asyncio.Event = field(default_factory=asyncio.Event)
  close_code: int | None = None

  def end(self, code: int) -> None:
    if self.close_code is None:
      self.close_code = code
    self.ended.set()

  async def next(self) -> str:
    message = await self.queue.get()
    self.queued_bytes -= len(message)
    return message


_sessions: dict[tuple[str, str], Session] = {}
_opening: dict[tuple[str, str], asyncio.Lock] = {}


def _latest_change_id(project_id: str) -> int:
  with SessionLocal() as db:
    return db.query(models.ProjectChange.id).filter(
      models.ProjectChange.project_id == project_id,
    ).order_by(models.ProjectChange.id.desc()).limit(1).scalar() or 0


def _load(project_id: str, root: Path, path: str) -> Session:
  """Build a session from the file, its last checkpoint and the changes
  stored after it (what a restart left). Accepted typing not yet written
  is rebuilt from its checkpoint even when the file has grown too large to
  edit together since: its checkpoint then decides, so the typing always
  reaches the write path (or the note of a refused checkpoint)."""
  # The change-log cursor comes before the read: a save landing after it is
  # then either already in the text read (its revision is the one loaded,
  # so _outside_changes skips it) or still ahead of the cursor for _tend.
  feed_cursor = _latest_change_id(project_id)
  target = workspace_files.resolve_path(root, path, hidden_dirs=workspace_files.GIT_METADATA_NAMES)
  if not target.is_file():
    raise SessionUnavailable("This file cannot be edited together.")
  raw = target.read_bytes() if target.stat().st_size <= MAX_SESSION_BYTES else None
  if raw is not None and not line_merge.is_text(raw):
    raise SessionUnavailable("Only text files are edited together.")
  disk_revision = project_versions.keep(project_id, raw) if raw is not None else None
  with SessionLocal() as db:
    checkpoint = db.get(models.TextSessionCheckpoint, (project_id, path))
    after = checkpoint.version if checkpoint is not None else 0
    pending = [
      (row.version, json.loads(row.changes), row.actor_key, row.display_name)
      for row in db.query(models.TextSessionUpdate).filter(
        models.TextSessionUpdate.project_id == project_id, models.TextSessionUpdate.path == path,
        models.TextSessionUpdate.version > after,
      ).order_by(models.TextSessionUpdate.version)
    ]
    oldest = db.query(models.TextSessionUpdate.version).filter(
      models.TextSessionUpdate.project_id == project_id, models.TextSessionUpdate.path == path,
    ).order_by(models.TextSessionUpdate.version).limit(1).scalar()
  base = project_versions.read(project_id, checkpoint.revision) if checkpoint is not None else None
  if base is not None and not line_merge.is_text(base):
    raise SessionUnavailable("Only text files are edited together.")
  start = base if base is not None else raw
  if start is None or (raw is None and not pending):
    raise SessionUnavailable("This file cannot be edited together.")
  text, style = to_session(start.decode("utf-8"))
  version, checkpoint_revision = (checkpoint.version, checkpoint.revision) if checkpoint is not None else (0, disk_revision)
  # A checkpoint whose text is not kept (a refused one names the file it
  # left standing, too large to keep then) no longer says which text its
  # version stands for. The session starts one version past it, with
  # nothing to catch up from, so every editor gets the whole text again
  # (``pull``'s reset) and none applies typing at a stale position.
  forget_versions = checkpoint is not None and base is None and not pending
  if forget_versions:
    version += 1
  authors: dict = {}
  for row_version, changes, actor_key, display_name in pending:
    text = apply_changes(text, changes)
    version = row_version
    if actor_key != "system":
      authors.setdefault(actor_key, [display_name, 0])[1] += 1
  session = Session(
    project_id, root, path, text, version, checkpoint_revision,
    checkpoint.version if checkpoint is not None else 0,
    log_from=version if forget_versions or oldest is None else oldest - 1, line_break=style,
  )
  session.feed_cursor = feed_cursor
  if pending:
    session.authors = authors
    session.dirty_since = time.monotonic()  # replayed typing: checkpoint it
  elif checkpoint is None:
    # Where this session starts, noted before any typing is stored, so a
    # restart always replays from a known text.
    _save_checkpoint(session)
  elif raw is not None and checkpoint.revision != disk_revision:
    # Changed on disk while nobody had it open: a change like any other, so
    # an editor catching up from an older version is not misled.
    session.checkpoint_revision = disk_revision
    on_disk, session.line_break = to_session(raw.decode("utf-8"))
    if on_disk != session.text:
      _take_in(session, on_disk)
    _save_checkpoint(session)
  return session


def _key_lock(key: tuple[str, str]) -> asyncio.Lock:
  return _opening.setdefault(key, asyncio.Lock())


def _drop_key_lock(key: tuple[str, str]) -> None:
  """Forget a file's opening lock once nothing holds, awaits or needs it."""
  lock = _opening.get(key)
  if lock is not None and key not in _sessions and not lock.locked() and not getattr(lock, "_waiters", None):
    _opening.pop(key, None)


async def join(project_id: str, root: Path, path: str, actor: str = "", name: str = "") -> tuple[Session, Listener]:
  """The file's session (opened if needed) and a new listener on it. The two
  happen without yielding in between, so a session never unloads under an
  editor that just joined it."""
  key = (project_id, path)
  session = _sessions.get(key)
  if session is None:
    failure: BaseException | None = None
    async with _key_lock(key):
      session = _sessions.get(key)
      if session is None:
        try:
          session = await settled.run_settled(_load, project_id, root, path)
          if session.authors:
            # Typing a restart left: written, or held as refused, before
            # anyone can type on top of it (``push``).
            async with session.lock:
              await _checkpoint(session)
        except BaseException as exc:
          failure = exc
        else:
          _sessions[key] = session
          session.task = asyncio.get_running_loop().create_task(_tend(session), name=f"text-session-{path}")
    if failure is not None:
      _drop_key_lock(key)
      raise failure
  listener = Listener(actor=actor, name=name)
  session.listeners.add(listener)
  session.idle_since = None
  return session, listener


def leave(session: Session, listener: Listener) -> None:
  session.listeners.discard(listener)
  if not session.listeners:
    session.idle_since = time.monotonic()
  else:
    announce(session)


# -- presence -------------------------------------------------------------------------

def announce(session: Session) -> None:
  """Tell every open editor who is here and where their cursors are, at the
  session's current version (editors skip their own entry by ``id``)."""
  _broadcast(session, {"type": "peers", "version": session.version, "peers": [
    {"id": listener.id, "actor": listener.actor, "name": listener.name,
     **({"anchor": listener.selection[0], "head": listener.selection[1]} if listener.selection else {})}
    for listener in sorted(session.listeners, key=lambda listener: listener.id)
  ]})


def map_position(position: int, changes: list) -> int:
  """Where a position (UTF-16 units) is after one change set (JSON), as
  CodeMirror's ``mapPos`` puts it: text inserted at it goes after it; inside
  replaced or deleted text it moves to the start of the replacement, and only
  from the very end of that text to after the replacement."""
  old = new = 0
  for part in changes:
    if isinstance(part, int):
      if position <= old + part:
        return new + position - old
      old, new = old + part, new + part
      continue
    removed = part[0]
    inserted = len(_units("\n".join(part[1:]))) // 2 if len(part) > 1 else 0
    if position < old + removed or (position == old and not removed):
      return new
    if position == old + removed:
      return new + inserted
    old, new = old + removed, new + inserted
  return new + position - old


def _carry_cursors(session: Session, changes: list) -> None:
  for listener in session.listeners:
    if listener.selection is not None:
      listener.selection = tuple(map_position(position, changes) for position in listener.selection)


async def set_cursor(session: Session, listener: Listener, version: int, anchor: int, head: int) -> None:
  """An editor's cursor at ``version``: carried to the current version and
  shown to everyone. One from a version no longer at hand is dropped (the
  editor sends its next one soon)."""
  async with session.lock:
    if session.closed or version > session.version:
      return
    after = [changes for entry_version, _client, changes in session.recent if entry_version > version]
    if len(after) != session.version - version:
      return
    for changes in after:
      anchor, head = map_position(anchor, changes), map_position(head, changes)
    limit = len(_units(session.text)) // 2
    listener.selection = (min(anchor, limit), min(head, limit))
    announce(session)


def _broadcast(session: Session, message: dict) -> None:
  text = json.dumps(message)
  for listener in list(session.listeners):
    if listener.queue.qsize() >= LISTENER_MAX_MESSAGES or listener.queued_bytes + len(text) > LISTENER_MAX_BYTES:
      # It stopped reading: disconnect it rather than drop it silently; it
      # reconnects and catches up from its version.
      session.listeners.discard(listener)
      listener.end(CLOSE_BEHIND)
      continue
    listener.queue.put_nowait(text)
    listener.queued_bytes += len(text)


def _end_all(session: Session, code: int) -> None:
  for listener in list(session.listeners):
    listener.end(code)
  session.listeners.clear()


@dataclass(frozen=True)
class PushResult:
  accepted: bool
  version: int
  # "client" or "too_large" when refused as such: the editor stops editing
  # together and saves its typing the ordinary way. "held": the session
  # holds typing it has not written (``_hold``).
  refused: str | None = None


class MalformedPush(ValueError):
  """Changes no editor of this session makes: the connection is closed."""


def _store_updates(session: Session, start: int, updates: list, actor_key: str, display_name: str) -> None:
  """Commit accepted changes before they are confirmed (the durability point)."""
  with SessionLocal() as db:
    for offset, update in enumerate(updates):
      db.add(models.TextSessionUpdate(
        project_id=session.project_id, path=session.path, version=start + offset + 1,
        client_id=update["clientID"], changes=json.dumps(update["changes"]),
        actor_key=actor_key, display_name=display_name[:256],
      ))
    db.commit()


async def push(session: Session, version: int, updates: list, actor_key: str, display_name: str) -> PushResult:
  """Accept changes made on top of ``version`` (CodeMirror's pushUpdates)."""
  async with session.lock:
    if session.closed:
      raise SessionClosed()
    if session.held is not None:
      return PushResult(False, session.version, refused="held")
    if version != session.version:
      return PushResult(False, session.version)
    for update in updates:
      # An editor label belongs to the person who first used it here, so no
      # connection can pass its changes off as another editor's own.
      if update["clientID"] == "server" or session.client_actors.setdefault(update["clientID"], actor_key) != actor_key:
        return PushResult(False, session.version, refused="client")
    if session.authors and actor_key not in session.authors \
        and time.monotonic() - session.last_change >= TURN_GAP_S:
      await _checkpoint(session)  # a new turn: the last one is credited to its typist
      if session.closed:  # its checkpoint was too large: the session ended
        raise SessionClosed()
      if session.held is not None:  # refused: nothing more is stored until it lands
        return PushResult(False, session.version, refused="held")
      if version != session.version:  # it took an outside change in
        return PushResult(False, session.version)
    if session.line_break != "mixed" and any(
        "\r" in line for update in updates for part in update["changes"] if isinstance(part, list) for line in part[1:]):
      # Its editors hold "\n" lines: a "\r" would silently mix the file's
      # line breaks.
      raise MalformedPush("a line break this file does not use")
    text = session.text
    try:
      for update in updates:
        text = apply_changes(text, update["changes"])
      size = len(text.encode("utf-8"))  # a split character cannot be encoded
    except ValueError as exc:
      raise MalformedPush(str(exc)) from exc
    if size > MAX_SESSION_BYTES:
      return PushResult(False, session.version, refused="too_large")
    # One settled section: an editor's connection cancelled mid-push (its
    # access ended) must not leave the change stored but not applied, or the
    # next push would claim the same version and every editor be refused.
    return await settled.settle(
      _accept(session, text, updates, actor_key, display_name), what="Storing typed changes")


async def _accept(session: Session, text: str, updates: list, actor_key: str, display_name: str) -> PushResult:
  """Store accepted changes, then apply and send them (the caller holds the
  session lock and settles this whole)."""
  start = session.version
  await asyncio.to_thread(_store_updates, session, start, updates, actor_key, display_name)
  session.text = text
  for offset, update in enumerate(updates):
    session.recent.append((start + offset + 1, update["clientID"], update["changes"]))
    _carry_cursors(session, update["changes"])
  session.recent = session.recent[-UPDATE_LOG_KEEP:]
  session.version = start + len(updates)
  session.authors.setdefault(actor_key, [display_name, 0])[1] += len(updates)
  now = time.monotonic()
  session.dirty_since = session.dirty_since or now
  session.last_change = now
  _broadcast(session, {"type": "updates", "version": session.version, "updates": [
    {"clientID": update["clientID"], "changes": update["changes"]} for update in updates
  ]})
  return PushResult(True, session.version)


async def pull(session: Session, after: int, joined: datetime | None = None) -> dict:
  """Changes after ``after`` (CodeMirror's pullUpdates), or the whole text
  when ``after`` is older than what is kept, or than when the member asking
  ``joined``: what was typed and removed before that is not theirs to see."""
  async with session.lock:
    if session.closed:
      raise SessionClosed()
    whole = {"type": "reset", "version": session.version, "text": session.text, "line_break": session.line_break}
    if after > session.version or after < session.log_from:
      return whole
    if joined is not None and after < await settled.run_settled(_version_at, session, joined):
      return whole
    kept = [entry for entry in session.recent if entry[0] > after]
    if kept and kept[0][0] == after + 1:
      entries = kept
    else:
      entries = await settled.run_settled(_stored_updates, session, after)
    if [entry[0] for entry in entries] != list(range(after + 1, session.version + 1)):
      return whole  # part of it is no longer kept
    return {"type": "updates", "version": session.version, "updates": [
      {"clientID": client, "changes": changes} for _version, client, changes in entries
    ]}


def _version_at(session: Session, moment: datetime) -> int:
  """The session's version at ``moment``, or a later one when the changes
  made right after it are no longer kept."""
  with SessionLocal() as db:
    first = db.query(func.min(models.TextSessionUpdate.version)).filter(
      models.TextSessionUpdate.project_id == session.project_id,
      models.TextSessionUpdate.path == session.path,
      models.TextSessionUpdate.created_at >= moment,
    ).scalar()
  return session.version if first is None else first - 1


def _stored_updates(session: Session, after: int) -> list:
  with SessionLocal() as db:
    rows = db.query(models.TextSessionUpdate).filter(
      models.TextSessionUpdate.project_id == session.project_id,
      models.TextSessionUpdate.path == session.path,
      models.TextSessionUpdate.version > after,
    ).order_by(models.TextSessionUpdate.version).all()
    return [(row.version, row.client_id, json.loads(row.changes)) for row in rows]


# -- checkpoints and outside changes ---------------------------------------------------

async def _checkpoint(session: Session) -> None:
  """Write the session's text through the write path (the caller holds the
  session lock). What the write path combined in comes back as a change.

  Settled as a whole, like every lock-held section here that changes both
  the database and the session: a cancelled caller (a closing editor, a
  shutdown) never releases the lock while a step still runs, and never
  leaves the file written but the session's record of it stale."""
  if session.authors:
    await settled.settle(_write_checkpoint(session), what="Writing a co-edited file")


async def save_held(project_id: str, root: Path, path: str, actor_key: str, display_name: str) -> dict | None:
  """Write typing a file's session holds as the project owner's own save:
  she is held to no member's limit, so what people typed together is in the
  file without waiting for room. Opens the session if it was unloaded.
  Returns what is still held, or None."""
  session, listener = await join(project_id, root, path, actor_key, display_name)
  try:
    async with session.lock:
      if session.closed:
        raise SessionClosed()
      if session.held is not None:
        await settled.settle(_write_checkpoint(session, saver=(actor_key, display_name)), what="Saving held typing")
      return session.held
  finally:
    leave(session, listener)


async def _write_checkpoint(session: Session, *, saver: tuple[str, str] | None = None) -> None:
  """``saver``: the owner writing typing that was held (``save_held``). It is
  her save, named with everyone who typed; it still counts as holding
  members' edits."""
  from app import project_member_storage, project_mutations as pm
  content = to_file(session.text, session.line_break).encode("utf-8")
  actor_key = max(session.authors, key=lambda key: session.authors[key][1])
  names = [name for name, _count in session.authors.values()]
  if saver is not None:
    actor_key = saver[0]
    names = [saver[1], *(name for name in names if name != saver[1])]
  display_name = ", ".join(names)[:256]
  # Typing is admitted per person as it arrives (``routes.project_documents``
  # checks access on every push), so the checkpoint carries only text its
  # authors were allowed to type, whoever of them is its actor. A member's
  # typing stays theirs whoever is credited (``project_mutations.Change``).
  try:
    _txn, [outcome] = await pm.apply_changeset(
      project_id=session.project_id, root=session.root, actor_key=actor_key, display_name=display_name,
      changes=[pm.Change(path=session.path, content=content, base_revision=session.checkpoint_revision,
                         author_keys=tuple(session.authors))],
      check_author=False,
    )
  except project_member_storage.StorageRefused as exc:
    # A member's typing past the room members are given: held, for a later
    # checkpoint once there is room.
    _hold(session, exc.code, exc.message)
    return
  if outcome.result == pm.REFUSED:
    await asyncio.to_thread(_keep_refused, session, content)
    _fail(session)
    return
  if outcome.result in _NOT_MADE:
    # Nothing was written: held like a storage refusal, so the typing is
    # never marked as written (or pruned) and its editors are told.
    _hold(session, *_NOT_MADE[outcome.result])
    return
  # Landed: released before anyone hears of the write, so an editor that
  # reads the file on hearing of it is told nothing is held any more.
  session.held = None
  await asyncio.to_thread(_publish, session.project_id, outcome)
  if outcome.moved_from:
    await _follow_move(session, outcome.path)
  # The file now holds exactly one text: the session's own, or what the
  # write path combined it with (a newer agent or outside change). The
  # session continues from that text, never from its own snapshot, so a
  # snapshot can never overwrite a newer change at the next checkpoint.
  landed_bytes, landed_revision = await asyncio.to_thread(_landed, session, outcome, content)
  if not line_merge.is_text(landed_bytes):
    # The file is no longer text: its editors go back to the ordinary
    # editor; the typing is in the file's history.
    _fail(session)
    return
  landed, session.line_break = to_session(landed_bytes.decode("utf-8"))
  session.checkpoint_revision = landed_revision
  session.authors, session.dirty_since, session.held = {}, None, None
  if outcome.change_id is not None:
    session.own_changes.add(outcome.change_id)
  if landed != session.text:
    await _adopt(session, landed)
  await asyncio.to_thread(_save_checkpoint, session)


# Write-path outcomes that wrote nothing but may land later
# (``project_mutations``), and the ``held`` code and message each leaves the
# session with.
_NOT_MADE = {
  "blocked": ("blocked", "A folder stands where this file goes, so the shared typing is not saved yet."),
  "no_room": ("storage_low", "There is not enough room to keep the version this would replace, "
                             "so the shared typing is not saved yet."),
}


def _keep_refused(session: Session, content: bytes) -> None:
  """A refused checkpoint (see the module docstring): the file stands, the
  typing is kept and its typists get the note, and only then is the typing
  marked as written, so a crash in between notes it again rather than
  losing it."""
  from app import edit_clashes
  edit_clashes.record_unwritten(
    project_id=session.project_id, root=session.root, path=session.path,
    base_revision=session.checkpoint_revision, content=content,
    authors=[(key, name) for key, (name, _count) in session.authors.items()],
  )
  target = workspace_files.resolve_path(session.root, session.path, hidden_dirs=workspace_files.GIT_METADATA_NAMES)
  session.checkpoint_revision = workspace_files.file_revision(target)
  session.authors, session.dirty_since = {}, None
  _save_checkpoint(session)


def _hold(session: Session, code: str, message: str) -> None:
  """The write path refused the session's text (``code``, ``message``, as
  its routes word it). Nothing of the typing is marked as written: it stays
  stored after the last checkpoint, for the next try (``_tend`` waits
  ``CHECKPOINT_MAX_S``) and for recovery. Every open editor, and any that
  joins, is sent ``held``: it stops editing together, leaving the typing the
  session took to these retries, and keeps its own typing unsaved until
  that typing is in the file. ``push`` stores no new typing meanwhile, so
  the pending history stays bounded. The project owner can write it at once
  (``save_held``)."""
  message += " The project owner can also open this file, press Edit and save this typing now."
  session.held = {"type": "held", "code": code, "message": message}
  session.dirty_since = time.monotonic()
  _broadcast(session, session.held)


def _publish(project_id: str, outcome) -> None:
  """Open shells hear about the checkpoint as about any save."""
  from app.routes.projects import _publish_landed
  with SessionLocal() as db:
    _publish_landed(db, project_id, [outcome])


def _landed(session: Session, outcome, content: bytes) -> tuple[bytes, str]:
  """The file's text after a checkpoint and its revision."""
  if outcome.content is not None:
    return outcome.content, outcome.revision
  if outcome.revision == project_versions.revision_of(content):
    return content, outcome.revision
  kept = project_versions.read(session.project_id, outcome.revision) if outcome.revision else None
  if kept is not None:
    return kept, outcome.revision
  raw = (session.root / session.path).read_bytes()
  return raw, project_versions.keep(session.project_id, raw)


def _take_in(session: Session, text: str) -> list:
  """Store an outside text as the server's own change, then apply it to the
  session; returns the change. Runs in a worker thread (or while loading)."""
  changes = changes_between(session.text, text)
  version = session.version + 1
  with SessionLocal() as db:
    db.add(models.TextSessionUpdate(
      project_id=session.project_id, path=session.path, version=version,
      client_id="server", changes=json.dumps(changes), actor_key="system", display_name="Möbius",
    ))
    db.commit()
  session.version = version
  session.text = text
  session.recent.append((version, "server", changes))
  session.recent = session.recent[-UPDATE_LOG_KEEP:]
  return changes


async def _adopt(session: Session, text: str) -> None:
  """Take an outside text in as the server's own change to every editor (the
  caller holds the session lock, in a settled section)."""
  changes = await asyncio.to_thread(_take_in, session, text)
  _carry_cursors(session, changes)
  _broadcast(session, {"type": "updates", "version": session.version,
                       "updates": [{"clientID": "server", "changes": changes}]})


def _save_checkpoint(session: Session) -> None:
  with SessionLocal() as db:
    row = db.get(models.TextSessionCheckpoint, (session.project_id, session.path))
    if row is None:
      row = models.TextSessionCheckpoint(project_id=session.project_id, path=session.path)
      db.add(row)
    row.revision, row.version, row.updated_at = session.checkpoint_revision, session.version, now_naive_utc()
    # Keep a tail of changes for editors catching up; older ones are history.
    cutoff = session.version - UPDATE_LOG_KEEP
    if cutoff > 0:
      db.query(models.TextSessionUpdate).filter(
        models.TextSessionUpdate.project_id == session.project_id,
        models.TextSessionUpdate.path == session.path,
        models.TextSessionUpdate.version <= cutoff,
      ).delete(synchronize_session=False)
      session.log_from = max(session.log_from, cutoff)
    db.commit()
  session.checkpoint_version = session.version


def _outside_changes(session: Session) -> tuple[int, str | None, list[str]]:
  """What the change log holds for this file since the session's cursor,
  from writers other than the session: (new cursor, the newest revision
  written or "deleted", paths it moved to)."""
  with SessionLocal() as db:
    rows = db.query(models.ProjectChange).filter(
      models.ProjectChange.project_id == session.project_id,
      models.ProjectChange.id > session.feed_cursor,
    ).order_by(models.ProjectChange.id).all()
  cursor = rows[-1].id if rows else session.feed_cursor
  revision = None
  moves: list[str] = []
  path = session.path
  for row in rows:
    if row.id in session.own_changes:
      session.own_changes.discard(row.id)
    elif row.kind == "path_moved" and row.prior_path and (
      path == row.prior_path or path.startswith(row.prior_path + "/")
    ):
      path = row.path + path[len(row.prior_path):]
      moves.append(path)
    elif row.kind in ("file_saved", "path_deleted") and row.path and (
      row.path == path or (row.kind == "path_deleted" and path.startswith(row.path + "/"))
    ) and row.revision != session.checkpoint_revision:
      revision = row.revision or "deleted"
  return cursor, revision, moves


async def _take_outside(session: Session) -> None:
  cursor, revision, moves = await asyncio.to_thread(_outside_changes, session)
  session.feed_cursor = cursor
  async with session.lock:
    await settled.settle(_take_outside_held(session, revision, moves), what="Taking a file's outside change in")


async def _take_outside_held(session: Session, revision: str | None, moves: list[str]) -> None:
  for path in moves:
    await _follow_move(session, path)
  if revision is None:
    return
  if session.authors:
    # The write path combines the session's typing with it (or, deleted,
    # brings the file back with the typing).
    await _write_checkpoint(session)
    return
  try:
    raw = (session.root / session.path).read_bytes()
  except OSError:
    if revision == "deleted":
      await _gone(session)  # nothing unsaved here: the session simply ends
    return
  if not line_merge.is_text(raw):
    _fail(session)
    return
  session.checkpoint_revision = await asyncio.to_thread(project_versions.keep, session.project_id, raw)
  text, session.line_break = to_session(raw.decode("utf-8"))
  if text != session.text:
    await _adopt(session, text)
  await asyncio.to_thread(_save_checkpoint, session)


async def _tend(session: Session) -> None:
  """Checkpoint after quiet typing, take outside changes in, unload when idle."""
  with project_feed.Follow(session.project_id) as follow:
    try:
      # A save between the load's cursor and this follower woke nobody.
      if await asyncio.to_thread(_latest_change_id, session.project_id) > session.feed_cursor:
        await _take_outside(session)
      while True:
        if await follow.changed(CHECKPOINT_QUIET_S / 2):
          await _take_outside(session)
        if session.closed:
          return
        now = time.monotonic()
        if session.authors and (
          (session.held is None and now - session.last_change >= CHECKPOINT_QUIET_S)
          or (session.dirty_since is not None and now - session.dirty_since >= CHECKPOINT_MAX_S)
        ):
          async with session.lock:
            await _checkpoint(session)
        if session.idle_since is not None and now - session.idle_since >= UNLOAD_IDLE_S:
          if await _unload(session):
            return
    except asyncio.CancelledError:
      raise
    except Exception:
      log.exception("co-editing session for %s in %s failed", session.path, session.project_id)
      _fail(session)


async def _unload(session: Session) -> bool:
  """Write and forget an idle session. Under the file's opening lock, so an
  editor arriving meanwhile waits and then gets a fresh session."""
  async with _key_lock(session.key):
    if session.listeners:
      session.idle_since = None
      return False
    session.closed = True
    if _sessions.get(session.key) is session:
      _sessions.pop(session.key, None)
    async with session.lock:
      await _checkpoint(session)
  _drop_key_lock(session.key)
  return True


async def _follow_move(session: Session, path: str) -> None:
  """The file was renamed or moved: the session moves with it; its open
  editors carry on (a new editor naming either path joins it). The caller
  holds the session lock, in a settled section."""
  if path == session.path:
    return
  old = session.key
  session.path = path
  if _sessions.get(old) is session:
    _sessions.pop(old, None)
    _sessions[session.key] = session
  lock = _opening.pop(old, None)
  if lock is not None:
    _opening.setdefault(session.key, lock)
  await asyncio.to_thread(_move_state, session.project_id, old[1], path)


def _move_state(project_id: str, old: str, new: str) -> None:
  """A path's stored session state belongs to the file there now: what a
  file deleted from ``new`` left is replaced by the moving file's own
  checkpoint and changes, together, so neither is replayed over the other."""
  with SessionLocal() as db:
    _delete_state(db, project_id, new)
    db.query(models.TextSessionCheckpoint).filter_by(project_id=project_id, path=old).update(
      {"path": new}, synchronize_session=False)
    db.query(models.TextSessionUpdate).filter_by(project_id=project_id, path=old).update(
      {"path": new}, synchronize_session=False)
    db.commit()


def _delete_state(db, project_id: str, path: str) -> None:
  for model in (models.TextSessionCheckpoint, models.TextSessionUpdate):
    db.query(model).filter_by(project_id=project_id, path=path).delete(synchronize_session=False)


def _forget_state(project_id: str, path: str) -> None:
  with SessionLocal() as db:
    _delete_state(db, project_id, path)
    db.commit()


async def _gone(session: Session) -> None:
  """The file was deleted with nothing unsaved: the session ends, its
  editors are told, and its stored state goes with the file, so it can
  never be replayed into a file that later takes the path."""
  session.closed = True
  if _sessions.get(session.key) is session:
    _sessions.pop(session.key, None)
  await asyncio.to_thread(_forget_state, session.project_id, session.path)
  _end_all(session, CLOSE_DELETED)
  _drop_key_lock(session.key)


def _fail(session: Session) -> None:
  """A session that failed: its editors reconnect (their unconfirmed typing
  stays with them; accepted typing is stored) and get a new session rebuilt
  from what was stored."""
  session.closed = True
  if _sessions.get(session.key) is session:
    _sessions.pop(session.key, None)
  _end_all(session, CLOSE_SESSION_ENDED)
  _drop_key_lock(session.key)


# -- after a crash ---------------------------------------------------------------------

def prune_history(now=None) -> int:
  """Forget stored changes older than a day that a checkpoint holds (an
  editor that far behind gets the whole text). Returns rows removed."""
  from datetime import timedelta
  cutoff = (now or now_naive_utc()) - timedelta(seconds=HISTORY_KEEP_S)
  removed = 0
  with SessionLocal() as db:
    for checkpoint in db.query(models.TextSessionCheckpoint).all():
      removed += db.query(models.TextSessionUpdate).filter(
        models.TextSessionUpdate.project_id == checkpoint.project_id,
        models.TextSessionUpdate.path == checkpoint.path,
        models.TextSessionUpdate.version <= checkpoint.version,
        models.TextSessionUpdate.created_at < cutoff,
      ).delete(synchronize_session=False)
    db.commit()
  return removed


def _unsaved_sessions() -> list[tuple[str, str]]:
  """(project, path) of every session with stored changes newer than its
  last checkpoint."""
  work = []
  with SessionLocal() as db:
    newest = db.query(
      models.TextSessionUpdate.project_id, models.TextSessionUpdate.path,
      func.max(models.TextSessionUpdate.version),
    ).group_by(models.TextSessionUpdate.project_id, models.TextSessionUpdate.path).all()
    for project_id, path, version in newest:
      checkpoint = db.get(models.TextSessionCheckpoint, (project_id, path))
      if checkpoint is None or version > checkpoint.version:
        work.append((project_id, path))
  return work


async def recover_unsaved() -> int:
  """Accepted changes that never reached a checkpoint are written into the
  file: at boot after a crash, and on the versions pass for a session that
  failed or could not write when it closed and that nobody reopened. A file
  with a session open now is left to that session. Returns how many files
  were written."""
  from app.routes.projects import _project_root
  recovered = 0
  for project_id, path in await asyncio.to_thread(_unsaved_sessions):
    try:
      with SessionLocal() as db:
        project = db.get(models.Project, project_id)
        root = _project_root(project) if project is not None and project.deleted_at is None else None
      if root is not None and await _recover_file(project_id, root, path):
        recovered += 1
    except Exception:
      log.exception("could not recover co-editing session for %s in %s", path, project_id)
  return recovered


async def _recover_file(project_id: str, root: Path, path: str) -> bool:
  """Write one file's accepted typing that no session holds, unless a
  session is open on it now (that session writes it). True when it wrote;
  typing the write path refused (``_hold``) stays pending for a later pass."""
  key = (project_id, path)
  async with _key_lock(key):
    if key in _sessions:
      return False
    session = await settled.run_settled(_load, project_id, root, path)
    async with session.lock:
      await _checkpoint(session)
    if session.held is None and session.checkpoint_version < session.version:
      # Only outside changes taken in (already in the file): note them as held.
      await settled.run_settled(_save_checkpoint, session)
  _drop_key_lock(key)
  return session.held is None
