"""Per-chat event broadcast for SSE delivery.

Decouples the runner (Claude SDK / Codex subprocess) from SSE
subscribers.  The runner publishes events here; any number of SSE
clients can subscribe and receive a catch-up burst of prior events
plus live streaming.
"""

import asyncio
import logging
import secrets
import time
from typing import Optional

log = logging.getLogger("moebius.broadcast")

# Hard cap on event_log entries. A long turn with rapid streaming-text events
# would otherwise grow the log without bound, consuming memory for the
# process lifetime of that broadcast (30s TTL after completion). When the
# cap is reached the OLDEST event is dropped so the tail (most recent
# state) is preserved for reconnect catch-up. The cap is generous — a
# typical turn produces far fewer events — and coalescing text chunks below
# keeps the effective count well under it.
_EVENT_LOG_MAX = 10_000
# Bound adjacent text coalescing so a long streamed reply does not repeatedly
# copy its entire accumulated body for every small delta (quadratic CPU and
# allocator churn). Reconnect clients already consume an ordered event list,
# so consecutive 64 KiB text segments are wire-equivalent to one giant entry.
_TEXT_LOG_SEGMENT_MAX = 64 * 1024

# Global registry of active broadcasts, keyed by chat_id.
_broadcasts: dict[str, "ChatBroadcast"] = {}

# A best-effort pointer to the most-recently-started chat's broadcast, for
# the notify endpoint which has no chat ID to target. This is NOT a "there is
# only one" guarantee: single-owner does not mean single-stream — two chats
# can stream concurrently, and `_broadcasts` holds them all per chat. The
# robust delivery path is the always-live system broadcast (notify always
# publishes there); this scalar is only the secondary "active chat" hint, so
# under concurrent turns it points at whichever started last. run_chat() sets
# it on start and clears it in its finally block.
_active_broadcast: "ChatBroadcast | None" = None


def set_active_broadcast(bc: "ChatBroadcast | None") -> None:
  """Track the broadcast for the currently running agent chat."""
  global _active_broadcast
  _active_broadcast = bc


def clear_active_broadcast_if(bc: "ChatBroadcast") -> bool:
  """Clear the process active-broadcast pointer ONLY if it still points at
  `bc`; return whether it did.

  The pointer is a single global tracking the one currently-streaming turn.
  A superseded run must not blindly clear it: a fresh turn that already called
  `set_active_broadcast` with its own broadcast owns the pointer now, and
  `set_active_broadcast(None)` would erase the live turn's pointer. But if NO
  fresh turn took over, the pointer is still this run's and must be cleared or
  it leaks. This identity-keyed compare-and-clear settles both: it clears (and
  returns True) only when `bc` is still the active broadcast.
  """
  global _active_broadcast
  if _active_broadcast is bc:
    _active_broadcast = None
    return True
  return False


def get_active_broadcast() -> "ChatBroadcast | None":
  """Return the active broadcast, or None if no agent is running."""
  return _active_broadcast


def has_running_chat_broadcast() -> bool:
  """Whether any chat turn is still live through terminal cleanup."""
  return any(bc.running for bc in list(_broadcasts.values()))


# How long a completed broadcast stays alive for late reconnectors.
_COMPLETED_TTL_SECS = 30


