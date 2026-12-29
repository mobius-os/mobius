"""Event processing for agent chat responses.

Pure data transforms that accumulate streaming events into the
assistant message structure.  No I/O — extracted from chat.py for
testability and clarity.

Events for one tool retain start/input/output/end order, but providers may
batch or interleave several tools. Stable ``tool_use_id`` is authoritative;
position is only the compatibility path for older id-less events.
"""

import copy
import json
import re
import time
from dataclasses import dataclass, field
from typing import Literal

from app.providers import PROVIDERS
from app.tool_sources import (
  MAX_TOOL_SOURCES,
  enrich_tool_source,
  normalize_tool_sources,
)
from app.viewed_images import SNAPSHOT_NAME


# The canonical terminal subagent statuses the persisted block stores, matching
# the frontend reducer's vocabulary so live and reloaded chats render the same
# dot. The SDK's "completed" is normalized to "done"; "failed"/"killed"/"stopped"
# pass through. Anything else terminal-ish also collapses to "done" — the chip
# only distinguishes success from failure, and an unknown non-failure reads as
# done rather than as the failed (red) dot.
_TERMINAL_SUBAGENT_STATUSES = frozenset({"done", "failed", "killed", "stopped"})
_TOOL_OUTPUT_COMMON_KEYS = frozenset({
  "result", "content", "text", "summary", "output", "data",
})


def _normalize_subagent_status(status: str | None) -> str:
  """Map a raw task_done status onto the canonical chip vocabulary."""
  if status in ("failed", "killed", "stopped"):
    return status
  return "done"


# Extra fields an "error" event may carry through onto its persisted block.
# process_event otherwise reduces an error to {type, message}, which would
# strip the boot-set `resumable` flag and the pause descriptor. Whitelisted
# (not a blanket passthrough) so an unexpected event key can't silently pollute
# the durable transcript: `resumable` drives the one-tap Resume affordance
# (MsgContent), and `pause` is the single descriptor
# `chat_event_sink._pause_note` builds
# — {kind: 'restart'|'rate_limit'|'usage_limit', resets_at?, check_at?, parked_at?} — that
# ErrorCard reads to render the calm "Paused" family or the live "resets at …"
# limit card. Folding the whole classification into `pause` keeps this
# whitelist at TWO keys no matter how many pause facts exist, so it never grows
# a field again.
ERROR_PASSTHROUGH_FIELDS: tuple[str, ...] = (
  "resumable",
  "pause",
)


EventType = Literal[
  "text",
  "text_final",
  "thinking",
  "thinking_final",
  "text_boundary",
  "context_compacting",
  "context_compacted",
  "context_usage",
  "tool_start",
  "tool_input",
  "tool_output",
  "tool_sources",
  "tool_end",
  "viewed_image",
  "skill_loaded",
  "generated_file",
  "task_start",
  "task_progress",
  "task_done",
  "question",
  "answers_applied",
  "secure_input_request",
  "secure_input_filled",
  "secure_input_consuming",
  "secure_input_settled",
  "queued_turn_starting",
  "catch_up_done",
  "error",
  "done",
  "session_init",
]

SYSTEM_EVENT_TYPES: frozenset[str] = frozenset({
  "theme_updated",
  # Internal lifecycle event emitted after explicit app apply has committed its
  # first runnable bundle. It refreshes app identity/list state; the separate
  # app_preview_ready action owns workspace placement.
  "app_created",
  # Emitted after any explicit app apply commits a coherent runnable revision.
  # Shell reveals the app beside the requesting chat (or activates its phone
  # tab) so later app_updated revisions are visible as they live-swap.
  "app_preview_ready",
  # Explicit agent-initiated "open this in the partner's workspace" request
  # (split-pane design §6.3). The agent POSTs it with a typed item + optional
  # source + placement/activation; Shell confirms the item exists, then routes
  # it through the same pane-aware resolver as app_preview_ready. itemKind
  # settings instead navigates to Settings (optionally one section). Like that
  # preview action it is system-bus-only (an action must never replay).
  "open_item",
  "app_updated",
  "app_build_failed",
  "shell_rebuilding",
  "shell_rebuilt",
  "shell_apply_now",
  "shell_rebuild_failed",
  "chat_run_started",
  "chat_run_finished",
  # The building agent POSTs `build_phase` at each milestone (unlike
  # `app_built`, which the backend derives from app_updated and never
  # accepts on the wire), so it must be a recognized type here or the
  # NotifyBody validator rejects the POST. Its delivery is chat-scoped —
  # notify.py routes it onto the building chat's broadcast alone, never the
  # system fan-out.
  "build_phase",
  # Durable Goal-plan snapshots are chat-local and replay-safe. The API writes
  # the snapshot before emitting this event; reconnect can always recover it
  # from GET /api/chats/<id>/goal-plan.
  "goal_plan_updated",
})


def _join_text_parts(parts: list[str]) -> str:
  """Join persisted text blocks without inventing duplicate whitespace."""
  out = ""
  for content in parts:
    if not content:
      continue
    if not out:
      out = content
    elif out[-1].isspace() or content[0].isspace():
      out += content
    else:
      out += "\n\n" + content
  return out


def _event_ts_ms(event: dict) -> int | None:
  """Return a normalized event timestamp when the runner supplied one."""
  try:
    return int(event["ts"])
  except (KeyError, TypeError, ValueError):
    return None


def _close_trailing_thinking(assistant_blocks: list) -> None:
  """Mark the latest thinking run closed without changing persisted shape."""
  if assistant_blocks and assistant_blocks[-1].get("type") == "thinking":
    assistant_blocks[-1]["_thinking_closed"] = True


def _tool_block_for_sources(assistant_blocks: list, tool_use_id) -> dict | None:
  """The tool block a `tool_sources` event belongs to.

  Prefer an exact `tool_use_id` match so batched searches each keep their own
  results. Events with no id (a provider that does not stamp one, or a
  transcript recorded before the id was carried) fall back to the historical
  last-WebSearch behaviour rather than dropping the sources.
  """
  if tool_use_id:
    for blk in reversed(assistant_blocks):
      if (blk.get("type") == "tool"
          and blk.get("tool") == "WebSearch"
          and blk.get("tool_use_id") == tool_use_id):
        return blk
    # An explicit id is authoritative. Falling back would silently attach one
    # search's sources to a different search (or to a non-search tool whose id
    # was accidentally stamped on the event).
    return None
  for blk in reversed(assistant_blocks):
    if blk.get("type") == "tool" and blk.get("tool") == "WebSearch":
      return blk
  return None


def _merge_sources(existing, incoming) -> list:
  """Bounded source union, preserving order and enriching weak duplicates.

  Merging (rather than replacing) keeps a block correct when one search
  reports its results across more than one event, and stays idempotent under
  the catch-up burst, which replays every event from the start of the turn.
  """
  merged = [
    src for src in (existing or [])
    if isinstance(src, dict) and src.get("url")
  ][:MAX_TOOL_SOURCES]
  by_url = {src["url"]: src for src in merged}
  for src in incoming:
    if not isinstance(src, dict):
      continue
    url = src.get("url")
    if not url:
      continue
    current = by_url.get(url)
    if current is not None:
      enrich_tool_source(current, src)
      continue
    if len(merged) >= MAX_TOOL_SOURCES:
      continue
    merged.append(src)
    by_url[url] = src
  return merged


def _tool_block_for_event(assistant_blocks: list, tool_use_id) -> dict | None:
  """Resolve a tool event by stable id, with a safe legacy fallback."""
  if tool_use_id:
    for blk in reversed(assistant_blocks):
      if (blk.get("type") == "tool"
          and blk.get("tool_use_id") == tool_use_id):
        return blk
    # A legacy start may lack the id that a later output carries. Adopt it only
    # when there is exactly one possible open block; guessing among a batch
    # would corrupt a different tool's state.
    candidates = [
      blk for blk in assistant_blocks
      if (blk.get("type") == "tool"
          and blk.get("status") != "done"
          and not blk.get("tool_use_id"))
    ]
    if len(candidates) == 1:
      candidates[0]["tool_use_id"] = tool_use_id
      return candidates[0]
    return None
  for blk in reversed(assistant_blocks):
    if blk.get("type") == "tool" and blk.get("status") != "done":
      return blk
  return None


