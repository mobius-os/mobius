"""Read-side projection for immutable chat history plus the live turn."""

from __future__ import annotations

import re

from app import transcript_rows
from app.agent_activity import control_tool_name
from app.events import tool_output_exit_code
from app.memory_recall import (
  RecallBinding,
  recall_from_command,
  recall_from_tool_block,
  settle_recall,
)
from app.owner_card_receipts import owner_card_receipt_id
from app.owner_input_activity import request_action, request_failed
from app.peer_message import bounded_peer_message
from app.platform_tools import CONTROL_TOOL_NAMES
from app.screenshot_steps import SAVED_IMAGE_FIELD, saved_screenshot_file
from app.tool_sources import normalize_tool_sources


_QUESTION_TOOLS = {"AskUserQuestion", "request_user_input"}
# The removed restart tool, kept so history recorded before restarts were
# asked through `owner_input` still folds its transport into the card.
_RESTART_REQUEST_TOOLS = {
  "mobius_control:request_restart",
  "mcp__mobius_control__request_restart",
}
_IMAGE_PATH_RE = re.compile(
  r"\.(?:avif|bmp|gif|heic|heif|jpe?g|png|svg|webp)(?:[?#].*)?$",
  re.IGNORECASE,
)
_MAX_SOURCE_ROWS_SCANNED = 512
MAX_ACTIVITY_DETAIL_BLOCKS = 2000


def redundant_interaction_tool_indexes(blocks: list[dict]) -> set[int]:
  """Return tool transport whose product card owns the visible interaction.

  New saved-card helpers carry an exact, sink-validated card identity and may
  complete after the card. Legacy native-question and restart tools are paired
  by family and position so already-persisted chats keep their repair.
  """
  question_ids = {
    block.get("question_id")
    for block in blocks
    if isinstance(block, dict)
    and block.get("type") == "question"
    and isinstance(block.get("question_id"), str)
  }
  latest_unowned: dict[str, int | None] = {"question": None, "restart": None}
  seen_continuation_ids: set[str] = set()
  owned: set[int] = set()
  for index, block in enumerate(blocks):
    if not isinstance(block, dict):
      continue
    if block.get("type") == "tool":
      if block.get("owner_card_question_id") in question_ids:
        owned.add(index)
      # Historical saved-card turns predate the explicit ownership stamp. They
      # can still be repaired without a migration: after a continuation card,
      # accept only the same bounded receipt shape used by the live sink and
      # require its exact id to name a card already seen in this message.
      elif seen_continuation_ids:
        exit_code = block.get("output_exit_code")
        if exit_code is None:
          exit_code = tool_output_exit_code(block.get("output"))
        failed = (
          isinstance(exit_code, (int, float))
          and not isinstance(exit_code, bool)
          and exit_code != 0
        )
        if not failed and owner_card_receipt_id(
          block.get("output")
        ) in seen_continuation_ids:
          owned.add(index)
      tool = block.get("tool")
      family = (
        "question" if tool in _QUESTION_TOOLS
        else "restart" if tool in _RESTART_REQUEST_TOOLS
        else None
      )
      if family is None:
        continue
      exit_code = block.get("output_exit_code")
      if exit_code is None:
        exit_code = tool_output_exit_code(block.get("output"))
      failed = (
        isinstance(exit_code, (int, float))
        and not isinstance(exit_code, bool)
        and exit_code != 0
      )
      if failed:
        continue
      latest_unowned[family] = index
      continue
    if block.get("type") != "question":
      continue
    if (
      block.get("response_mode") == "continuation"
      and isinstance(block.get("question_id"), str)
    ):
      seen_continuation_ids.add(block["question_id"])
    action = block.get("platform_action")
    family = (
      "restart"
      if isinstance(action, dict) and action.get("type") == "restart"
      else "question"
    )
    twin = latest_unowned[family]
    if twin is not None:
      owned.add(twin)
      latest_unowned[family] = None
  return owned