class ChatBroadcast:
  """Event bus for a single chat's agent session."""

  def __init__(self, chat_id: str):
    self.chat_id = chat_id
    self.event_log: list[dict] = []
    # The public watcher-presence contract is `app.presence.has_watchers`
    # — do NOT read this list from outside `broadcast.py` except for
    # observability (currently `routes/debug.py`'s subscriber_count
    # field, which is an inline read, not a presence check).
    self.subscribers: list[asyncio.Queue] = []
    self.running = True
    self.completed_at: Optional[float] = None
    # The loop that owns the subscriber queues (None outside one), so a
    # change committed on another thread can hand its event here.
    self.loop = _running_loop_or_none()

  def _coalesce_task_progress(self, event: dict) -> bool:
    """Move the latest same-task progress state to the log tail (card 187).

    A background sub-task emits a `task_progress` tick (usage + last_tool_name)
    repeatedly while it runs. Each tick is cumulative, so only the LATEST per
    task_id is meaningful on reconnect catch-up; appending every tick would grow
    event_log without bound for a long-running sub-task. The invariant is that
    the sole retained tick occupies its true replay chronology: remove every
    older same-task tick and append the newest at the tail. Unlike text, ticks
    are not adjacent because tool and text events can interleave, so scan the
    entire log. `task_start` and `task_done` are discrete lifecycle markers and
    are never coalesced. Returns True when the newest tick was appended here and
    False when this is the first tick for the task, which the caller appends.
    """
    task_id = event.get("task_id")
    if task_id is None:
      return False
    matches = [
      i for i, prior in enumerate(self.event_log)
      if prior.get("type") == "task_progress"
      and prior.get("task_id") == task_id
    ]
    if not matches:
      return False
    for i in reversed(matches):
      self.event_log.pop(i)
    self.event_log.append(event)
    return True

  def publish(self, event: dict):
    """Appends event to log and pushes to all subscriber queues.

    Coalesces adjacent streaming-text events in the log to bound memory use
    during long turns with many rapid chunks. The live push to subscribers
    is always the raw event — coalescing is log-only so in-flight streaming
    clients receive every chunk verbatim. A reconnecting client replays the
    coalesced log, which is semantically equivalent (same final text) with
    fewer entries. `task_progress` ticks coalesce by task_id the same way (see
    _coalesce_task_progress).

    When the log reaches _EVENT_LOG_MAX the oldest entry is dropped to keep
    the cap. The tail (most recent state) is always preserved.
    """
    # Coalesce: if the last log entry is also a streaming-text chunk, merge
    # the content rather than appending a new entry. This keeps the log size
    # proportional to contiguous-text-run count rather than character count.
    # The runners publish streaming text as {"type": "text", "content": ...}
    # (see claude_sdk_runner / codex_sdk_runner and the wire contract in
    # CLAUDE.md); there is no "text_delta"/"index" event on the wire, so we
    # key on the real shape. A text_boundary event breaks the run, so distinct
    # assistant text blocks stay separate log entries.
    event_type = event.get("type")
    if (
      event_type == "text"
      and self.event_log
      and self.event_log[-1].get("type") == "text"
      and len(self.event_log[-1].get("content") or "")
        + len(event.get("content") or "") <= _TEXT_LOG_SEGMENT_MAX
    ):
      # Merge into the last entry in-place (the entry is already in the log;
      # mutating it here is safe — subscribers got the original chunk live and
      # reconnect catch-up replays the coalesced form).
      prev = self.event_log[-1]
      self.event_log[-1] = dict(
        prev, content=(prev.get("content") or "") + (event.get("content") or "")
      )
    elif (
      event_type == "thinking"
      and self.event_log
      and self.event_log[-1].get("type") == "thinking"
      and self.event_log[-1].get("thinking_id") == event.get("thinking_id")
      and self.event_log[-1].get("segment_id") == event.get("segment_id")
      and len(self.event_log[-1].get("content") or "")
        + len(event.get("content") or "") <= _TEXT_LOG_SEGMENT_MAX
    ):
      # Reasoning now streams as deltas like text (the sink no longer blanks it),
      # so coalesce it in the replay log the same way: merge deltas of the same
      # thinking segment in place, keeping distinct segments (and distinct
      # thoughts) as separate entries so a reconnecting client replays the same
      # paragraph structure. Live subscribers already received each raw delta
      # below; this only bounds the log so a long thought is a handful of entries
      # instead of thousands.
      prev = self.event_log[-1]
      self.event_log[-1] = dict(
        prev, content=(prev.get("content") or "") + (event.get("content") or "")
      )
    elif event_type == "task_progress" and self._coalesce_task_progress(event):
      # The invariant is that the coalescer already appended the newest tick.
      pass
    elif event_type == "context_usage":
      # A whole reading supersedes every earlier one, so a reconnect needs only
      # the newest; one per model call would otherwise grow the log all turn.
      self.event_log = [
        prior for prior in self.event_log if prior.get("type") != event_type
      ]
      self.event_log.append(event)
    else:
      self.event_log.append(event)
      # Drop the oldest entry when the cap is exceeded to bound memory.
      if len(self.event_log) > _EVENT_LOG_MAX:
        self.event_log.pop(0)
    for q in self.subscribers:
      try:
        q.put_nowait(event)
      except asyncio.QueueFull:
        log.warning(
          "subscriber queue full for chat %s, dropping %s event",
          self.chat_id, event.get("type", "?"),
        )

  def subscribe(self) -> tuple[list[dict], asyncio.Queue]:
    """Returns (catch_up_events, live_queue) for a new subscriber."""
    q: asyncio.Queue = asyncio.Queue(maxsize=4096)
    catch_up = list(self.event_log)
    self.subscribers.append(q)
    return catch_up, q

  def unsubscribe(self, q: asyncio.Queue):
    """Removes a subscriber queue."""
    try:
      self.subscribers.remove(q)
    except ValueError:
      pass

  def mark_completed(self):
    """Marks the broadcast as done and schedules cleanup.

    Schedules a delayed pop from the global registry so broadcasts
    don't accumulate for chats whose SSE clients already disconnected
    (otherwise they'd only be cleaned up on next `get_broadcast` for
    the same chat_id — which may never come).
    """
    self.running = False
    self.completed_at = time.time()
    # Push a sentinel so subscribers unblock.
    for q in self.subscribers:
      try:
        q.put_nowait(None)
      except asyncio.QueueFull:
        pass
    log.info(
      "broadcast done chat_id=%s events=%d subscribers=%d",
      self.chat_id, len(self.event_log), len(self.subscribers),
    )
    # Drop subscriber references so a completed broadcast doesn't look
    # "watched" to push.notify_owner's suppression check. An SSE client
    # whose generator never ran its `finally: unsubscribe(queue)` (server
    # SIGKILL, mid-flight disconnect that bypassed the finally) would
    # otherwise leave a stale queue in this list and silently suppress
    # push delivery for the next notification on this chat.
    self.subscribers = []
    # Schedule cleanup after TTL so late reconnectors can still
    # replay.  Fire-and-forget — the task is tied to the current
    # event loop and survives until TTL elapses.
    try:
      bc_ref = self
      asyncio.get_running_loop().call_later(
        _COMPLETED_TTL_SECS,
        lambda: (
          _broadcasts.pop(bc_ref.chat_id, None)
          if _broadcasts.get(bc_ref.chat_id) is bc_ref
          else None
        ),
      )
    except RuntimeError:
      # No running loop (synchronous context) — the reactive
      # get_broadcast TTL check will handle cleanup later.
      pass