def _persisted_block(block: dict) -> dict:
  """Drop live-only reducer metadata from a block before storage."""
  persisted = dict(block)
  if block.get("type") == "text":
    # Provider item identity is only needed while interleaved live events are
    # being reduced. The finished transcript keeps plain text blocks.
    persisted.pop("text_item_id", None)
    return persisted
  if block.get("type") != "thinking":
    return block
  persisted.pop("_thinking_start_ts", None)
  persisted.pop("_thinking_closed", None)
  persisted.pop("_thinking_segment_id", None)
  persisted.pop("_thinking_segments", None)
  return persisted


# Event types that begin (or belong to) a DIFFERENT visible content block and
# therefore legitimately END a trailing thinking run. This is EXACTLY the set of
# branches below that can APPEND a new sibling block: text, text_final, text_boundary,
# context_compacting, context_compacted, tool_start, error, question,
# secure_input_request.
#
# Every OTHER event type must be TRANSPARENT to thinking coalescing:
#  - Bookkeeping events such as
#    context_usage / session_init / done / catch_up_done / queued_turn_starting. These
#    interleave BETWEEN successive thinking_delta events; closing the run on them
#    fragmented one continuous reasoning pass into dozens of ~1s "Thought for 1
#    second" blocks (even splitting mid-word). They change no block, so they must
#    not touch thinking structure.
#  - tool_input / tool_output / tool_sources / tool_end / viewed_image /
#    skill_loaded only MUTATE
#    an existing tool block. tool_start (which IS in this set) has already closed
#    thinking and made a tool the trailing block before any of these arrive, so a
#    later thinking auto-separates regardless.
_THINKING_INTERRUPTING_TYPES: frozenset[str] = frozenset({
  "text",
  "text_final",
  "text_boundary",
  "context_compacting",
  "context_compacted",
  "tool_start",
  "question",
  "secure_input_request",
  "error",
})


# -- tool-output reduction (contract rule 6) ------------------------------
# A tool_output larger than this is reduced to a bounded head+tail excerpt on
# the ONE event funnel (`chat_event_sink.ChatEventSink.publish`), so the live
# SSE wire,
# the catch-up replay, and the persisted Chat.messages blob all carry only the
# excerpt; the full text is stashed server-side keyed by tool_use_id and
# fetched lazily on expand. A round-trip costs more than a few KB, so small
# outputs stay whole.
TOOL_OUTPUT_INLINE_THRESHOLD = 4096
# Bytes kept from the start (preserves the start-anchored "Exit code N\n"
# failure head for a Claude bash result) and the end (the diagnostic tail the
# reader actually wants) of a carved plain-text output.
TOOL_OUTPUT_HEAD = 2048
TOOL_OUTPUT_TAIL = 1024
# A tool may publish a compact machine-readable receipt on its final line.
# Preserve that complete line when it is reasonably bounded; a plain tail slice
# can otherwise start halfway through the receipt and turn a successful result
# into an apparent failure.
TOOL_OUTPUT_FINAL_LINE_MAX = 8192
# Hard ceiling on the whole excerpt. Per-string carving handles the common shell
# envelope (one big stdout), but a JSON value with MANY small strings re-
# serializes near full size, which would defeat "bounded on the wire". When the
# re-serialized excerpt still exceeds this budget, fall back to a plain head+tail
# carve of the serialized string. That last carve can break JSON validity, but
# the exit code is already captured as a separate field (output_exit_code), so
# the failure chip is unaffected — only the inline preview's pretty rendering is,
# and the full valid text is one expand away. Generous enough that a realistic
# terminal envelope (stdout+stderr+exit_code) stays valid JSON.
TOOL_OUTPUT_EXCERPT_MAX = 16384
# Reasoning is normally tiny. Once a continuous run crosses this cap its full
# text moves to ``thinking_traces`` and every public/persisted surface carries
# metadata only. This is deliberately lower than tool output's cap: reasoning
# is collapsed by default and seldom needs to occupy the initial chat payload.
THINKING_INLINE_THRESHOLD = 1024
# Claude bash reports a failure as a start-anchored "Exit code N\n<stderr>"
# (a success is plain stdout with no prefix). Mirror toolResultFormat.js:27.
_TOOL_OUTPUT_EXIT_RE = re.compile(r"^Exit code (\d+)\r?\n")


def _shorten_text(s: str) -> str:
  """Head + marker + tail, preserving a bounded complete final line."""
  if len(s) <= TOOL_OUTPUT_HEAD + TOOL_OUTPUT_TAIL:
    return s
  head = s[:TOOL_OUTPUT_HEAD]
  tail = s[-TOOL_OUTPUT_TAIL:]
  trimmed = s.rstrip("\r\n")
  final_start = trimmed.rfind("\n") + 1
  final_suffix = s[final_start:]
  if (
    final_start > 0
    and final_start < len(s) - TOOL_OUTPUT_TAIL
    and len(final_suffix) <= TOOL_OUTPUT_FINAL_LINE_MAX
  ):
    tail = final_suffix
  shown = len(head) + len(tail)
  return f"{head}\n…[{len(s)} B total — {shown} shown, expand for full]…\n{tail}"


def _truncate_json_strings(value, depth: int = 0):
  """Return a copy of a parsed-JSON value with every long string field carved
  to a head+tail excerpt, so a re-serialization stays VALID JSON. This is how
  a shell envelope ({stdout, stderr, exit_code}) is truncated: the raw string
  is never cut mid-way (that breaks the JSON and loses the exit code); the
  inner stdout/stderr are shortened and small keys (exit_code) pass through."""
  if isinstance(value, str):
    return _shorten_text(value)
  if depth >= 6:
    return value
  if isinstance(value, dict):
    return {k: _truncate_json_strings(v, depth + 1) for k, v in value.items()}
  if isinstance(value, list):
    return [_truncate_json_strings(v, depth + 1) for v in value]
  return value


def _tool_output_exit_code(content: str, parsed):
  """Best-effort integer exit code, or None. A shell envelope carries it as a
  top-level exit_code/exitCode int; a Claude bash failure as the start-anchored
  'Exit code N\\n' head. Booleans are rejected (True == 1 in Python)."""
  if isinstance(parsed, dict):
    raw = parsed.get("exit_code")
    if raw is None:
      raw = parsed.get("exitCode")
    if isinstance(raw, bool):
      return None
    return raw if isinstance(raw, int) else None
  m = _TOOL_OUTPUT_EXIT_RE.match(content)
  return int(m.group(1)) if m else None


def _nested_tool_output_exit_code(content: str, parsed):
  """Read direct or common-wrapped output from one already-parsed value."""
  direct = _tool_output_exit_code(content, parsed)
  if direct is not None:
    return direct

  # Some providers wrap the real tool payload in one common single-key
  # envelope, sometimes as another JSON string. Match the bounded frontend
  # compatibility path so an old failed request cannot disappear only after
  # server-side projection.
  value = parsed
  for _depth in range(4):
    if not isinstance(value, dict) or len(value) != 1:
      return None
    key = next(iter(value))
    if key not in _TOOL_OUTPUT_COMMON_KEYS:
      return None
    value = value[key]
    if isinstance(value, str):
      stripped = value.lstrip()
      if stripped[:1] not in ("{", "["):
        return None
      try:
        value = json.loads(value)
      except (ValueError, TypeError):
        return None
    nested = _tool_output_exit_code("", value)
    if nested is not None:
      return nested
  return None


