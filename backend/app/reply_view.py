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

from sqlalchemy.orm import Session

from app import models
from app.agent_activity import control_tool_name
from app.chat_transcript import materialized_messages, redundant_interaction_tool_indexes

REPLY_BLOCKS = frozenset({
  "text", "question", "secure_input", "error", "generated_files",
  # Live only: separates one passage of the reply from the next.
  "text_boundary",
})
WORK = "work"
_MINOR_ITEMS = frozenset({"thinking", "context_compaction", "context_compacting", "helper_result"})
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
_NAME = r"[A-Za-z0-9][A-Za-z0-9._-]{0,200}"


def minor(step: Any) -> bool:
  """Whether a saved step, or the live event that begins one, is only thinking
  or bookkeeping."""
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
    or tool == "TodoWrite" or control_tool_name(tool) in _MINOR_TOOLS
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
  """A markdown image or link to one of this chat's own media files."""
  return re.compile(rf"/api/chats/{re.escape(chat_id)}/media/({_NAME})")


def _passages(chat: models.Chat) -> Iterator[str]:
  """Every reply's words, the one being written now first."""
  from app.chat_event_sink import get_active_sink
  sink = get_active_sink(chat.id)
  if sink is not None:
    yield prose({"role": "assistant", "blocks": list(sink.assistant_blocks)})
  for row in reversed(materialized_messages(chat)):
    yield prose(row)


def shows_media(db: Session, chat_id: str, name: str) -> bool:
  """Whether a reply displays or links this file of the chat's media. The rest
  of that folder is what the agent looked at while it worked. A person's own
  words never count: typed text could name any file there."""
  chat = db.get(models.Chat, chat_id)
  if chat is None or not re.fullmatch(_NAME, name):
    return False
  linked = media_ref(chat_id)
  return any(match[1] == name for text in _passages(chat) for match in linked.finditer(text))


def shown_image(db: Session, chat_id: str, name: str) -> Path | None:
  """The file of an image a reply displays, else None."""
  if Path(name).suffix.lower() not in IMAGE_TYPES or not shows_media(db, chat_id, name):
    return None
  from app.config import get_settings
  base = (Path(get_settings().data_dir) / "chats" / chat_id / "media").resolve()
  path = (base / name).resolve()
  return path if path.parent == base and path.is_file() else None
