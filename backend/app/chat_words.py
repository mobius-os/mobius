"""What was said in a shared chat, as words: who spoke, and what they said.

For readers that take text rather than the chat's screen: its public page
(``chat_public_view``) and a guest's own agent, which reads the chat from the
guest's Möbius (``routes/chat_shares``, ``messages``). Both get only what every
guest already sees: the people's messages, what guests' own agents said and
each reply's prose (``reply_view``), never the work behind a reply, an
approval, a secret request or a restart.
"""
from __future__ import annotations

import itertools
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.orm import Session

from app import chat_authors, guest_responses, models, reply_view, transcript_rows
from app.chat_message_content import strip_upload_augmentation
from app.continuations import (
  GUEST_AGENT_MESSAGE_KIND, GUEST_ASK_MESSAGE_KIND, GUEST_NOTE_MESSAGE_KIND, GUEST_SIDE_KINDS,
)

# One read of a guest's own agent: the newest messages first, up to either.
READ_MESSAGES = 40
READ_CHARS = 60_000
_ROWS_AT_A_TIME = 100
CHAT_AGENT = "this chat's agent"


def said(row: Any, owner: dict) -> tuple[dict | None, str] | None:
  """``(author, words)`` of one row, or None for a row that says nothing to
  the people in the chat. A reply of the chat's own agent has no author;
  ``owner`` stands for a person's row that carries no stamp."""
  if not isinstance(row, dict):
    return None
  if row.get("role") == "assistant":
    text = reply_view.prose(row)
    return (None, text) if text else None
  kind = row.get("kind")
  if (row.get("role") != "user" or row.get("hidden") or row.get("_agent_input")
      or not (kind is None or kind in GUEST_SIDE_KINDS)):
    return None
  content = row.get("content") if isinstance(row.get("content"), str) else ""
  # Only a person's row carries files, and with them the upload manifest.
  text = strip_upload_augmentation(content) if kind is None else content
  if not text:
    return None
  mark = chat_authors.speaker(row)
  guest = (mark or {}).get("handle") or "A guest"
  if kind == GUEST_AGENT_MESSAGE_KIND:
    return {"handle": None, "role": chat_authors.GUEST_AGENT_ROLE, "label": f"{guest}’s agent"}, text
  if kind == GUEST_NOTE_MESSAGE_KIND:
    return {"handle": None, "role": chat_authors.GUEST_AGENT_ROLE, "label": f"Note from {guest}’s agent"}, text
  if kind == GUEST_ASK_MESSAGE_KIND:
    return {"handle": None, "role": chat_authors.GUEST_ASK_ROLE, "label": f"{guest} to their agent"}, text
  if mark:
    return {"handle": mark["handle"], "role": mark["role"]}, text
  if row.get("_initiated_by_app_id") is not None:
    # An app's request, not the owner's words.
    return {"handle": None, "role": "app", "label": "An app"}, text
  if row.get("_browser_grant_id") is not None:
    return {"handle": None, "role": "browser_guest", "label": "A guest in a shared browser"}, text
  return owner, text


def _name(author: dict | None, owner: str) -> str:
  if author is None:
    return CHAT_AGENT
  return author.get("handle") or author.get("label") or owner


def _answers(row: Any, owner: str) -> list[tuple[str, str]]:
  """``(who, words)`` for each question of the chat's agent a row answers."""
  if not isinstance(row, dict):
    return []
  given = []
  for answer in guest_responses.questions(row.get("owner_answers") or []):
    words = [*(answer.get("selected") or []), *([answer["text"]] if answer.get("text") else [])]
    if words:
      who = answer.get("author") or ("Another participant" if answer.get("by") == "participant" else owner)
      given.append((who, f"Answered “{answer.get('prompt')}”: {'; '.join(map(str, words))}"))
  return given


def _when(row: dict) -> str | None:
  ts = row.get("ts")
  return datetime.fromtimestamp(ts / 1000, UTC).isoformat(timespec="seconds") if isinstance(ts, int) else None


def _open_questions(db: Session, chat: models.Chat, owner: str) -> list[dict]:
  from app.owner_input_requests import owner_requests
  asked = []
  for entry in guest_responses.questions(owner_requests(db, chat)):
    person = entry.get("for") or {}
    asked.append({
      "question": entry.get("prompt"),
      "for": person.get("handle") or (owner if person.get("role") == "owner" else "anyone"),
      "options": [option.get("label") for option in entry.get("options") or []],
    })
  return asked


def _newest_first(history, below: int):
  """``(position, row)`` from ``below`` down, decoding only what is read."""
  while below > 0:
    start = max(0, below - _ROWS_AT_A_TIME)
    yield from zip(range(below - 1, start - 1, -1), reversed(history[start:below]))
    below = start


def read_back(db: Session, chat: models.Chat, *, before: int | None = None) -> dict:
  """The chat's newest messages in the order they were said, or those before
  the ``before`` an earlier read gave. ``before`` in the answer is null once
  the beginning was read. The newest read also names the open questions, and
  whether the chat's agent is still writing."""
  from app.chat import is_chat_running
  share = db.get(models.ChatShare, chat.id)
  owner = chat_authors.clean_handle(share.owner_handle if share else None) or chat_authors.OWNER_FALLBACK_HANDLE
  unstamped = {"handle": owner, "role": "owner"}
  transcript_rows.pin_read_snapshot(db)
  messages: list[dict] = []
  history = transcript_rows.history(chat)
  room, earlier = READ_CHARS, None
  rows = _newest_first(history, len(history) if before is None else min(before, len(history)))
  if before is None:
    # Sent while the agent writes: everyone in the chat already sees them.
    waiting = [(len(history), row) for row in chat.pending_messages or []]
    rows = itertools.chain(reversed(waiting), rows)
  for seq, row in rows:
    spoken = said(row, unstamped)
    lines = [(_name(spoken[0], owner), spoken[1])] if spoken else _answers(row, owner)
    if not lines:
      continue
    size = sum(len(text) for _who, text in lines)
    if messages and (len(messages) >= READ_MESSAGES or size > room):
      earlier = messages[-1]["seq"]
      break
    room -= size
    messages.extend(
      {"seq": seq, "at": _when(row), "from": who, "text": text} for who, text in reversed(lines)
    )
  return {
    "title": chat.title or "Chat",
    "messages": [{key: value for key, value in message.items() if key != "seq"} for message in reversed(messages)],
    "before": earlier,
    **({"open_questions": _open_questions(db, chat, owner), "agent_is_writing": is_chat_running(chat.id)}
       if before is None else {}),
  }
