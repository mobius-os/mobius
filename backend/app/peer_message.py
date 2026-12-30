"""Bounded transcript metadata for Möbius peer-network sends.

Claude and Codex expose the same platform-owned MCP tools with different wire
names and result envelopes. This module is the single provider boundary for
recognizing those calls and reducing their results to the small, durable facts
the owner-facing transcript needs. Historic read markers remain displayable,
but next-turn context is now the only inbound delivery path.
"""

from __future__ import annotations

import json
from typing import Any

from app.chat_authors import COMMAND_TEXT
from app.context_budget import PEER_NOTE_CHARS, without_excerpt_marker
from app.agent_coordination import (
  MESSAGE_DELIVERIES as _DELIVERIES,
  MESSAGE_KINDS as _KINDS,
)
from app.continuations import DEPENDENCY_RESULT_MESSAGE_KIND, PEER_MESSAGE_WAKE_KIND
from app.tool_contract import (
  CLAIM_AGENT_WORK_TOOL, DECLARE_WAIT_TOOL, LIST_AGENTS_TOOL, OWNER_INPUT_TOOL, READ_MORE_TOOL,
  RETIRED_TOOLS, SEND_AGENT_MESSAGE_TOOL,
)


CLAUDE_SEND_TOOL = "mcp__mobius_control__send_agent_message"
CODEX_SEND_TOOL = "mobius_control:send_agent_message"

MAX_PEER_NOTES = 8
MAX_RESULT_MESSAGES = 200  # bounds both current receipts and historic markers
MAX_RESULT_CONTENT_ITEMS = 8
MAX_RESULT_ENVELOPE_CHARS = 512 * 1024
# The card shows a note whole within PEER_NOTE_CHARS, the display limit notes
# share with turn context. A longer note's receipt carries the agents' marked
# excerpt and truncated=true; the card drops the agent-facing marker and
# labels the excerpt for the owner (its marker's body_truncated) instead.
# The provider-handoff transcript stays tight regardless — a coordination note
# is summarized there, not reproduced in full, to protect the context budget.
MAX_COMPACTION_BODY_CHARS = 400
MAX_NAME_CHARS = 120
MAX_KIND_CHARS = 24
MAX_SEND_ID_CHARS = 64

DIRECTION_SEND = "send"
# Persisted transcripts may contain read markers created before inbound
# delivery became push-only. Keep their projection contract without exposing
# or recognizing a new model-facing read operation.
DIRECTION_READ = "read"

STATUS_SENDING = "sending"
STATUS_READING = "reading"
STATUS_SENT = "sent"
STATUS_RECEIVED = "received"
STATUS_EMPTY = "empty"
STATUS_FAILED = "failed"

_DEFAULT_KIND = "note"
# Kind taxonomy is owned by the coordination domain; import it so a new kind
# there can never be silently downgraded here.
_SEND_TOOLS = frozenset((CLAUDE_SEND_TOOL, CODEX_SEND_TOOL))
# Calls whose results can name another chat or quote what was written in it: its
# notes, the work it claimed, or a decision this chat followed there.
_NAMES_ABOUT_OTHER_CHATS = frozenset((
  SEND_AGENT_MESSAGE_TOOL, LIST_AGENTS_TOOL, READ_MORE_TOOL, CLAIM_AGENT_WORK_TOOL,
  OWNER_INPUT_TOOL, DECLARE_WAIT_TOOL,
))
# A saved chat keeps the name a tool had when it was called.
_ABOUT_OTHER_CHATS = frozenset(
  f"{server}{name}" for server in ("mcp__mobius_control__", "mobius_control:")
  for name in _NAMES_ABOUT_OTHER_CHATS.union(
    old for old, tool in RETIRED_TOOLS.items() if tool["replaced_by"] in _NAMES_ABOUT_OTHER_CHATS
  )
)
# The hidden rows that deliver a note, or the outcome of what a Goal followed.
_FROM_OTHER_CHATS = frozenset((PEER_MESSAGE_WAKE_KIND, DEPENDENCY_RESULT_MESSAGE_KIND))
_STATUSES = frozenset((
  STATUS_SENDING, STATUS_READING, STATUS_SENT, STATUS_RECEIVED,
  STATUS_EMPTY, STATUS_FAILED,
))


