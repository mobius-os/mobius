"""What a shared chat's guest is sent.

The counterpart of ``guest_requests``: a guest's answer is rebuilt from an
allow-list, never passed on as the owner's would be. One rule decides it: a
guest reads what people and the agent say to each other, and what their
screen needs to draw it. The agent's work (``reply_view``), its Goals, waits,
helpers and notes, what a reply cost, model settings, approvals and secret
requests, provider threads and other chats stay the owner's.

- ``CHAT_FIELDS`` / ``CHAT_WITHHELD``: the chat's detail and runtime reads;
- ``ROW_FIELDS``: one message;
- ``CONVERSATION_EVENTS`` / ``CONTROL_EVENTS`` / ``WORK_EVENTS`` /
  ``WITHHELD_EVENTS``: the chat's live stream;
- ``SYSTEM_EVENTS``: the shell's stream, for this chat.

A field or event listed nowhere is not sent. The ``WITHHELD`` lists are never
read here: they make leaving something out a decision, which
``test_shared_chat_guest_responses`` checks against the real responses.
"""
from __future__ import annotations

import json
from typing import Any, Iterable

from fastapi.responses import JSONResponse

from app import reply_view
from app.chat_transcript import QUESTION_TOOLS
from app.continuations import GUEST_SIDE_KINDS

CHAT_FIELDS = frozenset({
  "id", "title", "updated_at",
  "messages", "total", "offset", "requested_anchor_found", "lifecycle_projection_key",
  "pending_messages", "pending_revision", "pending_question_id",
  "running", "compacting", "run_id", "run_status", "runtime_revision",
  "active_assistant_message_id", "recovery_run_id", "continuation_wait",
  "has_assistant_turns", "agent_unseen_count", "handoff",
  # Already narrowed for a guest where they are built (``questions_only``).
  "owner_requests", "owner_block_run_id", "owner_requests_version",
  "guest_may_stop",
  # How a paused turn's card reads: which provider paused, and whether it
  # continues by itself.
  "provider", "auto_resume_on_limit",
})
CHAT_WITHHELD = frozenset({
  "goal", "active_goal_objective", "waits", "turn_results", "background_helpers",
  "agent_settings_json", "effective_agent_settings", "provider_switch_locked",
  "session_id", "title_locked", "pinned_at", "created_by_app_id", "project", "branch_origin",
  "helper_delegation_id", "helper_parent_chat_id", "helper_status",
})

ROW_FIELDS = frozenset({
  "role", "id", "cid", "ts", "run_ended_ts", "kind", "hidden", "content", "blocks",
  "attachments", "media_dimensions", "continuation_reason", "source_work_id",
  "steered", "provider_batch", "owner_answers", "owner_unanswered", "owner_block_run_id",
  "answered_during_run",
  # Server-side fields the chat screen reads: a row's author, the rows a
  # combined turn was made of, and what tells whether it releases held ones.
  "_author", "_messages", "_consumed_cids", "_pending_revision",
  "_owner_input_at", "_initiated_by_app_id", "_browser_grant_id",
})
# Why a paused or interrupted reply went on: a line of its own on screen.
_CONTINUATIONS = frozenset({"continuation", "auto_continuation"})

# What is said, as it is written: sent whole.
CONVERSATION_EVENTS = frozenset({
  "catch_up_done", "assistant_identity",
  "text", "text_final", "text_boundary", "generated_file",
  "question", "answers_applied", "error",
  "secure_input_request", "secure_input_filled", "secure_input_consuming", "secure_input_settled",
})
# What moves the screen along: only these fields.
CONTROL_EVENTS = {
  "stream_snapshot": frozenset({"items", "assistant_message_id"}),
  "done": frozenset({"run_ended_ts"}),
  "queued_turn_starting": frozenset({"ts", "message"}),
  "steered_into_turn": frozenset({
    "messages", "pending_revision", "assistant_message_id", "sealed_items",
    "next_assistant_message_id", "items",
  }),
  "steer_delivery_failed": frozenset({"consume_pending_cids"}),
  "owner_requests_changed": frozenset({"requests", "hidden", "block_run_id", "requests_version"}),
  "chat_run_started": frozenset({"chatId"}),
  "chat_run_finished": frozenset({"chatId"}),
}
# A step begins: the guest is told that, not which one (``Stream``).
WORK_EVENTS = frozenset({"thinking", "tool_start", "context_compacting"})
WITHHELD_EVENTS = frozenset({
  # The rest of a step.
  "thinking_final", "tool_input", "tool_output", "tool_sources", "tool_end",
  "viewed_image", "skill_loaded", "context_compacted", "build_phase",
  "task_start", "task_progress", "task_done",
  "context_usage", "session_init",
  # The owner's workspace, not this chat.
  "app_updated", "theme_updated",
})
SYSTEM_EVENTS = {
  "chat_run_started": frozenset({"chatId"}),
  "chat_run_finished": frozenset({"chatId"}),
  "chat_wait_changed": frozenset({"chatId"}),
}