def get_all_active_broadcasts() -> list["ChatBroadcast"]:
  """Return all broadcasts that are still running (agent not finished)."""
  return [bc for bc in _broadcasts.values() if bc.running]


def broadcast_memory_diagnostics(*, include_payloads: bool = True) -> list[dict]:
  """Describe payload owned by every live or reconnect-TTL broadcast.

  Payload size is calculated only when the authenticated debug surface asks
  for it. Publishing remains a constant-cost append/push path.
  """
  from app.memory_observability import estimate_payload_bytes

  diagnostics = []
  for bc in list(_broadcasts.values()):
    payload_bytes = None
    if include_payloads:
      try:
        payload_bytes = estimate_payload_bytes(bc.event_log)
      except RuntimeError:
        # A sync debug request can run in FastAPI's worker thread while the
        # event loop appends. Observability may be momentarily approximate; it
        # must never disrupt the stream it is observing.
        pass
    diagnostics.append({
      "chat_id": bc.chat_id,
      "running": bc.running,
      "event_count": len(bc.event_log),
      "event_payload_bytes": payload_bytes,
      "subscriber_count": len(bc.subscribers),
      "subscriber_queue_items": sum(q.qsize() for q in bc.subscribers),
    })
  return diagnostics


def get_broadcast(chat_id: str) -> Optional["ChatBroadcast"]:
  """Returns the active broadcast for a chat, or None."""
  bc = _broadcasts.get(chat_id)
  if bc and not bc.running and bc.completed_at:
    if time.time() - bc.completed_at > _COMPLETED_TTL_SECS:
      _broadcasts.pop(chat_id, None)
      return None
  return bc


def broadcast_loop(chat_id: str) -> asyncio.AbstractEventLoop | None:
  """From any thread: the loop that owns this chat's broadcast, if one is
  registered. Never mutates the registry (`get_broadcast` may)."""
  bc = _broadcasts.get(chat_id)
  return bc.loop if bc is not None else None


