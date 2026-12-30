"""Warm Claude processes: an owner chat's next turn reuses its idle CLI.

Starting Claude Code and connecting its Möbius control server costs about
0.7 s on every turn (`claude.connect` plus `claude.control_mcp_ready`). When an
owner turn ends normally, its connected client is parked here for a short idle
window, and the same chat's next turn sends its prompt with ``query()`` when
nothing about the session's configuration changed (``config_fingerprint``).

A warm process serves exactly one chat and carries no turn's identity:

- Its environment holds only values that are stable for the chat. Each turn's
  agent token, run token and run marker (``helper_hosts.PER_TURN_ENV``) reach
  its shell commands and the control server through that turn's private env
  file, which a PreToolUse hook stamps onto every Bash and control-tool call,
  the same mechanism a helper host uses (``claude_helper_host.pre_tool_use``).
- The CLI registers its SDK callbacks once, at connect, so they go through a
  ``HookRouter`` bound to the turn the process serves. While parked, nothing is
  bound: the callbacks refuse what the CLI tries on its own, and any such
  activity rules the process out for reuse.

A fresh session's first turn carries one-time startup context in its system
prompt, which the session's next turn resumes without, so that process is not
kept: reuse starts with the process of a chat's first follow-up.

Eviction closes the process through the runner's release registry
(``claude_sdk_runner._release_in_background``), so the next turn's resume and
the restart drain wait for it like for any other finished turn. A parked
process is evicted on: idle timeout, the warm cap (least recently used first),
memory or process pressure (at park time and before a resource wait),
Stop, chat deletion, restart drain, shutdown, and at its next use whenever its
configuration, session, age or health no longer qualifies.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import time
from contextlib import ExitStack
from dataclasses import dataclass, field
from typing import Any, Callable

from claude_agent_sdk.types import PermissionResultDeny

from app.claude_sdk_contract import client_is_idle

log = logging.getLogger(__name__)

# How many parked processes may wait for their chat's next turn (0 disables
# warm reuse), and for how long. Each idle CLI with its control server holds
# roughly 300–400 MB, so the cap stays small for a 4–8 GB container.
WARM_PROCESSES_ENV = "MOBIUS_CLAUDE_WARM_PROCESSES"
WARM_IDLE_SECONDS_ENV = "MOBIUS_CLAUDE_WARM_IDLE_SECONDS"
DEFAULT_WARM_PROCESSES = 2
DEFAULT_IDLE_SECONDS = 240.0
# Connector capabilities are minted for the turn that started the process
# (valid 24 h), as in a helper host; a process older than this starts anew.
MAX_AGE_SECONDS = 12 * 60 * 60
# Read by the control server: the turns this process serves are top-level, so
# it lists the owner's tools before any call names its caller (non-secret).
TOP_LEVEL_HOST_ENV = "MOBIUS_TOP_LEVEL_HOST"

_IDLE_REFUSAL = "No Möbius turn is running in this process."


def _env_number(name: str, default: float) -> float:
  """A non-negative setting; unreadable or infinite values mean the default."""
  try:
    value = float(os.environ.get(name, "").strip() or default)
  except ValueError:
    return default
  if not math.isfinite(value):
    return default
  return max(0.0, value)


def capacity() -> int:
  return int(_env_number(WARM_PROCESSES_ENV, DEFAULT_WARM_PROCESSES))


def idle_seconds() -> float:
  return _env_number(WARM_IDLE_SECONDS_ENV, DEFAULT_IDLE_SECONDS)


def enabled() -> bool:
  """Operational switch: ``MOBIUS_CLAUDE_WARM_PROCESSES=0`` starts every turn fresh."""
  return capacity() > 0 and idle_seconds() > 0


def config_fingerprint(parts: dict[str, Any]) -> str:
  """A digest of everything a process fixed at its start, the model included."""
  raw = json.dumps(parts, sort_keys=True, default=str).encode()
  return hashlib.sha256(raw).hexdigest()


@dataclass
class TurnCallbacks:
  """One turn's SDK callbacks, under the names a ``HookRouter`` routes."""

  can_use_tool: Callable
  user_prompt_submit: Callable
  before_card: Callable
  before_platform_write: Callable
  before_movable_tool: Callable
  after_tool: Callable
  after_card_failure: Callable
  precompact: Callable
  session_start: Callable
  stop: Callable
  stderr: Callable[[str], None]
  before_tool_identity: Callable | None = None


