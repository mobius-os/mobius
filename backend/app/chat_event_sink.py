"""Live chat event ownership and durable stream boundaries.

One ``ChatEventSink`` owns the provider-event reduction, live broadcast, and
single-writer transcript commands for a running turn. Keeping the live-sink
registry beside it makes steering and diagnostics operate on the same owner
rather than reaching through the broader chat scheduler.
"""

import asyncio
import copy
import secrets
import time
import uuid
from datetime import UTC, datetime
from typing import Awaitable

from app import project_watch, tracing
from app.activity import log_event
from app.agent_lifecycle import normalize_chat_event
from app.broadcast import get_broadcast
from app.chat_logging import get_logger as _get_logger
from app.chat_writer import (
  AppendSteeredUserMessage,
  CheckGeneratedFileCapacity,
  Finalize,
  PersistError,
  PersistTranscript,
  PersistTranscriptBarrier,
  QuestionCommit,
  RecordAgentLifecycle,
  RecordGeneratedFile,
  ResolveGeneratedFilePublication,
  StashThinkingTrace,
  StashToolOutput,
  await_ack as _await_ack,
  cid_of,
  get_writer,
)
from app.events import (
  THINKING_INLINE_THRESHOLD,
  TOOL_OUTPUT_INLINE_THRESHOLD,
  _tool_block_for_event,
  blocks_have_renderable_content,
  build_assistant_message,
  capture_question_scrub,
  commit_question_scrub,
  excerpt_tool_output,
  process_event,
  thinking_block_for_segment,
  tool_output_exit_code,
  undo_question_scrub,
)
from app.config import agent_scratch_root, get_settings
from app.generated_files import PUBLICATION_UNCERTAIN, _settle_capture
from app.agent_activity import (
  EMPTY_AGENT_ACTIVITY_BINDING,
  MAX_RESULT_SCAN_CHARS,
  AgentActivityBinding,
  activity_from_app_tool,
  activity_from_command,
  app_tool_result_text,
  is_app_tool_call,
  is_routine_tool,
  activity_from_result,
  activity_from_task_output,
  activity_without_receipt,
  background_dispatch,
  background_output_path,
  defer_activity,
)
from app.peer_message import (
  peer_message_from_call, settle_peer_message,
)
from app.owner_card_receipts import turn_end_receipt_id as _turn_end_receipt_id
from app.runtime_types import ChatEvent
from app.screenshot_steps import SAVED_IMAGE_FIELD, saved_screenshot_file
from app.secure_inputs import redact_reveal_markers
from app.silent_chat_note import record_failures, split_notes
from app.tool_edit_preview import edit_diff_sidecar_id


_active_sinks: dict[str, "ChatEventSink"] = {}


def _pause_note(
  message: str,
  *,
  kind: str | None = None,
  resets_at: str | None = None,
  check_at: str | None = None,
  provider: str | None = None,
  parked_at: str | None = None,
  can_continue: bool = True,
  resumable: bool = True,
) -> dict:
  """Build the ONE error-block/event shape every pause producer emits.

  A pause folds its whole classification into a single `pause` descriptor on
  the block: `kind` names the family ('restart' | 'rate_limit' |
  'usage_limit'). `check_at` is the next bounded retry/check; `resets_at` is
  only the provider-reported reset, when known. Both are explicit-UTC ISO.
  Absorbing the reset reason into `kind` keeps the wire at two block keys —
  `resumable` + `pause` —
  no matter how many pause facts exist, so the passthrough never grows a field
  again (events.ERROR_PASSTHROUGH_FIELDS stays `('resumable', 'pause')`).

  `resumable` is a SEPARATE top-level flag on purpose: it is the orthogonal
  Resume-button affordance, independent of whether the pause is benign — a
  genuine error can be resumable, and a benign pause behind a still-open
  question card is not (its answer is the affordance). A note with no `kind`
  carries no `pause` and renders as the plain error family.
  """
  note: dict = {"type": "error", "message": message}
  if resumable:
    note["resumable"] = True
  if kind is not None:
    pause: dict = {"kind": kind}
    if resets_at is not None:
      pause["resets_at"] = resets_at
    if check_at is not None:
      pause["check_at"] = check_at
    if provider is not None:
      pause["provider"] = provider
    # When the run was parked: where the card's retry bar starts. The
    # reply's own timestamp is its admission, often long before the park.
    if parked_at is not None:
      pause["parked_at"] = parked_at
    # A resource wait that Continue anyway could not end either.
    if not can_continue:
      pause["can_continue"] = False
    note["pause"] = pause
  return note


def register_active_sink(chat_id: str, sink: "ChatEventSink") -> None:
  """Publish the live sink for `chat_id` so the steer route can reach it."""
  _active_sinks[chat_id] = sink
  # A subscriber can attach in the short interval after the broadcast exists
  # but before the sink is registered, so it cannot receive a subscription
  # snapshot yet. Publish the same identity as a replay-safe control fact; a
  # later subscriber gets it from the snapshot instead.
  raw_bc = getattr(sink, "bc", None)
  assistant_message_id = getattr(sink, "assistant_message_id", None)
  if callable(getattr(raw_bc, "publish", None)) and assistant_message_id:
    raw_bc.publish({
      "type": "assistant_identity",
      "assistant_message_id": assistant_message_id,
    })


def get_active_sink(chat_id: str) -> "ChatEventSink | None":
  """Return the live sink for `chat_id`, or None when no turn is streaming."""
  return _active_sinks.get(chat_id)


def active_sink_assistant_message_id(chat_id: str) -> str | None:
  """Return the assistant segment currently owned by the live reducer.

  The sink rotates this identity synchronously at a steer cut, before the
  replacement snapshot can reach persistence. Read APIs use this narrow view
  to avoid briefly reporting the sealed segment as current.
  """
  sink = get_active_sink(chat_id)
  message_id = getattr(sink, "assistant_message_id", None)
  return str(message_id) if message_id else None


def active_sink_activity_position(chat_id: str) -> dict | None:
  """Read the loop-published immutable frontier, including from a send worker.

  Text offsets use browser UTF-16 units. Mutable reducer blocks never cross
  this boundary; conversion only runs once per activity, not once per token.
  """
  sink = get_active_sink(chat_id)
  frontier = getattr(sink, "_activity_frontier", None)
  if frontier is None:
    return None
  message_id, block_index, text, block_key, block_distance = frontier
  position = {"assistant_message_id": message_id, "block_index": block_index}
  if block_key is not None:
    position.update(block_key=block_key, block_distance=block_distance)
  if text is not None:
    position["text_offset"] = len(text.encode("utf-16-le", errors="surrogatepass")) // 2
  return position


def active_sink_stream_snapshot(chat_id: str, broadcast) -> dict | None:
  """Freeze the current assistant segment for one snapshot-capable subscriber.

  The sink is the reduction authority for a running turn: every content event
  reaches ``assistant_blocks`` before it reaches the broadcast.  Pairing by
  broadcast identity prevents a late sink from seeding a successor turn (or a
  successor sink from seeding a completed broadcast during teardown). ``None``
  means the caller must use ordinary event-log replay; an empty list is a valid
  live snapshot before the assistant has produced its first item.
  """
  sink = get_active_sink(chat_id)
  if sink is None or sink.bc is not broadcast:
    return None
  return {
    "items": copy.deepcopy(sink.assistant_blocks),
    "assistant_message_id": sink.assistant_message_id,
  }


def unregister_active_sink(chat_id: str, sink: "ChatEventSink") -> None:
  """Drop the live sink for `chat_id`, identity-keyed.

  Only clears when `sink` still owns the slot, so a turn ending after a
  successor turn already re-registered can't strand the successor's sink.
  """
  if _active_sinks.get(chat_id) is sink:
    _active_sinks.pop(chat_id, None)


def active_sink_memory_diagnostics(*, include_payloads: bool = True) -> list[dict]:
  """Describe live response payloads without exposing their content."""
  from app.memory_observability import estimate_payload_bytes

  diagnostics = []
  for chat_id, sink in list(_active_sinks.items()):
    payload_bytes = None
    if include_payloads:
      try:
        payload_bytes = estimate_payload_bytes(sink.assistant_blocks)
      except RuntimeError:
        pass
    diagnostics.append({
      "chat_id": chat_id,
      "assistant_block_count": len(sink.assistant_blocks),
      "assistant_payload_bytes": payload_bytes,
      "pending_lifecycle_writes": len(sink._lifecycle_writes),
    })
  return diagnostics


def steered_into_turn_event(
  stored_messages: list[dict],
  *,
  pending_revision: int,
  assistant_message_id: str | None = None,
  sealed_items: list[dict] | None = None,
  next_assistant_message_id: str | None = None,
  items: list[dict] | None = None,
) -> dict:
  """Build the `steered_into_turn` SSE payload for a batch of steered rows.

  `steered_into_turn` is the AUTHORITATIVE CUT and the client's ONLY "seal the
  live stream here and re-base it" signal. It means the transcript split has
  COMMITTED: A1 sealed, these rows appended after it, the sink reset for A2. So
  it may only be published from the instant the split really happens — by the
  live provider handle through the owning sink, after provider acknowledgement
  and ``split_for_steer`` both complete.

  Publishing it at HTTP arrival on a deferred path is what made a
  steer paint duplicated output for the rest of the turn: every block the runner
  streamed between arrival and the real seal was accumulated into the sealed A1
  AND left at the head of the client's freshly re-based stream. The deferred
  path publishes NOTHING at arrival — the 202's own `pending_messages` is what
  keeps the accepted row visible until the cut, so there is no second channel
  reconciling the same tray.

  ``pending_revision`` is the queue revision this cut committed, so the client
  ignores any queue list read before it.
  """
  return {
    "type": "steered_into_turn",
    "pending_revision": pending_revision,
    "messages": [
      {
        **copy.deepcopy(msg),
        "role": "user",
        "cid": cid_of(msg),
        "steered": True,
      }
      for msg in stored_messages
    ],
    # Backward-compatible shape for any existing client still expecting a
    # single steered row.
    "ts": stored_messages[-1].get("ts"),
    "content": stored_messages[-1].get("content", ""),
    **(
      {"assistant_message_id": assistant_message_id}
      if assistant_message_id else {}
    ),
    **({"sealed_items": copy.deepcopy(sealed_items)} if sealed_items is not None else {}),
    **(
      {"next_assistant_message_id": next_assistant_message_id}
      if next_assistant_message_id else {}
    ),
    **({"items": copy.deepcopy(items)} if items is not None else {}),
  }