def tool_output_exit_code(content: object):
  """Return a typed command exit code from any supported tool envelope."""
  if not isinstance(content, str):
    return None
  parsed = None
  stripped = content.lstrip()
  if stripped[:1] in ("{", "["):
    try:
      parsed = json.loads(content)
    except (ValueError, TypeError):
      parsed = None
  return _nested_tool_output_exit_code(content, parsed)


def excerpt_tool_output(content: str):
  """Reduce a large tool_output string to (excerpt, full_len, exit_code).

  Envelope-aware: a JSON container is parsed, its inner strings carved, and
  re-serialized so it stays valid JSON with the exit code intact (the frontend
  failure chip and terminal rendering both depend on parseable JSON). A plain
  string keeps its head (the 'Exit code N' failure signal survives) and tail.
  Called only when len(content) > TOOL_OUTPUT_INLINE_THRESHOLD."""
  full_len = len(content)
  parsed = None
  stripped = content.lstrip()
  if stripped[:1] in ("{", "["):
    try:
      parsed = json.loads(content)
    except (ValueError, TypeError):
      parsed = None
  exit_code = _nested_tool_output_exit_code(content, parsed)
  if parsed is not None:
    excerpt = json.dumps(_truncate_json_strings(parsed), ensure_ascii=True)
    # Boundedness ceiling: a JSON value whose size is in its STRUCTURE (many
    # small strings) survives per-string carving near full size. Cap it with a
    # plain carve — the exit code is already in `exit_code`, so this costs only
    # JSON validity of the inline preview (the full text is fetched on expand).
    if len(excerpt) > TOOL_OUTPUT_EXCERPT_MAX:
      excerpt = _shorten_text(excerpt)
  else:
    excerpt = _shorten_text(content)
  return excerpt, full_len, exit_code


def _process_error_event(event: dict, assistant_blocks: list) -> bool:
  """Coalesce one terminal error while preserving question-tail semantics."""
  event_type = event.get("type")
  if event_type == "error":
    # Persist the error into the assistant transcript so users see
    # what went wrong when scrolling back. The same event is also
    # broadcast live for active SSE subscribers (the sink handles
    # both). Coalesce: a single error is enough — additional error
    # events on the same turn replace rather than stack.
    message = event.get("message", "") or ""
    # Carry the whitelisted extras through onto the persisted block,
    # LATEST-EVENT-WINS: a coalescing error event's extras replace the
    # block's wholesale — keys the new event omits are REMOVED, not kept.
    # A park error followed by a different terminal error must degrade to a
    # plain error, not keep rendering a stale "resets at …" card for a park
    # the backend never scheduled (or already superseded).
    extras = {
      key: event[key] for key in ERROR_PASSTHROUGH_FIELDS if key in event
    }
    # A planned restart can interrupt a runner that is blocked on a durable
    # AskUserQuestion. Keep that question as the transcript tail so it remains
    # answerable after reload, and do not offer a competing Resume button: the
    # answer is the continuation. Repeated restart events update the one marker
    # immediately before the trailing question run.
    restart_pause = (extras.get("pause") or {}).get("kind") == "restart"
    trailing_open_start = len(assistant_blocks)
    if restart_pause:
      while trailing_open_start > 0:
        block = assistant_blocks[trailing_open_start - 1]
        if block.get("type") != "question" or block.get("answers"):
          break
        trailing_open_start -= 1
    if restart_pause and trailing_open_start < len(assistant_blocks):
      extras.pop("resumable", None)
      marker = {
        "type": "error",
        "message": message,
        **extras,
      }
      previous_idx = trailing_open_start - 1
      if (
        previous_idx >= 0
        and assistant_blocks[previous_idx].get("type") == "error"
        and (
          assistant_blocks[previous_idx].get("pause") or {}
        ).get("kind") == "restart"
      ):
        assistant_blocks[previous_idx] = marker
      else:
        assistant_blocks.insert(trailing_open_start, marker)
      return True
    if (assistant_blocks
        and assistant_blocks[-1].get("type") == "error"):
      block = assistant_blocks[-1]
      block["message"] = message
      for key in ERROR_PASSTHROUGH_FIELDS:
        if key in extras:
          block[key] = extras[key]
        else:
          block.pop(key, None)
    else:
      assistant_blocks.append({
        "type": "error",
        "message": message,
        **extras,
      })
    return True

  return False


def _process_question_event(event: dict, assistant_blocks: list) -> bool:
  """Coalesce one durable question by provider-stable identity."""
  event_type = event.get("type")
  if event_type == "question":
    # Two partial deliveries for the same AskUserQuestion call may
    # straddle other events (a text token or tool boundary often
    # lands between them). Coalesce by stable identity — the SDK-
    # provided question id, falling back to the first question's
    # text — instead of "is the last block a question?". Adjacency-
    # based dedup left duplicate cards when anything interleaved.
    #
    # The runner now publishes a `question_id` (the PendingQuestion's
    # id) on the event. When present, stamp it on the block so the
    # answer routes can match the exact open question by identity
    # (fixing the wrong-block bug when two questions are open at once),
    # and prefer it as the coalescing key — it is the most stable
    # identity for the call, independent of the sub-questions' shape.
    # When absent (legacy/defensive), behaviour is unchanged: no
    # question_id key on the block and dedup by `question_block_key`.
    questions = event.get("questions", [])
    question_id = event.get("question_id")
    new_block = {"type": "question", "questions": questions}
    action_key = event.get("action_key")
    if isinstance(action_key, str) and action_key:
      new_block["action_key"] = action_key
    platform_action = event.get("platform_action")
    if isinstance(platform_action, dict):
      new_block["platform_action"] = copy.deepcopy(platform_action)
    message = card_message(event)
    if message:
      new_block["message"] = message
    # Answer delivery is fixed when the card is created, not by later partial
    # updates. Continuation cards have no provider future to keep alive.
    if event.get("response_mode") == "continuation":
      new_block["response_mode"] = "continuation"
      if isinstance(event.get("secure_input"), dict):
        new_block["secure_input"] = copy.deepcopy(event["secure_input"])
      # An agent's key ask (app/key_request_cards.py): names the vault request.
      if isinstance(event.get("key_request"), dict):
        new_block["key_request"] = copy.deepcopy(event["key_request"])
      # A shared-project removal card (app/deletion_cards.py).
      if event.get("deletion_confirmation") is True:
        new_block["deletion_confirmation"] = True
    if question_id:
      new_block["question_id"] = question_id
    key = question_block_key(new_block)
    for i, existing in enumerate(assistant_blocks):
      if (existing.get("type") == "question"
          and question_block_key(existing) == key):
        existing["questions"] = questions
        if question_id:
          existing["question_id"] = question_id
        if isinstance(action_key, str) and action_key:
          existing["action_key"] = action_key
        if isinstance(platform_action, dict):
          existing["platform_action"] = copy.deepcopy(platform_action)
        return True
    assistant_blocks.append(new_block)
    return True

  return False


_SECURE_INPUT_EVENT_TYPES = frozenset({
  "secure_input_request",
  "secure_input_filled",
  "secure_input_consuming",
  "secure_input_settled",
})
_SECURE_INPUT_TERMINAL_STATUSES = frozenset({
  "completed", "failed", "cancelled", "expired",
})
_SECURE_INPUT_ACTIVE_PHASE = {"pending": 0, "filled": 1, "consuming": 2}