class HookRouter:
  """A warm process's SDK callbacks, dispatched to the turn it serves now."""

  def __init__(self, turn: TurnCallbacks):
    self._turn: TurnCallbacks | None = turn
    self.acted_while_idle = False
    self.chat_id = ""

  def bind(self, turn: TurnCallbacks) -> None:
    self._turn = turn

  def unbind(self) -> None:
    self._turn = None

  def _idle(self, what: str) -> None:
    self.acted_while_idle = True
    log.warning("Idle Claude process asked for %s chat_id=%s", what, self.chat_id)

  async def can_use_tool(self, tool_name, input_data, context):
    turn = self._turn
    if turn is None:
      self._idle(f"permission for {tool_name}")
      return PermissionResultDeny(message=_IDLE_REFUSAL)
    return await turn.can_use_tool(tool_name, input_data, context)

  async def user_prompt_submit(self, hook_input, tool_use_id, context):
    turn = self._turn
    if turn is None:
      self._idle("a prompt")
      return {"continue_": False, "stopReason": _IDLE_REFUSAL}
    return await turn.user_prompt_submit(hook_input, tool_use_id, context)

  async def before_tool_identity(self, hook_input, tool_use_id, context):
    turn = self._turn
    if turn is None or turn.before_tool_identity is None:
      self._idle(f"tool {hook_input.get('tool_name')}")
      return {"continue_": True, "hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": _IDLE_REFUSAL,
      }}
    return await turn.before_tool_identity(hook_input, tool_use_id, context)

  async def before_card(self, hook_input, tool_use_id, context):
    turn = self._turn
    if turn is None:
      self._idle("a card check")
      return {"continue_": True}
    return await turn.before_card(hook_input, tool_use_id, context)

  async def after_card_failure(self, hook_input, tool_use_id, context):
    turn = self._turn
    if turn is None:
      self._idle("a failed card call")
      return {"continue_": True}
    return await turn.after_card_failure(hook_input, tool_use_id, context)

  async def before_platform_write(self, hook_input, tool_use_id, context):
    turn = self._turn
    if turn is None:
      self._idle(f"tool {hook_input.get('tool_name')}")
      return {"continue_": True, "hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": _IDLE_REFUSAL,
      }}
    return await turn.before_platform_write(hook_input, tool_use_id, context)

  async def before_movable_tool(self, hook_input, tool_use_id, context):
    turn = self._turn
    if turn is None:
      self._idle(f"tool {hook_input.get('tool_name')}")
      return {"continue_": True}
    return await turn.before_movable_tool(hook_input, tool_use_id, context)

  async def after_tool(self, hook_input, tool_use_id, context):
    turn = self._turn
    if turn is None:
      self._idle("an after-tool step")
      return {"continue_": True}
    return await turn.after_tool(hook_input, tool_use_id, context)

  async def precompact(self, hook_input, tool_use_id, context):
    turn = self._turn
    if turn is None:
      self._idle("compaction")
      return {"continue_": True}
    return await turn.precompact(hook_input, tool_use_id, context)

  async def session_start(self, hook_input, tool_use_id, context):
    turn = self._turn
    if turn is None:
      self._idle("a session start")
      return {"continue_": True}
    return await turn.session_start(hook_input, tool_use_id, context)

  async def stop(self, hook_input, tool_use_id, context):
    turn = self._turn
    if turn is None:
      self._idle("a stop check")
      return {"continue_": True}
    return await turn.stop(hook_input, tool_use_id, context)

  def stderr(self, line: str) -> None:
    # The CLI logs to stderr whenever it likes; that is not activity.
    turn = self._turn
    if turn is not None:
      turn.stderr(line)


@dataclass(eq=False)
class WarmProcess:
  """One chat's connected Claude client that may outlive its first turn."""

  chat_id: str
  config: str
  client: Any
  # The system prompt, MCP configuration and app-tool catalogue the CLI reads
  # from: they live exactly as long as the process.
  files: ExitStack
  router: HookRouter
  process_group_id: int | None = None
  session_id: str | None = None
  born: float = field(default_factory=time.monotonic)
  _idle_timer: asyncio.TimerHandle | None = None


