"""What a shared chat's guest is sent.

The counterpart of ``guest_requests``: a guest's answer is rebuilt from an
allow-list, never passed on as the owner's would be. One rule decides it: a
guest reads the conversation (what people and the agent wrote, thinking,
tool calls and their output, the Goal's plan) and what their screen needs to
draw it. The owner's own side stays the owner's: what a reply cost, model
settings, approvals and secret requests, provider threads, and which other
chats exist. Something another chat told this one is part of the
conversation; which chat said it is not.

- ``CHAT_FIELDS`` / ``CHAT_WITHHELD``: the chat's detail and runtime reads;
- ``CONVERSATION_EVENTS`` / ``CONTROL_EVENTS`` / ``WITHHELD_EVENTS``: the
  chat's live stream;
- ``SYSTEM_EVENTS``: the shell's stream, for this chat;
- ``ROW_INTERNAL``: a message row's server-side (``_``) fields.

A field or event listed nowhere is not sent. The ``WITHHELD`` lists are never
read here: they make leaving something out a decision, which
``test_shared_chat_guest_responses`` checks against the real responses.
"""
from __future__ import annotations

import json
from typing import Any, Iterable

from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

CHAT_FIELDS = frozenset({
  "id", "title", "updated_at",
  "messages", "total", "offset", "requested_anchor_found", "lifecycle_projection_key",
  "pending_messages", "pending_revision", "pending_question_id",
  "running", "compacting", "run_id", "run_status", "runtime_revision",
  "active_assistant_message_id", "recovery_run_id", "continuation_wait",
  "has_assistant_turns", "agent_unseen_count", "handoff",
  "goal", "active_goal_objective",
  # Already narrowed for a guest where they are built (``questions_only``,
  # ``expose_session=False``).
  "owner_requests", "owner_block_run_id", "owner_requests_version",
  "waits", "background_helpers",
  "guest_may_stop",
  # How a paused turn's card reads: which provider paused, and whether it
  # continues by itself.
  "provider", "auto_resume_on_limit",
})
CHAT_WITHHELD = frozenset({
  "agent_settings_json", "effective_agent_settings", "provider_switch_locked",
  "session_id", "title_locked", "pinned_at", "created_by_app_id", "project", "branch_origin",
  "helper_delegation_id", "helper_parent_chat_id", "helper_status",
})

# The conversation as it is written: sent whole.
CONVERSATION_EVENTS = frozenset({
  "stream_snapshot", "catch_up_done", "assistant_identity",
  "text", "text_final", "text_boundary", "thinking", "thinking_final",
  "tool_start", "tool_input", "tool_output", "tool_sources", "tool_end",
  "viewed_image", "generated_file", "skill_loaded",
  "context_compacting", "context_compacted",
  "question", "answers_applied", "error",
  "secure_input_request", "secure_input_filled", "secure_input_consuming", "secure_input_settled",
})
# What moves the screen along: only these fields.
CONTROL_EVENTS = {
  "done": frozenset({"run_ended_ts"}),
  "task_start": frozenset({"task_id", "tool_use_id", "description", "task_type"}),
  "task_progress": frozenset({"task_id", "tool_use_id", "last_tool_name"}),
  "task_done": frozenset({"task_id", "tool_use_id", "status", "summary", "recall", "app_activity"}),
  "queued_turn_starting": frozenset({"ts", "message"}),
  "steered_into_turn": frozenset({
    "messages", "pending_revision", "assistant_message_id", "sealed_items",
    "next_assistant_message_id", "items",
  }),
  "steer_delivery_failed": frozenset({"consume_pending_cids"}),
  "owner_requests_changed": frozenset({"requests", "hidden", "block_run_id", "requests_version"}),
  "chat_run_started": frozenset({"chatId"}),
  "chat_run_finished": frozenset({"chatId"}),
  "build_phase": frozenset({"label", "ts"}),
}
WITHHELD_EVENTS = frozenset({
  "context_usage", "session_init",
  # The owner's workspace, not this chat.
  "app_updated", "theme_updated",
})
SYSTEM_EVENTS = {
  "chat_run_started": frozenset({"chatId"}),
  "chat_run_finished": frozenset({"chatId"}),
  "chat_wait_changed": frozenset({"chatId"}),
}

# Fields the chat screen reads on a row: its author, the rows a combined turn
# was made of, and what tells whether it releases held messages.
ROW_INTERNAL = frozenset({
  "_author", "_messages", "_consumed_cids", "_pending_revision",
  "_owner_input_at", "_initiated_by_app_id", "_browser_grant_id",
})

OTHER_CHAT = "Another chat"
# The names under which a projection of this chat's own Goal, waits or notes
# points at a different chat.
_OTHER_CHAT_IDS = frozenset({"source_chat_id", "source_question_id", "child_chat_id"})
_OTHER_CHAT_TITLES = frozenset({"source_chat_title"})