def _secure_input_fields(fields) -> list[dict]:
  """Copy only safe prompt metadata onto a durable secure-input receipt."""
  safe: list[dict] = []
  for raw in fields if isinstance(fields, list) else []:
    if not isinstance(raw, dict):
      continue
    name = raw.get("name")
    label = raw.get("label")
    if not isinstance(name, str) or not name or len(name) > 48:
      continue
    if not isinstance(label, str) or not label or len(label) > 80:
      continue
    input_type = raw.get("type")
    autocomplete = raw.get("autocomplete")
    safe.append({
      "name": name,
      "label": label,
      "type": input_type if input_type in {"text", "password"} else "password",
      "autocomplete": (
        autocomplete
        if isinstance(autocomplete, str) and len(autocomplete) <= 64
        else "off"
      ),
    })
    if len(safe) >= 8:
      break
  return safe


def _process_secure_input_event(event: dict, assistant_blocks: list) -> bool:
  """Persist prompts and state while structurally excluding entered values."""
  event_type = event.get("type")
  request_id = event.get("request_id")
  if not isinstance(request_id, str) or not request_id or len(request_id) > 128:
    return False

  existing = next((
    block for block in reversed(assistant_blocks)
    if block.get("type") == "secure_input"
    and block.get("request_id") == request_id
  ), None)

  if event_type == "secure_input_request":
    title = event.get("title")
    description = event.get("description")
    receipt = {
      "type": "secure_input",
      "request_id": request_id,
      "mode": "reveal" if event.get("mode") == "reveal" else "sealed",
      "title": title[:80] if isinstance(title, str) else "Secure input",
      "description": (
        description[:240] if isinstance(description, str) else ""
      ),
      "fields": _secure_input_fields(event.get("fields")),
      "status": "pending",
    }
    if existing is None:
      assistant_blocks.append(receipt)
      return True
    # A replayed request refreshes safe prompt metadata without turning a
    # completed receipt back into a live form.
    receipt["status"] = existing.get("status", "pending")
    changed = any(existing.get(key) != value for key, value in receipt.items())
    existing.update(receipt)
    return changed

  if existing is None:
    return False
  if event_type == "secure_input_filled":
    status = "filled"
  elif event_type == "secure_input_consuming":
    status = "consuming"
  else:
    raw_status = event.get("status")
    status = (
      raw_status if raw_status in _SECURE_INPUT_TERMINAL_STATUSES else "failed"
    )
  current = existing.get("status", "pending")
  if current in _SECURE_INPUT_TERMINAL_STATUSES:
    return False
  if (
    status not in _SECURE_INPUT_TERMINAL_STATUSES
    and _SECURE_INPUT_ACTIVE_PHASE.get(status, 0)
      <= _SECURE_INPUT_ACTIVE_PHASE.get(current, 0)
  ):
    return False
  existing["status"] = status
  return True


_SUBAGENT_EVENT_TYPES = frozenset({"task_start", "task_done"})


def _process_subagent_event(event: dict, assistant_blocks: list) -> bool:
  """Persist monotonic helper lifecycle on its parent tool block."""
  event_type = event.get("type")
  if event_type in ("task_start", "task_done"):
    # Subagent observability (card 247): a background Task/Agent sub-task reports
    # its lifecycle as task_start / task_done, each carrying the tool_use_id of
    # the parent turn's Task tool call that spawned it. Enrich that block in
    # place so the persisted transcript carries the chip data for historical
    # chats (ToolBlock.jsx / SubagentChips read block["subagent"]); the same
    # events also drive the LIVE chip on the wire. Codex opens one synthetic
    # Task host per delegating turn and points each activation at it, so the
    # same persistence path serves both providers. Route-through-the-actor is
    # implicit: process_event mutates assistant_blocks and returns True, so the
    # sink's normal PersistTranscript/Finalize path persists it — this never
    # writes Chat.messages directly (the single-writer guardrail).
    #
    # Persist startedAt with the lifecycle receipt so a reloaded chat can keep
    # showing the helper's elapsed time. task_progress stays LIVE-ONLY: its
    # per-tick usage/last_tool_name is not worth persisting (it falls through to
    # `return False` below). A missing id, or a tool_use_id with no matching
    # block (unknown), no-ops so a stray event can never append a phantom block.
    task_id = event.get("task_id")
    if task_id is None:
      return False
    tool_use_id = event.get("tool_use_id")
    task_key = str(task_id)
    # Locate the helper by task_id FIRST, then fall back to the parent tool by
    # tool_use_id — mirroring the frontend reducer. This ordering is load-bearing
    # for the terminal task_updated path: a task stopped via TaskStop reports
    # "killed" as a task_done carrying tool_use_id null (claude_sdk_runner drops
    # it), so requiring a tool_use_id would leave the helper persisted as
    # "running" forever. A tool_use_id is required only to MATERIALIZE a
    # previously-unseen helper (a first sighting must know its parent block).
    target = None
    for blk in reversed(assistant_blocks):
      if (blk.get("type") == "tool"
          and isinstance(blk.get("subagent"), dict)
          and task_key in blk["subagent"]):
        target = blk
        break
    if target is None and tool_use_id:
      for blk in reversed(assistant_blocks):
        if (blk.get("type") == "tool"
            and blk.get("tool_use_id") == tool_use_id):
          target = blk
          break
    if target is None:
      return False
    # A manifest-declared app command may run as a background task. The sink
    # stamps its bounded receipt on task_done and it lands on the parent tool.
    if event_type == "task_done" and isinstance(event.get("recall"), dict):
      target["recall"] = event["recall"]
    if event_type == "task_done" and isinstance(event.get("app_activity"), dict):
      target["app_activity"] = event["app_activity"]
    subagent = target.setdefault("subagent", {})
    entry = subagent.setdefault(task_key, {
      "description": "",
      "status": "running",
      "summary": None,
      "startedAt": int(time.time() * 1000),
    })
    entry.setdefault("startedAt", int(time.time() * 1000))
    was_terminal = entry["status"] in _TERMINAL_SUBAGENT_STATUSES
    if event_type == "task_start":
      if event.get("description"):
        entry["description"] = event["description"]
      # The live reducer keeps the kind too; a reloaded row needs it to tell
      # an agent (it has a conversation to open) from a shell task.
      if event.get("task_type"):
        entry["task_type"] = str(event["task_type"])[:64]
      # A re-delivered start (catch-up replay, or an out-of-order start after
      # the done) must NOT downgrade an already-terminal helper back to running
      # — mirrors the frontend reducer's monotonic guard.
      if not was_terminal:
        entry["status"] = "running"
    elif not was_terminal:
      # Persist the CANONICAL terminal status so the stored block matches what
      # the live reducer produces (completed -> done); otherwise a reloaded chat
      # renders a succeeded helper with the failed dot.
      entry["status"] = _normalize_subagent_status(event.get("status"))
      if event.get("summary") is not None:
        entry["summary"] = event.get("summary")
    return True

  return False


_TOOL_EVENT_TYPES = frozenset({
  "tool_start", "tool_input", "tool_output", "tool_sources", "tool_end",
  "viewed_image", "skill_loaded", "generated_file",
})


