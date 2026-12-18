"""Append-only provider-session -> chat identity map (subagent observability).

Deep module over the ``chat_session_links`` table: a caller hands it one
sighting — a ``(provider, session_id, chat_id)`` triple the runner just
persisted — and this module owns everything about turning that into a durable
record. The insert-or-bump upsert, the naive-UTC timestamps, the never-delete
invariant, and the concurrent-insert race all live here. A caller (the SDK
runner's session-id persistence path) knows only "tell the map I saw this
session for this chat"; it never learns whether the row already existed, whether
this was a first sight, or how a re-sight is folded in.

Why a separate table from ``Chat.session_id``: that column tracks only the
CURRENT session and is wiped on a provider switch or a session reset, so it
cannot answer "which chat did session X belong to?" once the live pointer moves
on. This map never forgets — see ``models.ChatSessionLink``.
"""

from __future__ import annotations

import asyncio
import logging

from sqlalchemy import or_
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError

from app import models
from app.database import SessionLocal
from app.timeutil import now_naive_utc

log = logging.getLogger(__name__)


def resume_retired(db, session_id: str | None) -> bool:
  """Whether Möbius has retired this provider session from being resumed.

  A retired session's history still teaches the model something the platform
  has withdrawn (for example an instruction that is no longer sent), and a
  model follows its own history. The caller starts a fresh session instead,
  reseeded from the chat's own transcript like a lost session. Session ids are
  provider-unique tokens, so any retired link for the id counts, whichever
  provider name recorded it (runner or upgrade seeding, migration 0120).
  """
  if db is None or not session_id:
    return False
  return db.query(models.ChatSessionLink.session_id).filter(
    models.ChatSessionLink.session_id == session_id,
    models.ChatSessionLink.resume_retired_at.isnot(None),
  ).first() is not None


async def record_session_link_async(
  provider: str, session_id: str, chat_id: str
) -> None:
  """Records a session->chat sighting from an async context, safely.

  The SDK runners call this from the event loop while a turn streams. The write
  is a synchronous SQLite commit, so it runs in a worker thread
  (``asyncio.to_thread``) on its OWN short-lived session — never the runner's
  request-local ``db`` (which ``chat.py`` deliberately ``close()``s before the
  long provider run to free the loop, and which the following unguarded
  ``Chat`` query reuses). Doing the commit inline on that shared session would
  both block the loop under WAL write contention and, on a non-Integrity commit
  failure, leave it pending-rollback so the later ``Chat.session_id`` save
  raises. Its own session isolates both failure modes: a failure here is logged
  and dropped, and the resume-continuity save is untouched.
  """
  if not provider or not session_id or not chat_id:
    return
  try:
    await asyncio.to_thread(_record_isolated, provider, session_id, chat_id)
  except Exception:
    log.warning(
      "session-link recording failed provider=%s session_id=%s chat_id=%s",
      provider, session_id, chat_id, exc_info=True,
    )


def _record_isolated(provider: str, session_id: str, chat_id: str) -> None:
  """Opens a dedicated session, records the link, and closes it."""
  with SessionLocal() as db:
    record_session_link(db, provider, session_id, chat_id)