class MaterializedHistory:
  """Position-addressed history with a single live assistant overlay."""

  def __init__(self, chat):
    self.chat = chat
    self.history = transcript_rows.history(chat)
    live = chat.live_assistant
    self.live = live if (isinstance(live, dict) and live.get("role") == "assistant"
                         and isinstance(live.get("blocks"), list) and live["blocks"]) else None
    self.live_index = (self.history.assistant_index(self.live)
                       if self.live is not None else -1)

  def __len__(self):
    return len(self.history) + int(self.live is not None and self.live_index < 0)

  def __getitem__(self, key):
    if isinstance(key, slice):
      start, stop, step = key.indices(len(self))
      if step != 1:
        return [self[i] for i in range(start, stop, step)]
      rows = self.history[start:min(stop, len(self.history))]
      if self.live is not None and start <= self.live_index < stop:
        rows[self.live_index - start] = self.live
      if self.live is not None and self.live_index < 0 and start <= len(self.history) < stop:
        rows.append(self.live)
      return rows
    index = key + len(self) if key < 0 else key
    if index < 0 or index >= len(self):
      raise IndexError(key)
    if self.live is not None and index == self.live_index:
      return self.live
    if index == len(self.history) and self.live is not None:
      return self.live
    return self.history[index]

  def __iter__(self):
    for index, message in enumerate(self.history):
      yield self.live if index == self.live_index else message
    if self.live is not None and self.live_index < 0:
      yield self.live

  def __reversed__(self):
    if self.live is not None and self.live_index < 0:
      yield self.live
    for index, message in self.history.items_reversed():
      yield self.live if index == self.live_index else message


def materialized_messages(chat):
  return MaterializedHistory(chat)


def materialized_metadata(chat, view=None):
  """Cheap stable coordinates for Goal, Wait and recovery placement."""
  view = view if view is not None else materialized_messages(chat)
  rows = view.history.metadata()
  if view.live is not None:
    if view.live_index < 0:
      rows.append(view.live)
    else:
      rows[view.live_index] = view.live
  return rows


def project_messages_for_detail(
  messages: list[dict],
  *,
  chat_id: str,
  fetchable_tool_output_ids: set[str],
  live_message: dict | None = None,
) -> list[dict]:
  """Project non-live tool blocks for a historical read.

  Large tool output is stored once in ``tool_outputs`` and exposed lazily when
  its disclosure opens.  The current live assistant message keeps its bounded
  excerpts so the streaming surface stays self-contained.  Historical messages
  do not need to repeat those excerpts merely because a newer turn is running.

  A task (helper or background command) still marked running in a historical
  message lost its terminal fact when its turn ended or was interrupted first,
  so it reads as stopped rather than live forever.

  A screenshot step stored before steps named their saved picture recovers
  ``saved_image`` from its excerpt here, before the excerpt is dropped, so the
  chat never downloads the full result to find it (see screenshot_steps).

  Copy only messages and blocks that change.  This keeps the persisted JSON and
  live-assistant snapshot immutable, and preserves the common small-chat path.
  A legacy truncated block without a stable sidecar key stays inline.
  """
  projected: list[dict] | None = None
  for message_index, message in enumerate(messages):
    if message is live_message:
      continue
    blocks = message.get("blocks")
    if not isinstance(blocks, list):
      continue

    next_blocks: list[dict] | None = None
    for block_index, block in enumerate(blocks):
      if not isinstance(block, dict) or block.get("type") != "tool":
        continue
      next_block = block
      if SAVED_IMAGE_FIELD not in block:
        saved_image = saved_screenshot_file(
          block.get("tool"), block.get("output"), chat_id,
        )
        if saved_image is not None:
          next_block = {**block, SAVED_IMAGE_FIELD: saved_image}
      if (
        block.get("output_truncated") is True
        and isinstance(block.get("tool_use_id"), str)
        and block["tool_use_id"]
        and block["tool_use_id"] in fetchable_tool_output_ids
        and "output" in block
      ):
        next_block = dict(next_block)
        next_block.pop("output", None)
      tasks = block.get("subagent")
      if isinstance(tasks, dict) and any(
        isinstance(task, dict) and task.get("status") == "running"
        for task in tasks.values()
      ):
        next_block = {**next_block, "subagent": {
          task_id: (
            {**task, "status": "stopped"}
            if isinstance(task, dict) and task.get("status") == "running"
            else task
          )
          for task_id, task in tasks.items()
        }}
      if next_block is block:
        continue

      if next_blocks is None:
        next_blocks = list(blocks)
      next_blocks[block_index] = next_block

    if next_blocks is None:
      continue
    if projected is None:
      projected = list(messages)
    next_message = dict(message)
    next_message["blocks"] = next_blocks
    projected[message_index] = next_message

  return projected if projected is not None else messages