def _process_tool_event(event: dict, assistant_blocks: list) -> bool:
  """Apply tool lifecycle/source events behind one family boundary."""
  event_type = event.get("type")
  if event_type == "tool_start":
    block = {
      "type": "tool",
      "tool": event.get("tool", ""),
      "input": event.get("input", ""),
      "output": "",
      "status": "running",
    }
    # Carry the tool's stable identity onto the block (contract rule 6) so a
    # reduced output can be fetched lazily by tool_use_id. Only stamp it when
    # the runner supplied one — a tokenless legacy/test event keeps the block
    # shape unchanged.
    tool_use_id = event.get("tool_use_id")
    if tool_use_id:
      block["tool_use_id"] = tool_use_id
    if isinstance(event.get("recall"), dict):
      block["recall"] = event["recall"]
    if event.get("routine") is True:
      block["routine"] = True
    if isinstance(event.get("app_activity"), dict):
      block["app_activity"] = event["app_activity"]
    if isinstance(event.get("peer_message"), dict):
      block["peer_message"] = event["peer_message"]
    if isinstance(event.get("edit_preview"), dict):
      block["edit_preview"] = event["edit_preview"]
    assistant_blocks.append(block)
    return True

  if event_type == "tool_input":
    # Backfill the input summary. Prefer an exact tool_use_id match (Codex
    # backfills a WebSearch query at completion, when several searches may be
    # in flight); older id-less events retain the earliest input-less fallback.
    def _apply_tool_input(blk: dict) -> None:
      blk["input"] = event.get("input", "")
      # A Memory lookup is identified from the command it runs (stamped on the
      # event by the sink). Carrying that marker onto the block is what lets the
      # turn name the recall while it is still running, and is the ONLY thing
      # that authorizes the later output phase to cite notes.
      if isinstance(event.get("recall"), dict):
        blk["recall"] = event["recall"]
      if isinstance(event.get("app_activity"), dict):
        blk["app_activity"] = event["app_activity"]
      if isinstance(event.get("peer_message"), dict):
        blk["peer_message"] = event["peer_message"]
      if isinstance(event.get("edit_preview"), dict):
        blk["edit_preview"] = event["edit_preview"]

    tool_use_id = event.get("tool_use_id")
    if tool_use_id:
      for blk in assistant_blocks:
        if (blk.get("type") == "tool"
            and blk.get("tool_use_id") == tool_use_id):
          _apply_tool_input(blk)
          return True
      candidates = [
        blk for blk in assistant_blocks
        if (blk.get("type") == "tool"
            and blk.get("status") != "done"
            and not blk.get("tool_use_id") and not blk.get("input"))
      ]
      if len(candidates) == 1:
        candidates[0]["tool_use_id"] = tool_use_id
        _apply_tool_input(candidates[0])
        return True
      return False
    for blk in assistant_blocks:
      if blk.get("type") == "tool" and not blk.get("input"):
        _apply_tool_input(blk)
        break
    return True

  if event_type == "tool_output":
    blk = _tool_block_for_event(assistant_blocks, event.get("tool_use_id"))
    if blk is not None:
      # Streaming deltas carry the output in chunks; the completing event can
      # arrive with an EMPTY payload when the provider omits its re-aggregated
      # copy (Codex's aggregatedOutput is optional). An empty completed payload
      # is not evidence that the output was empty — never erase what streamed.
      # A marked delta is the next piece of a running command's output: append
      # it, keeping a bounded tail until the completed item replaces it with the
      # (separately reduced and stashed) full text. Every other output replaces.
      if event.get("output_delta") is True:
        if event.get("content", ""):
          combined = (blk.get("output") or "") + event["content"]
          blk["output"] = combined[-TOOL_OUTPUT_INLINE_THRESHOLD:]
      elif event.get("content", ""):
        blk["output"] = event.get("content", "")
      # A tool_output the sink reduced (contract rule 6) carries a bounded
      # excerpt as `content` plus the metadata below; carry it onto the block
      # so the persisted transcript + wire agree and the frontend can fetch
      # the full text and read a failure exit code from a field, not a parse
      # of the possibly-carved excerpt. Absent fields leave the block shape
      # unchanged (a small, un-reduced output).
      exit_code = event.get("output_exit_code")
      if exit_code is not None:
        blk["output_exit_code"] = exit_code
      if event.get("output_truncated"):
        blk["output_truncated"] = True
        blk["output_full_len"] = event.get("output_full_len")
      # Settle a Memory lookup from "searching" to what it actually recalled.
      # The app prints its bounded result last, so it survives any head+tail
      # carving the sink performed before parsing.
      if isinstance(event.get("recall"), dict):
        blk["recall"] = event["recall"]
      if isinstance(event.get("app_activity"), dict):
        blk["app_activity"] = event["app_activity"]
      # Settle a peer-network exchange from "sending"/"reading" to what was
      # actually said/received (see chat_event_sink._stamp_peer_message).
      if isinstance(event.get("peer_message"), dict):
        blk["peer_message"] = event["peer_message"]
      # A successful command/MCP result can be the transport receipt for a
      # saved owner card. The sink validates that exact relationship before
      # stamping it; preserve the identity on the owning tool so presentation
      # can suppress transport without guessing from tool names or output.
      if isinstance(event.get("owner_card_question_id"), str):
        blk["owner_card_question_id"] = event["owner_card_question_id"]
      # A screenshot step names its saved chat-media picture (stamped by the
      # sink from the full result; see screenshot_steps).
      if isinstance(event.get("saved_image"), str):
        blk["saved_image"] = event["saved_image"]
      return True
    return False

  if event_type == "tool_sources":
    # This is the single event funnel feeding persistence, catch-up replay, and
    # live SSE. Normalize here even though both runners already do so, keeping a
    # future producer from bypassing the resource and URL-safety contract.
    sources = normalize_tool_sources(event.get("sources"))
    event["sources"] = sources
    if not sources:
      return False
    # Bind the result to the search that produced it, by id. A turn can run
    # several WebSearch calls in ONE batch, and their results then arrive back
    # to back while the LAST search block is the trailing one — so matching by
    # position alone drops every batch member's sources but the final one.
    target = _tool_block_for_sources(assistant_blocks, event.get("tool_use_id"))
    if target is None:
      return False
    target["sources"] = _merge_sources(target.get("sources"), sources)
    return True

  if event_type == "tool_end":
    blk = _tool_block_for_event(assistant_blocks, event.get("tool_use_id"))
    if blk is None:
      return False
    blk["status"] = "done"
    if "viewed_image_sha256" in event and blk.get("tool") == "ViewImage":
      digest = event["viewed_image_sha256"]
      if isinstance(digest, str):
        blk["viewed_image_sha256"] = digest
    return True

  if event_type == "viewed_image":
    # Codex records a view's model-bound image only after the view completes,
    # so the runner binds the chat snapshot of it once the turn has ended.
    # Exact id only: a snapshot must never be adopted by a different view.
    view_id = event.get("tool_use_id")
    blk = next((
      candidate for candidate in reversed(assistant_blocks)
      if view_id and candidate.get("type") == "tool"
      and candidate.get("tool_use_id") == view_id
    ), None)
    name = event.get("viewed_image_media")
    if (
      blk is None
      or blk.get("tool") != "ViewImage"
      or not isinstance(name, str)
      or not SNAPSHOT_NAME.fullmatch(name)
    ):
      return False
    blk["viewed_image_media"] = name
    return True

  if event_type == "skill_loaded":
    # Skill observability belongs to the tool that performed the read. Both
    # providers usually load skill files through Read/Bash rather than a
    # first-class Skill tool, so keep a small deduped receipt on the owning
    # running tool (matched by tool_use_id when available). The frontend
    # presents that same tool as one distinctive,
    # provider-neutral skill-read block; expanding it still reveals the raw
    # command/read details. A native Skill tool keeps its singular `skill`
    # field too, so its own row can name the skill directly.
    skill = str(event.get("skill") or "").strip()
    if not skill:
      return False

    target = _tool_block_for_event(
      assistant_blocks, event.get("tool_use_id"),
    )
    if target is None:
      # A repeated/replayed observation after the tool settled is idempotent
      # when the last tool already owns this receipt.
      latest_tool = next((
        blk for blk in reversed(assistant_blocks)
        if blk.get("type") == "tool"
      ), None)
      latest_skills = (
        latest_tool.get("skills") if isinstance(latest_tool, dict) else None
      )
      if isinstance(latest_skills, list) and skill in latest_skills:
        return False

    if target is not None:
      skills = target.get("skills")
      if not isinstance(skills, list):
        skills = []
      if skill not in skills:
        target["skills"] = [*skills, skill]
      if target.get("tool") == "Skill":
        target["skill"] = skill
      return True

    # Defensive fallback for provider/event-order drift: the observation must
    # stay visible even if no owning tool_start reached the reducer.
    assistant_blocks.append({
      "type": "tool",
      "tool": "Skill",
      "skill": skill,
      "skills": [skill],
      "input": "",
      "output": "",
      "status": "done",
    })
    return True

  if event_type == "generated_file":
    # Deliverables belong to the assistant turn, never to a guessed provider
    # tool. A dedicated block keeps the transcript contract identical across
    # providers and lets the UI render one handoff after the final text.
    name = event.get("name")
    if not isinstance(name, str) or not name:
      return False
    entry = {
      "name": name,
      "size": event.get("size"),
      "mime_type": event.get("mime_type"),
      "previewable": event.get("previewable") is True,
    }
    if isinstance(event.get("sha256"), str):
      entry["sha256"] = event["sha256"]
    # A native picture's runner knows (not guesses) the step that produced
    # it and its decoded size: the UI shows it beside that step in a frame
    # sized before any byte loads.
    source = event.get("source_tool_use_id")
    if isinstance(source, str) and source:
      entry["source_tool_use_id"] = source
    width, height = event.get("width"), event.get("height")
    if all(type(side) is int and side > 0 for side in (width, height)):
      entry["width"], entry["height"] = width, height
    target = next((
      block for block in reversed(assistant_blocks)
      if block.get("type") == "generated_files"
    ), None)
    if target is None:
      assistant_blocks.append({"type": "generated_files", "files": [entry]})
      return True
    files = target.get("files") if isinstance(target.get("files"), list) else []
    if any(file.get("name") == name for file in files):
      return False
    target["files"] = [*files, entry]
    return True

  return False