def peer_call_direction(tool_name: Any) -> str | None:
  """Return the shared action represented by a provider's exact tool name."""
  if tool_name in _SEND_TOOLS:
    return DIRECTION_SEND
  return None


def peer_message_from_call(tool_name: Any) -> dict | None:
  """Build the provisional marker visible while the MCP call is running."""
  direction = peer_call_direction(tool_name)
  if direction == DIRECTION_SEND:
    return {"direction": DIRECTION_SEND, "status": STATUS_SENDING}
  return None


def _from_another_chat(row: Any) -> bool:
  return isinstance(row, dict) and bool(row.get("hidden")) and row.get("kind") in _FROM_OTHER_CHATS


def without_notes(value: Any) -> Any:
  """Messages, blocks or a live event as someone else than the chat's author
  reads them (``agent_coordination.read_by_another``).

  A transcript keeps its own copies of notes, named for the author: the hidden
  row that delivered one, a card's names, and the results of calls about other
  chats. The notes this reader may see come with the chat's activity instead.
  The same goes for what a Goal followed in another chat: that it did, and how
  it ended, is all that is left. Rows and blocks stay, so positions in the
  transcript hold."""
  if isinstance(value, list):
    return [without_notes(item) for item in value]
  if not isinstance(value, dict):
    return value
  shown = {key: without_notes(item) for key, item in value.items()}
  if _from_another_chat(shown):
    shown["content"] = ""
  if any(_from_another_chat(part) for part in shown.get("_messages") or ()):
    # A turn's combined row repeats what its rows say.
    shown["content"] = "\n".join(part["content"] for part in shown["_messages"] if part.get("content"))
    shown.pop(COMMAND_TEXT, None)
  if "source_chat_title" in shown and "target_kind" in shown:
    # A followed decision or piece of work (``goal_dependencies.dependency_summary``).
    outcome = shown.get("outcome")
    shown |= {
      "condition": "Shared work", "source_chat_title": "Another chat", "truncated": False,
      "outcome": {"kind": outcome.get("kind")} if outcome else None,
    }
  marker = shown.get("peer_message")
  if isinstance(marker, dict):
    # A failed card's reason quotes the call's result, left out below.
    shown["peer_message"] = {
      key: [] if key in ("peers", "notes") else item
      for key, item in marker.items() if key != "reason"
    }
  if shown.get("tool") in _ABOUT_OTHER_CHATS and "output" in shown:
    shown["output"] = ""
    shown.pop("output_truncated", None)
  return shown


def calls_about_other_chats(value: Any) -> set[str]:
  """The ids of the calls in ``value`` whose results ``without_notes`` leaves
  out, for a result that is sent apart from its call."""
  if isinstance(value, list):
    return set().union(*(calls_about_other_chats(item) for item in value))
  if not isinstance(value, dict):
    return set()
  own = {value.get("tool_use_id")} if value.get("tool") in _ABOUT_OTHER_CHATS else set()
  return own.union(*(calls_about_other_chats(value.get(key)) for key in ("blocks", "items", "sealed_items")))


def event_without_notes(event: dict, calls: set[str]) -> dict:
  """``without_notes`` for one event of a live stream. ``calls`` holds that
  stream's calls about other chats: a result names only its call."""
  calls |= calls_about_other_chats(event)
  if event.get("type") == "tool_output" and event.get("tool_use_id") in calls:
    event = {**event, "content": ""}
  return without_notes(event)


def _clip(value: Any, limit: int) -> str:
  if not isinstance(value, str):
    return ""
  return value.strip()[:limit]