def historical_tool_output_ids(
  messages: list[dict],
  *,
  live_message: dict | None = None,
) -> set[str]:
  """Return stable tool ids whose historical excerpts could be projected."""
  ids: set[str] = set()
  for message in messages:
    if message is live_message:
      continue
    blocks = message.get("blocks")
    if not isinstance(blocks, list):
      continue
    for block in blocks:
      if not (
        isinstance(block, dict)
        and block.get("type") == "tool"
        and block.get("output_truncated") is True
        and isinstance(block.get("tool_use_id"), str)
        and block["tool_use_id"]
        and "output" in block
      ):
        continue
      ids.add(block["tool_use_id"])
  return ids


def message_sources_for_detail(message: dict) -> list[dict[str, str]]:
  """Return one answer's bounded, safe, first-seen web references.

  Persisted source metadata belongs to the tool blocks that discovered it.
  Compact transcript reads expose only a count + message index, while the
  dedicated read endpoint calls this same derivation when the owner expands
  References. Keeping both projections behind one function prevents the
  collapsed count and expanded list from drifting.
  """
  blocks = message.get("blocks") if isinstance(message, dict) else None
  if not isinstance(blocks, list):
    return []

  rows: list[dict] = []
  for block in blocks:
    if not isinstance(block, dict) or not isinstance(block.get("sources"), list):
      continue
    remaining = _MAX_SOURCE_ROWS_SCANNED - len(rows)
    if remaining <= 0:
      break
    rows.extend(
      source for source in block["sources"][:remaining]
      if isinstance(source, dict)
    )
  return normalize_tool_sources(rows)


def legacy_memory_recall_output_ids(
  messages: list[dict],
  *,
  binding: RecallBinding,
  live_message: dict | None = None,
) -> set[str]:
  """Return old Memory tools whose result receipt lives in a sidecar.

  Current tool events persist bounded ``recall`` metadata directly. A short
  window of older Codex history predates that stamp and can only be recovered
  from its exact Memory command plus the structured receipt at the end of the
  tool output. Restrict sidecar reads to those recognizable, settled, truncated
  blocks so ordinary large command outputs stay lazy.
  """
  ids: set[str] = set()
  for message in messages:
    if message is live_message:
      continue
    blocks = message.get("blocks")
    if not isinstance(blocks, list):
      continue
    for block in blocks:
      if not (
        isinstance(block, dict)
        and block.get("type") == "tool"
        and not isinstance(block.get("recall"), dict)
        and block.get("status") != "running"
        and block.get("output_truncated") is True
        and isinstance(block.get("tool_use_id"), str)
        and block["tool_use_id"]
        and recall_from_command(block.get("input"), binding) is not None
      ):
        continue
      ids.add(block["tool_use_id"])
  return ids


def project_legacy_memory_recalls(
  messages: list[dict],
  *,
  output_tails: dict[str, str],
  binding: RecallBinding,
  live_message: dict | None = None,
) -> list[dict]:
  """Enrich old Memory blocks from bounded sidecar tails, without mutation."""
  if not output_tails:
    return messages

  projected: list[dict] | None = None
  for message_index, message in enumerate(messages):
    if message is live_message:
      continue
    blocks = message.get("blocks")
    if not isinstance(blocks, list):
      continue

    next_blocks: list[dict] | None = None
    for block_index, block in enumerate(blocks):
      if not (
        isinstance(block, dict)
        and block.get("type") == "tool"
        and not isinstance(block.get("recall"), dict)
        and block.get("status") != "running"
        and isinstance(block.get("tool_use_id"), str)
        and block["tool_use_id"] in output_tails
      ):
        continue
      pending = recall_from_command(block.get("input"), binding)
      if pending is None:
        continue
      if next_blocks is None:
        next_blocks = list(blocks)
      next_block = dict(block)
      next_block["recall"] = settle_recall(
        pending,
        output_tails[block["tool_use_id"]],
        block.get("output_exit_code"),
      )
      next_blocks[block_index] = next_block

    if next_blocks is None:
      continue
    if projected is None:
      projected = list(messages)
    next_message = dict(message)
    next_message["blocks"] = next_blocks
    projected[message_index] = next_message

  return projected if projected is not None else messages


def _quiet_routine_call(block: dict) -> bool:
  """A routine call that did not fail (the shell's isRoutineTool)."""
  activity = block.get("app_activity")
  activity = activity if isinstance(activity, dict) else {}
  return (
    block.get("routine") is True
    and block.get("status") != "failed"
    and block.get("output_exit_code") in (None, 0)
    and activity.get("status") != "failed"
    and not activity.get("warning")
    and not activity.get("receipt_missing")
  )