class WarmPool:
  """Every warm-mode Claude process of this server: parked ones and in-use ones."""

  def __init__(self) -> None:
    # Insertion order is least recently parked first.
    self._parked: dict[str, WarmProcess] = {}
    self._live: set[WarmProcess] = set()
    # Evicted processes whose close has not finished yet.
    self._closing: set[asyncio.Task] = set()

  def adopt(self, process: WarmProcess) -> None:
    """A warm-mode process started; it counts as live until it is closed."""
    process.router.chat_id = process.chat_id
    self._live.add(process)

  def forget(self, process: WarmProcess) -> None:
    """Its turn closes the process itself (Stop, an error, no room to park)."""
    self._live.discard(process)
    if self._parked.get(process.chat_id) is process:
      del self._parked[process.chat_id]

  def discard(self, process: WarmProcess, reason: str) -> asyncio.Task:
    """Close a taken process that cannot serve its turn after all."""
    return self._close(process, reason)

  def holds_live_process(self) -> bool:
    """Whether a warm-mode CLI still maps the binary (see page-cache advice)."""
    return bool(self._live)

  def parked_chat_ids(self) -> list[str]:
    return list(self._parked)

  def closing(self) -> list[asyncio.Task]:
    """Closes still running on this loop, which a resource wait may join."""
    loop = asyncio.get_running_loop()
    return [task for task in self._closing if task.get_loop() is loop]

  def take(
    self, chat_id: str, *, config: str, session_id: str | None,
  ) -> tuple[WarmProcess | None, str]:
    """This chat's parked process when it can serve the turn, else ``None``.

    Returns why it was or was not reused (for tracing). A parked process that
    does not qualify is evicted; the caller's ``await_claude_release`` then
    waits for it before a new process resumes the same session.
    """
    process = self._parked.pop(chat_id, None)
    if process is None:
      return None, "none parked"
    self._cancel_timer(process)
    reason = None
    if process.config != config:
      reason = "configuration changed"
    elif not session_id or process.session_id != session_id:
      reason = "session changed"
    elif time.monotonic() - process.born > MAX_AGE_SECONDS:
      reason = "too old"
    elif process.router.acted_while_idle:
      reason = "acted while idle"
    elif not client_is_idle(process.client):
      reason = "not idle"
    if reason is not None:
      self._close(process, reason)
      return None, reason
    return process, "reused"

  def park(self, process: WarmProcess, *, session_id: str) -> bool:
    """Keep a finished turn's process for the chat's next turn.

    The caller has already unbound its turn and checked that the turn ended
    normally. Returns False when it may not be kept; the caller then closes it.
    """
    limit = capacity()
    if limit <= 0 or process not in self._live:
      return False
    previous = self._parked.pop(process.chat_id, None)
    if previous is not None and previous is not process:
      self._close(previous, "replaced")
    while len(self._parked) >= limit:
      oldest = next(iter(self._parked))
      self._close(self._parked.pop(oldest), "warm cap")
    process.session_id = session_id
    self._parked[process.chat_id] = process
    process._idle_timer = asyncio.get_running_loop().call_later(
      idle_seconds(), self._expire, process,
    )
    return True

  def evict(self, chat_id: str, reason: str) -> asyncio.Task | None:
    """Close this chat's parked process, if any (Stop, deletion)."""
    process = self._parked.pop(chat_id, None)
    if process is None:
      return None
    self._cancel_timer(process)
    return self._close(process, reason)

  def evict_all(self, reason: str) -> list[asyncio.Task]:
    """Close every parked process (restart drain, shutdown, resource pressure)."""
    tasks = []
    for chat_id in list(self._parked):
      task = self.evict(chat_id, reason)
      if task is not None:
        tasks.append(task)
    return tasks

  def _expire(self, process: WarmProcess) -> None:
    process._idle_timer = None
    if self._parked.get(process.chat_id) is process:
      del self._parked[process.chat_id]
      self._close(process, "idle")

  @staticmethod
  def _cancel_timer(process: WarmProcess) -> None:
    if process._idle_timer is not None:
      process._idle_timer.cancel()
      process._idle_timer = None

  def _close(self, process: WarmProcess, reason: str) -> asyncio.Task:
    from app.claude_sdk_runner import _close_warm_process

    self._live.discard(process)
    process.router.unbind()
    log.info(
      "Closing warm Claude process chat_id=%s reason=%s", process.chat_id, reason,
    )
    task = _close_warm_process(process, reason)
    self._closing.add(task)
    task.add_done_callback(self._closing.discard)
    return task


POOL = WarmPool()


async def resources_allow_parking() -> bool:
  """Whether the container can spare an idle process's memory and threads.

  Parking is a speed-up, never worth pushing another turn into a resource
  wait, so constrained memory or process headroom keeps no process. Unknown
  telemetry (no cgroup limit) allows it, as admission does.
  """
  from app.config import get_settings
  from app.resource_pressure import resource_status

  try:
    status = await asyncio.to_thread(resource_status, get_settings().data_dir)
  except Exception:
    log.warning("Resource check before parking a Claude process failed", exc_info=True)
    return False
  pressure = status.get("pressure") or {}
  return all(
    (pressure.get(resource) or {}).get("state") not in ("constrained", "critical")
    for resource in ("memory", "processes")
  )


async def release_for_resource_wait(timeout: float = 10.0) -> bool:
  """Close every parked process before a turn waits for memory or processes.

  Also joins closes already in flight: an overlapping admission finds nothing
  parked while an earlier one's evictions are still freeing their memory.
  Returns whether any close was awaited, so the caller measures again.
  """
  POOL.evict_all("resource pressure")
  tasks = POOL.closing()
  if not tasks:
    return False
  await asyncio.wait(tasks, timeout=timeout)
  return True