def _flatten(value: Any, limit: int) -> str:
  """Collapse ALL whitespace to single spaces, then clip.

  Used where a bounded string is spliced into a single logical line — a name in
  a header, or a note body joined into the provider-handoff transcript. An
  untrusted note body carrying "\\n\\nUSER:" must not be able to forge a turn in
  the compaction source, so newlines never survive there. The card keeps the
  raw (newline-preserving) body for display.
  """
  if not isinstance(value, str):
    return ""
  return " ".join(value.split())[:limit]


MAX_REASON_CHARS = 200


def _is_failure_exit(code: Any) -> bool:
  """A tool's own nonzero exit is the authoritative signal that it failed."""
  return isinstance(code, (int, float)) and not isinstance(code, bool) and code != 0


def _failure_reason(output: Any, exit_code: Any = None) -> str:
  """Extract a bounded, single-line failure reason from a tool result.

  Restores the observability the generic "Ran commands" block gave on expand:
  the owner most needs the error text exactly when a coordination call failed
  (e.g. "recipient is unavailable"). Bounded and whitespace-flattened.
  """
  data = _decode_object(output)
  if isinstance(data, dict):
    error = data.get("error")
    if isinstance(error, dict):
      message = _flatten(error.get("message"), MAX_REASON_CHARS)
      if message:
        return message
    if data.get("isError") and isinstance(data.get("content"), list):
      for item in data["content"][:MAX_RESULT_CONTENT_ITEMS]:
        text = item if isinstance(item, str) else (
          item.get("text") if isinstance(item, dict) else None
        )
        flattened = _flatten(text, MAX_REASON_CHARS)
        if flattened:
          return flattened
    # Codex serializes item.error as a TOP-LEVEL {"message": ...} object; a
    # success carries "messages", so a top-level "message" is unambiguously an
    # error.
    return _flatten(data.get("message"), MAX_REASON_CHARS)
  # Not JSON. A raw string is a reason ONLY when the tool's own exit proves it
  # failed (Claude MCP errors surface their message as plain content) — never
  # dump raw bytes from a merely-unparseable success.
  if _is_failure_exit(exit_code):
    return _flatten(output, MAX_REASON_CHARS)
  return ""


def _failed(direction: Any, output: Any, exit_code: Any = None) -> dict:
  marker = {"direction": direction, "status": STATUS_FAILED}
  reason = _failure_reason(output, exit_code)
  if reason:
    marker["reason"] = reason
  return marker


def _decode_object(value: Any) -> dict | None:
  """Decode one bounded JSON object without recursively chasing wrappers."""
  if isinstance(value, dict):
    return value
  if not isinstance(value, str) or len(value) > MAX_RESULT_ENVELOPE_CHARS:
    return None
  try:
    decoded = json.loads(value)
  except (ValueError, TypeError, RecursionError):
    return None
  return decoded if isinstance(decoded, dict) else None


def _result_payload(output: Any) -> dict | None:
  """Return the direct control result from a Claude or Codex MCP envelope.

  Claude normally supplies the control server's JSON text directly. Codex
  supplies an MCP result object whose authoritative object may be under
  ``structuredContent`` or inside a text content item. Inspect only one wrapper
  layer and a fixed number of content items so malformed provider output cannot
  create an unbounded parse walk.
  """
  root = _decode_object(output)
  if root is None:
    return None
  if isinstance(root.get("messages"), list):
    return root

  for key in ("structuredContent", "structured_content"):
    payload = _decode_object(root.get(key))
    if payload is not None and isinstance(payload.get("messages"), list):
      return payload

  content = root.get("content")
  if not isinstance(content, list):
    return None
  for item in content[:MAX_RESULT_CONTENT_ITEMS]:
    if isinstance(item, str):
      text = item
    elif isinstance(item, dict) and item.get("type") == "text":
      text = item.get("text")
    else:
      continue
    payload = _decode_object(text)
    if payload is not None and isinstance(payload.get("messages"), list):
      return payload
  return None