# Messages to other agents, Memory lookups and notifications: the shell's
# MESSAGE_CONTROLS and NotifyControl (ChatView/activityGrouping.js).
_MOMENT_CONTROLS = frozenset({
  "send_agent_message", "message_agent", "read_agent_message",
  "memory_search", "memory_read", "notify_owner",
})


def _stands_alone(block: dict) -> bool:
  """Whether the shell draws this call beside a reply's one line, not in it.

  Mirrors the tool half of ``staysOutsideReplyFold`` in the shell. A compact
  run holding such a call cannot fold, so its ordinary steps would leave the
  line, and its count, once the reply is saved. A failed call to a connected
  service or an app stands alone too; Möbius's own controls are the agent's to
  retry. Breaking a run too often is harmless, since the shell joins
  neighbouring runs again; missing a break is not.
  """
  tool = block.get("tool")
  if not isinstance(tool, str):
    return False
  control = control_tool_name(tool)
  if control is None:
    return tool.startswith(("mcp__", "mobius_connector_")) and request_failed(block)
  return control in _MOMENT_CONTROLS or (
    control not in CONTROL_TOOL_NAMES and request_failed(block)
  )


def _distinctive_activity(block: dict, binding: RecallBinding) -> bool:
  """Keep notable one-line activity beats out of a folded metadata run.

  A routine call folds into the run even when it carries an app activity.
  """
  if block.get("type") != "tool" or _quiet_routine_call(block):
    return False
  skills = block.get("skills")
  if (
    isinstance(skills, list)
    and any(isinstance(skill, str) and skill.strip() for skill in skills)
  ):
    return True
  if (
    block.get("tool") == "Skill"
    and isinstance(block.get("skill"), str)
    and block["skill"].strip()
  ):
    return True
  if isinstance(block.get("app_activity"), dict):
    return True
  # Consulting Memory is a beat worth seeing on its own, not shell housekeeping
  # folded into "ran commands". New blocks carry a marker from the event
  # funnel; older Codex blocks recover the same bounded marker from their exact
  # command + structured receipt.
  if recall_from_tool_block(block, binding) is not None:
    return True
  # Agent coordination is product activity, not generic command plumbing. The
  # bounded marker is all its dedicated card needs after raw MCP output is
  # omitted from a compact chat read.
  if bounded_peer_message(block.get("peer_message")) is not None:
    return True
  if _stands_alone(block):
    return True
  # A generation anchors its picture. A native view owns its snapshot, path
  # and digest, just as an image Read below owns its path. Keep each intact
  # even in a run of commands: an activity summary samples repeated steps.
  if block.get("tool") in ("ImageGen", "ViewImage"):
    return True
  if block.get("tool") != "Read":
    return False
  raw = block.get("input")
  if isinstance(raw, dict):
    raw = raw.get("file_path") or raw.get("path") or ""
  return isinstance(raw, str) and bool(_IMAGE_PATH_RE.search(raw))


def _compact_activity_item(block: dict, binding: RecallBinding) -> dict:
  """Return only the metadata needed to paint a collapsed activity line."""
  if block.get("type") == "thinking":
    return {
      "type": "thinking",
      **(
        {"thinking_id": block["thinking_id"]}
        if isinstance(block.get("thinking_id"), str)
        and block["thinking_id"]
        else {}
      ),
      **(
        {"duration_ms": block["duration_ms"]}
        if isinstance(block.get("duration_ms"), (int, float))
        else {}
      ),
    }

  tool = {
    "type": "tool",
    "tool": block.get("tool") or "Tool",
    # This projection never touches the live assistant. A stale persisted
    # "running" flag belongs to an interrupted historical step, not current
    # liveness, so normalize it at the read boundary.
    "status": (
      "done" if block.get("status") == "running"
      else block.get("status") or "done"
    ),
  }
  for key in ("tool_use_id", "output_exit_code", "routine"):
    if key in block:
      tool[key] = block[key]
  if isinstance(block.get("subagent"), dict):
    # The same read-boundary rule for helper rows: a helper persisted as
    # running in a settled turn lost its terminal fact to an interruption (a
    # restart or crash ends the runner before it can close the row).
    tool["subagent"] = {
      task_id: (
        {**helper, "status": "stopped"}
        if isinstance(helper, dict) and helper.get("status") == "running"
        else helper
      )
      for task_id, helper in block["subagent"].items()
    }
  # Image reads are intentionally a distinctive beat. Keep the path bounded; full
  # tool input remains in the on-demand activity detail.
  if block.get("tool") == "Read" and isinstance(block.get("input"), str):
    tool["input"] = block["input"][:2048]
  # A Memory recall is already a bounded citation set, and it is what the
  # collapsed line says ("Recalled 4 notes from Memory"). Dropping it here
  # would make the beat visible live and gone on the next chat load.
  recall = recall_from_tool_block(block, binding)
  if recall is not None:
    tool["recall"] = recall
  if isinstance(block.get("app_activity"), dict):
    tool["app_activity"] = block["app_activity"]
  peer_message = bounded_peer_message(block.get("peer_message"))
  if peer_message is not None:
    tool["peer_message"] = peer_message
  return tool