def create_broadcast(chat_id: str) -> "ChatBroadcast":
  """Creates and registers a new broadcast for a chat."""
  # Clean up any stale broadcast.
  _broadcasts.pop(chat_id, None)
  bc = ChatBroadcast(chat_id)
  _broadcasts[chat_id] = bc
  log.info("broadcast created chat_id=%s", chat_id)
  return bc


def remove_broadcast(chat_id: str):
  """Removes a broadcast immediately."""
  _broadcasts.pop(chat_id, None)


class SystemSubscription(asyncio.Queue):
  """One live system-stream subscriber: its event queue plus what that
  subscriber has reported it is showing.

  `id` is an opaque handle the shell learns from the stream's first event.
  The shell reports its visibly shown apps against it, so the report lives
  exactly as long as the connection that carries it — unsubscribe drops both,
  with no timer or heartbeat to go stale. `visible_app_ids` stays empty for
  subscribers that never report (internal waiters, embedded chats).

  The queue belongs to the event loop its reader runs on. asyncio queues are
  not thread-safe, and synchronous routes publish from worker threads, so
  `offer` hands a cross-thread event to that loop instead of touching the
  queue directly. A direct cross-thread put does not wake the loop (delivery
  stalls until something else does) and can race a reader cancelling its
  wait, raising after the publisher's own work already committed.
  """

  def __init__(self, *, internal: bool = False):
    super().__init__(maxsize=256)
    self.id = secrets.token_urlsafe(16)
    # A supervisor loop waiting for events stands for no client; every other
    # subscriber is a client page: a shell tab, an installed app, an embedded chat.
    self.internal = internal
    self.visible_app_ids: frozenset[str] = frozenset()
    self.visible_apps_sequence = 0
    # None when created outside a running loop (synchronous tests and
    # tools); such a subscriber is read on the publisher's own thread.
    self._reader_loop = _running_loop_or_none()

  def offer(self, event: dict) -> None:
    """Queue ``event`` for this subscriber from any thread; never raises."""
    loop = self._reader_loop
    if loop is None or _running_loop_or_none() is loop:
      self._put_or_drop(event)
      return
    try:
      loop.call_soon_threadsafe(self._put_or_drop, event)
    except RuntimeError:
      # The reader's loop has closed (shutdown): nobody is left to read it.
      pass

  def _put_or_drop(self, event: dict) -> None:
    try:
      self.put_nowait(event)
    except asyncio.QueueFull:
      log.warning(
        "system subscriber queue full, dropping %s", event.get("type", "?"),
      )


def _running_loop_or_none() -> asyncio.AbstractEventLoop | None:
  try:
    return asyncio.get_running_loop()
  except RuntimeError:
    return None


