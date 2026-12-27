"""Position-addressed transcript persistence.

Each saved transcript item is a ``chat_messages`` row keyed by
``(chat_id, seq)``; rows are dense from 0. Optional ``id``/``cid`` values are
lookup hints, never keys. Every write goes through a ``chat_writer`` domain
command, which calls the mutation functions below inside its transaction and
leaves commit/rollback to that command. The one sanctioned direct append is
``owner_input_requests._stage_unanswered_record`` (and its sibling
``stage_owner_message_record``): it runs in the caller's
request-closure/claim-release transaction, so the closed status and its
history row commit or roll back together. Sending that append to
the separate writer actor after commit could leave either half missing.
A ``before_commit`` hook keeps each changed chat's ``has_messages`` and
``updated_at`` in the same transaction.

The rows are the only copy (TRANSCRIPT_STORAGE_DESIGN.md): migration 0123
retired the previous release's whole-transcript ``chats.messages`` column.
Search entries and purge cleanup are maintained by schema triggers (see
``schema_migrations._add_transcript_rows``) and need no code here.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime

from sqlalchemy import (
  DateTime, Text, and_, bindparam, delete, event, func, insert, inspect, select, text, update,
)
from sqlalchemy.orm import Session, object_session

from app import models
from app.continuations import SIDE_QUESTION_MESSAGE_KIND

EDIT_PREVIEW = 1
HIDDEN = 8
GOAL_COMPLETION = 16
PROSE = 32
DERIVED_CID = 64
ATTACHMENTS = 128
# An added /btw answer the agent has not received yet (side_questions.py).
SIDE_QUESTION_OWED = 256

_PROSE_ROLES = ("user", "assistant")
# Set by chat_writer on the actor's own Session.
WRITER_SESSION = "transcript_writer"
_DIRTY = "transcript_dirty"
# New chats whose initial rows this transaction wrote; settled at commit.
_NEW_TRANSCRIPTS = "transcript_new_chats"
_M = models.ChatMessage


# -- Projections -------------------------------------------------------------

def _is_goal_tool(block) -> bool:
  from app.goal_plans import UPDATE_GOAL_TOOLS
  tool = block.get("tool")
  return block.get("type") == "tool" and isinstance(tool, str) and tool in UPDATE_GOAL_TOOLS


def attributes(body) -> dict:
  """Lookup projections of one body; the body itself stays authoritative.

  Total over arbitrary JSON: transcripts may hold any value anywhere, and a
  projection must never be the reason a transcript cannot be stored.
  """
  if not isinstance(body, dict):
    return {"message_key": None, "message_id": None, "client_id": None,
            "role": None, "ts": None, "flags": 0}
  from app.chat_writer import cid_of
  # Truthiness, as every reader of `hidden` (and the search rule) uses it.
  hidden = bool(body.get("hidden"))
  flags = HIDDEN if hidden else 0
  if body.get("attachments"):
    flags |= ATTACHMENTS
  blocks = body.get("blocks")
  for block in blocks if isinstance(blocks, list) else []:
    if not isinstance(block, dict):
      continue
    if block.get("attachments"):
      flags |= ATTACHMENTS
    if block.get("type") == "tool" and isinstance(block.get("edit_preview"), dict):
      flags |= EDIT_PREVIEW
    if _is_goal_tool(block):
      flags |= GOAL_COMPLETION
  if body.get("kind") == SIDE_QUESTION_MESSAGE_KIND and body.get("delivered_to_agent") is not True:
    flags |= SIDE_QUESTION_OWED
  role = body.get("role") if isinstance(body.get("role"), str) else None
  content = body.get("content")
  # Search prose: the previous release's indexing rule, decided only here.
  # The row triggers copy `content` for rows carrying this flag.
  if not hidden and role in _PROSE_ROLES and isinstance(content, str) and content.strip():
    flags |= PROSE
  # Exactly the writers' identity (cid_of), so one equality lookup matches
  # what every dedupe compares; flagged when derived so coordinates never
  # present a cid the body does not carry.
  client_id = cid_of(body)
  if client_id is not None and not body.get("cid"):
    flags |= DERIVED_CID
  message_id = body.get("id")
  return {"message_key": None if message_id is None else _key(message_id),
          "message_id": message_id, "client_id": client_id, "role": role,
          "ts": body.get("ts"), "flags": flags}


def _key(value) -> str:
  # str() is the identity comparison the writers always used; the ASCII JSON
  # escape makes any id (even a lone surrogate) a storable equality key.
  return json.dumps(str(value))


def _row(chat_id, seq, body) -> dict:
  return {"chat_id": chat_id, "seq": seq, "body": body, **attributes(body)}


def _id(chat) -> str:
  return chat if isinstance(chat, str) else chat.id


def _flushed(db, chat) -> str:
  """The chat's id, with a chat created in this session flushed first."""
  if not isinstance(chat, str) and inspect(chat).pending:
    db.flush()  # Its initial rows are written by that flush (below).
  return _id(chat)