def _compact_activity_entries(
  blocks: list[tuple[int, dict]],
  *,
  binding: RecallBinding,
) -> list[dict]:
  """Bound header metadata by activity variety, not raw step count.

  Repeated shell/edit loops are the pathological transcripts this projection
  exists for. The collapsed label needs first-seen activity order and whether
  an activity occurred once or repeatedly, so two entries per tool name are
  sufficient except for request actions, which carry exact counts. Keep
  other helper-bearing or failed entries visible while collapsed. Thinking
  contributes one entry with the run's total measured duration.
  """
  entries: list[dict] = []
  tool_counts: dict[str, int] = {}
  request_counts = {}
  first_thinking_entry: dict | None = None
  thinking_duration = 0.0
  has_thinking_duration = False

  for raw_index, block in blocks:
    if block.get("type") == "thinking":
      duration = block.get("duration_ms")
      if isinstance(duration, (int, float)) and not isinstance(duration, bool):
        thinking_duration += duration
        has_thinking_duration = True
      if first_thinking_entry is None:
        first_thinking_entry = {
          "item": _compact_activity_item(block, binding),
          "idx": raw_index,
        }
        entries.append(first_thinking_entry)
      continue

    tool_name = block.get("tool") or "Tool"
    if group := request_action(block):
      # Request labels need exact counts, not just singular vs plural.
      if group in request_counts:
        request_counts[group]["count"] += 1
      else:
        op, kind, failed = group
        summary = {"op": op, "kind": kind, "failed": failed, "count": 1}
        request_counts[group] = summary
        item = _compact_activity_item(block, binding)
        entries.append({"item": {**item, "request_summary": summary}, "idx": raw_index})
      continue
    occurrence = tool_counts.get(tool_name, 0) + 1
    tool_counts[tool_name] = occurrence
    has_helpers = isinstance(block.get("subagent"), dict) and block["subagent"]
    exit_code = block.get("output_exit_code")
    failed = (
      isinstance(exit_code, (int, float))
      and not isinstance(exit_code, bool)
      and exit_code != 0
    )
    if occurrence <= 2 or has_helpers or failed:
      entries.append({
        "item": _compact_activity_item(block, binding),
        "idx": raw_index,
      })

  if first_thinking_entry is not None:
    item = first_thinking_entry["item"]
    if has_thinking_duration:
      item["duration_ms"] = thinking_duration
    else:
      item.pop("duration_ms", None)
  return entries


def _compact_activity_run(
  blocks: list[tuple[int, dict]],
  *,
  message_index: int,
  binding: RecallBinding,
) -> dict:
  start = blocks[0][0]
  end = blocks[-1][0] + 1
  return {
    "type": "activity",
    "activity_id": f"{message_index}:{start}:{end}",
    "message_index": message_index,
    "start": start,
    "end": end,
    "entries": _compact_activity_entries(blocks, binding=binding),
    "tool_count": sum(
      block.get("type") == "tool" for _, block in blocks
    ),
    # The entries keep one thought for all of them; the reply's step count
    # needs how many there were.
    "thinking_count": sum(
      block.get("type") == "thinking" for _, block in blocks
    ),
  }