def thinking_block_for_segment(
  assistant_blocks: list, segment_id: str | None,
) -> dict | None:
  """The thinking block that holds the provider segment ``segment_id``."""
  if segment_id is None:
    return None
  for block in reversed(assistant_blocks):
    if block.get("type") != "thinking":
      continue
    if any(seg[0] == segment_id for seg in block.get("_thinking_segments") or ()):
      return block
  return None


def process_event(event: dict, assistant_blocks: list) -> bool:
  """Accumulates a parsed event into the assistant blocks list.

  Updates assistant_blocks in place with text content, tool starts,
  tool input/output, and tool completion markers.  Returns True if the
  blocks changed and a DB save may be warranted.
  """
  event_type = event.get("type")

  if event_type == "answers_applied":
    for block in assistant_blocks:
      if (block.get("type") == "question"
          and block.get("question_id") == event.get("question_id")):
        for key in ("answers", "answer_turn", "selected_options", "platform_action"):
          if key in event:
            block[key] = copy.deepcopy(event[key])
        return True
    return False

  # Only a NEW visible content block ends a thinking run. Closing on transparent
  # bookkeeping events (usage, done, …)
  # is what fragmented one reasoning pass into dozens of tiny blocks.
  if event_type in _THINKING_INTERRUPTING_TYPES:
    _close_trailing_thinking(assistant_blocks)

  if event_type == "text":
    content = event.get("content", "")
    text_item_id = event.get("text_item_id")
    if text_item_id:
      # request_user_input is a synchronous server request, but the Codex
      # notification stream can still deliver the rest of the SAME assistant
      # message item after the question card was published. Positional
      # reduction would append that suffix after the card and make a genuinely
      # live question look historical. Item identity lets the suffix return
      # to the text block it belongs to, even across an interleaved question.
      for block in reversed(assistant_blocks):
        if (block.get("type") == "text"
            and block.get("text_item_id") == text_item_id):
          block["content"] += content
          return True
    # Append to last text block or create new one. A preceding internal
    # text_boundary marker means the provider started a new assistant
    # message item without a visible tool block; replace the marker with
    # the real text block instead of concatenating into the prior text.
    if (assistant_blocks
        and assistant_blocks[-1].get("type") == "text_boundary"):
      assistant_blocks[-1] = {
        "type": "text", "content": content,
        **({"text_item_id": text_item_id} if text_item_id else {}),
      }
    elif (assistant_blocks
        and assistant_blocks[-1].get("type") == "text"):
      assistant_blocks[-1]["content"] += content
    else:
      assistant_blocks.append({
        "type": "text", "content": content,
        **({"text_item_id": text_item_id} if text_item_id else {}),
      })
    return True

  if event_type == "thinking":
    content = event.get("content", "")
    if not content:
      return False
    ts = _event_ts_ms(event)
    segment_id = event.get("segment_id") or None
    thinking_id = event.get("thinking_id") or None
    last = assistant_blocks[-1] if assistant_blocks else None
    if (
      last
      and last.get("type") == "thinking"
      and not last.get("_thinking_closed")
    ):
      start_ts = last.get("_thinking_start_ts")
      if start_ts is None and ts is not None:
        start_ts = ts - int(last.get("duration_ms") or 0)
        last["_thinking_start_ts"] = start_ts
      previous_segment_id = last.get("_thinking_segment_id")
      segments = last.setdefault(
        "_thinking_segments", [[previous_segment_id, last["content"]]],
      )
      if (
        segment_id is not None
        and previous_segment_id is not None
        and segment_id != previous_segment_id
      ):
        last["content"] += "\n\n" + content
        segments.append([segment_id, content])
      else:
        last["content"] += content
        segments[-1][1] += content
        if segment_id is not None:
          segments[-1][0] = segment_id
      if segment_id is not None:
        last["_thinking_segment_id"] = segment_id
      if thinking_id is not None:
        last["thinking_id"] = thinking_id
      if start_ts is not None and ts is not None:
        last["duration_ms"] = max(0, ts - int(start_ts))
    else:
      block = {
        "type": "thinking",
        "content": content,
        "duration_ms": 0,
      }
      if ts is not None:
        block["_thinking_start_ts"] = ts
      if segment_id is not None:
        block["_thinking_segment_id"] = segment_id
      # Per-segment text, so a completed provider block can replace exactly
      # the segment it finishes (see thinking_final). The block's content is
      # always these texts joined by the paragraph separator.
      block["_thinking_segments"] = [[segment_id, content]]
      if thinking_id is not None:
        block["thinking_id"] = thinking_id
      assistant_blocks.append(block)
    return True

  if event_type == "thinking_final":
    # The provider's completed thinking block is the record; its streamed
    # deltas were a live preview that can miss a chunk (observed: a paragraph
    # persisted starting mid-sentence). Replace the segment it completes by
    # identity, never positionally, and never append a duplicate.
    content = event.get("content", "")
    segment_id = event.get("segment_id") or None
    if not content or segment_id is None:
      return False
    block = thinking_block_for_segment(assistant_blocks, segment_id)
    if block is None:
      # No streamed segment carries this identity (every delta was lost):
      # the completed block is all there is, so it becomes new thinking.
      return process_event({**event, "type": "thinking"}, assistant_blocks)
    segments = block["_thinking_segments"]
    segment = next(seg for seg in segments if seg[0] == segment_id)
    if segment[1] == content:
      return False
    segment[1] = content
    block["content"] = "\n\n".join(text for _, text in segments)
    return True

  if event_type == "text_final":
    # Authoritative full text of a completed assistant item (from the SDK's
    # AssistantMessage TextBlock), emitted at item end AFTER its deltas. The
    # streamed deltas are the only other source of durable prose, so if any
    # delta was dropped in the persist path this REPLACES the accumulated
    # block with the complete text — idempotent when nothing was lost.
    # Known item identities also distinguish final-only SDK envelopes: no
    # delta or boundary need precede them. Only anonymous legacy items may
    # fall back to replacing the trailing text block.
    content = event.get("content", "")
    if not content:
      return False
    text_item_id = event.get("text_item_id")
    if text_item_id:
      for block in reversed(assistant_blocks):
        if (block.get("type") == "text"
            and block.get("text_item_id") == text_item_id):
          if block.get("content") == content:
            return False
          block["content"] = content
          return True
    # Compatibility for replay logs written before text_item_id existed. A
    # completed full item can arrive after: prefix, question, suffix. Repair
    # that exact shape by replacing the earlier prefix and removing the suffix
    # instead of placing authoritative prose after the still-live card.
    if (assistant_blocks
        and assistant_blocks[-1].get("type") == "text"):
      trailing_idx = len(assistant_blocks) - 1
      trailing = str(assistant_blocks[trailing_idx].get("content") or "")
      saw_question = False
      for idx in range(trailing_idx - 1, -1, -1):
        block = assistant_blocks[idx]
        if block.get("type") == "question":
          saw_question = True
          continue
        if block.get("type") != "text" or not saw_question:
          continue
        prefix = str(block.get("content") or "")
        if prefix and content.startswith(prefix) and (
          content == prefix + trailing or content.endswith(trailing)
        ):
          block["content"] = content
          assistant_blocks.pop(trailing_idx)
          return True
        break
    # Codex can publish the question after only a PREFIX of the preceding
    # assistant-message item, then complete that item with one authoritative
    # text_final carrying a different/missing item id. There is no suffix text
    # block in that shape: prefix -> unanswered question -> full text. The
    # full text still belongs to the prefix item; appending it after the card
    # duplicates the reply and, worse, makes the live question cease to be the
    # transcript tail (so the UI correctly refuses its answer). An unanswered
    # trailing question is a protocol barrier, therefore no genuinely new
    # assistant item can follow it until an answer arrives. That makes this
    # prefix replacement deterministic even when provider item identity is
    # absent or changes between delta and completion.
    if (assistant_blocks
        and assistant_blocks[-1].get("type") == "question"
        and not assistant_blocks[-1].get("answers")):
      for idx in range(len(assistant_blocks) - 2, -1, -1):
        block = assistant_blocks[idx]
        if block.get("type") != "text":
          continue
        prefix = str(block.get("content") or "")
        if prefix and content.startswith(prefix):
          block["content"] = content
          return True
        break
    if (assistant_blocks
        and assistant_blocks[-1].get("type") == "text"):
      trailing = assistant_blocks[-1]
      if not (text_item_id and trailing.get("text_item_id")
              and trailing["text_item_id"] != text_item_id):
        changed = trailing.get("content") != content
        trailing["content"] = content
        if text_item_id and trailing.get("text_item_id") != text_item_id:
          trailing["text_item_id"] = text_item_id
          changed = True
        return changed
    final_block = {"type": "text", "content": content}
    if text_item_id:
      final_block["text_item_id"] = text_item_id
    if (assistant_blocks
        and assistant_blocks[-1].get("type") == "text_boundary"):
      assistant_blocks[-1] = final_block
      return True
    # No trailing text block (e.g. every delta for this item was dropped) —
    # the authoritative text is all we have, so materialise it.
    assistant_blocks.append(final_block)
    return True

  if event_type == "text_boundary":
    # Provider streams can contain multiple assistant message items separated
    # by hidden/internal work that Möbius does not render as a tool block.
    # Preserve that provider boundary explicitly so later text starts a fresh
    # paragraph instead of becoming `previous.next`. The marker is internal:
    # build_assistant_message ignores it and finalize_blocks removes any
    # trailing boundary that never received text.
    changed = False
    replace_text_item_id = event.get("replace_text_item_id")
    if replace_text_item_id:
      for idx in range(len(assistant_blocks) - 1, -1, -1):
        block = assistant_blocks[idx]
        if (block.get("type") == "text"
            and block.get("text_item_id") == replace_text_item_id):
          assistant_blocks.pop(idx)
          changed = True
          break
    if (assistant_blocks
        and assistant_blocks[-1].get("type") == "text"
        and assistant_blocks[-1].get("content")):
      assistant_blocks.append({"type": "text_boundary"})
      return True
    return changed

  if event_type in ("context_compacting", "context_compacted"):
    # Provider-native compaction is a chronological product event, not tool
    # activity and not the readable cross-provider handoff summary stored as a
    # top-level ``kind=compaction`` message. Keep a deliberately small block so
    # it survives live snapshots, final persistence, and compact transcript
    # reads without pretending the provider exposed its private summary.
    #
    # Compacting takes many seconds, so its start opens the block as running
    # and its end settles that same block. A provider that reports only the
    # end appends a settled one.
    if event_type == "context_compacted":
      opened = next((
        block for block in reversed(assistant_blocks)
        if block.get("type") == "context_compaction"
      ), None)
      if opened is not None and opened.pop("status", None) == "running":
        return True
    block = {"type": "context_compaction"}
    if event_type == "context_compacting":
      block["status"] = "running"
    provider = event.get("provider")
    if isinstance(provider, str) and provider in PROVIDERS:
      block["provider"] = provider
    trigger = event.get("trigger")
    if trigger in ("auto", "manual"):
      block["trigger"] = trigger
    assistant_blocks.append(block)
    return True

  if event_type in _TOOL_EVENT_TYPES:
    return _process_tool_event(event, assistant_blocks)

  if event_type in _SUBAGENT_EVENT_TYPES:
    return _process_subagent_event(event, assistant_blocks)

  if event_type == "error":
    return _process_error_event(event, assistant_blocks)

  if event_type == "question":
    return _process_question_event(event, assistant_blocks)

  if event_type in _SECURE_INPUT_EVENT_TYPES:
    return _process_secure_input_event(event, assistant_blocks)

  return False