# -- Changed chats' scalars: one write path ---------------------------------

def _changed(db, chat) -> None:
  db.info.setdefault(_DIRTY, set()).add(_id(chat))


_SCALARS = text(
  "UPDATE chats SET has_messages = EXISTS (SELECT 1 FROM chat_messages WHERE chat_id = :id), "
  "updated_at = :now WHERE id = :id"
).bindparams(bindparam("now", type_=DateTime))


@event.listens_for(Session, "before_commit")
def _settle_changed_transcripts(session) -> None:
  """Update each changed chat's ``has_messages`` and ``updated_at``.

  One small update per changed chat per root commit; the transcript itself
  is only ever its rows. The changed set belongs to the root transaction
  (cleared only when it ends, below), so a rolled-back savepoint or a failed
  and retried commit still settles every chat the committing transaction
  changed. Settling a chat whose savepoint change was rolled back is
  harmless: the scalars are derived from the rows as they commit.
  """
  if session.in_nested_transaction():
    return  # A savepoint release; the root commit settles.
  session.flush()
  dirty = session.info.get(_DIRTY)
  if not dirty:
    return
  now = datetime.now(UTC)
  for chat_id in sorted(dirty):
    session.execute(_SCALARS, {"id": chat_id, "now": now})


@event.listens_for(Session, "after_commit")
def _settle_new_chat_transcripts(session) -> None:
  for chat in session.info.pop(_NEW_TRANSCRIPTS, ()):
    chat.__dict__.pop("_initial_transcript", None)


@event.listens_for(Session, "after_transaction_end")
def _forget_changes_with_their_transaction(session, transaction) -> None:
  # Root commit, rollback or close; never a savepoint inside it.
  if transaction.parent is None:
    session.info.pop(_DIRTY, None)
    session.info.pop(_NEW_TRANSCRIPTS, None)


# -- Mutations (writer domain commands only) --------------------------------

def _insert(db, chat_id: str, start: int, messages) -> None:
  rows = [_row(chat_id, start + i, body) for i, body in enumerate(messages)]
  if rows:
    db.execute(insert(_M.__table__), rows)


def _size(db, chat_id: str) -> int:
  last = db.execute(select(func.max(_M.seq)).where(_M.chat_id == chat_id)).scalar()
  return 0 if last is None else last + 1


def initialize_new(chat, messages) -> None:
  """Attach a new chat's initial transcript; ``chat_writer.create_chat`` owns
  this. The chat has no session yet, so its rows are written when the
  session it joins next flushes (below).
  """
  chat._initial_transcript = list(messages)


@event.listens_for(Session, "before_flush")
def _write_new_chat_transcripts(session, _context, _instances) -> None:
  new = [obj for obj in session.new
         if isinstance(obj, models.Chat) and hasattr(obj, "_initial_transcript")]
  if not new:
    return
  for chat in new:
    # Kept on the object until the transaction commits: a failed flush or
    # commit rolls these rows back, and a retry of the same object writes
    # them again.
    messages = chat._initial_transcript
    session.info.setdefault(_NEW_TRANSCRIPTS, []).append(chat)
    _insert(session, chat.id, 0, messages)
    _changed(session, chat.id)


def append(db, chat, message) -> int:
  chat_id = _flushed(db, chat)
  seq = _size(db, chat_id)
  _insert(db, chat_id, seq, [message])
  _changed(db, chat_id)
  return seq