def compact_messages_for_detail(
  messages: list[dict],
  *,
  message_offset: int,
  binding: RecallBinding,
  live_message: dict | None = None,
) -> list[dict]:
  """Project settled activity runs into small, lazily expandable summaries.

  Stored message rows remain the full source of truth. The normal chat
  read only needs prose, cards, and the metadata that paints each collapsed
  activity header. Expanding a header reads its original block range through
  the activity-detail endpoint.

  Single activity entries stay inline: introducing a network boundary for one
  ordinary tool/thought would cost more complexity than it saves. Distinctive
  image-view, skill-read, and Memory beats also stay independent, preserving
  the transcript's visual punctuation. Question-tool twins are omitted when
  the message already owns the canonical question card, matching the
  frontend's historical repair.
  """
  projected: list[dict] | None = None
  for page_index, message in enumerate(messages):
    if message is live_message or message.get("role") != "assistant":
      continue
    blocks = message.get("blocks")
    if not isinstance(blocks, list):
      continue

    sources = message_sources_for_detail(message)
    redundant_tool_indexes = redundant_interaction_tool_indexes(blocks)
    next_blocks: list[dict] = []
    # Stored-block index of each emitted passthrough block (None for a compact
    # run, which carries start/end). Recorded activity positions use stored
    # coordinates, so a renumbered projection must say where each block came from.
    next_raw: list[int | None] = []
    run: list[tuple[int, dict]] = []
    changed = False
    emitted_activity_projection = False

    def flush() -> None:
      nonlocal changed, emitted_activity_projection
      while run:
        chunk = run[:MAX_ACTIVITY_DETAIL_BLOCKS]
        del run[:MAX_ACTIVITY_DETAIL_BLOCKS]
        if len(chunk) >= 2:
          next_blocks.append(_compact_activity_run(
            chunk,
            message_index=message_offset + page_index,
            binding=binding,
          ))
          next_raw.append(None)
          changed = True
          emitted_activity_projection = True
        else:
          for raw_index, block in chunk:
            next_blocks.append(block)
            next_raw.append(raw_index)
      run.clear()

    for projected_index, block in enumerate(blocks):
      # Read-side lifecycle cards have no stored ordinal; passthrough activity
      # keeps its original address even when such a card precedes it.
      raw_index = block.get("raw_index", projected_index) if isinstance(block, dict) else projected_index
      activity = (
        isinstance(block, dict)
        and block.get("type") in {"tool", "thinking"}
      )
      if activity and projected_index in redundant_tool_indexes:
        flush()
        changed = True
        continue
      recovered_recall = (
        recall_from_tool_block(block, binding)
        if activity and block.get("type") == "tool"
        else None
      )
      distinctive = activity and _distinctive_activity(block, binding)
      if activity and not distinctive:
        run.append((raw_index, block))
        continue
      flush()
      peer_message = (
        bounded_peer_message(block.get("peer_message"))
        if activity and block.get("type") == "tool"
        else None
      )
      if peer_message is not None:
        # The dedicated card reads only this marker. Remove raw MCP input/output
        # from the normal compact payload while the persisted source of truth
        # remains unchanged for full-detail reads.
        next_blocks.append(_compact_activity_item(
          {**block, "peer_message": peer_message}, binding,
        ))
        changed = True
      elif recovered_recall is not None and not isinstance(block.get("recall"), dict):
        next_blocks.append({**block, "recall": recovered_recall})
        changed = True
      else:
        next_blocks.append(block)
      next_raw.append(raw_index)
    flush()
    if changed:
      next_blocks = [
        {**block, "raw_index": raw}
        if raw is not None and isinstance(block, dict) else block
        for block, raw in zip(next_blocks, next_raw, strict=True)
      ]

    if not changed and not sources:
      continue
    if projected is None:
      projected = list(messages)
    next_message = dict(message)
    if emitted_activity_projection:
      # Fresh compact projections already omit the exact interaction tool
      # owned by a product card. Older cached messages have no marker, so the
      # frontend can repair their sampled counts without undercounting current
      # payloads.
      next_message["interaction_tool_projection_version"] = 1
    if sources:
      # Historical source cards are deliberately absent from the ordinary
      # transcript payload. A single source_ref paints the collapsed row and
      # names the exact immutable message the expansion endpoint must read.
      # Single-tool answers do not pass through _compact_activity_run, so
      # remove source arrays from those blocks here as well.
      source_free_blocks: list[dict] | None = None
      for block_index, block in enumerate(next_blocks):
        if not isinstance(block, dict) or "sources" not in block:
          continue
        if source_free_blocks is None:
          source_free_blocks = list(next_blocks)
        next_block = dict(block)
        next_block.pop("sources", None)
        source_free_blocks[block_index] = next_block
      if source_free_blocks is not None:
        next_blocks = source_free_blocks
      next_message["source_ref"] = {
        "message_index": message_offset + page_index,
        "count": len(sources),
      }
    next_message["blocks"] = next_blocks
    # Assistant content duplicates its text blocks. Once blocks are present,
    # copying and rendering already read those blocks, so the duplicate string
    # only inflates parse/cache cost.
    if changed:
      next_message.pop("content", None)
    projected[page_index] = next_message

  return projected if projected is not None else messages