def record_session_link(
  db, provider: str, session_id: str, chat_id: str
) -> None:
  """Records that ``session_id`` (under ``provider``) belongs to ``chat_id``.

  Idempotent upsert: the first sighting inserts a row stamped
  ``first_seen_at == last_seen_at``; every later sighting of the same
  ``(provider, session_id)`` only advances ``last_seen_at`` (monotonically — a
  clock-skewed older stamp never moves it backwards). The mapping is
  append-only — a re-sight never rewrites ``chat_id``; a re-sight that arrives
  with a DIFFERENT ``chat_id`` is a contract violation (a session id is unique
  within a provider) and is logged and ignored rather than silently accepted.

  No-ops on any missing argument so a caller on a first turn (no session id
  established yet) can invoke it unconditionally. Commits the ``db`` session it
  is handed. Prefer ``record_session_link_async`` from an event-loop context —
  this synchronous form is for a session the caller already owns off the loop.
  """
  if db is None or not provider or not session_id or not chat_id:
    return
  now = now_naive_utc()
  existing = db.get(models.ChatSessionLink, (provider, session_id))
  if existing is not None:
    if existing.chat_id != chat_id:
      log.warning(
        "session-link conflict: (%s, %s) already maps to chat %s, not %s — "
        "keeping the first binding", provider, session_id,
        existing.chat_id, chat_id,
      )
      return
    if existing.last_seen_at is None or existing.last_seen_at < now:
      existing.last_seen_at = now
    db.commit()
    return
  db.add(models.ChatSessionLink(
    provider=provider,
    session_id=session_id,
    chat_id=chat_id,
    first_seen_at=now,
    last_seen_at=now,
  ))
  try:
    db.commit()
  except IntegrityError:
    # A concurrent sighting inserted the same (provider, session_id) first.
    # Roll back our losing insert and fold this sighting into the winner as a
    # re-sight — the append-only invariant holds whichever writer won the PK.
    db.rollback()
    existing = db.get(models.ChatSessionLink, (provider, session_id))
    if existing is not None:
      # Mirror the ordinary existing-row path: only re-sight (bump last_seen_at)
      # when the winner maps to the SAME chat. A different chat_id means the
      # winner owns this session id (first-writer-wins attribution); bumping its
      # recency for our losing sighting would corrupt the audit ordering.
      if existing.chat_id != chat_id:
        log.warning(
          "session-link race conflict: (%s, %s) won by chat %s, not %s — "
          "keeping the first binding", provider, session_id,
          existing.chat_id, chat_id,
        )
        return
      if existing.last_seen_at is None or existing.last_seen_at < now:
        existing.last_seen_at = now
      db.commit()


def forget_provider_history(db, chat: models.Chat) -> None:
  """``chat``'s next turn inherits no provider history: it starts fresh,
  reseeded from its own transcript.

  This covers every way a top-level turn takes over provider history, so a
  new way must be added here too:

  * resuming the chat's current session (``Chat.session_id``);
  * forking an earlier reply's session, for a branch made from this chat
    later (``chat_branches.reply_fork``);
  * an unstarted branch's deferred fork of its source chat's session
    (``Chat.branch_origin["fork"]``, read by ``chat_branches.first_turn_fork``).

  The chat's own sessions, those its links, its run records and its current
  pointer name, are retired. Recording a link is best-effort, so a session
  known only from a run or the pointer gets a link added already retired; a
  concurrent sighting of the same session folds into it. A deferred fork
  names another chat's session, so it is dropped from this chat instead of
  retired for both; the branch keeps its copied transcript and its origin.
  Runs in the caller's transaction.
  """
  origin = chat.branch_origin
  if isinstance(origin, dict) and origin.get("fork"):
    chat.branch_origin = {**origin, "fork": None}
  now = now_naive_utc()
  sessions: dict[str, str | None] = {}
  if chat.session_id:
    sessions[chat.session_id] = chat.provider
  for session_id, provider in db.query(
    models.ChatRun.provider_session_id, models.ChatRun.provider,
  ).filter(
    models.ChatRun.chat_id == chat.id, models.ChatRun.provider_session_id.isnot(None),
  ):
    sessions.setdefault(session_id, provider or chat.provider)
  links = db.query(models.ChatSessionLink).filter(or_(
    models.ChatSessionLink.chat_id == chat.id,
    models.ChatSessionLink.session_id.in_(list(sessions)),
  )).all()
  for link in links:
    if link.resume_retired_at is None:
      link.resume_retired_at = now
  linked = {link.session_id for link in links}
  for session_id, provider in sessions.items():
    if session_id in linked or not provider:
      continue
    db.execute(sqlite_insert(models.ChatSessionLink).values(
      provider=provider, session_id=session_id, chat_id=chat.id,
      first_seen_at=now, last_seen_at=now, resume_retired_at=now,
    ).on_conflict_do_update(
      index_elements=[models.ChatSessionLink.provider, models.ChatSessionLink.session_id],
      set_={"resume_retired_at": now},
    ))