def append_many(db, chat, messages) -> None:
  chat_id = _flushed(db, chat)
  _insert(db, chat_id, _size(db, chat_id), list(messages))
  _changed(db, chat_id)


def _stored_text(db, chat_id: str, seq: int):
  return db.execute(select(_M.body.cast(Text)).where(
    _M.chat_id == chat_id, _M.seq == seq,
  )).scalar()


def update_at(db, chat, index: int, body) -> None:
  chat_id = _flushed(db, chat)
  stored = _stored_text(db, chat_id, index)
  if stored is None:
    raise IndexError(index)
  if stored == json.dumps(body):
    return
  db.execute(update(_M).where(_M.chat_id == chat_id, _M.seq == index).values(
    body=body, **attributes(body),
  ))
  _changed(db, chat_id)


def _rewrite(db, chat_id: str, messages: list) -> bool:
  """Make the rows equal ``messages``, writing only positions that differ."""
  stored = dict(db.execute(text(
    "SELECT seq, body FROM chat_messages WHERE chat_id = :id"
  ), {"id": chat_id}).tuples().all())
  changed = False
  for index, body in enumerate(messages):
    if index in stored and stored[index] != json.dumps(body):
      db.execute(update(_M).where(_M.chat_id == chat_id, _M.seq == index).values(
        body=body, **attributes(body),
      ))
      changed = True
  if len(messages) > len(stored):
    _insert(db, chat_id, len(stored), messages[len(stored):])
    changed = True
  elif len(messages) < len(stored):
    db.execute(delete(_M).where(_M.chat_id == chat_id, _M.seq >= len(messages)))
    changed = True
  return changed


def replace_all(db, chat, messages) -> None:
  """Explicit whole-history operations rewrite only positions that changed."""
  chat_id = _flushed(db, chat)
  if _rewrite(db, chat_id, list(messages)):
    _changed(db, chat_id)


# -- Reads -------------------------------------------------------------------

def pin_read_snapshot(db) -> None:
  """Keep one read owner's metadata and body windows on one SQLite snapshot.

  Python's legacy sqlite3 transaction mode issues no BEGIN for SELECT, so a
  concurrently settled reply could otherwise move a page's coordinates
  between its reads. Taken before the first read.
  """
  connection = db.connection()
  if connection.dialect.name == "sqlite":
    raw = connection.connection.driver_connection
    if not raw.in_transaction:
      connection.exec_driver_sql("BEGIN")


def count(db, chat) -> int:
  return _size(db, _flushed(db, chat))


def at(db, chat, index: int):
  """The body at ``index`` (negative from the end); None outside the range."""
  chat_id = _flushed(db, chat)
  if index < 0:
    index += _size(db, chat_id)
  if index < 0:
    return None
  row = db.execute(select(_M.body).where(_M.chat_id == chat_id, _M.seq == index)).first()
  return None if row is None else row[0]


def _window(db, chat_id: str, start: int, end: int) -> list:
  return list(db.execute(select(_M.body).where(
    _M.chat_id == chat_id, _M.seq >= start, _M.seq < end,
  ).order_by(_M.seq)).scalars())


def _stream(db, chat_id: str, *, descending: bool = False,
            below: int | None = None) -> Iterator[tuple[int, object]]:
  # One statement is one consistent SQLite snapshot, without row-count batches.
  order = _M.seq.desc() if descending else _M.seq
  condition = _M.chat_id == chat_id
  if below is not None:
    condition = condition & (_M.seq < below)
  yield from db.execute(select(_M.seq, _M.body).where(condition).order_by(order)).tuples()


def iterate(db, chat) -> Iterator:
  return (body for _seq, body in _stream(db, _flushed(db, chat)))


def reverse_iter(db, chat) -> Iterator[tuple[int, object]]:
  return _stream(db, _flushed(db, chat), descending=True)


def last_assistant(db, chat):
  """The chat's newest assistant body, or None, reading only that one row.

  Walking `reverse_iter` for this decodes the whole transcript first (the ORM
  buffers every row), which a list that asks it of many chats cannot afford.
  """
  return db.execute(select(_M.body).where(
    _M.chat_id == _flushed(db, chat), _M.role == "assistant",
  ).order_by(_M.seq.desc()).limit(1)).scalar()


def read_all(db, chat) -> list:
  return [body for _seq, body in _stream(db, _flushed(db, chat))]


