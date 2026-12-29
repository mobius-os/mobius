"""What an agent's message shows someone other than its owner.

An agent's message holds two things: the work it did (thinking, tool calls and
what they returned, what it looked at, helpers) and its reply (its words, the
files it hands over, a question, an error that ended it). The owner can open
the work; it runs on her Möbius, over her files and Memory, so it is hers.
Anyone else she lets read the chat gets the reply, and one ``work`` marker
where a run of steps was, so their screen can say the agent worked without
saying on what. A run in which it only thought or kept its own records is
marked ``minor``: the words before it may then be the answer, not a note on
the way to one (``foldFinishedReply`` in the shell).

The one place that decides this, for a shared chat's guests
(``guest_responses``) and its public link (``chat_public_view``). A kind of
block listed nowhere is work.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Iterable, Iterator
from urllib.parse import unquote

from sqlalchemy.orm import Session

from app import models
from app.agent_activity import control_tool_name
from app.chat_media_dimensions import MEDIA_FILENAME
from app.chat_transcript import materialized_messages, redundant_interaction_tool_indexes, stands_alone
from app.events import card_message

REPLY_BLOCKS = frozenset({
  "text", "question", "secure_input", "error", "generated_files",
  # Live only: separates one passage of the reply from the next.
  "text_boundary",
})
WORK = "work"
# Besides thinking: marks in the transcript that are no step of the agent's.
_MINOR_ITEMS = frozenset({
  "thinking", "context_compaction", "context_compacting", "helper_result", "goal_history",
})
# The shell's BOOKKEEPING (activityGrouping.js), by the tools' own names.
_MINOR_TOOLS = frozenset({
  "promote_goal", "update_goal", "update_goal_tasks", "read_goal",
  "declare_wait", "wait_for_decision", "cancel_wait",
  "owner_input", "request_question", "request_approval", "request_secret", "request_key",
  "request_deletion_confirmation",
  "claim_agent_work", "finish_agent_work", "read_work_claim",
  "memory_search", "memory_read", "memory_remember",
  "checkpoint_chat", "reflection_log_friction",
})

IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
               ".gif": "image/gif", ".webp": "image/webp", ".avif": "image/avif"}


def minor(step: Any) -> bool:
  """Whether a saved step, or the live event that begins one, says nothing
  about the words before it: thinking, bookkeeping, or a failed call to a
  connected service, which the owner sees beside her folded work."""
  if not isinstance(step, dict):
    return False
  if step.get("type") == "activity":
    # A saved run lists every kind of step it holds.
    entries = step.get("entries")
    return bool(entries) and all(
      isinstance(entry, dict) and minor(entry.get("item")) for entry in entries
    )
  tool = step.get("tool")
  return (
    step.get("type") in _MINOR_ITEMS or step.get("routine") is True
    or tool == "TodoWrite" or control_tool_name(tool) in _MINOR_TOOLS or stands_alone(step)
  )


def marker(is_minor: bool) -> dict:
  return {"type": WORK, **({"minor": True} if is_minor else {})}


def blocks(items: Iterable[Any]) -> list[dict]:
  """The reply's blocks, in place, with each run of work as one marker. The
  call behind a card that is shown is that card, not a step before it."""
  items = [item for item in items if isinstance(item, dict)]
  carded = redundant_interaction_tool_indexes(items)
  shown: list[dict] = []
  for index, item in enumerate(items):
    if index in carded:
      continue
    if item.get("type") in REPLY_BLOCKS:
      shown.append(item)
    elif not shown or shown[-1].get("type") != WORK:
      shown.append(marker(minor(item)))
    elif not minor(item):
      shown[-1] = marker(False)
  return shown


def is_reply(row: Any) -> bool:
  """Whether a row is a message the agent wrote to the people in the chat, not
  one the platform keeps for the agent (a summary of the chat, a hidden row)."""
  return (
    isinstance(row, dict) and row.get("role") == "assistant"
    and row.get("kind") is None and not row.get("hidden")
  )


def prose(row: Any) -> str:
  """The reply's words. What it wrote before and after a tool call are
  paragraphs of their own, as the chat shows them; empty for any other row."""
  if not is_reply(row):
    return ""
  if isinstance(row.get("blocks"), list):
    parts = (
      block["content"].strip() for block in row["blocks"]
      if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("content"), str)
    )
    return "\n\n".join(part for part in parts if part)
  content = row.get("content")
  return content.strip() if isinstance(content, str) else ""


def media_ref(chat_id: str) -> re.Pattern[str]:
  """A markdown image or link to one of this chat's own media files. The name
  is as written there: percent-encoded where it has to be."""
  return re.compile(rf"/api/chats/{re.escape(chat_id)}/media/({MEDIA_FILENAME})")


def _replies(chat: models.Chat) -> Iterator[dict]:
  """Every reply, the one being written now first."""
  from app.chat_event_sink import get_active_sink
  sink = get_active_sink(chat.id)
  if sink is not None:
    yield {"role": "assistant", "blocks": list(sink.assistant_blocks)}
  yield from (row for row in reversed(materialized_messages(chat)) if is_reply(row))


def _card_messages(row: dict) -> Iterator[str]:
  """What the reply says above its cards."""
  return (
    card_message(block) for block in row.get("blocks") or []
    if isinstance(block, dict) and block.get("type") == "question"
  )


def shows_media(db: Session, chat_id: str, name: str, *, cards: bool = True) -> bool:
  """Whether a reply displays or links this file of the chat's media. The rest
  of that folder is what the agent looked at while it worked. A person's own
  words never count: typed text could name any file there. ``cards`` is off
  for a reader who isn't shown them."""
  chat = db.get(models.Chat, chat_id)
  if chat is None:
    return False
  linked = media_ref(chat_id)
  return any(
    unquote(match[1]) == name
    for row in _replies(chat) for text in (prose(row), *(_card_messages(row) if cards else ()))
    for match in linked.finditer(text)
  )


def shown_image(db: Session, chat_id: str, name: str) -> Path | None:
  """The file of an image the public page displays, else None."""
  if Path(name).suffix.lower() not in IMAGE_TYPES or not shows_media(db, chat_id, name, cards=False):
    return None
  from app.config import get_settings
  base = (Path(get_settings().data_dir) / "chats" / chat_id / "media").resolve()
  path = (base / name).resolve()
  return path if path.parent == base and path.is_file() else None