class SystemBroadcast:
  """Process-lifetime event bus for shell-level system events
  (theme/app updates, exact resource deletion/recovery, shell rebuilds).

  Why this exists separately from ChatBroadcast: shell-level state
  (which app version is current, which theme is active) needs to
  reach the Shell regardless of which view the user is currently on.
  ChatBroadcasts are scoped to a single chat session — when the user
  is on the canvas (mini-app), settings, or a different chat than
  the one whose agent emitted the update, the per-chat broadcast
  has no shell-side subscriber and the event is dropped. Result: the
  iframe URL never bumps version, the SW serves the stale bundle,
  the user sees a spinner that never resolves.

  No catch-up: subscribers see only live events. Past system events
  are reconciled by polling the underlying state (GET /api/apps/,
  GET /api/theme) — there's no per-event-log replay because system
  events are notifications about state changes, not the state itself.
  """

  def __init__(self):
    self.subscribers: list[SystemSubscription] = []

  def publish(self, event: dict) -> None:
    """Push an event to every live subscriber, from any thread. Failures
    are dropped (a full queue is also logged) — publishers such as
    explicit app apply or the agent's POST /api/notify cannot usefully
    block on a stuck subscriber, and a committed owner action must never
    turn into an error response because a notification could not be sent.

    Iterate a snapshot: a worker-thread publish can overlap the loop
    subscribing or unsubscribing, and a live list may skip a subscriber."""
    for q in tuple(self.subscribers):
      q.offer(event)

  def subscribe(self, *, internal: bool = False) -> SystemSubscription:
    """Returns a queue that receives live events. The caller MUST
    call unsubscribe() in a finally block — a leaked queue keeps
    the subscriber list growing and silently consumes events that
    no one will read. A server-side waiter passes ``internal=True`` so it is
    not counted as a connected client."""
    q = SystemSubscription(internal=internal)
    self.subscribers.append(q)
    return q

  def client_subscriptions(self) -> tuple[SystemSubscription, ...]:
    """Live subscribers that are client pages, not the server's own waiters."""
    return tuple(sub for sub in self.subscribers if not sub.internal)

  def unsubscribe(self, q: asyncio.Queue) -> None:
    try:
      self.subscribers.remove(q)
    except ValueError:
      pass

  def subscription(self, subscription_id: str) -> SystemSubscription | None:
    """The live subscriber with this id, or None once it has disconnected."""
    return next((sub for sub in tuple(self.subscribers) if sub.id == subscription_id), None)

  def report_visible_apps(
    self, subscription_id: str, sequence: int, app_ids: frozenset[str],
  ) -> bool:
    """Record the apps a live subscriber is visibly showing.

    Returns False when no live subscription has that id (it disconnected).
    `sequence` orders one subscriber's reports: a report that arrives after a
    newer one is ignored, so a delayed "visible" can never overwrite a later
    "hidden" and silence pushes the owner is no longer looking at.
    """
    sub = self.subscription(subscription_id)
    if sub is None:
      return False
    if sequence > sub.visible_apps_sequence:
      sub.visible_apps_sequence = sequence
      sub.visible_app_ids = app_ids
    return True

  def app_is_visible(self, app_id: str) -> bool:
    return any(app_id in sub.visible_app_ids for sub in self.subscribers)


_system_broadcast = SystemBroadcast()


def get_system_broadcast() -> SystemBroadcast:
  """Returns the process-wide system broadcast singleton."""
  return _system_broadcast


# Catch-up-unsafe events: they ride the system broadcast alone and are NEVER
# fanned out to per-chat broadcasts, because a chat reconnect replaying an old
# copy from its event log would fire a spurious shell apply (or a stale
# failure signal). SystemBroadcast has no replay, so one delivery per client —
# no frontend dedup needed. These diagnostics remain classified here so every
# producer uses the same system-bus-only contract (the frontend also never
# recognizes them on a chat stream).
_SYSTEM_BUS_ONLY_EVENTS = frozenset({
  "shell_rebuilding",
  "shell_rebuilt",
  "shell_apply_now",
  "shell_rebuild_failed",
  "app_build_failed",
  "app_created",
  "app_preview_ready",
  # open_item is an ACTION event (open this now); a chat reconnect replaying it
  # would re-open the item a second time, so it rides the replay-free system bus.
  "open_item",
})


def publish_system_event(event: dict) -> None:
  """Deliver a system event to the Shell, and to running chats when its
  replay is safe."""
  # ALWAYS publish to the system broadcast — Shell subscribes to it
  # for system events regardless of which view the user is on.
  # Without this, an app_updated emitted after the chat finished
  # streaming (or while the user is on the canvas / settings) would
  # have nowhere to land: chat broadcasts close shortly after the
  # turn ends, and the canvas view never had a subscription.
  get_system_broadcast().publish(event)

  # Fan out to running per-chat broadcasts ONLY for catch-up-SAFE list/theme
  # refreshes (theme_updated, app_updated), where a chat reconnect's replay is
  # a genuine backstop for a dropped system stream. The shell-rebuild lifecycle
  # events (shell_rebuilding/rebuilt/apply_now/rebuild_failed) are
  # catch-up-UNSAFE: a replayed `shell_rebuilt` tells the Shell a fresh build
  # just landed and triggers a spurious apply. They ride the system broadcast
  # alone (no replay), so single-bus delivery is exactly one hit and the
  # frontend needs no dedup.
  if event["type"] not in _SYSTEM_BUS_ONLY_EVENTS:
    targets = get_all_active_broadcasts()
    if not targets:
      bc = get_active_broadcast()
      if bc is not None:
        targets = [bc]
    for bc in targets:
      bc.publish(event)