def question_block_key(block: dict) -> tuple:
  """Stable identity for an AskUserQuestion call across partial events.

  Two question blocks compare equal iff they represent the same
  AskUserQuestion invocation. Prefer the block-level `question_id`
  (the PendingQuestion id the runner now publishes) — it is the most
  stable identity for the call and is unaffected by the sub-questions'
  shape. Fall back to the first sub-question's SDK-assigned id, then
  its text, so a defensive runner that omits the question_id still
  dedups correctly.

  The first question is enough — a single AskUserQuestion call can
  carry multiple sub-questions, but their order and first member
  are stable across the partial-message stream while the trailing
  list grows progressively.
  """
  question_id = block.get("question_id")
  if question_id:
    return ("question_id", question_id)
  questions = block.get("questions") or []
  if not questions:
    return ("empty",)
  first = questions[0] or {}
  if first.get("id"):
    return ("id", first["id"])
  return ("text", first.get("question") or first.get("text") or "")


@dataclass
class QuestionScrubReceipt:
  """What a single `process_event(question)` did to `assistant_blocks`.

  Captured by `capture_question_scrub` BEFORE the event is processed, so a
  failed QuestionCommit can be reverted by EXACT IDENTITY rather than the
  old tail-slice (`del blocks[blocks_before:]`). The slice was wrong on two
  counts: `process_event` may COALESCE the question into a pre-existing
  block (appending nothing, so the slice deletes the wrong thing or
  nothing), and a concurrent same-loop append after `blocks_before` would
  be deleted along with the orphan.

  - `kind == "appended"`: the event will append a NEW question block.
    `undo_question_scrub` removes ONLY that object by Python identity
    (`target_ref`), so prior + later blocks survive.
  - `kind == "coalesced"`: the event will mutate the pre-existing
    `target_ref` block in place. `undo_question_scrub` restores ONLY the
    fields this event touched (`questions`, `question_id`, and the optional
    exact `action_key`), and ONLY when the field's current value still
    EQUALS what this event wrote — so a later same-loop event that mutated
    the same block again is not clobbered by the revert.
  """

  kind: Literal["appended", "coalesced"]
  target_ref: dict | None = None
  # The exact values this event wrote (used to confirm equality-still-holds
  # before restoring) — only meaningful for the coalesced kind.
  wrote_questions: list | None = None
  wrote_question_id: str | None = None
  wrote_action_key: str | None = None
  # The pre-event values to restore on the coalesced target, with presence
  # flags so a field the block did NOT have before is removed (not set to
  # None) on revert.
  had_questions: bool = False
  prev_questions: list | None = None
  had_question_id: bool = False
  prev_question_id: str | None = None
  had_action_key: bool = False
  prev_action_key: str | None = None