def steer_delivery_failed_event(consume_pending_cids: list[str]) -> dict:
  """Tell the client that an admitted steer stayed in the durable queue.

  Provider steering is settled by the live runner after the HTTP request has
  returned. If that provider-side delivery fails or the turn ends first, the
  rows remain in ``pending_messages`` and are still safe, but the client must
  release their temporary "being steered" presentation reservation and show
  them as ordinary queued work again.
  """
  return {
    "type": "steer_delivery_failed",
    "consume_pending_cids": list(consume_pending_cids),
  }


class ChatEventSink:
  """Bridges SDK-runner events to broadcast + the chat-writer actor.

  SDK runners publish Möbius events via `sink.publish(event)`. The
  sink forwards each event to the real broadcast, accumulates assistant
  content blocks for the message-in-progress, captures
  `session_id` + `cost_usd` from terminal events, and routes every
  transcript write through the single-writer actor (`chat_writer`) keyed
  on `(chat_id, run_token)`. This keeps SDK runners pure (one-way SDK →
  events) while the chat-side state stays here.

  Lifetime: one sink per `_run_chat_impl` call. After the runner
  returns, the chat-impl wrapper awaits `finalize()`, which submits the
  terminal `Finalize` to the actor and awaits its ack before the turn's
  queue-drain / continuation runs.

  Why the actor (this is the C2 activation): the streaming save is a
  `db.commit()` against SQLite. With `busy_timeout=5000` (database.py) a
  commit under write contention can block its thread for up to 5s.
  Running that on the event loop stalled every other chat's SSE; running
  it inline on the request session re-introduced the lost-update race
  (the actor builds a snapshot from an old read while a request commits
  an answer, then the actor's stale snapshot clobbers it). The actor is
  the SOLE runtime mutator of both JSON blobs (`messages`,
  `pending_messages`), so the blocking commit is off-loop AND
  serialized: no lost update, no SSE stall.

  Write semantics:
    - ordinary events (text/tool/etc.) → `PersistTranscript`
      (coalescible, fire-and-forget; a later snapshot or Finalize
      repairs a dropped write — a done-callback logs an exception so a
      failure is visible);
    - `error` → `PersistError` (fire-and-forget, non-coalescing);
    - `question` is REJECTED by `publish()` — it must go through
      `publish_question()` (save-before-broadcast), so a runner can't
      bypass the QuestionCommit barrier;
    - private helper lifecycle facts are buffered and fenced (with one retry)
      by `finalize()` because no transcript snapshot can reconstruct them;
    - `finalize()` → `Finalize` (commit-before-ack: the queue only
      drains / a continuation only schedules once the terminal state is
      durable).
  """

  _SAVE_INTERVAL_SECS = 1.0
  # Subset of app.events.EventType that forces a save so the user does
  # not reconnect into a stale transcript mid-turn. Each is a
  # fire-and-forget PersistTranscript / PersistError. (`question` is not
  # here: publish() rejects question events outright — they go through
  # publish_question()'s save-before-broadcast barrier instead.)
  _IMMEDIATE_SAVE_TYPES = frozenset(
    {
      "context_compacting", "context_compacted", "tool_start", "tool_end",
      "task_start", "task_done", "secure_input_request", "secure_input_settled", "error",
    }
  )

  def __init__(
    self,
    bc,
    chat_id: str,
    run_token: str | None = None,
    *,
    agent_activity_binding: AgentActivityBinding = EMPTY_AGENT_ACTIVITY_BINDING,
    provider_id: str | None = None,
    silent_chat_note: bool = False,
    names_change_only: bool = False,
  ):
    self.bc = bc
    self.chat_id = chat_id
    self.provider_id = provider_id
    # Exact manifest-declared app commands this turn may decorate. Resolve once
    # while the caller's DB session is live; provider turns can run for hours.
    self._agent_activity_binding = agent_activity_binding
    self._side_tasks: set[asyncio.Task] = set()
    # Per-turn run identity, allocated by the scheduler and threaded in
    # via `_run_chat_impl`. The sink stamps it on every writer-actor
    # command so the actor coalesces/fences this turn's snapshots under
    # `(chat_id, run_token)`. `""` for a tokenless legacy/test caller —
    # the actor tolerates an empty token (its own key).
    self.run_token = run_token
    # One identity follows this assistant segment through the live stub,
    # snapshots, SSE reconnects, terminal persistence, and browser promotion.
    # The first segment reuses the durable physical-run id; a steer rotates to
    # a run-scoped segment id after sealing the prior one.
    self._assistant_segment = 0
    self.assistant_message_id = (
      run_token or f"assistant-{uuid.uuid4().hex}"
    )
    self.assistant_blocks: list = []
    # Exact helper report for this assistant segment; not live prose.
    self._assistant_result: tuple[str, str] | None = None
    self._activity_frontier = None
    self._activity_raw_length = 0
    self.session_id: str | None = None
    self.cost_usd: float | None = None
    self._last_save = 0.0
    # Generated-file publication briefly waits for the writer to choose a
    # collision-free display name. Ordinary provider events may still arrive
    # in that window. Keep reducing/broadcasting them, but defer snapshots
    # until the final file entry can be merged without exposing a placeholder.
    self._generated_file_lock = asyncio.Lock()
    self._generated_file_pending = False
    self._generated_file_revision = 0
    self._uncertain_generated_files: dict[str, dict] = {}
    # The last error message published via publish() during this turn, or None.
    # Used by finalize(): a turn that errors before accumulating any content
    # (auth failure, connect timeout) leaves assistant_blocks empty, so the
    # normal finalize no-op fires and the error is never persisted — it exists
    # only in the 30s in-memory event log. On reconnect the failure is
    # invisible. When blocks are empty but _last_error is set, finalize()
    # synthesizes a minimal error block so the turn is durable.
    self._last_error: str | None = None

    # True only for the duration of `split_for_steer`. While set, `publish()`
    # still broadcasts and accumulates the continuation's blocks, but does NOT
    # submit a transcript snapshot — a snapshot landing mid-split would target
    # the still-trailing pre-steer assistant message (A1) and overwrite it
    # with continuation text before A1 is sealed and the steered user row is
    # appended. Cleared once the split's transcript writes have committed, so
    # the next snapshot (or the terminal finalize) appends the continuation as
    # a fresh assistant message.
    self._steering = False
    self._lifecycle_writes: list[tuple[RecordAgentLifecycle, object]] = []
    # Some providers stream command output but omit the final aggregate. Keep
    # only the bounded raw tail needed by protocol receipts; presentation
    # carving and persisted tool output remain independent.
    self._app_output_tails: dict[str, str] = {}
    self._turn_end_ids: set[str] = set()
    # Open tracing spans for this turn's tool calls, keyed by tool_use_id.
    self._tool_spans: dict[str, object] = {}
    # Chat-note blocks (app.silent_chat_note). Off (a confined room agent, or
    # no model run): text passes through untouched. On: each assistant text
    # item's raw stream is kept per item so only its note-free prefix is
    # broadcast and persisted, and its blocks are saved once the item is
    # complete.
    self._silent_note = silent_chat_note
    # A shared project's agent: of its blocks only ``project_change`` counts,
    # so what other people write never reaches the owner's own notes.
    self._names_change_only = names_change_only
    self._note_streams: dict[str, dict] = {}
    self._note_anon = 0
    self._note_last: asyncio.Task | None = None
    self._note_pending: list[tuple[asyncio.Task, object]] = []
    self._note_outcomes: list[dict] = []
    self._notes_settled = False

  def _start_side_task(
    self,
    awaitable: Awaitable[None],
    *,
    failure_message: str,
    warn: bool = False,
  ) -> None:
    """Keep a short in-turn side task alive and consume its terminal state."""
    task = asyncio.create_task(awaitable)
    self._side_tasks.add(task)

    def _settle(done: asyncio.Task) -> None:
      self._side_tasks.discard(done)
      try:
        done.result()
      except asyncio.CancelledError:
        pass
      except Exception:
        report = _get_logger().warning if warn else _get_logger().debug
        report(failure_message, self.chat_id, exc_info=True)

    task.add_done_callback(_settle)

  def _prepare_thinking_event(self, event: ChatEvent) -> None:
    """Give a reasoning run stable identity before reducer + broadcast."""
    if event.get("type") not in ("thinking", "thinking_final"):
      return
    last = self.assistant_blocks[-1] if self.assistant_blocks else None
    if (
      last
      and last.get("type") == "thinking"
      and not last.get("_thinking_closed")
      and last.get("thinking_id")
    ):
      event["thinking_id"] = last["thinking_id"]
    else:
      event["thinking_id"] = event.get("thinking_id") or (
        f"think-{uuid.uuid4().hex}"
      )

  def _publish_activity_frontier(self) -> None:
    """Replace one immutable cross-thread view after the loop-owned reduction.

    Keep text itself (immutable) here; UTF-16 sizing happens only when an
    activity is captured, never for each streamed token. Boundary markers are
    reducer-only and absent from persisted blocks.
    """
    previous = self._activity_frontier
    if (
      previous is not None
      and len(self.assistant_blocks) == self._activity_raw_length
      and previous[0] == self.assistant_message_id
      and previous[2] is not None
      and self.assistant_blocks
      and self.assistant_blocks[-1].get("type") == "text"
    ):
      # Most calls only extend the same immutable text string. Do not scan
      # the full tool history for each token in a long-running turn.
      self._activity_frontier = (
        previous[0], previous[1],
        str(self.assistant_blocks[-1].get("content") or ""),
        previous[3], previous[4],
      )
      return
    self._activity_raw_length = len(self.assistant_blocks)
    # Share the seal contract: an early steer drops empty/whitespace-only
    # segments. Advertising their identity would permanently orphan activity.
    if not blocks_have_renderable_content(self.assistant_blocks):
      self._activity_frontier = None
      return
    blocks = [b for b in self.assistant_blocks if b.get("type") != "text_boundary"]
    trailing = blocks[-1] if blocks else None
    text = None
    index = len(blocks)
    if trailing and trailing.get("type") == "text":
      index -= 1
      text = str(trailing.get("content") or "")
    block_key = None
    distance = None
    for reference in range(min(index, len(blocks) - 1), -1, -1):
      block = blocks[reference]
      for field, prefix in (
        ("question_id", "question"), ("tool_use_id", "tool"),
        ("thinking_id", "thinking"),
      ):
        if block.get(field):
          block_key = f"{prefix}:{block[field]}"
          distance = index - reference
          break
      if block_key is not None:
        break
    self._activity_frontier = (
      self.assistant_message_id, index, text, block_key, distance,
    )

  def _deferred_snapshot(
    self,
    blocks: list,
    *,
    complete_all: bool = False,
    assistant_message_id: str | None = None,
  ) -> tuple[dict, list[StashThinkingTrace]]:
    """Build a bounded transcript snapshot plus its full-text sidecars."""
    snapshot = copy.deepcopy(build_assistant_message(blocks))
    snapshot["id"] = assistant_message_id or self.assistant_message_id
    report = self._assistant_result
    if report is not None and report[0] == snapshot["id"]:
      # The ordinary last text already carries most final answers. Persist a
      # separate result only when it differs (including an explicit empty one).
      texts = [block["content"].strip() for block in snapshot.get("blocks") or []
               if block.get("type") == "text" and isinstance(block.get("content"), str)
               and block["content"].strip()]
      if not texts or texts[-1] != report[1].strip():
        snapshot["result"] = report[1]
    stashes: list[StashThinkingTrace] = []
    for source, persisted in zip(
      [b for b in blocks if b.get("type") != "text_boundary"],
      snapshot.get("blocks") or [],
    ):
      if source.get("type") != "thinking":
        continue
      content = str(source.get("content") or "")
      if len(content) <= THINKING_INLINE_THRESHOLD:
        continue
      thinking_id = source.get("thinking_id") or f"think-{uuid.uuid4().hex}"
      source["thinking_id"] = thinking_id
      revision = len(content)
      complete = bool(complete_all or source.get("_thinking_closed"))
      persisted.clear()
      persisted.update({
        "type": "thinking",
        "thinking_id": thinking_id,
        "thinking_deferred": True,
        "thinking_revision": revision,
        "thinking_complete": complete,
        "duration_ms": source.get("duration_ms", 0),
      })
      stashes.append(StashThinkingTrace(
        chat_id=self.chat_id,
        thinking_id=thinking_id,
        content=content,
        revision=revision,
        complete=complete,
      ))
    return snapshot, stashes

  def _submit_fire_and_forget(self, cmd) -> None:
    """Submit a fire-and-forget transcript write; log a failed ack.

    `PersistTranscript` / `PersistError` are coalescible / non-terminal:
    a dropped write is repaired by a later snapshot or the terminal
    `Finalize`, so the caller does NOT await the ack. But a silently
    failing ack would hide a real persistence problem, so attach a
    done-callback that logs the exception (a `None` result — a coalesced
    snapshot superseded before it committed — is the normal drop and is
    not logged).
    """
    ack = get_writer().submit(cmd)

    def _log_if_failed(fut, _kind=type(cmd).__name__, _cid=self.chat_id):
      try:
        fut.result()
      except Exception:
        _get_logger().exception(
          "chat writer %s ack failed chat_id=%s (a later snapshot/"
          "Finalize repairs)", _kind, _cid,
        )

    ack.add_done_callback(_log_if_failed)

  def _app_activity_for_tool(self, tool_use_id) -> dict | None:
    """Return the command-authenticated app marker for this tool."""
    for blk in reversed(self.assistant_blocks):
      if blk.get("type") != "tool":
        continue
      if tool_use_id:
        if blk.get("tool_use_id") == tool_use_id:
          activity = blk.get("app_activity")
          return activity if isinstance(activity, dict) else None
        continue
      # Legacy events without an id: the newest still-open tool is the only
      # safe candidate, matching `_tool_block_for_event`'s fallback.
      if blk.get("status") != "done":
        activity = blk.get("app_activity")
        return activity if isinstance(activity, dict) else None
    return None

  def _stamp_app_activity(
    self, event: ChatEvent, *, result_content: object = None,
  ) -> None:
    """Attach one generic app-owned activity across the tool lifecycle.

    A call whose owner declared the tool routine is marked once, at its start.
    """
    if event.get("type") in ("tool_start", "tool_input"):
      if event.get("type") == "tool_start":
        if is_routine_tool(event.get("tool"), self._agent_activity_binding):
          event["routine"] = True
        activity = activity_from_app_tool(
          event.get("tool"), self._agent_activity_binding,
        )
        if activity is not None:
          event["app_activity"] = activity
          return
      if event.get("type") == "tool_start" and event.get("tool") != "Bash":
        return
      # Both a tool_start AND a tool_input can arrive for one tool call on the
      # Claude runner. Stamp the command-derived marker exactly once per block:
      # if the block for this tool_use_id already carries an activity marker, leave
      # it settled and skip. (Codex has no tool_input; Claude's tool_start input
      # is empty, so in practice only one phase produces a marker — this keeps a
      # future runner that populates both from double-stamping.)
      if self._app_activity_for_tool(event.get("tool_use_id")) is not None:
        return
      activity = activity_from_command(
        event.get("input"), self._agent_activity_binding,
      )
      if activity is not None:
        event["app_activity"] = activity
      return
    pending = self._app_activity_for_tool(event.get("tool_use_id"))
    if event.get("output_complete") and pending is not None:
      blk = _tool_block_for_event(self.assistant_blocks, event.get("tool_use_id"))
      content = (
        event.get("content") if result_content is None else result_content
      )
      # A provider reports an app tool's result as text (Claude) or as the JSON
      # of the MCP result object (Codex); its receipt is a line inside that
      # text. A shell-command activity's output is already that text, so only
      # unwrap for an app-tool call.
      if is_app_tool_call(
        blk.get("tool") if isinstance(blk, dict) else None,
        self._agent_activity_binding,
      ):
        content = app_tool_result_text(content)
      dispatch = background_dispatch(content)
      if dispatch is not None and event.get("output_exit_code") in (None, 0):
        event["app_activity"] = defer_activity(pending, dispatch)
        return
      if (
        event.get("output_exit_code") in (None, 0)
        and (not isinstance(content, str) or not content.strip())
      ):
        # Codex can deliver a command result to the model while omitting the
        # terminal aggregate. Prefer any transcript-facing streamed tail:
        # App receipts print last, so the streamed tail is sufficient without
        # accumulating unbounded command output in a second buffer.
        streamed = blk.get("output") if isinstance(blk, dict) else None
        if isinstance(streamed, str) and streamed.strip():
          content = streamed
      if (
        event.get("output_exit_code") in (None, 0)
        and (not isinstance(content, str) or not content.strip())
      ):
        event["app_activity"] = activity_without_receipt(pending)
      else:
        event["app_activity"] = activity_from_result(
          pending, content, event.get("output_exit_code"),
        )

  def _deferred_app_activity_blocks(
    self, task_id: str | None = None,
  ) -> list[dict]:
    """Tool blocks whose app activity is waiting on a background task."""
    found = []
    for blk in self.assistant_blocks:
      if blk.get("type") != "tool":
        continue
      activity = blk.get("app_activity")
      if not isinstance(activity, dict) or activity.get("status") != "running":
        continue
      if not isinstance(activity.get("task_id"), str):
        continue
      if task_id is not None and activity["task_id"] != task_id:
        continue
      found.append(blk)
    return found

  def _settle_deferred_app_activity(
    self, pending: dict, task_status: object,
  ) -> dict:
    """Read the background task's captured output and settle the lookup.

    Only this chat's own scratch task file is honored; an unreadable or
    still-empty file is a failed lookup, never a silent success.
    """
    path = background_output_path(
      pending, str(agent_scratch_root() / str(self.chat_id)),
    )
    text = None
    if path is not None:
      try:
        with open(path, "rb") as handle:
          handle.seek(0, 2)
          size = handle.tell()
          handle.seek(max(0, size - MAX_RESULT_SCAN_CHARS))
          text = handle.read().decode("utf-8", "replace")
      except OSError:
        text = None
    return activity_from_task_output(pending, text, task_status)

  def _stamp_deferred_app_activity_done(self, event: ChatEvent) -> None:
    """Settle an app activity from its background task's terminal event."""
    task_id = event.get("task_id")
    if task_id is None:
      return
    blocks = self._deferred_app_activity_blocks(str(task_id))
    if blocks:
      event["app_activity"] = self._settle_deferred_app_activity(
        blocks[0]["app_activity"], event.get("status"),
      )

  def _peer_message_for_tool(self, tool_use_id) -> dict | None:
    """Return the start-phase peer-network marker for this tool, if any."""
    for blk in reversed(self.assistant_blocks):
      if blk.get("type") != "tool":
        continue
      if tool_use_id:
        if blk.get("tool_use_id") == tool_use_id:
          pm = blk.get("peer_message")
          return pm if isinstance(pm, dict) else None
        continue
      if blk.get("status") != "done":
        pm = blk.get("peer_message")
        return pm if isinstance(pm, dict) else None
    return None

  def _stamp_saved_screenshot(self, event: ChatEvent) -> None:
    """Name the chat-media file a screenshot step saved (screenshot_steps).

    Read from the full result before reduction, so the step can render its
    picture without the chat downloading that result again.
    """
    blk = _tool_block_for_event(self.assistant_blocks, event.get("tool_use_id"))
    name = saved_screenshot_file(
      blk.get("tool") if blk is not None else None,
      event.get("content"),
      self.chat_id,
    )
    if name is not None:
      event[SAVED_IMAGE_FIELD] = name

  def _stamp_peer_message(self, event: ChatEvent) -> None:
    """Name a Möbius peer-network exchange on the event, in two phases.

    The tool NAME alone identifies the exchange, so the live turn can say it is
    coordinating while the call runs. The output phase settles it from the
    tool's own structured JSON (resolved peer names, kind, body) — the sole
    authority, so a running marker can never prematurely claim what was said.
    The output settle runs BEFORE reduction so the full result JSON is parsed.
    """
    if event.get("type") in ("tool_start", "tool_input"):
      if self._peer_message_for_tool(event.get("tool_use_id")) is not None:
        return
      marker = peer_message_from_call(event.get("tool"))
      if marker is not None:
        event["peer_message"] = marker
      return
    pending = self._peer_message_for_tool(event.get("tool_use_id"))
    if event.get("output_complete") and pending is not None:
      event["peer_message"] = settle_peer_message(
        pending,
        event.get("content"),
        event.get("output_exit_code"),
      )

  def _reduce_tool_output(self, event: ChatEvent) -> bool:
    """Move a large tool_output's full text OFF the wire (contract rule 6).

    This is the single funnel where the live SSE push, the catch-up event_log,
    and the persisted Chat.messages blob all branch from one event object, so
    rewriting the event here bounds all three at once and keeps the live and
    replayed excerpts byte-identical by construction.

    Rewrites the event to a bounded head+tail excerpt and stamps
    `output_truncated` / `output_full_len` / `output_exit_code` / `tool_use_id`,
    then stashes the FULL text via the writer actor keyed by tool_use_id.

    One pass-through leaves the event unchanged: a small output (<= threshold),
    where a fetch round-trip costs more than the bytes.

    Both SDK runners tag every tool block's id now, so a large tool_output with
    NO tool_use_id is unexpected. Rather than keep the full text inline (the
    retired dual-read `?ts=&i=` fallback), mint a stash id, log loudly, and still
    reduce+stash under it — the smallest behavior that can't silently ship a fat
    block with no fetchable full text.

    The stash is submitted UNCONDITIONALLY — never gated on `_steering` (unlike
    the transcript save in `publish`) — so a tool that completes during a steer
    split does not strand a truncated block with no fetchable full text."""
    content = event.get("content")
    if (not isinstance(content, str)
        or len(content) <= TOOL_OUTPUT_INLINE_THRESHOLD):
      return False
    if not self.chat_id:
      # No chat to key a stash by (a detached/synthetic sink — chat_id is always
      # set on the live path). Can't move the text off-wire safely, so leave it.
      return False
    tool_use_id = event.get("tool_use_id")
    if not tool_use_id:
      # Unexpected post-card-221: mint a stash id and stamp it on the event so
      # the block fetches the full text by id via /tool-output/{tool_use_id}.
      tool_use_id = f"synth-{uuid.uuid4().hex}"
      event["tool_use_id"] = tool_use_id
      _get_logger().warning(
        "large tool_output arrived with no tool_use_id chat_id=%s; "
        "minted stash id %s", self.chat_id, tool_use_id,
      )
    full = content
    excerpt, full_len, parsed_exit_code = excerpt_tool_output(full)
    event["content"] = excerpt
    event["output_truncated"] = True
    event["output_full_len"] = full_len
    # Codex can supply a typed exit code independently of its display text.
    # That runner-owned fact outranks best-effort parsing of the excerpt.
    typed_exit_code = event.get("output_exit_code")
    if not isinstance(typed_exit_code, int) or isinstance(typed_exit_code, bool):
      event["output_exit_code"] = parsed_exit_code
    self._submit_fire_and_forget(
      StashToolOutput(
        chat_id=self.chat_id, tool_use_id=tool_use_id, output=full,
      )
    )
    return True

  def _stash_full_edit_diff(self, event: ChatEvent) -> None:
    """Move a truncated edit preview's complete diff off-wire.

    Provider adapters attach ``_full_diff`` only as an in-process handoff.
    This funnel removes it before reduction, persistence, catch-up replay, or
    SSE can observe the event, then records a stable sidecar id on the bounded
    preview. Repeated patch updates for the same tool overwrite that sidecar,
    so the final complete patch wins without growing Chat.messages.
    """
    preview = event.get("edit_preview")
    if not isinstance(preview, dict):
      return
    clean_preview = dict(preview)
    full_diff = clean_preview.pop("_full_diff", None)
    event["edit_preview"] = clean_preview
    if not isinstance(full_diff, str) or not full_diff:
      return
    tool_use_id = event.get("tool_use_id")
    if not self.chat_id or not isinstance(tool_use_id, str) or not tool_use_id:
      _get_logger().warning(
        "full edit diff arrived without a stable owner chat_id=%s tool_use_id=%s",
        self.chat_id, tool_use_id,
      )
      return
    sidecar_id = edit_diff_sidecar_id(self.chat_id, tool_use_id)
    clean_preview["full_id"] = sidecar_id
    self._submit_fire_and_forget(
      StashToolOutput(
        chat_id=self.chat_id, tool_use_id=sidecar_id, output=full_diff,
      )
    )

  async def publish_generated_file(self, event: dict) -> str | object | None:
    """Atomically save a detected download and its transcript association.

    `RecordGeneratedFile` may suffix a repeated display name. A unique private
    placeholder lets the writer choose that name and commit both the metadata
    row and complete live transcript snapshot in one transaction. Only then do
    we expose the final key on SSE and let the caller consume the inbox source.
    """
    public_event = {
      key: value for key, value in event.items() if not key.startswith("_")
    }
    name = public_event.get("name")
    path = public_event.get("path")
    if not isinstance(name, str) or not name or not isinstance(path, str) or not path:
      return None
    if not self.chat_id:
      return None
    async with self._generated_file_lock:
      if self._uncertain_generated_files:
        return PUBLICATION_UNCERTAIN
      placeholder = f"__pending_generated_{uuid.uuid4().hex}"
      provisional_blocks = copy.deepcopy(self.assistant_blocks)
      provisional = dict(public_event)
      provisional["name"] = placeholder
      if not process_event(provisional, provisional_blocks):
        return None
      snapshot, stashes = self._deferred_snapshot(provisional_blocks)
      self._generated_file_pending = True
      try:
        ack = get_writer().submit(
          RecordGeneratedFile(
            chat_id=self.chat_id,
            name=name,
            path=path,
            size=public_event.get("size") or 0,
            mime_type=public_event.get("mime_type") or "application/octet-stream",
            snapshot=snapshot,
            placeholder=placeholder,
            thinking_stashes=stashes,
          )
        )
        try:
          final_name = await _await_ack(ack)
        except asyncio.TimeoutError:
          _get_logger().warning(
            "generated-file atomic commit timed out chat_id=%s name=%s",
            self.chat_id, name, exc_info=True,
          )
          self._uncertain_generated_files[path] = {
            "event": copy.deepcopy(public_event),
            "data_dir": event.get("_capture_data_dir"),
            "captured": {
              "name": name,
              "path": path,
              "_source_identity": event.get("_source_identity"),
            },
          }
          return PUBLICATION_UNCERTAIN
        except Exception:
          _get_logger().warning(
            "generated-file atomic commit failed chat_id=%s name=%s",
            self.chat_id, name, exc_info=True,
          )
          final_name = None

        if isinstance(final_name, str) and final_name:
          public_event["name"] = final_name
          process_event(public_event, self.assistant_blocks)
          self._generated_file_revision += 1
        else:
          final_name = None

        # Events reduced while the writer chose a collision-free name were
        # deliberately not snapshotted: they would omit the file or persist a
        # private placeholder. Commit the merged state, and repeat if another
        # event landed while that barrier itself was in flight.
        while self.assistant_blocks and (
          final_name is not None or self._generated_file_revision
        ):
          revision = self._generated_file_revision
          merged_snapshot, merged_stashes = self._deferred_snapshot(
            self.assistant_blocks,
          )
          try:
            await _await_ack(get_writer().submit(
              PersistTranscriptBarrier(
                chat_id=self.chat_id,
                run_token=self.run_token or "",
                snapshot=merged_snapshot,
                thinking_stashes=merged_stashes,
              )
            ))
          except Exception:
            _get_logger().warning(
              "generated-file transcript barrier failed chat_id=%s name=%s",
              self.chat_id, name, exc_info=True,
            )
            break
          self._last_save = time.monotonic()
          if self._generated_file_revision == revision:
            break
      finally:
        self._generated_file_pending = False

      if final_name is None:
        return None
      self._publish_activity_frontier()
      try:
        self.bc.publish(public_event)
      except Exception:
        _get_logger().warning(
          "generated-file live broadcast failed chat_id=%s name=%s",
          self.chat_id, final_name, exc_info=True,
        )
      return final_name

  def generated_file_commit_unresolved(self) -> bool:
    """Whether a timed-out file commit may still land; settling decides it."""
    return bool(self._uncertain_generated_files)

  async def settle_uncertain_generated_files(self) -> None:
    """Merge every late file commit before a terminal snapshot can replace it.

    Finalize always calls this; a runner may call it earlier to learn a
    capture's outcome while the turn can still say so.
    """
    for path, pending in list(self._uncertain_generated_files.items()):
      final_name = await _await_ack(get_writer().submit(
        ResolveGeneratedFilePublication(chat_id=self.chat_id, path=path),
      ))
      data_dir = pending.get("data_dir")
      captured = pending.get("captured")
      if (
        not isinstance(data_dir, str) or not data_dir
        or not isinstance(captured, dict)
      ):
        raise RuntimeError("late generated-file commit lost settlement evidence")
      if isinstance(final_name, str) and final_name:
        committed = copy.deepcopy(pending["event"])
        committed["name"] = final_name
        if process_event(committed, self.assistant_blocks):
          self._generated_file_revision += 1
          self._publish_activity_frontier()
          try:
            self.bc.publish(committed)
          except Exception:
            _get_logger().warning(
              "late generated-file broadcast failed chat_id=%s name=%s",
              self.chat_id, final_name, exc_info=True,
            )
      accepted = isinstance(final_name, str) and bool(final_name)
      if not await asyncio.to_thread(
        _settle_capture,
        data_dir,
        self.chat_id,
        captured,
        accepted=accepted,
      ):
        raise RuntimeError("late generated-file commit could not settle capture")
      self._uncertain_generated_files.pop(path, None)

  async def generated_file_capacity(self) -> int:
    """Return how many files can fit before performing any disk copies."""
    # An unresolved commit may still consume a row, and a publication behind
    # it would only leave another frozen copy. Report no room until it settles.
    if not self.chat_id or self._uncertain_generated_files:
      return 0
    try:
      return int(await _await_ack(get_writer().submit(
        CheckGeneratedFileCapacity(chat_id=self.chat_id),
      )))
    except Exception:
      _get_logger().warning(
        "generated-file capacity check failed chat_id=%s",
        self.chat_id, exc_info=True,
      )
      return 0

  def record_lifecycle(self, event: dict) -> None:
    """Queue private lifecycle metadata without broadcasting it.

    Unlike coalescible transcript snapshots, these append-only facts cannot be
    reconstructed by Finalize. Their acknowledgements are retained and fenced
    at turn finalization, with one idempotent retry on failure.
    """
    if not (self.chat_id and self.run_token):
      return
    lifecycle = normalize_chat_event(
      chat_id=self.chat_id,
      chat_run_id=self.run_token,
      event=event,
      observed_at=datetime.now(UTC),
    )
    if lifecycle is not None:
      cmd = RecordAgentLifecycle(values=lifecycle)
      ack = get_writer().submit(cmd)
      self._lifecycle_writes.append((cmd, ack))

  async def _flush_lifecycle(self) -> None:
    pending = self._lifecycle_writes
    self._lifecycle_writes = []
    for cmd, ack in pending:
      try:
        await _await_ack(ack)
      except Exception:
        _get_logger().warning(
          "agent lifecycle write failed; retrying once chat_id=%s",
          self.chat_id, exc_info=True,
        )
        # RecordAgentLifecycle is event-key idempotent, so retrying after an
        # ambiguous timeout cannot duplicate a committed fact. A fresh command
        # is essential: writer commands own their ack Future, and resubmitting
        # the failed object would just return that already-failed Future.
        retry = RecordAgentLifecycle(values=cmd.values)
        await _await_ack(get_writer().submit(retry))

  def _trace_tool_event(self, event: ChatEvent) -> None:
    """One span per tool call: its name, duration and failure, never content."""
    tool_use_id = event.get("tool_use_id")
    if not isinstance(tool_use_id, str) or not tool_use_id:
      return
    event_type = event.get("type")
    if event_type == "tool_start" and tool_use_id not in self._tool_spans:
      tool = str(event.get("tool") or "unknown")
      self._tool_spans[tool_use_id] = tracing.start_span(
        f"tool {tool}", {"mobius.tool": tool, "mobius.chat_id": self.chat_id},
      )
    elif event_type == "tool_output" and event.get("output_exit_code") not in (None, 0):
      tracing.annotate(self._tool_spans.get(tool_use_id), {"mobius.tool.failed": True})
    elif event_type == "tool_end":
      tracing.end_span(self._tool_spans.pop(tool_use_id, None))

  def _end_open_tool_spans(self) -> None:
    for handle in self._tool_spans.values():
      tracing.end_span(handle, error="turn ended before the tool finished")
    self._tool_spans.clear()

  def _filter_note_text(self, event: ChatEvent) -> bool:
    """Withhold chat-note blocks from assistant text; False drops it.

    Runs before any reduction or broadcast, so neither the live stream, its
    catch-up log nor the transcript ever holds block text. Applies only to
    this run's provider text events, never tool output or user messages.
    """
    event_type = event.get("type")
    if event_type not in ("text", "text_final"):
      abandoned = self._note_streams.get(event.get("replace_text_item_id") or "")
      if event_type == "text_boundary" and abandoned is not None:
        abandoned["final"] = True  # the provider discarded this item's text
      if event_type not in ("done", "usage"):
        self._note_anon += 1
      return True
    content = event.get("content")
    if not isinstance(content, str):
      return True
    key = event.get("text_item_id") or f"anon-{self._note_anon}"
    stream = self._note_streams.setdefault(
      key, {"raw": "", "shown": "", "applied": 0, "final": False,
            "item": event.get("text_item_id")},
    )
    if event_type == "text":
      if stream["final"]:
        return False
      stream["raw"] += content
      visible = split_notes(stream["raw"], final=False).visible
      if not visible.startswith(stream["shown"]):
        return False
      event["content"] = visible[len(stream["shown"]):]
      stream["shown"] = visible
      return bool(event["content"])
    if stream["item"] is None:
      # An anonymous final may follow its deltas across a boundary event; it
      # is authoritative for the stream it completes, so that stream's
      # blocks are counted here rather than settled a second time.
      for other in self._note_streams.values():
        if (other is not stream and other["item"] is None and not other["final"]
            and content.startswith(other["raw"])):
          other["final"] = True
          stream["applied"] = max(stream["applied"], other["applied"])
    stream["raw"], stream["final"] = content, True
    split = split_notes(content, final=True)
    self._queue_note_blocks(stream, split.blocks)
    stream["shown"] = split.visible
    event["content"] = split.visible if split.visible.strip() else ""
    return True

  @property
  def wrote_note_text(self) -> bool:
    """Whether the agent wrote any assistant text, even if all of it was a
    hidden chat-note block."""
    return any(stream["raw"].strip() for stream in self._note_streams.values())

  def _queue_note_blocks(self, stream: dict, blocks: list) -> None:
    """Save each new block in order, through the note's one save path."""
    for block in blocks[stream["applied"]:]:
      if block.fields is None:
        self._note_outcomes.append({
          "outcome": "shown" if block.shown else "malformed",
          "reason": block.error, "body": block.body,
        })
        continue
      self._note_last = asyncio.create_task(
        self._apply_note(self._note_last, block),
      )
      self._note_pending.append((self._note_last, block))
    stream["applied"] = max(stream["applied"], len(blocks))

  async def _apply_note(self, previous: asyncio.Task | None, block) -> None:
    from pydantic import ValidationError
    from app.routes.chat_continuity import (
      CheckpointBody, CheckpointRefused, save_checkpoint,
    )
    if previous is not None:
      await asyncio.wait({previous})
    fields = block.fields
    if self._names_change_only:
      fields = {name: value for name, value in fields.items() if name == "project_change"}
    try:
      await save_checkpoint(
        self.chat_id, self.run_token or "", CheckpointBody.model_validate(fields),
      )
    except ValidationError as exc:
      reason = "; ".join(
        f"{'.'.join(map(str, e.get('loc', ())))}: {e.get('msg')}" for e in exc.errors()
      )
      self._note_outcomes.append({"outcome": "refused", "reason": reason, "body": block.body})
    except CheckpointRefused as exc:
      self._note_outcomes.append({"outcome": "refused", "reason": str(exc), "body": block.body})
    except Exception as exc:
      _get_logger().warning("silent chat note save failed chat_id=%s", self.chat_id, exc_info=True)
      self._note_outcomes.append({
        "outcome": "refused", "reason": f"the save failed ({type(exc).__name__}).",
        "body": block.body,
      })
    else:
      self._note_outcomes.append({"outcome": "applied"})

  async def _settle_silent_notes(self, *, transition_lock_held: bool) -> None:
    """Close every unfinished text item, await its saves, record the run."""
    for stream in list(self._note_streams.values()):
      if stream["final"]:
        continue
      stream["final"] = True
      split = split_notes(stream["raw"], final=True)
      self._queue_note_blocks(stream, split.blocks)
      tail = split.visible[len(stream["shown"]):]
      if tail and split.visible.startswith(stream["shown"]):
        # A withheld partial line that never became a marker is prose.
        stream["shown"] = split.visible
        tail_event = {"type": "text", "content": tail}
        if stream["item"]:
          tail_event["text_item_id"] = stream["item"]
        process_event(tail_event, self.assistant_blocks)
        self.bc.publish(tail_event)
    pending = [task for task, _block in self._note_pending if not task.done()]
    # Each save takes the chat's transition lock, so a caller that ends the
    # turn while holding it (a storage pause, a failed compaction) must not
    # wait for them: they are reported instead.
    if pending and not transition_lock_held:
      await asyncio.wait(pending, timeout=15)
    for task, block in self._note_pending:
      if not task.done():
        task.cancel()
        self._note_outcomes.append({
          "outcome": "refused", "body": block.body,
          "reason": "the save did not finish before the turn ended; read the "
                    "note before writing it again so nothing is added twice.",
        })
    failures = [o for o in self._note_outcomes if o["outcome"] != "applied"]
    log_event(
      "silent_chat_note", chat_id=self.chat_id, run_id=self.run_token,
      provider=self.provider_id,
      applied=sum(o["outcome"] == "applied" for o in self._note_outcomes),
      failures=[{"outcome": o["outcome"], "reason": o["reason"]} for o in failures],
    )
    if failures and not self._names_change_only:
      try:
        record_failures(get_settings().data_dir, self.chat_id, failures)
      except Exception:
        _get_logger().warning(
          "silent chat note failures not recorded chat_id=%s", self.chat_id, exc_info=True,
        )

  def publish(self, event: ChatEvent) -> bool:
    """Publishes an ordinary event and routes any due save to the actor.

    Live broadcast is best-effort independent from persistence and
    always happens here, synchronously, so SSE ordering is preserved.
    The blocking `db.commit()` runs on the actor thread (off-loop,
    serialized), submitted fire-and-forget so the loop never waits.

    `question` events are a programming error here — they must go
    through `publish_question()` so the QuestionCommit save-before-
    broadcast barrier can't be bypassed. Returns True (the bool is
    vestigial now that no commit runs inline; kept so the runner's
    call-site contract is unchanged).

    Generated files have their own atomic metadata/transcript barrier and may
    not enter this ordinary broadcast-before-save path.
    """
    event_type = event.get("type")
    if event_type == "assistant_result":
      # Projection metadata belongs to the exact segment and goes through the
      # normal writer snapshot, never a second user-visible text broadcast.
      content = event.get("content")
      if isinstance(content, str):
        if self._silent_note:
          visible = split_notes(content, final=True).visible
          if content.strip() and not visible.strip():
            # A report that was only a note block is no report; the
            # transcript's last text stands instead of an empty result.
            return True
          content = visible
        self._assistant_result = (self.assistant_message_id, content)
      return True
    if self._silent_note and not self._filter_note_text(event):
      return True
    assert event_type != "question", (
      "question events must go through publish_question(), not publish()"
    )
    assert event_type != "generated_file", (
      "generated_file events must go through publish_generated_file(), "
      "not publish() — see its docstring for the save-before-broadcast "
      "reason"
    )

    # Edit diffs have the same inline-vs-full split as large tool output, but
    # their bounded preview is nested on tool_start/tool_input. Strip and stash
    # its private complete-text handoff before the event reaches any durable or
    # live transcript surface.
    if event_type in ("tool_start", "tool_input"):
      self._stash_full_edit_diff(event)
    self._trace_tool_event(event)
    if event_type in ("tool_start", "tool_input"):
      # A helper's parent shows what the helper is doing right now. Claude
      # names the tool on tool_start and sends its text on tool_input.
      from app.delegations import note_helper_activity
      note_helper_activity(self.chat_id, event.get("tool"), event.get("input"))

    # Contract rule 6: reduce a large tool_output to a bounded excerpt and stash
    # its full text BEFORE process_event (which copies content onto the block)
    # and before the broadcast below, so the rewritten event is the single
    # source feeding the persisted block, the live wire, and the catch-up log.
    #
    # Protocol-owned receipts are parsed from the saved full result rather than
    # the carved presentation. Generic reduction establishes a missing exit
    # code first, so a failed command cannot mint successful protocol state.
    output_reduced = False
    turn_end_receipt_id = None
    if event_type == "tool_output":
      # An explicit secure-input reveal reaches the provider as a tool result,
      # but the marked envelope must not enter Möbius's live UI, transcript, or
      # chat-side logs. Normal sealed execution never emits these markers.
      event["content"] = redact_reveal_markers(event.get("content"))
      full_tool_output = event.get("content")
      tool_use_id = event.get("tool_use_id")
      pending_activity = self._app_activity_for_tool(tool_use_id)
      if isinstance(tool_use_id, str) and pending_activity is not None:
        chunk = full_tool_output if isinstance(full_tool_output, str) else ""
        if event.get("output_complete") is True:
          streamed = self._app_output_tails.pop(tool_use_id, "")
          full_tool_output = (streamed + chunk)[-MAX_RESULT_SCAN_CHARS:]
        elif chunk:
          self._app_output_tails[tool_use_id] = (
            self._app_output_tails.get(tool_use_id, "") + chunk
          )[-MAX_RESULT_SCAN_CHARS:]
      # Settle a peer-network exchange from the FULL result JSON before it can be
      # carved by reduction (the envelope is one object, not a tail-safe line).
      self._stamp_peer_message(event)
      self._stamp_saved_screenshot(event)
      if (
        event.get("output_complete") is True
        and event.get("output_exit_code") in (None, 0)
      ):
        turn_end_receipt_id = _turn_end_receipt_id(event.get("content"))
        if turn_end_receipt_id is None and not event.get("content"):
          # A provider that streams output deltas may omit its re-aggregated
          # copy on completion (see events.py's no-clobber rule). The receipt
          # text still lives in the tool block's streamed output, and the
          # card-end boundary must not depend on which channel carried it.
          blk = _tool_block_for_event(
            self.assistant_blocks, event.get("tool_use_id"),
          )
          if blk is not None:
            turn_end_receipt_id = _turn_end_receipt_id(blk.get("output"))
      if event.get("output_delta") is True:
        # One piece is not the tool's full output, so never stash it under the
        # tool's id. The reducer keeps only a bounded tail; bound the wire too.
        output_reduced = False
        if isinstance(event.get("content"), str):
          event["content"] = event["content"][-TOOL_OUTPUT_INLINE_THRESHOLD:]
      else:
        output_reduced = self._reduce_tool_output(event)
        # Its edits reach everyone on the project now, not at the turn's end.
        project_watch.tool_finished(self.chat_id)
      if not output_reduced and event.get("output_exit_code") is None:
        exit_code = tool_output_exit_code(full_tool_output)
        if exit_code is not None:
          event["output_exit_code"] = exit_code
      self._stamp_app_activity(event, result_content=full_tool_output)
    if event_type in ("tool_start", "tool_input"):
      self._stamp_app_activity(event)
    if event_type == "task_done":
      self._stamp_deferred_app_activity_done(event)
    if event_type in ("tool_start", "tool_input"):
      self._stamp_peer_message(event)
    if event_type in ("thinking", "thinking_final"):
      self._prepare_thinking_event(event)

    # The tool that saves a key or removal card is transport, not a second
    # user-visible action. Mark only a successful, completed receipt whose
    # exact card is already present in this turn. That validated identity lets
    # both the live renderer and historical projection hide the enclosing
    # command/tool even though its result necessarily arrives AFTER the card.
    if (
      turn_end_receipt_id is not None
      and event.get("output_exit_code") in (None, 0)
      and self.has_saved_card(turn_end_receipt_id)
    ):
      event["owner_card_question_id"] = turn_end_receipt_id

    # Accumulate the event into assistant_blocks and decide whether a
    # save is due (immediate for save-triggering types, throttled
    # otherwise).
    accumulated = process_event(event, self.assistant_blocks)
    if event_type == "thinking_final":
      if not accumulated:
        # The stream already matched the completed block: nothing to send.
        return True
      # Live clients hold the thought as streamed; give them the repaired
      # whole, addressed by the thought it belongs to.
      repaired = thinking_block_for_segment(
        self.assistant_blocks, event.get("segment_id"),
      )
      if repaired is not None:
        event["thinking_id"] = repaired.get("thinking_id")
        event["thinking_content"] = repaired.get("content", "")
    # Thinking streams live like answer text: the raw delta goes out on every
    # event so a connected client appends it token-by-token (see
    # streamReducers.appendThinkingChunk). We deliberately do NOT blank the delta
    # past a size cutoff. The broadcaster coalesces thinking in its replay log
    # the same way it coalesces text (see ChatBroadcast.publish), so the log
    # stays bounded even as deltas flow; and persistence still stashes the full
    # trace out-of-band as a deferred sidecar (see _deferred_snapshot), so the
    # durable transcript stays lean and a reopened thought is fetched on demand.
    # `not self._steering`: a snapshot submitted mid-split would replace the
    # still-trailing pre-steer assistant message (A1) with continuation text
    # before A1 is sealed and the steered user row is appended. The split's
    # own transcript writes carry the durable state across this window; once
    # it completes the next snapshot appends the continuation cleanly.
    if accumulated:
      self._generated_file_revision += 1
    needs_save = accumulated and self.chat_id and self.run_token and (
      not self._steering
    ) and (
      not self._generated_file_pending and not self._uncertain_generated_files
    ) and (
      event_type in self._IMMEDIATE_SAVE_TYPES
      or time.monotonic() - self._last_save >= self._SAVE_INTERVAL_SECS
    )

    # Track the most recent error message so finalize() can synthesize a
    # durable error block when the turn produced no assistant content at all
    # (e.g. auth failure or connect timeout before any text arrived).
    if event_type == "error":
      self._last_error = event.get("message") or "An error occurred."

    self._publish_activity_frontier()
    self.bc.publish(event)

    # done: capture cost.
    if event_type == "done":
      self.cost_usd = event.get("cost_usd")

    # Route the due save to the actor AFTER broadcast. An `error` is a
    # non-coalescing PersistError (it must not be collapsed away by a
    # later text snapshot); everything else is a coalescible
    # PersistTranscript. Both fire-and-forget — the off-loop commit can't
    # stall the stream, and a dropped write is repaired by a later
    # snapshot or the terminal Finalize.
    #
    # Deep-copy is load-bearing: build_assistant_message can alias the
    # live block dicts (process_event mutates those dicts in place). The
    # actor reads the snapshot on its own thread; copying here means it
    # reads a frozen value no later publish()/process_event on the loop
    # can mutate underneath it. Snapshots are <=1/sec (throttle) and
    # tiny next to a commit, so the copy is free.
    if needs_save:
      self._last_save = time.monotonic()
      snapshot, stashes = self._deferred_snapshot(self.assistant_blocks)
      if event_type == "error":
        self._submit_fire_and_forget(
          PersistError(
            chat_id=self.chat_id, run_token=self.run_token, snapshot=snapshot,
            thinking_stashes=stashes,
          )
        )
      else:
        self._submit_fire_and_forget(
          PersistTranscript(
            chat_id=self.chat_id, run_token=self.run_token, snapshot=snapshot,
            thinking_stashes=stashes,
          )
        )
    if (turn_end_receipt_id is not None
        and event.get("output_exit_code") in (None, 0)
        and self.ends_turn(turn_end_receipt_id)):
      # A completed provider event is the first universal boundary at which the
      # result is no longer in flight. It covers MCP and command-backed helpers
      # alike, without a timer or a second transport callback. Claude's root
      # turns have normally already ended themselves there (its runner's
      # PostToolUse hook), in which case this is a no-op claim.
      self._request_finish_turn_after_owner_card(turn_end_receipt_id)
    return True

  async def finalize(
    self, *, incorporate_activity_delivery: bool = False,
    transition_lock_held: bool = False,
  ) -> None:
    """Submit the terminal assistant-message write and await its ack.

    Runs once per turn AFTER the runner's stream loop returns, BEFORE the
    queue drain / continuation. `Finalize` is commit-before-ack and
    must-persist: the actor force-completes any running tool block and
    writes the terminal snapshot, raising (failing the ack) if the write
    did not land. The caller (`_run_chat_impl`) awaits this and, on a
    failed ack, emits a transport-only error + `done` and does NOT
    promote the queue or schedule a continuation (the run marker is left
    set for reconciliation to repair) — see the design's failure
    semantics. No fallback direct write.

    The optional intent lets that commit also incorporate an admitted helper-
    result envelope. No-op when there's nothing to finalize (no chat_id, no
    token, and no accumulated blocks AND no recorded error — a truly empty
    turn).
    When blocks are empty but _last_error is set (a turn that errored before
    any content arrived — auth failure, connect timeout, provider error),
    synthesize a minimal error block so the turn is durably persisted rather
    than vanishing from the transcript after the 30s in-memory event log expires.
    The error block shape matches the renderer's "error" branch (see
    reconcile_interrupted_chats and MsgContent.jsx: keyed on block["message"]).

    A caller that already holds the chat's transition lock says so with
    ``transition_lock_held``: chat-note saves need that lock, so they are
    reported to the next turn rather than awaited.
    """
    self._end_open_tool_spans()
    if not (self.chat_id and self.run_token):
      return
    if self._silent_note and not self._notes_settled:
      self._notes_settled = True
      await self._settle_silent_notes(transition_lock_held=transition_lock_held)
    # A timed-out RecordGeneratedFile may still be ahead of us in the same
    # FIFO writer. Resolve it before Finalize can replace its atomic live
    # snapshot with this sink's file-less in-memory state. If the writer is
    # still unavailable, let the terminal barrier fail closed instead.
    await self.settle_uncertain_generated_files()
    await self._flush_lifecycle()
    # An app activity deferred to a background task whose task_done never reached us
    # (turn stopped, provider suppressed the terminal frame) must not persist
    # as searching forever: settle it from the file if the task did finish.
    for blk in self._deferred_app_activity_blocks():
      blk["app_activity"] = self._settle_deferred_app_activity(
        blk["app_activity"], None,
      )
    if not blocks_have_renderable_content(self.assistant_blocks):
      if self._last_error:
        # Synthesize an error block so the failure is durable in the transcript.
        blocks = [{"type": "error", "message": self._last_error}]
      elif (self._assistant_result is not None
            and self._assistant_result[0] == self.assistant_message_id
            and self._assistant_result[1]):
        # A provider report without renderable prose is still a real answer.
        blocks = [{"type": "text", "content": self._assistant_result[1]}]
      elif getattr(self, "_lost_reply_marker", False):
        # Defense-in-depth: a normally-owned run reached a CLEAN provider
        # terminal but produced zero renderable content (a Claude synthetic-
        # resume no-op, or a codex message whose text was lost). Persist a
        # neutral marker so the turn is never a silent user->user gap.
        #
        # Built via _pause_note so the marker carries `resumable` — the flag
        # MsgContent gates the one-tap Resume button on. No `kind`, so no
        # `pause` descriptor: a lost reply is a failure, not a benign pause,
        # and stays in the Error family. The button is the affordance; the
        # message just states the fact.
        blocks = [_pause_note("This turn ended without a response.")]
      else:
        # Genuinely empty turn (no content, no error, not a lost reply) —
        # nothing to persist.
        return
    else:
      blocks = self.assistant_blocks
    snapshot, stashes = self._deferred_snapshot(blocks, complete_all=True)
    ack = get_writer().submit(
      Finalize(
        chat_id=self.chat_id, run_token=self.run_token, snapshot=snapshot,
        thinking_stashes=stashes,
        incorporate_activity_delivery=incorporate_activity_delivery,
      )
    )
    await _await_ack(ack)

  async def split_for_steer(
    self, user_msg: dict | list[dict], consume_pending_cids: list[str],
  ) -> dict:
    """Split the streaming turn at a steer boundary so reload order is
    Q1, A1, Q2, A2.

    Deterministic for Claude: its steer is interrupt + re-query, a real turn
    boundary, so the sealed A1 is exactly the pre-interrupt text. For Codex,
    `turn.steer()` injects into the SAME running turn with no boundary, so the
    A1/A2 cut is best-effort — a continuation delta already in flight when the
    steer lands can be sealed as the tail of A1 rather than the head of A2.
    The split still imposes Möbius-side ordering (seal A1-so-far, append Q2,
    accumulate A2 fresh); only the exact cut point is upstream-determined for
    Codex. Stop (interrupt + fresh turn) is the path with a real boundary on
    both providers.

    Called by the live provider handle after steering delivery is acknowledged:
    Claude at its root input replay, Codex when ``turn.steer()`` returns.
    Both run on the one FastAPI event loop, so the cut is serialized with this
    sink's ``publish()`` snapshots. The pre-steer assistant text (A1) becomes
    its own trailing assistant message, the steered user message (Q2) is
    appended at the END, and the sink resets its blocks so the post-steer
    continuation (A2) accumulates fresh and the next snapshot appends it as a
    NEW assistant message. The reset is what preserves the durable order A1,
    Q2, A2: without it A1+A2 persist as one message with Q2 inserted before
    them, reloading as Q1, Q2, A1A2.

    Race-free without a lock: `_steering` is set and the blocks captured +
    reset SYNCHRONOUSLY before the first `await`, so any continuation delta
    arriving during the awaited writes broadcasts and accumulates into the
    fresh block list but submits no snapshot (publish gates on `_steering`).
    The two transcript writes run as fenced actor commands, so a coalescible
    snapshot enqueued earlier cannot clobber them. Returns the steered append
    result (`stored` + remaining `pending`).

    When the pre-steer segment has no renderable content (an empty pre-steer
    turn, or only an empty/whitespace token streamed before the cut) the seal
    step is skipped — there is no A1 worth committing — and Q2 is simply
    appended; the trailing assistant message, if any, is already the
    in-progress one the next snapshot will replace, matching the no-partial
    seed case. Keeping that empty A1 would leave a stray empty assistant row
    before Q2 on reload (card 166).
    """
    self._steering = True
    sealed_message_id = self.assistant_message_id
    self._assistant_segment += 1
    self.assistant_message_id = (
      f"{self.run_token}:assistant:{self._assistant_segment}"
      if self.run_token
      else f"assistant-{uuid.uuid4().hex}"
    )
    try:
      sealed_blocks = self.assistant_blocks
      # Reset BEFORE the first await so the continuation accumulates into a
      # fresh list the instant the steer lands.
      self.assistant_blocks = []
      self._publish_activity_frontier()
      # Skip the seal when the pre-steer segment has no renderable content — a
      # steer that lands before the assistant emitted any real output would
      # otherwise commit a stray empty assistant message (A1) before the
      # steered user row, the durable twin of card 166's orphaned fragment. A
      # single REAL token ("I ") still seals; only the empty/whitespace case is
      # dropped (no A1 to commit, matching the no-partial seed case).
      if (
        self.chat_id
        and self.run_token
        and blocks_have_renderable_content(sealed_blocks)
      ):
        snapshot, stashes = self._deferred_snapshot(
          sealed_blocks,
          complete_all=True,
          assistant_message_id=sealed_message_id,
        )
        ack = get_writer().submit(
          Finalize(
            chat_id=self.chat_id,
            run_token=self.run_token,
            snapshot=snapshot,
            thinking_stashes=stashes,
          )
        )
        try:
          await _await_ack(ack)
        except Exception:
          # Finalize ack failed: assistant_blocks was already reset. Restore
          # the sealed blocks before re-raising so the turn-end Finalize
          # carries A1+A2 rather than only the post-steer continuation.
          # Continuation deltas that arrived during the await are already in
          # self.assistant_blocks (the reset list); prepend the sealed content
          # so the combined snapshot is complete.
          self.assistant_blocks = sealed_blocks + self.assistant_blocks
          self.assistant_message_id = sealed_message_id
          self._assistant_segment -= 1
          self._publish_activity_frontier()
          raise
      user_msgs = user_msg if isinstance(user_msg, list) else [user_msg]
      from app.chat_steering import active_model_for_chat
      ack = get_writer().submit(
        AppendSteeredUserMessage(
          chat_id=self.chat_id,
          run_token="",
          reply_segment_id=self.assistant_message_id,
          user_msgs=user_msgs,
          consume_pending_cids=consume_pending_cids,
          active_model=(
            active_model_for_chat(self.chat_id, self.provider_id)
            if self.provider_id else None
          ),
        )
      )
      return await _await_ack(ack)
    finally:
      self._steering = False

  async def commit_steer_cut(
    self, user_msg: dict | list[dict], consume_pending_cids: list[str],
  ) -> dict:
    """Commit and publish one authoritative steering cut.

    The sink owns both sides of the boundary: ``split_for_steer`` persists
    Q1/A1/Q2 ordering, then this method publishes ``steered_into_turn`` on the
    same broadcast before any caller can mistake provider acceptance for a
    durable cut. Provider runners call this only after their control channel
    has acknowledged the steering input.
    """
    user_msgs = user_msg if isinstance(user_msg, list) else [user_msg]
    sealed_items = copy.deepcopy(self.assistant_blocks)
    sealed_message_id = self.assistant_message_id
    stored_result = await self.split_for_steer(
      user_msgs, consume_pending_cids,
    )
    stored_messages = stored_result["stored_messages"]
    try:
      self.bc.publish(steered_into_turn_event(
        stored_messages,
        pending_revision=stored_result["pending_revision"],
        assistant_message_id=sealed_message_id,
        sealed_items=sealed_items,
        next_assistant_message_id=self.assistant_message_id,
        items=self.assistant_blocks,
      ))
    except Exception:
      # The transcript cut already committed. A lost notification must not be
      # reported as a delivery failure (which would falsely claim the rows are
      # still queued and invite a duplicate retry). Turn completion/refetch
      # repairs the client; durability and exactly-once ownership win here.
      _get_logger().exception(
        "publishing the steer cut failed chat_id=%s; the split committed but "
        "the client must refetch", self.chat_id,
      )
    return stored_result

  async def publish_question(
    self,
    event: ChatEvent,
    *,
    secure_request: dict | None = None,
  ) -> None:
    """Save-before-broadcast for an AskUserQuestion card.

    A question is a protocol barrier: its `question_id` MUST be durably
    persisted before the SSE card is shown, or a fast user Submit races
    the DB write and the answer is lost. So this does NOT go through the
    coalescible `publish()` path; it:

      1. accumulates the question into `assistant_blocks` (so the saved
         snapshot carries the card), then
      2. submits a `QuestionCommit` and AWAITS its ack — a distinct,
         non-coalescing writer-actor command that commits the full
         assistant-message snapshot before resolving, and
      3. ONLY THEN broadcasts the event.

    On a failed commit the actor's ack raises (missing row / empty
    transcript / dropped commit); this method propagates that and does
    NOT broadcast the card. The runner catches it and ends the turn with
    a transport-only error (Claude → PermissionResultDeny, Codex →
    _BridgeError) — no fallback direct write, no unpersisted card on the
    wire. `deepcopy` freezes the snapshot the actor reads so a later
    same-loop event can't mutate the block list out from under it.
    """
    assert event.get("type") == "question", (
      "publish_question only accepts question events; ordinary events go "
      "through publish()"
    )
    assert event.get("question_id"), "a saved question card needs its question_id"
    # A continuation card and a native provider question share one owner-input
    # slot. Claim it synchronously in the reducer before awaiting persistence,
    # so concurrently dispatched tools cannot publish competing cards.
    if any(
      block.get("type") == "question"
      and not block.get("answers")
      and block.get("question_id") != event.get("question_id")
      and (block.get("response_mode") == "continuation"
           or event.get("response_mode") == "continuation")
      for block in self.assistant_blocks
    ):
      raise RuntimeError("Another unanswered question owns this chat.")
    # Capture EXACTLY what process_event will do to assistant_blocks BEFORE
    # it runs, so a failed commit can be reverted by identity (not the old
    # tail-slice, which was wrong when process_event COALESCED into an
    # existing block or when a concurrent same-loop append landed after the
    # slice point). The receipt records APPENDED (a new object to delete by
    # identity) vs COALESCED (an existing block whose touched fields we
    # restore, guarded by equality-still-holds).
    receipt = capture_question_scrub(event, self.assistant_blocks)
    process_event(event, self.assistant_blocks)
    commit_question_scrub(receipt, self.assistant_blocks)
    snapshot, stashes = self._deferred_snapshot(self.assistant_blocks)
    ack = get_writer().submit(
      QuestionCommit(
        chat_id=self.chat_id, run_token=self.run_token or "", snapshot=snapshot,
        thinking_stashes=stashes,
        **({"secure_request": secure_request} if secure_request is not None else {}),
      )
    )
    try:
      await _await_ack(ack)
    except Exception:
      # The commit did not land (missing row / empty transcript / dropped
      # commit / wedged writer past the timeout). `process_event` either
      # appended a new question block or coalesced into an existing one; if
      # that survives, a later `Finalize` would persist an UNANSWERABLE card
      # (a question card with no live pending future — reload shows a card
      # that can never be answered). Revert by exact identity before
      # propagating so the terminal Finalize can't persist the orphan and a
      # concurrent same-loop block is never collaterally deleted. The runner
      # catches the re-raised error and ends the turn with a transport-only
      # error (Claude → PermissionResultDeny, Codex → _BridgeError); the
      # card is NOT broadcast.
      undo_question_scrub(receipt, self.assistant_blocks)
      raise
    # The saved card owns its owner notification. Start it from the commit,
    # not the broadcast, so a lost live publish cannot drop it, and keep the
    # remote push off this save path (callers may hold the chat locks).
    from app.owner_input import notify_owner_input_card
    self._start_side_task(
      notify_owner_input_card(
        self.chat_id, event["question_id"], event.get("questions") or [],
      ),
      failure_message="owner-input notification failed chat_id=%s",
      warn=True,
    )
    # Committed durably — now (and only now) show the card.
    self._publish_activity_frontier()
    self.bc.publish(event)
    # A key or removal card (routes/key_requests.py) is saved inside the
    # provider's tool call: ending the turn here would reject that in-flight
    # call before its receipt reaches the tool. The turn ends at the next
    # boundary instead — for Claude in the PostToolUse hook that sees the
    # receipt, for Codex in its turn-end rendezvous, otherwise in `publish()`
    # on the matching completed tool result. Committing the card here is what
    # makes `has_saved_card` true by the time either boundary asks.
    # The card is persisted: record the save time so a subsequent throttled
    # snapshot in publish() doesn't redundantly re-commit the same state
    # immediately after.
    self._last_save = time.monotonic()

  def _request_finish_turn_after_owner_card(self, question_id: str) -> None:
    """Claim the clean turn end synchronously, then signal it asynchronously.

    The provider-neutral turn-end signal for a recorded helper question or a
    saved key or removal card. A runner that already ended its own turn there
    (Claude's root agents do, before the receipt ever reaches the model)
    reports the end already owned and nothing more happens here.

    Validate that this turn recorded the exact receipt before touching a
    runner. The provider's ownership marker must be set in this same
    callback: its terminal event can already be queued behind the
    completed tool result, so deferring the whole request to a task races that
    terminal and can leak its raw interruption error. Only the actual provider
    interrupt runs as a side task. Native provider questions record no
    receipt and are never cut here.
    """
    if not self.ends_turn(question_id):
      raise ValueError("Turn-end receipt is not current for this turn.")
    from app.runner_registry import registry
    for handle in registry.get_handles(self.chat_id):
      begin = getattr(handle, "begin_finish_after_owner_card", None)
      if not callable(begin):
        continue
      try:
        interrupt = begin()
      except Exception:
        _get_logger().warning(
          "finish-after-owner-card failed chat_id=%s kind=%s",
          self.chat_id,
          getattr(handle, "kind", "?"),
          exc_info=True,
        )
        continue
      if interrupt is not None:
        self._start_side_task(
          interrupt,
          failure_message="finish-after-owner-card failed chat_id=%s",
          warn=True,
        )

  def record_turn_end(self) -> str:
    """Name a recorded turn-ending result so this turn's end hook honors it."""
    receipt_id = secrets.token_urlsafe(12)
    self._turn_end_ids.add(receipt_id)
    return receipt_id

  def ends_turn(self, receipt_id: str) -> bool:
    """Whether this turn produced this turn-ending receipt: a helper's
    question to its parent, or a key or removal card it saved.

    Claude's card-end hook and Codex's turn-end route ask before ending the
    turn, so an arbitrary receipt-shaped tool result — an old receipt
    re-printed, a child agent's receipt quoted in a Task summary — can never
    end a turn. Owner-input requests never end a turn.
    """
    return receipt_id in self._turn_end_ids or self.has_saved_card(receipt_id)

  def has_saved_card(self, question_id: str) -> bool:
    """Whether this turn saved exactly this platform card, one of the two
    owner cards saved mid-turn: a key card (`request_key`) or a
    shared-project removal card (`request_deletion_confirmation`)."""
    return any(
      block.get("type") == "question"
      and block.get("question_id") == question_id
      and block.get("response_mode") == "continuation"
      and (
        isinstance(block.get("key_request"), dict)
        or block.get("deletion_confirmation") is True
      )
      for block in self.assistant_blocks
    )