def assistant_index(db, chat, message) -> int:
  """Position of the assistant row this message updates, or -1 to append."""
  return _assistant_index(db, _flushed(db, chat), message)


def _assistant_index(db, chat_id: str, message) -> int:
  key = message.get("id") if isinstance(message, dict) else None
  if key is not None:
    found = db.execute(select(_M.seq).where(
      _M.chat_id == chat_id, _M.role == "assistant", _M.message_key == _key(key),
    ).order_by(_M.seq).limit(1)).scalar()
    if found is not None:
      return found
  size = _size(db, chat_id)
  if not size:
    return -1
  last = db.execute(select(_M.role, _M.message_id).where(
    _M.chat_id == chat_id, _M.seq == size - 1,
  )).first()
  if last.role == "assistant" and (key is None or last.message_id is None):
    return size - 1
  return -1


def client_message_seq(db, chat, client_id: str, *, role: str = "user") -> int | None:
  """Position of the first ``role`` row whose cid (``cid_of``) matches."""
  return db.execute(select(_M.seq).where(
    _M.chat_id == _flushed(db, chat), _M.role == role, _M.client_id == client_id,
  ).order_by(_M.seq).limit(1)).scalar()


def attachment_bodies(db, chat, *, first: int = 0) -> list:
  """Bodies of the rows that name attachments (on the message or a block),
  from position ``first`` on.

  Upload release asks whether anything still names a file; only these rows
  can, so a chat's other history is never decoded.
  """
  return list(db.execute(select(_M.body).where(
    _M.chat_id == _flushed(db, chat), _M.seq >= first, _M.flags.op("&")(ATTACHMENTS) != 0,
  ).order_by(_M.seq)).scalars())


def owed_side_questions(db, chat) -> list[tuple[int, dict]]:
  """(position, body) of added side questions the agent has not received.

  Only those rows carry SIDE_QUESTION_OWED, so the check every turn makes
  never decodes the rest of a chat's history.
  """
  return [tuple(row) for row in db.execute(select(_M.seq, _M.body).where(
    _M.chat_id == _flushed(db, chat), _M.flags.op("&")(SIDE_QUESTION_OWED) != 0,
  ).order_by(_M.seq)).all()]


def max_timestamp(db, chat):
  """Largest finite numeric ``ts`` (never bool), exact as stored; 0 when none."""
  value = db.execute(text(
    "SELECT ts FROM chat_messages WHERE chat_id = :id "
    "AND json_type(ts) IN ('integer', 'real') "
    "ORDER BY CAST(ts AS REAL) DESC LIMIT 1"
  ), {"id": _flushed(db, chat)}).scalar()
  return 0 if value is None else json.loads(value)


def _coordinates(message_id, client_id, role, ts, flags) -> dict:
  message = {"role": role, "ts": ts, "hidden": bool(flags & HIDDEN)}
  if message_id is not None:
    message["id"] = message_id
  if client_id is not None and not flags & DERIVED_CID:
    message["cid"] = client_id
  return message


def metadata(db, chat) -> list[dict]:
  """Identity and lifecycle coordinates without hydrating ordinary bodies."""
  return _metadata(db, _flushed(db, chat))


def _metadata(db, chat_id: str) -> list[dict]:
  result, goal_rows = [], []
  for seq, message_id, client_id, role, ts, flags in db.execute(select(
    _M.seq, _M.message_id, _M.client_id, _M.role, _M.ts, _M.flags,
  ).where(_M.chat_id == chat_id).order_by(_M.seq)).tuples():
    if flags & GOAL_COMPLETION:
      goal_rows.append(seq)
    result.append(_coordinates(message_id, client_id, role, ts, flags))
  for seq in goal_rows:
    # Goal placement may need those rows' blocks; only they carry them.
    result[seq]["blocks"] = GoalCompletionBlocks(db, chat_id, seq)
  return result