def questions_only(projection: dict[str, Any]) -> dict[str, Any]:
  """``owner_projection`` for a guest: approvals, secret requests and restarts
  are the owner's to see and settle."""
  return {**projection, "requests": questions(projection["requests"])}


def questions(entries: Iterable[Any]) -> list[dict]:
  """Of open or answered requests, the questions. An answered one says what it
  was in ``asked``."""
  return [
    entry for entry in entries
    if isinstance(entry, dict) and (entry.get("asked") or entry).get("kind") == "question"
  ]


def _said_here(message: dict) -> bool:
  """Whether a person, or a guest's own agent, said this row before the others."""
  kind = message.get("kind")
  return (
    message.get("role") == "user" and (kind is None or kind in GUEST_SIDE_KINDS)
    and not message.get("hidden") and not message.get("_agent_input")
  )


def row(message: Any) -> Any:
  """One message row. Only what a person wrote, what a guest's own agent said
  and what the agent replied keep their words. A row the platform or another
  agent wrote for the agent keeps its place, for what is drawn from it,
  without them."""
  if not isinstance(message, dict):
    return message
  shown = {key: value for key, value in message.items() if key in ROW_FIELDS}
  for key in ("owner_answers", "owner_unanswered"):
    if isinstance(shown.get(key), list):
      shown[key] = questions(shown[key])
  if reply_view.is_reply(message):
    if isinstance(shown.get("blocks"), list):
      shown["blocks"] = reply_view.blocks(shown["blocks"])
  elif _said_here(message):
    # Typed text could name a picture only the agent looked at.
    if isinstance(shown.get("media_dimensions"), dict):
      shown["media_dimensions"] = {
        path: size for path, size in shown["media_dimensions"].items() if "/media/" not in path
      }
  else:
    shown.pop("blocks", None)
    shown.pop("media_dimensions", None)
    shown["content"] = ""
    if message.get("kind") not in _CONTINUATIONS:
      shown["hidden"] = True
      shown.pop("attachments", None)
  if isinstance(shown.get("_messages"), list):
    # A turn's combined row repeats what its rows say, so it is rebuilt from
    # them as a guest reads them.
    shown["_messages"] = rows(shown["_messages"])
    said = [part for part in shown["_messages"] if not part.get("hidden")]
    shown["content"] = "\n".join(part["content"] for part in said if part.get("content"))
    shown.pop("attachments", None)
    if files := [file for part in said for file in part.get("attachments") or []]:
      shown["attachments"] = files
  return shown


def rows(messages: Iterable[Any]) -> list:
  return [row(message) for message in messages]


def chat(response: dict[str, Any]) -> dict[str, Any]:
  """The chat's detail or runtime read."""
  shown = {key: value for key, value in response.items() if key in CHAT_FIELDS}
  for key in ("messages", "pending_messages"):
    if key in shown:
      shown[key] = rows(shown[key])
  if isinstance(shown.get("handoff"), dict):
    # Whether it goes on by itself, not which Goal or hold it waits on.
    shown["handoff"] = {key: shown["handoff"].get(key) for key in ("kind", "reason")}
  return shown


class Stream:
  """The chat's live stream as one guest is sent it, event by event."""

  def __init__(self) -> None:
    # The marker of the run of steps going on, once the guest was told of it.
    self._work: dict | None = None

  def event(self, payload: dict[str, Any]) -> dict[str, Any] | None:
    """The event as a guest is sent it, or None when it isn't theirs."""
    kind = payload.get("type")
    if kind in WORK_EVENTS:
      # A question's own call is its card.
      if payload.get("tool") in QUESTION_TOOLS:
        return None
      # Told once for the run, and again if it turns out to be more than minor.
      minor = reply_view.minor(payload)
      if self._work and (minor or not self._work.get("minor")):
        return None
      self._work = reply_view.marker(minor)
      return self._work
    if kind in CONVERSATION_EVENTS:
      self._work = None
      return payload
    shown = _listed(payload, CONTROL_EVENTS)
    if shown is None:
      return None
    if kind == "owner_requests_changed":
      return questions_only(shown)
    for key in ("items", "sealed_items"):
      if isinstance(shown.get(key), list):
        shown[key] = reply_view.blocks(shown[key])
    if kind in ("stream_snapshot", "steered_into_turn"):
      last = (shown.get("items") or [{}])[-1]
      self._work = last if last.get("type") == reply_view.WORK else None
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