async def commit_steer_cut(
  chat_id: str,
  user_msg: dict | list[dict],
  consume_pending_cids: list[str],
  *,
  sink=None,
) -> dict:
  """Commit a provider-acknowledged cut through the owning live sink.

  Production runners pass their exact sink so the cut lands on the same event
  log as the streamed A1/A2 blocks. The fallback is for out-of-band callers and
  isolated tests that have no sink: it still consumes the durable rows and
  publishes on the chat broadcast, preserving the same exactly-once contract.
  """
  target = sink or get_active_sink(chat_id)
  commit = getattr(target, "commit_steer_cut", None)
  if callable(commit):
    return await commit(user_msg, consume_pending_cids)

  user_msgs = user_msg if isinstance(user_msg, list) else [user_msg]
  from app.runner_registry import RunnerKind, registry
  handles = [handle for kind in (RunnerKind.CLAUDE_SDK, RunnerKind.CODEX_SDK)
             if (handle := registry.get_handle(chat_id, kind)) is not None]
  ack = get_writer().submit(
    AppendSteeredUserMessage(
      chat_id=chat_id,
      run_token="",
      user_msgs=user_msgs,
      consume_pending_cids=consume_pending_cids,
      # Out-of-band fallback has no owning sink/provider; fail closed if two
      # stale cross-provider handles coexist rather than guess a model.
      active_model=getattr(handles[0], "model", None) if len(handles) == 1 else None,
    )
  )
  stored_result = await _await_ack(ack)
  raw_bc = get_broadcast(chat_id)
  if raw_bc is not None:
    stored_messages = stored_result.get("stored_messages")
    if not isinstance(stored_messages, list) or not stored_messages:
      stored_messages = user_msgs
    try:
      raw_bc.publish(steered_into_turn_event(
        stored_messages, pending_revision=stored_result["pending_revision"],
      ))
    except Exception:
      _get_logger().exception(
        "publishing the fallback steer cut failed chat_id=%s; the split "
        "committed but the client must refetch", chat_id,
      )
  return stored_result