class GoalCompletionBlocks(Sequence):
  """A Goal-completion row's ``blocks``, decoded the first time they are read.

  Only Goal placement reads them, and only for a finished Goal without an
  immutable outcome position (the legacy receipt search). These rows hold a
  Goal turn's whole reply, often hundreds of KB each, so decoding all of them
  on every chat open cost more than the coordinates themselves. The read uses
  the caller's session, so a pinned read snapshot covers it too, and the value
  is exactly what an eager decode of the same row attaches.
  """

  __slots__ = ("_db", "_chat_id", "_seq", "_blocks", "loaded")
  __hash__ = None

  def __init__(self, db, chat_id: str, seq: int):
    self._db, self._chat_id, self._seq = db, chat_id, seq
    self._blocks, self.loaded = None, False

  def value(self):
    if not self.loaded:
      body = self._db.execute(select(_M.body).where(
        _M.chat_id == self._chat_id, _M.seq == self._seq,
      )).scalar()
      self._blocks = body.get("blocks", []) if isinstance(body, dict) else []
      self.loaded = True
    return self._blocks

  def __bool__(self):
    return bool(self.value())

  def __len__(self):
    return len(self.value())

  def __getitem__(self, index):
    return self.value()[index]

  def __iter__(self):
    return iter(self.value())

  def __reversed__(self):
    return reversed(self.value())

  def __eq__(self, other):
    if isinstance(other, GoalCompletionBlocks):
      other = other.value()
    return self.value() == other

  def __repr__(self):
    return repr(self.value())


def chats_with_flag(flag: int):
  """Chat ids with a row carrying ``flag``, as a subquery."""
  return select(_M.chat_id).where(_M.flags.op("&")(flag) != 0)


class History(Sequence):
  """A position-addressed view of one chat's transcript, sized when opened.

  Iteration streams the current rows; indexing a position that has since
  vanished raises IndexError instead of returning a placeholder.
  """

  def __init__(self, chat):
    self.chat = chat
    self.db = object_session(chat)
    if self.db is None:
      raise RuntimeError("Transcript reads require the chat's database session")
    self.size = _size(self.db, _flushed(self.db, chat))

  def __len__(self):
    return self.size

  def __getitem__(self, key):
    if isinstance(key, slice):
      start, stop, step = key.indices(self.size)
      if step == 1:
        return _window(self.db, self.chat.id, start, stop)
      return [self[index] for index in range(start, stop, step)]
    index = key + self.size if key < 0 else key
    if index < 0 or index >= self.size:
      raise IndexError(key)
    row = self.db.execute(select(_M.body).where(
      _M.chat_id == self.chat.id, _M.seq == index,
    )).first()
    if row is None:
      raise IndexError(key)
    return row[0]

  def __iter__(self):
    # Bounded by the size taken at opening, so iteration never yields more
    # items than len(); positions removed since then are simply absent.
    if not self.size:
      return iter(())  # An empty transcript is known from opening; read nothing.
    return (body for _seq, body in _stream(self.db, self.chat.id, below=self.size))

  def items_reversed(self) -> Iterator[tuple[int, object]]:
    """(position, body) from the last position, bounded like iteration."""
    if not self.size:
      return iter(())
    return _stream(self.db, self.chat.id, descending=True, below=self.size)

  def __reversed__(self):
    return (body for _seq, body in self.items_reversed())

  def assistant_index(self, message) -> int:
    """``assistant_index`` for this chat."""
    return _assistant_index(self.db, self.chat.id, message)

  def metadata(self) -> list[dict]:
    """``metadata`` for this chat."""
    return _metadata(self.db, self.chat.id)


def assistant_bodies_by_chat(db, chat_ids) -> dict[str, list[dict]]:
  """Batch assistant bodies, newest first.

  Failed-helper status projections must not issue a transcript SELECT per
  child; this reads only assistant rows, in one statement.
  """
  ids = list(dict.fromkeys(chat_ids))
  if not ids:
    return {}
  message = models.ChatMessage
  rows = db.execute(
    select(models.Chat.id, message.seq, message.body)
    .outerjoin(message, and_(
      message.chat_id == models.Chat.id,
      message.role == "assistant",
    ))
    .where(models.Chat.id.in_(ids))
    .order_by(models.Chat.id, message.seq.desc())
  )
  result: dict[str, list[dict]] = {chat_id: [] for chat_id in ids}
  for chat_id, seq, body in rows:
    if seq is not None and isinstance(body, dict):
      result[chat_id].append(body)
  return result


def history(chat) -> History:
  return History(chat)