def _bounded_message_rows(messages: list[Any]) -> list[dict]:
  """Return displayable rows (one per valid message, up to the API page)."""
  rows = []
  for message in messages[:MAX_RESULT_MESSAGES]:
    if not isinstance(message, dict):
      continue
    raw = message.get("body")
    stripped = raw.strip() if isinstance(raw, str) else ""
    body = stripped[:PEER_NOTE_CHARS]
    # The platform contract requires a non-empty body. Do not manufacture an
    # expandable card from a malformed empty row.
    if not body:
      continue
    truncated = bool(message.get("truncated"))
    if truncated:
      body = without_excerpt_marker(body)
    rows.append({
      **message, "body": body,
      "body_truncated": truncated or len(stripped) > PEER_NOTE_CHARS,
    })
  return rows


def _safe_count(value: Any, minimum: int = 0) -> int:
  if isinstance(value, int) and not isinstance(value, bool) and value >= minimum:
    return min(value, MAX_RESULT_MESSAGES)
  return minimum


def _kind(value: Any) -> str:
  candidate = _clip(value, MAX_KIND_CHARS)
  return candidate if candidate in _KINDS else _DEFAULT_KIND


def _delivery(value: Any) -> str | None:
  candidate = _clip(value, MAX_KIND_CHARS)
  return candidate if candidate in _DELIVERIES else None


def bounded_peer_message(value: Any) -> dict | None:
  """Validate and re-bound a persisted marker before read-side projection."""
  if not isinstance(value, dict) or value.get("status") not in _STATUSES:
    return None
  status = value["status"]
  direction = value.get("direction")
  if direction not in (DIRECTION_SEND, DIRECTION_READ):
    return None
  if status in (STATUS_SENDING, STATUS_SENT) and direction != DIRECTION_SEND:
    return None
  if status in (STATUS_READING, STATUS_RECEIVED, STATUS_EMPTY) \
      and direction != DIRECTION_READ:
    return None

  if status == STATUS_SENT:
    peers: list[str] = []
    raw_peers = value.get("peers") if isinstance(value.get("peers"), list) else []
    for raw in raw_peers:
      name = _clip(raw, MAX_NAME_CHARS)
      if name and name not in peers:
        peers.append(name)
      if len(peers) >= MAX_PEER_NOTES:
        break
    marker = {
      "direction": DIRECTION_SEND,
      "status": STATUS_SENT,
      "peers": peers,
      "count": _safe_count(value.get("count"), len(peers)),
      "kind": _kind(value.get("kind")),
      "body": _clip(value.get("body"), PEER_NOTE_CHARS),
      "body_truncated": bool(value.get("body_truncated")),
      "broadcast": bool(value.get("broadcast")),
    }
    delivery = _delivery(value.get("delivery"))
    if delivery:
      marker["delivery"] = delivery
    for key in ("send_id", "run_id"):
      identity = _clip(value.get(key), MAX_SEND_ID_CHARS)
      if identity:
        marker[key] = identity
    return marker

  if status == STATUS_RECEIVED:
    notes: list[dict] = []
    source = value.get("notes") if isinstance(value.get("notes"), list) else []
    for note in source[:MAX_PEER_NOTES]:
      if not isinstance(note, dict):
        continue
      body = _clip(note.get("body"), PEER_NOTE_CHARS)
      if not body:
        continue
      bounded_note = {
        "sender": _clip(note.get("sender"), MAX_NAME_CHARS),
        "kind": _kind(note.get("kind")),
        "body": body,
        "body_truncated": bool(note.get("body_truncated")),
      }
      delivery = _delivery(note.get("delivery"))
      if delivery:
        bounded_note["delivery"] = delivery
      notes.append(bounded_note)
    return {
      "direction": DIRECTION_READ,
      "status": STATUS_RECEIVED,
      "count": _safe_count(value.get("count"), len(notes)),
      "notes": notes,
    }

  marker = {"direction": direction, "status": status}
  if status == STATUS_FAILED:
    reason = _flatten(value.get("reason"), MAX_REASON_CHARS)
    if reason:
      marker["reason"] = reason
  return marker