def questions_only(projection: dict[str, Any]) -> dict[str, Any]:
  """``owner_projection`` for a guest: approvals, secret requests and restarts
  are the owner's to see and settle."""
  return {**projection, "requests": _questions(projection["requests"])}


def _questions(entries: Iterable[Any]) -> list[dict]:
  """Of open or answered requests, the questions. An answered one says what it
  was in ``asked``."""
  return [
    entry for entry in entries
    if isinstance(entry, dict) and (entry.get("asked") or entry).get("kind") == "question"
  ]


def _without_other_chats(value: Any) -> Any:
  """``value`` with every pointer to a different chat unnamed, at any depth."""
  if isinstance(value, list):
    return [_without_other_chats(item) for item in value]
  if not isinstance(value, dict):
    return value
  return {
    key: None if key in _OTHER_CHAT_IDS else OTHER_CHAT if key in _OTHER_CHAT_TITLES
    else _without_other_chats(item)
    for key, item in value.items()
  }


def row(message: Any) -> Any:
  """One message row. A hidden row carries what the platform told the agent
  and is never drawn, so its text is left out; what is drawn from it stays."""
  if not isinstance(message, dict):
    return message
  shown = {key: value for key, value in message.items() if not key.startswith("_") or key in ROW_INTERNAL}
  if shown.get("hidden") and "content" in shown:
    shown["content"] = ""
  if isinstance(shown.get("_messages"), list):
    shown["_messages"] = rows(shown["_messages"])
  for key in ("owner_answers", "owner_unanswered"):
    if isinstance(shown.get(key), list):
      shown[key] = _questions(shown[key])
  for key in ("goal_summaries", "wait_summaries"):
    if key in shown:
      shown[key] = _without_other_chats(shown[key])
  if isinstance(shown.get("blocks"), list):
    shown["blocks"] = [
      _without_other_chats(block) if isinstance(block, dict) and block.get("type") == "goal_history" else block
      for block in shown["blocks"]
    ]
  return shown


def rows(messages: Iterable[Any]) -> list:
  return [row(message) for message in messages]


def chat(response: dict[str, Any]) -> dict[str, Any]:
  """The chat's detail or runtime read."""
  shown = {key: value for key, value in response.items() if key in CHAT_FIELDS}
  for key in ("messages", "pending_messages"):
    if key in shown:
      shown[key] = rows(shown[key])
  if "goal" in shown:
    shown["goal"] = _without_other_chats(shown["goal"])
  return shown


def event(payload: dict[str, Any]) -> dict[str, Any] | None:
  """One event of the chat's live stream, or None when it isn't a guest's."""
  kind = payload.get("type")
  if kind in CONVERSATION_EVENTS:
    return payload
  shown = _listed(payload, CONTROL_EVENTS)
  if shown is None:
    return None
  if kind == "owner_requests_changed":
    return questions_only(shown)
  if "message" in shown:
    shown["message"] = row(shown["message"])
  if "messages" in shown:
    shown["messages"] = rows(shown["messages"])
  return shown


def system_event(payload: dict[str, Any]) -> dict[str, Any] | None:
  """One event of the shell's stream about this chat, or None."""
  return _listed(payload, SYSTEM_EVENTS)


def _listed(payload: dict[str, Any], events: dict[str, frozenset[str]]) -> dict[str, Any] | None:
  fields = events.get(payload.get("type"))
  if fields is None:
    return None
  return {key: value for key, value in payload.items() if key == "type" or key in fields}


def receipt(payload: dict[str, Any]) -> dict[str, Any]:
  """What a guest's own send, answer, edit or removal answers with: every row
  in it, as a guest reads rows."""
  shown = dict(payload)
  for key in ("message", "pending_message"):
    if key in shown:
      shown[key] = row(shown[key])
  if isinstance(shown.get("pending_messages"), list):
    shown["pending_messages"] = rows(shown["pending_messages"])
  return shown


def sent(response: JSONResponse) -> JSONResponse:
  """``receipt`` for a response already built."""
  return JSONResponse(status_code=response.status_code, content=receipt(json.loads(response.body)))


def notes(db: Session, chat_id: str, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
  """Agents' notes and helper rows of this chat. A helper it started keeps its
  name, which the conversation says too; any other chat is ``OTHER_CHAT``, and
  no chat but this one keeps its id."""
  from app.agent_coordination import chats_outside

  ends = {
    str(item[f"{end}_chat_id"]) for item in items for end in ("sender", "recipient")
    if item.get(f"{end}_chat_id")
  }
  outside = chats_outside(db, chat_id, ends)
  shown = []
  for item in items:
    item = _without_other_chats(item)
    for end in ("sender", "recipient"):
      other = item.get(f"{end}_chat_id")
      if other and other != chat_id:
        item[f"{end}_chat_id"] = None
        if other in outside:
          item[f"{end}_name"] = OTHER_CHAT
        if end == "sender":
          item["sender_run_id"] = None
    shown.append(item)
  return shown