def capture_question_scrub(
  event: dict, assistant_blocks: list
) -> QuestionScrubReceipt:
  """Capture how `process_event` would handle this question event.

  Replicates `process_event`'s question coalescing identity decision
  WITHOUT mutating `assistant_blocks`: build the candidate block the same
  way, compute its `question_block_key`, and scan for a pre-existing
  question block with the same key.

  - A match → COALESCED: capture the target block by identity plus a deep
    copy of the fields the event will overwrite (`questions`, `question_id`,
    and `action_key` when present) with presence flags.
  - No match → APPENDED: the receipt's `target_ref` is filled in by
    `commit_question_scrub` after `process_event` appends the new object.

  This is the question-specific helper the design calls for — it does NOT
  change `process_event`'s bool contract for ordinary callers.
  """
  questions = event.get("questions", [])
  question_id = event.get("question_id")
  candidate = {"type": "question", "questions": questions}
  action_key = event.get("action_key")
  if question_id:
    candidate["question_id"] = question_id
  if isinstance(action_key, str) and action_key:
    candidate["action_key"] = action_key
  key = question_block_key(candidate)
  for existing in assistant_blocks:
    if (
      existing.get("type") == "question"
      and question_block_key(existing) == key
    ):
      return QuestionScrubReceipt(
        kind="coalesced",
        target_ref=existing,
        wrote_questions=questions,
        wrote_question_id=question_id if question_id else None,
        wrote_action_key=(
          action_key if isinstance(action_key, str) and action_key else None
        ),
        had_questions="questions" in existing,
        prev_questions=copy.deepcopy(existing.get("questions")),
        had_question_id="question_id" in existing,
        prev_question_id=existing.get("question_id"),
        had_action_key="action_key" in existing,
        prev_action_key=existing.get("action_key"),
      )
  return QuestionScrubReceipt(kind="appended")


def commit_question_scrub(
  receipt: QuestionScrubReceipt, assistant_blocks: list
) -> None:
  """After `process_event`, bind an APPENDED receipt to the new object.

  For the appended kind, the new question block is the one
  `process_event` just appended — capture it by identity (the last block,
  which is the freshly appended question object) so a later revert removes
  exactly it. The coalesced kind already holds its `target_ref`.
  """
  if receipt.kind == "appended" and assistant_blocks:
    receipt.target_ref = assistant_blocks[-1]


def undo_question_scrub(
  receipt: QuestionScrubReceipt, assistant_blocks: list
) -> None:
  """Revert what `process_event` did, by exact identity (failure path).

  APPENDED → remove ONLY the appended object by Python identity (no slice,
  no stale index) so prior + concurrently-appended later blocks survive.
  COALESCED → restore ONLY the touched fields on the target block, and a
  field ONLY when its current value still EQUALS what this event wrote
  (guards a later same-loop mutation of the same block); a field the block
  did not have before is removed rather than set to None.
  """
  target = receipt.target_ref
  if target is None:
    return
  if receipt.kind == "appended":
    for i, blk in enumerate(assistant_blocks):
      if blk is target:
        del assistant_blocks[i]
        return
    return
  # Coalesced: restore each touched field iff equality still holds.
  if target.get("questions") == receipt.wrote_questions:
    if receipt.had_questions:
      target["questions"] = receipt.prev_questions
    else:
      target.pop("questions", None)
  if receipt.wrote_question_id is not None:
    if target.get("question_id") == receipt.wrote_question_id:
      if receipt.had_question_id:
        target["question_id"] = receipt.prev_question_id
      else:
        target.pop("question_id", None)
  if receipt.wrote_action_key is not None:
    if target.get("action_key") == receipt.wrote_action_key:
      if receipt.had_action_key:
        target["action_key"] = receipt.prev_action_key
      else:
        target.pop("action_key", None)


def card_message(block: dict) -> str:
  """The closing message an owner card carries, shown above the card."""
  message = block.get("message")
  return message if isinstance(message, str) else ""


def assistant_prose(blocks: list) -> str:
  """The reply's prose in transcript order: text blocks and card messages."""
  return _join_text_parts([
    b.get("content") if b.get("type") == "text" else card_message(b)
    for b in blocks
    if isinstance(b, dict) and b.get("type") in ("text", "question")
  ])


def build_assistant_message(
  assistant_blocks: list,
) -> dict:
  """Converts accumulated blocks into a message dict for DB storage."""
  # `content` is what search, compaction and handoffs read, so a card's
  # closing message counts as the reply's prose at the card's position.
  all_text = assistant_prose(assistant_blocks)
  # Drop the internal `text_boundary` marker from the persisted blocks. It is
  # a live-stream-only signal (the frontend's forceNewTextBlock) and is never
  # a renderable block; the throttled mid-turn PersistTranscript path writes
  # `blocks` as-is (only the terminal finalize_blocks strips it), so without
  # this a mid-turn snapshot could carry the marker into Chat.messages. Filter
  # a copy so the live broadcast still receives the marker.
  return {
    "role": "assistant",
    "content": all_text,
    "blocks": [
      _persisted_block(b)
      for b in assistant_blocks
      if b.get("type") != "text_boundary"
    ],
  }


def _drop_cut_off_compaction(assistant_blocks: list) -> None:
  """Remove a compaction the end of its reply cut off.

  A restart or Stop can land while the provider is still compacting. That
  compaction never took effect and the next run starts it over, so keeping its
  marker would report one that did not happen, next to the real one. Work after
  it proves it ended, even when its end was never reported. One that finished
  just as its turn ended, before the report arrived, is dropped too.
  """
  tail = len(assistant_blocks)
  while tail and assistant_blocks[tail - 1].get("type") == "error":
    tail -= 1
  if tail and _is_running_compaction(assistant_blocks[tail - 1]):
    del assistant_blocks[tail - 1]


def _is_running_compaction(block: dict) -> bool:
  return (block.get("type") == "context_compaction"
          and block.get("status") == "running")


def blocks_have_renderable_content(assistant_blocks: list) -> bool:
  """True when the blocks carry something worth sealing as a message.

  A steer can cut over before the assistant produced any real output — the
  only accumulated block is an empty or whitespace-only text token (or just
  the internal `text_boundary` marker). Sealing that produces a stray empty
  assistant message sitting before the steered user row, which reads as an
  orphaned fragment (card 166). A single REAL token ("I ") IS renderable and
  is kept; a compaction still running is dropped at the seal, so it does not
  count; any other non-text block (tool/question/error) is always renderable.
  """
  for blk in assistant_blocks or []:
    btype = blk.get("type")
    if btype == "text_boundary" or _is_running_compaction(blk):
      continue
    if btype == "text":
      if str(blk.get("content") or "").strip():
        return True
      continue
    return True
  return False


def finalize_blocks(assistant_blocks: list) -> None:
  """Settles running tools; removes cut-off compactions and internal markers."""
  assistant_blocks[:] = [
    _persisted_block(blk)
    for blk in assistant_blocks
    if blk.get("type") != "text_boundary"
  ]
  _drop_cut_off_compaction(assistant_blocks)
  for blk in assistant_blocks:
    if (blk.get("type") == "tool"
        and blk.get("status") == "running"):
      blk["status"] = "done"
    if blk.get("type") == "context_compaction":
      blk.pop("status", None)
    if (
      blk.get("type") == "secure_input"
      and blk.get("status") in {"pending", "filled", "consuming"}
    ):
      # A finalized/recovered turn no longer has an in-memory request behind
      # the receipt. Never persist an apparently-live form after that boundary.
      blk["status"] = "expired"