def settle_peer_message(
  pending: dict,
  output: Any,
  output_exit_code: Any = None,
) -> dict:
  """Settle a provisional marker from a completed provider tool result."""
  direction = pending.get("direction")
  if direction != DIRECTION_SEND:
    return _failed(direction, output, output_exit_code)
  if _is_failure_exit(output_exit_code):
    return _failed(direction, output, output_exit_code)

  data = _result_payload(output)
  if data is None:
    return _failed(direction, output)
  messages = data.get("messages")
  if not isinstance(messages, list):
    return _failed(direction, output)
  rows = _bounded_message_rows(messages)

  if not rows:
    return _failed(DIRECTION_SEND, output)
  peers: list[str] = []
  recipient_ids: set[str] = set()
  broadcast = bool(data.get("broadcast"))
  for index, message in enumerate(rows):
    if message.get("broadcast"):
      broadcast = True
    name = _clip(message.get("recipient_name"), MAX_NAME_CHARS)
    if name and name not in peers:
      peers.append(name)
    rid = message.get("recipient_chat_id")
    recipient_ids.add(rid if isinstance(rid, str) and rid else f"__row{index}")
  receipt_names = data.get("recipient_names")
  if isinstance(receipt_names, list):
    for raw_name in receipt_names[:MAX_RESULT_MESSAGES]:
      name = _clip(raw_name, MAX_NAME_CHARS)
      if name and name not in peers:
        peers.append(name)
  visible_peers = peers[:MAX_PEER_NOTES]
  # Count distinct recipient CHATS, not deduped display names: two chats can
  # share a title/task key, and an unresolved name must not collapse to one.
  count = _safe_count(
    data.get("recipient_count"),
    max(len(recipient_ids), len(visible_peers)),
  )
  first = rows[0]
  marker = {
    "direction": DIRECTION_SEND,
    "status": STATUS_SENT,
    "peers": visible_peers,
    "count": count,
    "kind": _kind(first.get("kind")),
    "body": first["body"],
    "body_truncated": bool(first.get("body_truncated")),
    "broadcast": broadcast,
  }
  delivery = _delivery(first.get("delivery"))
  if delivery:
    marker["delivery"] = delivery
  # The send's identity joins this card to its stored rows in the timeline.
  # A send id is unique only within its run, so the run is kept with it; the
  # join never relies on a recipient's name, which is resolved for its reader
  # when read.
  for key, field in (("send_id", "send_id"), ("run_id", "sender_run_id")):
    identity = _clip(first.get(field), MAX_SEND_ID_CHARS)
    if identity:
      marker[key] = identity
  return marker


def peer_message_compaction_lines(value: Any) -> list[str]:
  """Render bounded coordination facts for a provider-handoff transcript."""
  marker = bounded_peer_message(value)
  if marker is None:
    return []
  # Every interpolated value is whitespace-flattened: these lines are joined
  # into the provider-handoff transcript as `ROLE: content`, so an untrusted
  # note body must not be able to inject a newline and forge a turn.
  if marker["status"] == STATUS_SENT and marker.get("body"):
    peers = "the scope" if marker.get("broadcast") else ", ".join(
      _flatten(name, MAX_NAME_CHARS) for name in (marker.get("peers") or [])
    )
    destination = peers or "another agent"
    return [
      f"AGENT COORDINATION: sent {marker['kind']} to {destination}: "
      f"{_flatten(marker['body'], MAX_COMPACTION_BODY_CHARS)}"
    ]
  if marker["status"] == STATUS_RECEIVED:
    return [
      f"AGENT COORDINATION: received {note['kind']}"
      f"{' from ' + _flatten(note['sender'], MAX_NAME_CHARS) if note.get('sender') else ''}: "
      f"{_flatten(note['body'], MAX_COMPACTION_BODY_CHARS)}"
      for note in marker.get("notes") or []
    ]
  if marker["status"] == STATUS_FAILED:
    reason = marker.get("reason")
    if reason:
      return [f"AGENT COORDINATION: peer-message call failed: {reason}"]
    return ["AGENT COORDINATION: peer-message call failed"]
  return []
