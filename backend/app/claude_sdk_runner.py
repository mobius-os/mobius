"""Claude SDK turn runner for Möbius.

This module isolates the Claude Agent SDK integration behind one
function that executes exactly one Möbius chat turn and publishes the
same event shapes the rest of the backend already understands.

Design choices:

- Owner questions use the provider-neutral Möbius `owner_input` control: the
  request is recorded without ending the turn, shown on a durable card when
  the turn ends, and its answer starts exactly one continuation. Claude's
  native `AskUserQuestion` / `request_user_input` tools are excluded on new and
  resumed turns so a visually identical, process-bound wait cannot bypass that
  lifecycle.
- `ClaudeSDKClient` is used instead of one-shot `query()` because
  Möbius needs the bidirectional control surface: explicit `connect()`,
  `query()`, streaming `receive_response()`, and external
  `interrupt()` support for Stop.
- Steering uses the CLI's native input queue. Root user replays acknowledge
  consumption; a ResultMessage may precede queued input, so the runner drains
  every admitted message before ending the Möbius turn. A person's message
  goes in with priority `now` and a human origin, so the CLI reads it at once:
  it drops a block Claude is still writing or a web call, and moves running
  commands and app tools to the background, where they finish. It is held only
  while something runs that the CLI would stop instead (`_ResponseProgress`).
  The turn stays open until the moved work has reported back
  (`NativeContinuationTracker.keep_moved_work`). Everything else goes in with
  priority `next`, read at the next step.
  Only Stop and owner-card termination interrupt the connected client.
- `system_prompt` is passed on EVERY turn, not just the first. The
  installed SDK transport
  (`claude_agent_sdk/_internal/transport/subprocess_cli.py`)
  serializes `system_prompt is None → --system-prompt ""`, which on
  resume silently wipes the original session's system prompt. Since
  ClaudeAgentOptions defaults `system_prompt` to `None`, omitting the
  kwarg has the same effect. Always passing `skill_text` keeps the
  skill load-bearing across resumes and matches our "skill is always-
  on" contract. The CLI records the prompt on a conversation's first
  request and reuses that record on resume until compaction
  (`--system-prompt-snapshot` defaults on), so updated text reaches an
  existing session only after it compacts.
- We deliberately pass `skill_text` as a custom string (not
  `SystemPromptPreset{append=skill_text, exclude_dynamic_sections=True}`).
  The preset+append form would layer Claude Code's default
  engineer-facing preset on top of our Möbius skill — adding
  generic tool-use / communication guidance that our skill already
  defines in Möbius-specific terms (and sometimes contradicts).
  `exclude_dynamic_sections` only applies with the default preset
  (the CLI ignores it with `--system-prompt`, per the CLI's own
  `--help`), so for our custom-string path it would be a no-op
  even if we set it. Möbius owns its system prompt end-to-end;
  the skill is the contract, not a layer on top of someone else's.
- That custom prompt reaches the CLI through `--system-prompt-file`, never as
  a `--system-prompt` argument: Linux refuses to start a process with any
  single argument of 128 KiB or more, so a long prompt would stop every turn.
- The prompt is the chat's snapshot and register, Claude Code's dynamic
  boundary line, then the session's startup context and deliverables path
  (`_claude_system_prompt`). Claude caches each side of the boundary as its own
  block, so new chats reuse the fixed part instead of writing it again.
- A top-level owner turn's connected client may be kept for the same chat's
  next turn, which then skips starting the CLI and its control server
  (`claude_warm`). Such a process holds no turn's identity: each turn's
  token and run marker reach its tools through a per-turn env file.
"""

from __future__ import annotations

import asyncio
import hashlib
import itertools
import json
import logging
import os
import re
import shlex
import signal
import shutil
import tempfile
import threading
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from itertools import groupby
from pathlib import Path
from uuid import uuid4
from typing import Any, Literal

from claude_agent_sdk import (
  ClaudeAgentOptions,
  ClaudeSDKClient,
  HookMatcher,
  ProcessError,
  ResultError,
)
from claude_agent_sdk.types import (
  AssistantMessage,
  PermissionResultAllow,
  PermissionResultDeny,
  RateLimitEvent,
  ResultMessage,
  StreamEvent,
  SystemMessage,
  TaskStartedMessage,
  ToolResultBlock,
  ToolUseBlock,
  UserMessage,
)

from app import activity, answer_check, chat_steering, claude_warm, generated_files, settled, tracing
from app.memory_observability import cgroup_oom_kill_count, process_was_oom_killed
from app.claude_events import (
  NativeContinuationTracker,
  _clip_task_text,
  dispatch_sdk_message,
  is_provider_response,
  is_root_conversation_message,
)
from app.claude_sdk_contract import client_is_idle, transport_process_pid
from app.owner_card_receipts import turn_end_receipt_id
from app.platform_tools import (
  ASK_PARENT_TOOL_NAME,
  CONTROL_SERVER_NAME,
  DELETION_CONFIRMATION_TOOL_NAME,
  KEY_TOOL_NAME,
)
from app.process_groups import (
  isolated_process_group_id,
  agent_oom_score_adj,
  lower_process_group_priority,
  RUN_MARKER_ENV,
  terminate_agent_processes,
  terminate_run_processes,
)
from app.runner_registry import RunnerKind, registry
from app.runtime_types import RunnerResult, prompt_not_sent_result
from app.skills import SKILL_FILE_NAME
from app.viewed_images import chat_media_dir

log = logging.getLogger(__name__)

_CONTROL_MCP_READY_TIMEOUT_SECONDS = 10.0
# Nothing waits for this query; the bound only ends one that will never answer.
_CONTEXT_USAGE_TIMEOUT_SECONDS = 15.0
_compact_window_queries: set[asyncio.Task] = set()


async def _await_control_mcp_ready(
  client,
  *,
  enabled: bool,
  expected_tool_names: tuple[str, ...] | None = None,
) -> str | None:
  """Wait for Claude's local control tool to be discoverable before query.

  ``ClaudeSDKClient.connect()`` establishes the SDK control channel, but stdio
  MCP servers may still be pending. Querying before the tool appears creates a
  cold-start race where ToolSearch reports no match and the same session sees
  it only later. The SDK's MCP status is the owning readiness signal.

  Return ``None`` when ready, otherwise a bounded diagnostic. Agent turns keep
  the documented shell fallback rather than failing wholesale when this
  optional control cannot start.
  """
  if not enabled:
    return None
  get_status = getattr(client, "get_mcp_status", None)
  if not callable(get_status):
    # Lightweight test doubles and older compatible SDK clients do not expose
    # the status call. Production's pinned SDK does.
    return None

  from app.platform_tools import CONTROL_SERVER_NAME, CONTROL_TOOL_NAMES

  required_tools = expected_tool_names or CONTROL_TOOL_NAMES

  loop = asyncio.get_running_loop()
  deadline = loop.time() + _CONTROL_MCP_READY_TIMEOUT_SECONDS
  last_state = "not listed"
  while True:
    remaining = deadline - loop.time()
    if remaining <= 0:
      return f"timed out ({last_state})"
    try:
      payload = await asyncio.wait_for(get_status(), timeout=remaining)
    except asyncio.TimeoutError:
      return f"timed out ({last_state})"
    except Exception as exc:
      return f"status unavailable: {exc}"

    servers = payload.get("mcpServers", []) if isinstance(payload, dict) else []
    server = next((
      item for item in servers
      if isinstance(item, dict) and item.get("name") == CONTROL_SERVER_NAME
    ), None)
    if server is not None:
      status = str(server.get("status") or "unknown")
      tools = server.get("tools") if isinstance(server.get("tools"), list) else []
      available_tools = {
        tool.get("name") for tool in tools if isinstance(tool, dict)
      }
      if (
        status == "connected"
        and set(required_tools).issubset(available_tools)
      ):
        return None
      if status in {"failed", "needs-auth", "disabled"}:
        detail = server.get("error")
        return f"{status}: {detail}" if detail else status
      last_state = status
    await asyncio.sleep(min(0.05, max(0, deadline - loop.time())))

# --- Provider register (documented amendment to system_prompts.py's contract) ---
# The per-chat snapshot in `system_prompts.py` is the identical behavioral
# constitution handed to every provider. A runner MAY append its own small,
# provider-authored behavioral register on top of that shared base — the narrow,
# deliberate exception that module's contract now allows. The Codex runner
# declares none, so it is unaffected. This is the Claude runner's register:
# appended AFTER the constitution, never substituted for it.
# Waiting guidance names shell patterns, not Claude tool names: the bundled CLI
# retires tools between releases (TaskOutput went in 2.1.x), and a register that
# names a missing tool sends every agent into guessed `sleep` waits instead.
_CONCISE_REGISTER = r"""# Concise register

Keep replies proportionate: lead with the result and skip preamble. Match length to what the partner needs: brief for simple answers, complete for findings, decisions, and anything they must act on. Brevity never drops substance: a required citation, the escaped `\$` for currency, a screenshot embedded before you describe it, the detail the chat's saved summary or a future continuation needs, or the deliberate speech acts the constitution requires (the one-sentence intent opener, making non-obvious findings explicit, clarifying-question cards, destructive-op and restart confirmations, and the turn closeout).

# Execution lifetimes in Möbius

Bash background tasks are local to this running turn. Their native receipt's
"You will be notified" promise does not survive ending this turn or a restart,
and a command you started in the background never keeps the turn open (one that
a person's message moved there does). Run work that
finishes within the Bash timeout in the foreground. To join longer work in
this turn, start it so it records its own exit
(`cmd > "$TMPDIR/job.log" 2>&1; echo $? > "$TMPDIR/job.exit"`), then wait in
the foreground with `until [ -e "$TMPDIR/job.exit" ]; do sleep 5; done` and
read the log; an output file alone is not completion. For an external
condition that must outlive this turn, declare a durable Möbius Wait and
confirm its saved receipt. Never end with
"I'm waiting" on a Bash task, an output file, or ListAgents. Workflow work
is also turn-local; join and synthesize it. Helpers started with the Möbius
`spawn_agent` tool are durable: their results reach this chat by themselves,
so never wait on them.

# Interruptions in Möbius

A person's message reaches you at once. It cuts short what you were still
thinking or writing: a tool call you had not finished writing never ran, so
write it again if it is still needed. A web search or page fetch it stopped is
safe to repeat. A running command or app tool instead moves to the background
and keeps running: never start it again. Answer the message and carry on with
work that does not need its result; this turn stays open and the result
arrives here by itself, even if you have finished replying. Stop it only when
the message makes it unwanted. Other messages join at your next step. Stop and
restart can interrupt work.
Follow the stated reason for an interruption rather than inferring that
the owner rejected a particular tool call.
"""
# Cross-turn scheduling has one owner in Möbius: the durable Waiting lifecycle.
# Provider-native schedulers cannot render its card, survive the same restart
# boundary, or reliably wake a top-level parent from a delegated child.
_CLAUDE_NATIVE_SCHEDULING_TOOLS = (
  "Monitor",
  "ScheduleWakeup",
  "CronCreate",
)
# Owner input also has one platform-owned lifecycle. These native tools wait
# inside a provider process, while Möbius's owner_input requests and their
# cards are durable across turn settlement and restart.
_CLAUDE_NATIVE_OWNER_INPUT_TOOLS = (
  "AskUserQuestion",
  "request_user_input",
)
# Every built-in tool Claude Code gives a Möbius agent. It is an allowlist: a
# CLI update adds tools of its own (teams, plugins, task lists, a second
# `ListAgents`), and an agent must not gain, or pay for, one nobody chose here.
# Search is `grep`/`find` in Bash, as on the other providers. Claude Code's
# `Skill` tool is offered only for skills the owner's folders carry
# (`native_skill_options`), never for its bundled and claude.ai-synced ones.
CLAUDE_BUILTIN_TOOLS = (
  "Bash",
  "Edit",
  "NotebookEdit",
  "Read",
  "TaskStop",
  "ToolSearch",
  "WebFetch",
  "WebSearch",
  "Write",
)


def claude_setting_sources(folder_settings: bool) -> list[str]:
  """The Claude settings files a session loads.

  The user's always: Möbius keeps its own defaults there (transcript cleanup,
  attribution). A folder's own, which can declare hooks, only where the owner
  allows it. Never None: Claude Code then loads every source.
  """
  return ["user", "project"] if folder_settings else ["user"]


def native_skill_options(cwd: str, env: dict[str, str]) -> dict[str, Any]:
  """The SDK options that offer the `Skill` tool, or nothing.

  Möbius lists its own skills as `<available_skills>` on every provider. This
  covers only `.claude/skills` in the session's folder (a project's copy can
  bring them) and the owner's own Claude folder. Naming them keeps every
  bundled and synced skill out of the list. The SDK refuses the whole session
  over one name it cannot quote, so a folder named oddly is left out.
  """
  config = env.get("CLAUDE_CONFIG_DIR") or Path(env.get("HOME") or Path.home()) / ".claude"
  names = sorted({
    entry.parent.name
    for root in (Path(cwd) / ".claude" / "skills", Path(config) / "skills")
    for entry in root.glob("*/SKILL.md") if SKILL_FILE_NAME.fullmatch(entry.parent.name)
  })
  return {"skills": names} if names else {}


# Helpers are Möbius's: agents delegate with the Möbius `spawn_agent` tool,
# whose helpers run on any provider, outlive the turn, and share a helper host
# (see helper_hosts). Claude's own helper tool (Agent, formerly Task) is off.
# Workflows keep their own lifecycle for the owner's top effort tier.
_CLAUDE_BUILTIN_HELPER_TOOLS = (
  "Agent",
  "Task",
)
# The tools whose result can end a turn: a helper's recorded question
# (`ask_parent`), the key vault's saved `request_key` card and the saved
# shared-project removal card, plus Bash for the `mobius_control_mcp.py call`
# command-line fallbacks, which print the same receipts. Owner-input requests
# never end a turn (they are shown when it ends by itself); those two saved
# cards are the owner cards that do. Naming the tools
# keeps the hook from cutting on an unrelated tool that merely echoes
# receipt-shaped JSON — notably a Task result quoting a child agent's receipt.
_CLAUDE_TURN_END_TOOLS = (
  f"mcp__{CONTROL_SERVER_NAME}__{ASK_PARENT_TOOL_NAME}",
  f"mcp__{CONTROL_SERVER_NAME}__{KEY_TOOL_NAME}",
  f"mcp__{CONTROL_SERVER_NAME}__{DELETION_CONFIRMATION_TOOL_NAME}",
  "Bash",
)
# The two owner cards saved mid-turn, so the visible-answer check runs just
# before each is saved (see `answer_check.reason`); owner-input requests are
# shown after the end-of-turn check. Neither call always ends the turn: a key
# request often answers at once without a card, and a removal card is refused
# when nothing waits for the owner's OK. The turn then goes on, so a hold
# before the call is forgotten once it returns and the end-of-turn check still
# sees what the hold covered. Both are kept out of the after-step note.
# The CLI reads a hook matcher of only letters, digits, `_` and `|` as a list
# of exact tool names, so only these calls pay the PreToolUse round trip.
_ANSWER_CHECK_KEY_TOOL = f"mcp__{CONTROL_SERVER_NAME}__{KEY_TOOL_NAME}"
_ANSWER_CHECK_REMOVAL_TOOL = (
  f"mcp__{CONTROL_SERVER_NAME}__{DELETION_CONFIRMATION_TOOL_NAME}"
)
_ANSWER_CHECK_CARD_TOOLS = (_ANSWER_CHECK_KEY_TOOL, _ANSWER_CHECK_REMOVAL_TOOL)
# Tools `can_use_tool` always allows unchanged, named so the CLI applies that
# decision itself instead of sending each call's whole input through Python
# first. A call a rule here covers still meets every disallowed tool, deny
# rule, PreToolUse hook (the visible-answer check before a card) and the
# CLI's own safety prompts, which fall back to `can_use_tool`. Anything not
# named (another MCP server, a tool a later CLI adds) keeps the callback.
_CLAUDE_AUTO_ALLOWED_TOOLS = (
  *CLAUDE_BUILTIN_TOOLS,
  f"mcp__{CONTROL_SERVER_NAME}",
)


def _system_prompt_with_register(skill_text: str) -> str:
  """Append this runner's provider-authored register to the shared constitution.

  The SDK `system_prompt` is the shared per-chat snapshot (`skill_text`) plus the
  Claude runner's own concise register. The register is appended, never
  substituted, so the constitution the other provider receives is unchanged. An
  empty register returns `skill_text` unchanged, keeping the seam behavior-neutral.
  """
  register = _CONCISE_REGISTER.strip()
  if not register:
    return skill_text
  return skill_text.rstrip() + "\n\n" + register + "\n"


# Claude Code splits a `--system-prompt(-file)` at the first line that is only
# this marker, after trimming whitespace, into two system blocks that are
# cached separately, and drops that line (Claude Code 2.1.275, or 2.1.334
# through a gateway). Any later marker line stays in the text. Claude caches a
# block only whole, so everything before the marker must be identical for every
# chat with the same constitution and installed apps; then a new chat reads it
# from the cache instead of writing it again.
_DYNAMIC_BOUNDARY = "__SYSTEM_PROMPT_DYNAMIC_BOUNDARY__"
_BOUNDARY_LINE = re.compile(
  rf"^(?:[^\S\n]|\ufeff)*{_DYNAMIC_BOUNDARY}(?:[^\S\n]|\ufeff)*$", re.MULTILINE,
)


def _claude_system_prompt(skill_text: str, *per_session: str) -> str:
  """The chat's fixed prompt, then the cache boundary, then this session's parts.

  A marker line inside any part (an app fragment, a custom prompt, a recent
  chat summary) is blanked, so only the boundary placed here splits the prompt.
  """
  fixed = _BOUNDARY_LINE.sub("", _system_prompt_with_register(skill_text))
  session = "\n\n".join(
    _BOUNDARY_LINE.sub("", part).strip() for part in per_session if part.strip()
  )
  return f"{fixed.rstrip()}\n\n{_DYNAMIC_BOUNDARY}\n\n{session}\n"


@contextmanager
def _system_prompt_file(text: str) -> Iterator[str]:
  """Yield the path the Claude CLI reads its system prompt from.

  The file is anonymous, so nothing is left behind after a crash, and stays
  open for the client's whole lifetime. Like the MCP config, the CLI opens it
  through this process's ``/proc`` fd.
  """
  with tempfile.TemporaryFile(prefix="mobius-prompt-", suffix=".md") as handle:
    handle.write(text.encode("utf-8"))
    handle.flush()
    yield f"/proc/{os.getpid()}/fd/{handle.fileno()}"


_CLAUDE_CLI = "/usr/local/bin/claude"
_ISOLATED_CLAUDE_CLI = "/app/scripts/claude-isolated"
def _claude_cli_path() -> str:
  """Use the baked process-group wrapper when its runtime is available."""
  if (
    os.path.isfile(_ISOLATED_CLAUDE_CLI)
    and os.access(_ISOLATED_CLAUDE_CLI, os.X_OK)
    and shutil.which("setsid")
  ):
    return _ISOLATED_CLAUDE_CLI
  return _CLAUDE_CLI


_HELPER_REPORT_LOST = (
  "Background work ended before Claude reported its results back. "
  "The reply above is saved; ask again to redo the background work."
)


def _helper_phase_spend(helper_result: dict[str, Any] | None) -> dict[str, Any]:
  """Cost and usage already spent before a turn's helper phase ended early."""
  if helper_result is None:
    return {"cost_usd": None, "usage": None}
  return {
    "cost_usd": helper_result.get("cost_usd"),
    "usage": helper_result.get("usage"),
  }


async def _learn_default_compact_window(
  client: ClaudeSDKClient, model: str | None, env: dict[str, str],
  *, reused: bool,
) -> None:
  """Record where Claude Code compacts when the owner set no limit.

  Only Claude Code knows: Anthropic sets it remotely and the result message
  names just the model's full window. A new process can finish a short reply
  before that remote value arrives, and until then it reports the full window
  as ``model-default``; only a ``reused`` process is believed on that.
  """
  from app import providers
  if (
    not model or "CLAUDE_CODE_AUTO_COMPACT_WINDOW" in env
    or providers.default_compact_window_is_recent(model)
  ):
    return
  try:
    usage = await asyncio.wait_for(
      client.get_context_usage(), timeout=_CONTEXT_USAGE_TIMEOUT_SECONDS,
    )
    if reused or usage["autocompactSource"] != "model-default":
      providers.remember_default_compact_window(model, int(usage["maxTokens"]))
  except Exception as exc:  # noqa: BLE001 — the gauge keeps its last size
    log.info("Claude compaction size unavailable: %r", exc)


def _learn_default_compact_window_in_background(
  client: ClaudeSDKClient, model: str | None, env: dict[str, str],
  *, reused: bool,
) -> None:
  """Ask off the turn's path: a process's first query can take seconds."""
  task = asyncio.get_running_loop().create_task(
    _learn_default_compact_window(client, model, env, reused=reused),
  )
  _compact_window_queries.add(task)
  task.add_done_callback(_compact_window_queries.discard)


def _claude_process_group_id(client: ClaudeSDKClient) -> int | None:
  """Return the isolated Claude CLI PGID through the SDK transport."""
  pid = transport_process_pid(client)
  pgid = isolated_process_group_id(pid)
  if pgid is None and isinstance(pid, int):
    log.error(
      "Claude CLI process group is not isolated pid=%s; "
      "descendant cleanup disabled",
      pid,
    )
  return pgid


def _claude_process_was_force_stopped(error: ProcessError) -> bool:
  """Whether a public SDK process error is from Möbius's force-stop signals.

  claude-agent-sdk 0.2.152 preserves ``ProcessError`` (and its structured
  ``ResultError`` subclass) through ``receive_response()``. Classifying the
  public exit code removes the old dependency on transport ``_exit_error``;
  only the TERM/KILL signals sent by ``terminate_agent_processes`` are hidden.
  """
  return (
    error.exit_code in (-signal.SIGTERM, -signal.SIGKILL)
  )


_UNSTRUCTURED_PROCESS_STDERR = "Check stderr output for details"


def _process_error_with_stderr_tail(
  error: ProcessError,
  stderr_tail: deque[str],
) -> str:
  """Enrich only a public, pre-result process failure with bounded stderr.

  ``ResultError`` carries the CLI's structured terminal result and is therefore
  already actionable. A bare ``ProcessError`` with the SDK's documented stderr
  placeholder is the early-start/crash path where the captured tail is the
  only additional diagnostic available to the owner.
  """
  message = str(error)
  if (
    isinstance(error, ResultError)
    or error.stderr != _UNSTRUCTURED_PROCESS_STDERR
  ):
    return message
  tail = "\n".join(stderr_tail).strip()
  if tail:
    return f"{message}\nstderr (tail):\n{tail}"
  return (
    f"{message}\n(no stderr captured — the CLI was likely killed "
    "before writing output, e.g. OOM or timeout)"
  )


def _terminate_claude_processes(pgid: int | None, run_marker: str | None) -> bool:
  return terminate_agent_processes(
    pgid,
    run_marker=run_marker,
    logger=log,
    label="Claude descendant",
  )


# --- Releasing a finished turn's Claude process ------------------------------
# A turn's reply is complete when Claude's result arrives. Closing its process
# afterwards (stdin EOF, the CLI's session-file flush, the SDK's wait for exit,
# descendant reaping and page-cache advice) used to run before Möbius saved the
# reply, published `done` and started the next queued message. A normally
# ended turn now releases its process in the background. Only work that reads
# the same session transcript waits for that release: the same chat's next
# turn (`--resume` must see the fully flushed file) and a branch that forks
# the session. Other chats never wait. A Stop or a failed queue withdrawal
# keeps the release in the foreground, and Stop also joins every release of
# its chat (a turn that ended on its own just before, or a kept process it
# evicted), so Stop returns only after the process has gone. A top-level
# turn's process may instead be parked for the chat's next turn
# (claude_warm); evicting it later is a release like these.
_RELEASE_WAIT_SECONDS = 30.0


@dataclass(eq=False)
class _ClaudeRelease:
  chat_id: str
  session_ids: frozenset[str]
  task: asyncio.Task
  # Set from the loop when the release ends; worker threads wait on it.
  ended: threading.Event


_releases: set[_ClaudeRelease] = set()


async def _release_claude_process(
  client: ClaudeSDKClient,
  startup_file_stack: ExitStack,
  *,
  chat_id: str,
  reap: Callable[[], Awaitable[None]],
  on_exit=None,
  reason: str = "turn ended",
) -> None:
  """Close one CLI: EOF and session flush, descendants, then cache advice.

  Every step runs even when an earlier one fails. ``reap`` ends what the SDK
  does not (the process group and the run's commands). ``on_exit`` runs once
  the process and its descendants are gone, before the optional cache advice.
  """
  with tracing.span("claude.teardown", {
    "mobius.chat_id": chat_id, "mobius.claude.release_reason": reason,
  }):
    try:
      await client.disconnect()
    finally:
      startup_file_stack.close()
      try:
        await reap()
      finally:
        if on_exit is not None:
          on_exit()
        # A warm process still maps the binary; dropping its pages would only
        # make that process fault them back in.
        if not claude_warm.POOL.holds_live_process():
          from app.file_cache import reclaim_provider_cache
          await reclaim_provider_cache("claude")


def _close_warm_process(process: "claude_warm.WarmProcess", reason: str) -> asyncio.Task:
  """Close an evicted warm process as a findable release (see claude_warm)."""
  async def reap() -> None:
    if process.process_group_id is not None:
      await settled.run_settled(
        _terminate_claude_processes, process.process_group_id, None,
      )

  return _release_in_background(
    process.chat_id, {process.session_id},
    _release_claude_process(
      process.client, process.files, chat_id=process.chat_id, reap=reap,
      reason=f"warm process {reason}",
    ),
  )


# --- Warm processes (claude_warm) ---------------------------------------------
# A warm process's environment belongs to every turn it serves, so the Bash
# and Möbius control calls of each turn load that turn's identity from its
# private env file. This matcher is a regular expression (it has characters
# other than letters, digits, `_` and `|`), so only those calls pay the
# PreToolUse round trip.
_TURN_IDENTITY_MATCHER = f"^(Bash|mcp__{CONTROL_SERVER_NAME}__.+)$"
# Options a turn may change without a new process. Everything else was fixed
# when the CLI started and is part of its configuration fingerprint. The model
# is part of it too: a model change starts a new process rather than switching
# a kept one in place, so a reused process never waits on the CLI before its
# prompt except for the control-tools check.
_PER_TURN_OPTIONS = frozenset({
  "can_use_tool", "hooks", "stderr", "env", "mcp_servers", "system_prompt",
  "resume", "fork_session", "resume_session_at",
})
# The chat's scratch is stable for the chat, and the CLI's own temporary files
# belong on that bounded volume too, so the process keeps it. The control
# server lists spawn_agent's providers once, from the process's environment;
# that list is non-secret and part of the fingerprint, so a change of it
# starts a new process.
_WARM_PROCESS_KEEPS = ("TMPDIR", "TMP", "TEMP", "MOBIUS_HELPER_PROVIDERS")


def _warm_process_env(env: dict[str, str]) -> tuple[dict[str, str], dict[str, str]]:
  """``(process_env, turn_env)`` for a process that may serve later turns."""
  from app import helper_hosts

  process_env, turn_env = helper_hosts.split_env(env)
  for name in _WARM_PROCESS_KEEPS:
    if name in turn_env:
      process_env[name] = turn_env[name]
  return process_env, turn_env


def _turn_identity_hook(env_file: str):
  """Run one turn's Bash and control calls as that turn (see claude_warm)."""
  from app.helper_hosts import CALLER_ENV_ARGUMENT

  async def before_tool_identity(hook_input, tool_use_id, context):
    del tool_use_id, context
    name = hook_input.get("tool_name") or ""
    tool_input = hook_input.get("tool_input")
    if not isinstance(tool_input, dict):
      return {"continue_": True}
    if name == "Bash" and isinstance(tool_input.get("command"), str):
      updated = {
        **tool_input,
        "command": f". {shlex.quote(env_file)} && {tool_input['command']}",
      }
    elif name.startswith(f"mcp__{CONTROL_SERVER_NAME}__"):
      # Replaces any value the model wrote; the server honours it only
      # inside a shared process.
      updated = {**tool_input, CALLER_ENV_ARGUMENT: env_file}
    else:
      return {"continue_": True}
    return {"continue_": True, "hookSpecificOutput": {
      "hookEventName": "PreToolUse",
      "permissionDecision": "allow",
      "updatedInput": updated,
    }}

  return before_tool_identity


# The file tools that write a path, checked against "Let the agent change
# Möbius itself" (platform_edit_mode). An exact-name matcher (see
# _ANSWER_CHECK_KEY_TOOL), so other calls pay no round trip.
_PLATFORM_WRITE_TOOLS = "Write|Edit|MultiEdit|NotebookEdit"


def platform_write_hook(chat_id: str):
  """Refuse a file tool's write to Möbius's own code while this chat may not
  change it. A speed bump, not a wall: Bash stays a deliberate path."""
  from app import platform_edit_mode

  async def before_platform_write(hook_input, tool_use_id, context):
    del tool_use_id, context
    tool_input = hook_input.get("tool_input")
    if not isinstance(tool_input, dict):
      return {"continue_": True}
    path = tool_input.get("file_path") or tool_input.get("notebook_path")
    refusal = await asyncio.to_thread(
      platform_edit_mode.platform_write_refusal, chat_id, path, hook_input.get("cwd"),
    )
    if refusal is None:
      return {"continue_": True}
    return {"continue_": True, "hookSpecificOutput": {
      "hookEventName": "PreToolUse",
      "permissionDecision": "deny",
      "permissionDecisionReason": refusal,
    }}

  return before_platform_write


def _sdk_hooks(callbacks, *, turn_identity: bool) -> dict[str, list[HookMatcher]]:
  """The SDK hook table, from one turn's callbacks or a warm process's router."""
  before_tool = [HookMatcher(
    matcher="|".join(_ANSWER_CHECK_CARD_TOOLS),
    hooks=[callbacks.before_card],
  ), HookMatcher(
    matcher=_PLATFORM_WRITE_TOOLS, hooks=[callbacks.before_platform_write],
  ), HookMatcher(matcher="^(Bash|mcp__.+)$", hooks=[callbacks.before_movable_tool])]
  if turn_identity:
    # Without its identity a call must not run at all, never as nobody.
    before_tool.insert(0, HookMatcher(
      matcher=_TURN_IDENTITY_MATCHER, hooks=[callbacks.before_tool_identity],
      on_failure="block",
    ))
  return {
    # The queued-prompt gate keeps Stop and a turn-ending receipt final, so a
    # hook that raises or returns no valid decision refuses the prompt
    # rather than letting it start new work.
    # The PostToolUse, PreCompact, SessionStart and Stop hooks stay
    # permissive: failing one closed would turn a completed tool (even
    # the turn-ending receipt itself) into an error result, inviting a
    # duplicate.
    "UserPromptSubmit": [HookMatcher(
      matcher=None, hooks=[callbacks.user_prompt_submit], on_failure="block",
    )],
    "PreToolUse": before_tool,
    "PostToolUse": [HookMatcher(matcher=None, hooks=[callbacks.after_tool])],
    "PostToolUseFailure": [HookMatcher(
      matcher="|".join(_ANSWER_CHECK_CARD_TOOLS),
      hooks=[callbacks.after_card_failure],
    )],
    "PreCompact": [HookMatcher(matcher=None, hooks=[callbacks.precompact])],
    "SessionStart": [HookMatcher(matcher=None, hooks=[callbacks.session_start])],
    "Stop": [HookMatcher(matcher=None, hooks=[callbacks.stop])],
  }


def _cli_identity(cli_path: str) -> list:
  """Which CLI binary a process runs, so an update starts a new process."""
  identity = []
  for path in dict.fromkeys((cli_path, _CLAUDE_CLI)):
    try:
      stat = os.stat(path)
      identity.append([path, stat.st_ino, stat.st_size, stat.st_mtime_ns])
    except OSError:
      identity.append([path, None])
  return identity


def _connector_identity(connector_plan) -> dict | None:
  """Connected services by identity; their capabilities are minted per turn.

  As in a helper host, a warm process keeps the capabilities minted for the
  turn that started it (valid for 24 h; claude_warm.MAX_AGE_SECONDS is 12 h).
  They act for that turn's lineage and for each connection's generation, so a
  turn of another lineage (a browser grant instead of the owner, or a newer
  owner epoch) or after a connection was disabled and enabled again needs a
  new process.
  """
  if connector_plan is None:
    return None
  return {
    "lineage": list(connector_plan.lineage),
    "servers": sorted(
      (
        name,
        server.get("url") if isinstance(server, dict) else None,
        list(connector_plan.generations.get(name, ())),
      )
      for name, server in (connector_plan.claude_servers or {}).items()
    ),
  }


def _app_tool_catalogue() -> dict[str, Any]:
  """The live installed-app tools, as an owner run's listing would show them."""
  from app import app_tools
  from app.database import SessionLocal

  with SessionLocal() as db:
    return {"tools": [tool.listing() for tool in app_tools.live_app_tools(db)]}


def _warm_control_server_env(files: ExitStack, catalogue: dict[str, Any]) -> dict[str, str]:
  """The control server's own env in a warm process: tools metadata, no bearer.

  The server lists tools before any call names its caller, so, as in a helper
  host, it reads reviewed app-tool metadata from a file that lives as long as
  the process. Each call still authenticates as its own turn.
  """
  directory = files.enter_context(tempfile.TemporaryDirectory(prefix="mobius-owner-tools-"))
  path = Path(directory) / "catalogue.json"
  path.write_text(json.dumps(catalogue), encoding="utf-8")
  return {
    "MOBIUS_APP_TOOL_CATALOGUE_FILE": str(path),
    claude_warm.TOP_LEVEL_HOST_ENV: "1",
  }


def _keep_warm_process(
  process: "claude_warm.WarmProcess",
  active_client: "ActiveClaudeClient",
  *,
  session_id: str,
) -> bool:
  """Park a cleanly finished turn's process for the chat's next turn.

  Synchronous, so the process passes straight from its turn to the pool.
  Returns False when it may not be kept; the caller then closes it.
  """
  # A Stop, a deletion or a restart drain since the turn ended keeps nothing.
  if (
    registry.current_generation(process.chat_id) != active_client._run_generation
    or not registry.admission_open()
    or not client_is_idle(process.client)
  ):
    return False
  # Idle, it is only a speed-up: the first process an out-of-memory event takes.
  lower_process_group_priority(
    process.process_group_id, logger=log, label="Kept Claude CLI",
  )
  process.router.unbind()
  return claude_warm.POOL.park(process, session_id=session_id)


def _release_in_background(
  chat_id: str, session_ids: set[str | None], release: Awaitable[None],
) -> asyncio.Task:
  """Run ``release`` off the turn's path, findable by chat and session id."""
  async def run() -> None:
    try:
      await release
    except asyncio.CancelledError:
      raise
    except Exception:
      log.error("Claude process release failed chat_id=%s", chat_id, exc_info=True)

  record = _ClaudeRelease(
    chat_id=chat_id,
    session_ids=frozenset(sid for sid in session_ids if sid),
    task=asyncio.get_running_loop().create_task(run()),
    ended=threading.Event(),
  )
  _releases.add(record)

  def ended(_task: asyncio.Task) -> None:
    _releases.discard(record)
    record.ended.set()

  record.task.add_done_callback(ended)
  return record.task


def _matching_releases(
  chat_id: str | None, session_ids: tuple[str | None, ...],
) -> list[_ClaudeRelease]:
  wanted = {sid for sid in session_ids if sid}
  return [
    record for record in list(_releases)
    # A loop that closed (process shutdown) can no longer finish its release.
    if not record.task.get_loop().is_closed()
    and (record.chat_id == chat_id or record.session_ids & wanted)
  ]


async def await_claude_release(
  *,
  chat_id: str | None = None,
  session_ids: tuple[str | None, ...] = (),
  timeout: float = _RELEASE_WAIT_SECONDS,
) -> bool:
  """Wait until earlier Claude processes of this chat or these sessions are gone.

  Returns at once when none is still closing, which is the usual case. A
  release that outlives ``timeout`` is logged and no longer waited for; the
  SDK bounds its own close, so this only guards against a wedged one.
  Returns whether every such release has finished.
  """
  loop = asyncio.get_running_loop()
  tasks = [
    record.task for record in _matching_releases(chat_id, session_ids)
    if record.task.get_loop() is loop
  ]
  if not tasks:
    return True
  with tracing.span("claude.wait_previous_teardown", {"mobius.chat_id": chat_id or ""}):
    _, pending = await asyncio.wait(tasks, timeout=timeout)
  if pending:
    log.warning(
      "Claude process release still running after %.0fs chat_id=%s",
      timeout, chat_id,
    )
  return not pending


def wait_for_session_release_blocking(
  session_id: str | None, timeout: float = _RELEASE_WAIT_SECONDS,
) -> bool:
  """Thread-side wait for a session's last process to finish writing it.

  For worker-thread readers of a transcript (a branch's fork point). Returns
  whether no release of that session is still running.
  """
  for record in _matching_releases(None, (session_id,)):
    if not record.ended.wait(timeout):
      return False
  return True


async def join_claude_releases(timeout: float) -> None:
  """Let every background release finish, bounded, before a planned restart."""
  loop = asyncio.get_running_loop()
  tasks = [record.task for record in list(_releases) if record.task.get_loop() is loop]
  if tasks:
    await asyncio.wait(tasks, timeout=timeout)


# The SDK's 1 MiB default is smaller than a single base64-encoded screenshot
# tool result, so the subprocess transport can reject an otherwise healthy
# turn before Möbius sees the message. This is a per-record ceiling, not a
# preallocation: keep it bounded while leaving enough room for image tools.
_CLAUDE_SDK_MAX_BUFFER_SIZE = 10 * 1024 * 1024


def _claude_thinking_config(model: str | None) -> dict[str, str] | None:
  """Request displayable thinking summaries on adaptive-thinking models."""
  mid = (model or "").lower()
  if not mid:
    return {"type": "adaptive", "display": "summarized"}
  adaptive_prefixes = (
    "claude-opus-4-6",
    "claude-opus-4-7",
    "claude-opus-4-8",
    "claude-sonnet-4-6",
    "claude-sonnet-4-7",
    "claude-opus-5",
    "claude-sonnet-5",
    "claude-haiku-5",
    "claude-fable-5",
    "claude-mythos",
  )
  if mid.startswith(adaptive_prefixes):
    return {"type": "adaptive", "display": "summarized"}
  return None


async def _persist_session_id(chat_id: str, session_id: str | None) -> None:
  """Best-effort early persistence for provider resume continuity.

  Advances two records from the same sighting: the CURRENT-session pointer on
  the chat row (via the single-writer actor, since it lives on the hot Chat
  row), and the append-only ``chat_session_links`` map. The link write goes
  through ``record_session_link_async``, which commits on its OWN short-lived
  session in a worker thread, so a link-write stall or failure can neither
  block the loop nor poison the chat's session. The link record survives a
  provider switch / session reset that later NULLs ``Chat.session_id``.
  """
  if not chat_id or not session_id:
    return
  try:
    from app.chat_writer import PersistSessionId, await_ack, get_writer
    from app.session_links import record_session_link_async
    ack = get_writer().submit(
      PersistSessionId(chat_id=chat_id, session_id=session_id)
    )
    await await_ack(ack)
    await record_session_link_async("claude", session_id, chat_id)
  except Exception:
    log.warning(
      "Claude session id persistence failed chat_id=%s session_id=%s",
      chat_id,
      session_id,
      exc_info=True,
    )


def _resumable(
  session_id: str | None, cwd: str, config_dir: str | None = None
) -> bool:
  """True iff a transcript .jsonl for session_id exists for this cwd.

  `claude --resume <id>` reads the transcript the CLI stored under
  `<CLAUDE_CONFIG_DIR>/projects/<encoded-cwd>/<id>.jsonl`, where the
  project dir encodes the cwd by stripping the leading slash and
  replacing every `/` with `-` (cwd `/data` -> `-data`, cwd
  `/data/apps/news-2` -> `-data-apps-news-2`). A stored id can fail to
  resolve two ways, both of which make `--resume` die "No conversation
  found" (exit 1): a pre-fix PHANTOM id (the codex plugin's SessionStart
  hook minted an id that got a `session-env/<id>` dir but never a
  transcript), or a real id whose transcript the CLI's ~30-day cleanup
  has since deleted. Callers use this to fall back to a DB-transcript
  reseed instead of letting the turn hard-fail.

  The `-data` derivation is verified against prod: every stored
  session id that resolves on disk lives under `projects/-data/`, and
  `fork-chat.sh` resumes chat sessions from the same `/data` cwd.
  """
  if not session_id:
    return False
  path = claude_session_path(config_dir, cwd, session_id)
  return path is not None and path.is_file()


def claude_session_path(config_dir: str | os.PathLike | None, cwd: str, session_id: str) -> Path | None:
  """Where the CLI keeps the transcript of ``session_id`` started in ``cwd``.

  ``config_dir`` is the turn's ``CLAUDE_CONFIG_DIR`` (``ClaudeProvider.build_env``);
  without one the CLI uses this process's own. None when neither is set.
  """
  base = config_dir or os.environ.get("CLAUDE_CONFIG_DIR", "")
  if not base:
    return None
  proj = "-" + cwd.strip("/").replace("/", "-")
  return Path(base) / "projects" / proj / f"{session_id}.jsonl"


# The CLI's refusals of a resume target. It prints them and exits before any
# session starts, so no session id has been reported (see fork_rejected).
_RESUME_TARGET_REFUSALS = ("No message found with message.uuid", "No conversation found")


def fork_rejected(result: RunnerResult) -> bool:
  """Whether a turn started with ``fork_from`` failed because the fork was refused.

  Only a refused resume target ends a turn before Claude reports its new
  session id. Usage limits, auth and provider errors come from the API after
  the session started, so they keep the fork for the next attempt.
  """
  error = result.get("error")
  return (
    bool(error) and not result.get("session_id")
    and any(refusal in str(error) for refusal in _RESUME_TARGET_REFUSALS)
  )


# A person's message stops these: they only read, and Claude can ask again.
_CLAUDE_WEB_TOOLS = frozenset({"WebFetch", "WebSearch"})


# How long a tool about to start waits for a message already on its way to
# Claude. Reading it ends the response that asked for the tool.
_STEER_BEFORE_TOOL_SECONDS = 3.0


def _user_message(text: str, **extra: Any) -> dict[str, Any]:
  """A message whose text Claude Code delivers exactly as written.

  Chat text is data, not a Claude Code command line, so native @file and
  /command shortcuts are deliberately unavailable in Möbius chats.
  """
  return {
    "type": "user",
    "message": {"role": "user", "content": text},
    "parent_tool_use_id": None,
    "client_composed": True,
    **extra,
  }


def _names_claude_code_mention(mention: str, cwd: str) -> bool:
  """Whether the CLI would act on ``@mention``: attach a file or folder that
  exists, or read it as a quoted name, an agent or a `server:resource`.

  The CLI drops a line range (`#L2`) and the punctuation around a path, so
  every shorter name that leaves counts too. One that would take many lookups
  counts without them: this runs on the event loop."""
  if mention.startswith(('"', "agent-")) or ":" in mention or len(mention) > 4096:
    return True
  whole = mention.replace("\\ ", " ")
  for name in {whole, whole.split("#", 1)[0]}:
    for _ in range(16):
      if not name:
        break
      if os.path.exists(os.path.join(cwd, os.path.expanduser(name))):
        return True
      if name[-1].isalnum() or name[-1] == "_":
        break
      name = name[:-1]
    else:
      return True
  return False


def _person_message(text: str, *, cwd: str, **extra: Any) -> dict[str, Any]:
  """A person's message that moves running work to the background.

  The CLI does that only for a human origin, and stops the work instead when
  the message is marked `client_composed`. Without that mark it would act on
  @file and a leading /command, so an invisible word joiner keeps both plain.
  Any other @ (`npm install @types/node`) stays untouched: the agent could copy
  the joiner into a command. Past 100 of them, none is looked up.
  """
  seen = itertools.count(1)
  literal = re.sub(
    r"(?<!\S)@((?:[^\s\\]|\\ )+)|\A/",
    lambda found: (
      "\u2060" if found[1] is None or next(seen) > 100
      or _names_claude_code_mention(found[1], cwd) else ""
    ) + found[0],
    text,
  )
  message = _user_message(literal, origin={"kind": "human"}, **extra)
  del message["client_composed"]
  return message


async def _one_message(message: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
  """The SDK's streamed form, the only one that carries a message's own fields."""
  yield message


class _ResponseProgress:
  """What Claude is doing now, read from the root messages it streams.

  Decides when a person's message may go in with priority `now`. The CLI then
  moves running work to the background, with two exceptions it stops instead:
  a command it has not yet registered as a task (about its first five
  seconds), and its own quick file tools. A message waits for those to finish
  or become movable. It also waits for a compaction, and for a tool whose
  result ends the turn.
  """

  def __init__(self) -> None:
    self._running_tools: dict[str, ToolUseBlock] = {}
    # Tools admitted by their PreToolUse hook. It arrives ahead of messages
    # still buffered, so only the tool's own result clears one.
    self._started_tools: dict[str, ToolUseBlock] = {}
    # Commands the CLI has registered as tasks, so it can move them.
    self._movable_commands: set[str] = set()
    self._compacting = False

  def tool_started(self, call: ToolUseBlock) -> None:
    self._started_tools[call.id] = call

  def compaction_started(self) -> None:
    self._compacting = True

  def observe(self, message: Any) -> None:
    if not is_root_conversation_message(message):
      return
    if isinstance(message, StreamEvent):
      if message.event.get("type") == "message_start":
        self._compacting = False
    elif isinstance(message, AssistantMessage):
      for block in message.content:
        if isinstance(block, ToolUseBlock):
          self._running_tools[block.id] = block
    elif isinstance(message, TaskStartedMessage):
      if message.tool_use_id:
        self._movable_commands.add(message.tool_use_id)
    elif isinstance(message, UserMessage):
      if isinstance(message.content, list):
        for block in message.content:
          if isinstance(block, ToolResultBlock):
            self._running_tools.pop(block.tool_use_id, None)
            self._started_tools.pop(block.tool_use_id, None)
            self._movable_commands.discard(block.tool_use_id)
    elif isinstance(message, ResultMessage):
      self._compacting = False
      self._running_tools.clear()
      self._started_tools.clear()
      self._movable_commands.clear()
    elif getattr(message, "subtype", None) == "compact_boundary":
      self._compacting = False

  def running_tools(self) -> dict[str, ToolUseBlock]:
    return {**self._running_tools, **self._started_tools}

  def takes_person_message(self) -> bool:
    """Whether a `now` message would stop nothing that is running."""
    return not self._compacting and all(
      self._steps_aside(call) for call in self.running_tools().values()
    )

  def _steps_aside(self, call: ToolUseBlock) -> bool:
    if call.name == "Bash":
      # One started in the background returns at once, and must not hold the
      # turn open as moved work does.
      return (
        call.id in self._movable_commands
        and not (call.input or {}).get("run_in_background")
      )
    if call.name in _CLAUDE_TURN_END_TOOLS:
      return False
    return call.name.startswith("mcp__") or call.name in _CLAUDE_WEB_TOOLS


@dataclass
class _ClaudeSteer:
  """One native input and its durable rows, retained until a result follows it."""

  uuid: str
  text: str
  user_msgs: list[dict]
  consume_pending_cids: list[str]
  # Set once it is being sent; None while it is held (`_ResponseProgress`).
  priority: Literal["now", "next"] | None = None
  from_person: bool = False
  sent: bool = False
  # Set when Claude has read it, or it was rejected.
  settled: asyncio.Event = field(default_factory=asyncio.Event)
  consumed: bool = False
  committed: bool = False
  write_failed: bool = False


class ActiveClaudeClient:
  """Stop/steer handle registered for SDK-backed Claude turns.

  Ordering contract: `interrupt()` signals the SDK and then awaits
  `_finished`, which the runner resolves only once it will publish nothing
  more and has unregistered this handle, before chat.py's terminal save. A
  turn that Stop interrupted resolves it only after `client.disconnect()`
  returns, so Stop blocks until the SDK subprocess is fully torn down and a
  late `bc.publish(done)` from the runner cannot land after
  `bc.mark_completed()` has closed the broadcast. A turn that ended on its own
  resolves it first and closes its process in the background
  (`_release_in_background`), or keeps it for the chat's next turn
  (`claude_warm`).
  """

  def __init__(
    self, client: ClaudeSDKClient, chat_id: str, run_marker: str | None = None,
    *, sink=None, run_generation: int | None = None, model: str | None = None,
    cwd: str = "",
  ):
    self.chat_id = chat_id
    self._cwd = cwd
    self.model = model
    self.kind = RunnerKind.CLAUDE_SDK
    self._client = client
    self._sink = sink
    self._process_group_id: int | None = None
    # Names this turn's commands after the CLI (and its group) are gone.
    self._run_marker = run_marker
    # Never signal a retained PGID twice; the kernel can eventually reuse it
    # after the first hard stop.
    self._force_stop_started = False
    self._interrupt_owner: Literal["stop", "card"] | None = None
    # The generation this run was admitted for, not whatever is current when
    # the handle is built: a Stop during startup must leave this handle stale.
    self._run_generation = (
      registry.current_generation(chat_id)
      if run_generation is None else run_generation
    )
    self._connected = False
    self._ready = False
    self._admission_closed = False
    self._native_queue_needs_cancel = False
    self._steers: dict[str, _ClaudeSteer] = {}
    self._steer_cids: set[str] = set()
    self.progress = _ResponseProgress()
    # Set by the runner once the turn's prompt is on the wire.
    self.native_work: NativeContinuationTracker | None = None
    self._send_lock = asyncio.Lock()
    self._send_tasks: set[asyncio.Task] = set()
    self._finished: asyncio.Future[None] = (
      asyncio.get_running_loop().create_future()
    )

  @property
  def accepts_native_prompt(self) -> bool:
    """Whether this run still owns permission to start another model request."""
    return bool(
      not self._admission_closed
      and not self._finished.done()
      and self._interrupt_owner is None
      and registry.current_generation(self.chat_id) == self._run_generation
    )

  @property
  def is_steerable(self) -> bool:
    return self._ready and self.accepts_native_prompt

  def mark_connected(self) -> None:
    """The SDK client connected; before this it cannot take an interrupt."""
    self._connected = True

  def mark_ready(self) -> None:
    """The initial query is on the wire; steers can no longer overtake it."""
    self._ready = True

  def offer_waiting_answers(self) -> None:
    self._send_tasks.add(asyncio.create_task(chat_steering.offer_waiting_answers(self.chat_id)))

  async def steer(
    self,
    text: str,
    user_msgs: list[dict] | None = None,
    consume_pending_cids: list[str] | None = None,
  ) -> bool:
    """Admit native input without blocking Send or Stop on I/O.

    Writing stdin is not a consumption receipt. The durable rows remain in
    the pending queue until Claude replays this UUID into its root context.
    No interrupt, duplicate requery, or inferred delivery at a terminal.
    A person's message may be held until it can go in without stopping a tool.
    """
    if not self.is_steerable:
      return False
    from app.chat_writer import cid_of

    rows = list(user_msgs or [])
    cids = {cid_of(row) for row in rows} - {None}
    if cids and cids <= self._steer_cids:
      return True
    if cids & self._steer_cids:
      # A composite provider prompt cannot be partially deduplicated without
      # replaying accepted text. Leave the whole new admission queued.
      return False
    self._steer_cids.update(cids)
    from_person = chat_steering.from_person(rows)
    attempt = _ClaudeSteer(
      uuid=str(uuid4()),
      text=_steer_redirect_message([text], from_person=from_person),
      user_msgs=rows,
      consume_pending_cids=list(consume_pending_cids or []),
      priority=None if from_person else "next",
      from_person=from_person,
    )
    self._steers[attempt.uuid] = attempt
    if from_person:
      self._send_held_steers()
    else:
      self._start_send(attempt)
    return True

  def _start_send(self, attempt: _ClaudeSteer) -> None:
    self._send_tasks.add(asyncio.create_task(self._send_steer(attempt)))

  def _send_held_steers(self) -> None:
    if not self.progress.takes_person_message():
      return
    for attempt in self._steers.values():
      if attempt.priority is None:
        attempt.priority = "now"
        self._start_send(attempt)

  def observe(self, message: Any) -> None:
    """Follow Claude's progress; send held messages once that stops no tool."""
    self.progress.observe(message)
    self._send_held_steers()

  def ended_phase_for_steer(self, result: ResultMessage) -> bool:
    """Whether this result is only our own `now` message cutting the response.

    Claude reads that message next, in the same turn, so neither the abort nor
    the error shape it has when nothing was finished yet is a failure.
    """
    return (
      result.terminal_reason in ("aborted_streaming", "aborted_tools")
      and not self.turn_cut_owned
      and any(
        attempt.sent and attempt.priority == "now" and not attempt.consumed
        for attempt in self._steers.values()
      )
    )

  def follow_folder(self, hook_input: dict[str, Any]) -> None:
    """Note where the CLI is now: it looks there for a file a message names,
    and its commands can move it, also before a reused process's next turn."""
    if not hook_input.get("agent_id"):
      self._cwd = hook_input.get("cwd") or self._cwd

  async def admit_tool(self, call: ToolUseBlock) -> bool:
    """Whether a command or app tool may start; asked just before it would.

    What Claude streams can be read late, so this is what guarantees that a
    `now` message never stops a command that has just begun: it either counts
    as running before such a message is sent, or has not started when one
    arrives.
    """
    try:
      async with asyncio.timeout(_STEER_BEFORE_TOOL_SECONDS):
        while on_its_way := [
          attempt for attempt in self._steers.values()
          if attempt.sent and attempt.priority == "now" and not attempt.settled.is_set()
        ]:
          await on_its_way[0].settled.wait()
    except TimeoutError:
      return False
    self.progress.tool_started(call)
    return True

  def _reject_steer(self, attempt: _ClaudeSteer) -> None:
    if attempt.consumed or self._steers.pop(attempt.uuid, None) is None:
      return
    attempt.settled.set()
    from app.chat_writer import cid_of
    from app.chat_event_sink import steer_delivery_failed_event
    from app.broadcast import get_broadcast

    self._steer_cids.difference_update(cid_of(row) for row in attempt.user_msgs)
    bc = (
      (getattr(self._sink, "bc", None) or self._sink)
      if self._sink is not None else get_broadcast(self.chat_id)
    )
    if bc is not None:
      try:
        bc.publish(steer_delivery_failed_event(attempt.consume_pending_cids))
      except Exception:
        log.exception(
          "Claude steer failure notification lost chat_id=%s", self.chat_id,
        )

  async def _send_steer(self, attempt: _ClaudeSteer) -> None:
    write_started = False
    try:
      async with self._send_lock:
        if not self.is_steerable:
          self._reject_steer(attempt)
          return
        if attempt.from_person:
          # A tool may have started since it was admitted: hold it again.
          if not self.progress.takes_person_message():
            attempt.priority = None
            return
          attempt.priority = "now"
          if self.native_work is not None:
            self.native_work.keep_moved_work(self.progress.running_tools())
        write_started = attempt.sent = True
        fields = {"uuid": attempt.uuid, "priority": attempt.priority}
        await self._client.query(_one_message(
          _person_message(attempt.text, cwd=self._cwd, **fields)
          if attempt.from_person else _user_message(attempt.text, **fields)
        ))
    except asyncio.CancelledError:
      self._native_queue_needs_cancel |= write_started
      self._reject_steer(attempt)
      raise
    except Exception:
      # A complete line may have reached the CLI before the write raised.
      # No receipt means no durable delivery, but shutdown must withdraw it.
      self._native_queue_needs_cancel |= write_started
      log.warning(
        "Claude native steer write failed chat_id=%s", self.chat_id, exc_info=True,
      )
      # Keep the UUID matchable until the response settles: a replay can prove
      # consumption even when the write reported an ambiguous failure.
      attempt.write_failed = True

  async def consume_steer(self, message: Any, sink) -> None:
    """Commit replayed inputs as one cut, atomically against Stop's clear.

    Called for every SDK message, before it is dispatched. Claude replays all
    the inputs it picked up at one step back to back, so a replay is held while
    another input is still outstanding and the next root message of any other
    kind ends the group. Owner messages sent one after another then reach the
    transcript as the one combined message their provisional row showed.
    """
    if not is_root_conversation_message(message):
      return
    attempt = (
      self._steers.get(message.uuid) if isinstance(message, UserMessage) else None
    )
    if attempt is not None and not attempt.consumed:
      attempt.consumed = True
      attempt.settled.set()
      if any(not other.consumed for other in self._steers.values()):
        return
    held = [
      other for other in self._steers.values()
      if other.consumed and not other.committed
    ]
    if not held:
      return
    if any(not other.consumed for other in self._steers.values()) and (
      isinstance(message, SystemMessage)
      or isinstance(message, ResultMessage) and self.ended_phase_for_steer(message)
    ):
      # A `now` message starts a phase of its own, so this bookkeeping can fall
      # between two messages sent together. Claude has said nothing in between.
      return
    from app.chat_queue import get_lock

    async with get_lock(self.chat_id):
      # Stop bumps generation BEFORE clearing pending rows and calling stop().
      # Checking only interrupt_requested would append an already-cleared cid
      # in that gap, duplicating the frontend's deliberate resend.
      if not self.is_steerable:
        for other in held:
          other.consumed = False
          self._reject_steer(other)
        return
      await _seal_steer_split(sink, self, self.chat_id)

  async def settle_response(self) -> bool:
    """Keep reading when a successful Result precedes native queued input.

    A result completes inputs whose consumption replay we already observed.
    Finish outstanding stdin writes before deciding: a failed write must not
    strand the reader waiting for a response that can never arrive. These
    tasks never hold the queue lock; Stop can cancel them immediately.
    """
    for uuid, attempt in list(self._steers.items()):
      if attempt.consumed and attempt.committed:
        del self._steers[uuid]
    while self._send_tasks:
      tasks = tuple(self._send_tasks)
      await asyncio.gather(*tasks, return_exceptions=True)
      self._send_tasks.difference_update(tasks)
    for attempt in list(self._steers.values()):
      if attempt.write_failed:
        self._reject_steer(attempt)
    return bool(self._steers) and self.is_steerable

  def close_admission(self) -> None:
    """Fence new and unconsumed inputs before yielding to teardown."""
    self._admission_closed = True
    for task in self._send_tasks:
      task.cancel()
    for attempt in list(self._steers.values()):
      if attempt.priority is not None and not attempt.consumed:
        self._native_queue_needs_cancel = True
      self._reject_steer(attempt)

  async def cancel_native_queue(self) -> bool:
    """Withdraw rejected CLI inputs before its transport can drain on EOF.

    Python SDK interrupt() omits the CLI's cancel_queued option. Its disconnect
    also retires hook callbacks before closing stdin, so a prompt hook alone
    cannot prevent queued work during shutdown. Use the same public dict-stream
    transport as native input; no SDK internals or premature process kill.
    The runner's final drain/disconnect, not this write, acknowledges Stop.
    """
    # Admission is already closed. Join cancellation before withdrawing the
    # queue so a partially written input cannot race behind the withdrawal.
    tasks = tuple(self._send_tasks)
    if tasks:
      await asyncio.gather(*tasks, return_exceptions=True)
      self._send_tasks.difference_update(tasks)
    if not self._native_queue_needs_cancel:
      return False

    async def request():
      yield {
        "type": "control_request",
        "request_id": str(uuid4()),
        "request": {"subtype": "interrupt", "cancel_queued": True},
      }

    await self._client.query(request())
    self._native_queue_needs_cancel = False
    return True

  def claim_owner_card_end(self) -> bool:
    """Own this turn's end at a turn-ending result, cutting no generation yet.

    A helper's recorded question to its parent (`ask_parent`) or a saved key
    card (`request_key`) is the terminal action of the turn: the answer
    resumes the chat in a LATER turn, so nothing said after it could be
    delivered. (Owner-input requests never end a turn; their cards are shown
    after the turn ends by itself.) The
    PostToolUse turn-end hook calls this while the receipt is still inside the
    CLI, then refuses to continue the agent loop — so the next model request
    is never made and there is no post-receipt generation to interrupt.

    Tagged `card` so the terminal branch classifies the result as a clean
    completion, not a resumable "Paused" note; the recorded helper question
    or the key card already owns resumption. Returns False when Stop or
    another receipt already owns the cut.
    """
    if self._finished.done():
      return False
    if self._interrupt_owner is not None:
      return False
    self._interrupt_owner = "card"
    self.close_admission()
    return True

  def begin_finish_after_owner_card(self) -> Awaitable[None] | None:
    """Fallback cut for a card receipt the card-end hook could not observe.

    `claim_owner_card_end` is the mechanism: PostToolUse ends the ROOT agent's
    loop before the receipt reaches the model, so the normal path reaches here
    already owned and returns None without interrupting. A native child agent's
    card is the case the hook deliberately leaves open — cutting inside a
    subagent's hook would end the child, not the turn, so the child's receipt
    only reaches Möbius later, echoed inside its parent Task tool result. This
    soft interrupt still ends such a turn at its
    source, accepting the historical race with generation already in flight.
    Events emitted during that window still drain through the sink and remain
    visible and durable.

    Claim ownership synchronously, before returning the interrupt awaitable:
    the SDK terminal may already be queued behind the tool result and must see
    `card` ownership even if the event loop has not yet run the interrupt task.
    Defers to a Stop or card that already owns this turn's cut.
    """
    if not self.claim_owner_card_end():
      return None
    return self._client.interrupt()

  async def interrupt(self) -> None:
    """Interrupts the live run and waits for runner-side drain.

    Waits on `_finished` without a bound of its own: ``stop(timeout)`` is
    the only budget, so its caller decides how long a drain may take (2s for
    ordinary Stop, longer for the restart drain). A wedged runner (one that
    never reaches its `finally` block) makes ``stop`` time out and report the
    turn as not stopped.

    Unconsumed input remains owned by Stop's clear-and-resend flow. Consumed
    rows have already committed under the queue lock and cannot be resent.
    """
    self._interrupt_owner = "stop"
    self.close_admission()
    # Before connect() returns the SDK refuses an interrupt ("Not connected"),
    # and there is no model request to cut yet: the runner sees this Stop at
    # its pre-prompt `accepts_native_prompt` check and ends cleanly.
    if not await self.cancel_native_queue() and self._connected:
      await self._client.interrupt()
    await asyncio.shield(self._finished)

  @property
  def interrupt_requested(self) -> bool:
    """Whether an owner Stop owns this turn's interrupt."""
    return self._interrupt_owner == "stop"

  @property
  def turn_cut_owned(self) -> bool:
    """Whether Möbius — not the provider — ended this turn deliberately.

    True for a Stop and a turn-ending receipt (a recorded helper question or
    a saved key card), so the terminal branch can tell our own ending apart
    from a provider abort. A receipt end cuts through the PostToolUse hook
    rather than `client.interrupt()`.
    """
    return self._interrupt_owner is not None

  @property
  def cut_tool_label(self) -> str | None:
    """How the chat shows a tool call cut by Stop."""
    if self._interrupt_owner == "stop":
      return "Stopped"
    return None

  @property
  def owner_card_end(self) -> bool:
    """Whether a turn-ending receipt (a helper question or key card) ended this turn."""
    return self._interrupt_owner == "card"

  async def stop(self, timeout: float = 2.0) -> bool:
    """Interrupts the SDK run and waits up to `timeout` seconds."""
    try:
      await asyncio.wait_for(self.interrupt(), timeout=timeout)
      return True
    except asyncio.CancelledError:
      raise
    except asyncio.TimeoutError:
      log.warning(
        "Claude SDK stop timed out chat_id=%s", self.chat_id,
      )
      return False
    except Exception:
      log.exception(
        "Claude SDK stop failed chat_id=%s", self.chat_id,
      )
      return False

  def set_process_group_id(self, pgid: int | None) -> None:
    self._process_group_id = pgid

  def _owned_process_group_id(self) -> int | None:
    """This turn's verified CLI process group, also before the runner records it.

    A warm-mode CLI (claude_warm) carries no turn's run marker, so while it
    connects or answers the control-tools check its group is the only way a
    hard stop can end it.
    """
    if self._process_group_id is None:
      self._process_group_id = _claude_process_group_id(self._client)
    return self._process_group_id

  async def force_stop(self, timeout: float = 5.0) -> bool:
    """One-shot hard stop for this turn's verified private process group."""
    if self._owned_process_group_id() is None and not self._run_marker:
      return False
    await self.terminate_owned_processes()
    try:
      await asyncio.wait_for(
        asyncio.shield(self._finished), timeout=max(0.0, timeout),
      )
      return True
    except asyncio.CancelledError:
      raise
    except asyncio.TimeoutError:
      log.warning(
        "Claude SDK hard stop did not finish chat_id=%s", self.chat_id,
      )
      return False

  async def terminate_owned_processes(self) -> None:
    """Reap this run once, completing signal escalation despite cancellation."""
    if self._force_stop_started or (
      self._owned_process_group_id() is None and not self._run_marker
    ):
      return
    self._force_stop_started = True
    process_group_id, run_marker = self._process_group_id, self._run_marker

    def reap() -> None:
      try:
        _terminate_claude_processes(process_group_id, run_marker)
      except Exception:
        log.warning("Claude process-group cleanup failed chat_id=%s", self.chat_id,
                    exc_info=True)

    await settled.run_settled(reap)

  def mark_finished(self) -> None:
    """Resolves the stop waiter once the runner is fully drained."""
    self.close_admission()
    if not self._finished.done():
      self._finished.set_result(None)


def _steer_redirect_message(texts: list[str], *, from_person: bool) -> str:
  """Frame native queued input without changing its authority.

  A person's message is owed a visible acknowledgement (a question folded
  silently into the work went unanswered), but it usually adds to the current
  task rather than replacing it, so the agent keeps going unless it is told to
  stop or change course. Agent-originated carriers (helper results, peer
  notes) remain context for the ongoing work.
  """
  text = "\n\n".join(texts)
  if from_person:
    return (
      "The partner sent this message while you were working. "
      "It usually "
      "adds to your current task rather than replacing it: unless it asks "
      "you to stop or change course, keep going with what you were doing and "
      "fold it in where it fits, or handle it once the current step is done. "
      "Acknowledge it in your visible response and answer any question it "
      "asks:\n\n"
      f"{text}"
    )
  return (
    "New context arrived while you were working. Incorporate the update according "
    "to its stated authority and continue the same task:\n\n"
    f"{text}"
  )


async def steer_into_active_turn(
  chat_id: str,
  text: str,
  user_msgs: list[dict] | None = None,
  consume_pending_cids: list[str] | None = None,
) -> bool:
  """Admit a native message into a live Claude turn."""
  handle = registry.get_handle(chat_id, RunnerKind.CLAUDE_SDK)
  if not isinstance(handle, ActiveClaudeClient):
    return False
  return await handle.steer(text, user_msgs, consume_pending_cids)


async def _seal_steer_split(bc, active_client, chat_id: str) -> None:
  """Persist consumed native inputs only; called with the chat queue lock held.

  An SDK write or terminal cannot prove consumption. Failed writes and missing
  replays keep their durable pending rows, rather than manufacturing delivery
  in a finally block. Consumed rows survive a failed seal for teardown retry.
  Everything consumed since the last cut is one cut, so its visible rows share
  one provider batch; a guest's input stays apart, as in queue promotion.
  """
  from app.chat_event_sink import commit_steer_cut

  consumed = [
    attempt for attempt in active_client._steers.values()
    if attempt.consumed and not attempt.committed
  ]
  for _grant, group in groupby(
    consumed,
    key=lambda attempt: next(
      (row.get("_browser_grant_id") for row in attempt.user_msgs), None,
    ),
  ):
    attempts = list(group)
    rows = [row for attempt in attempts for row in attempt.user_msgs]
    if rows:
      await commit_steer_cut(
        chat_id, rows,
        [cid for attempt in attempts for cid in attempt.consume_pending_cids],
        sink=bc,
      )
    for attempt in attempts:
      attempt.committed = True


def _skill_file_read_name(
  tool_name: str, input_data: Any, cwd: str,
) -> str:
  """Returns the skill name when a Read targets a Möbius skill file.

  The in-product agent loads its skills by Reading
  `<data_dir>/shared/skills/<name>.md` (flat) or
  `<data_dir>/shared/skills/<name>/SKILL.md` (the external
  directory convention installed skills use) — on the default posture
  (skills_enabled off) the SDK Skill tool is never offered, so the
  Read input is the only place skill loads are actually observable.
  The match is purely lexical (normpath, no filesystem access) and
  returns "" for anything that isn't a direct skill-file read. A
  relative path is resolved against the turn's cwd: the agent runs
  with cwd=/data, so `shared/skills/example.md` is the same load.
  Deeper resource reads inside a skill directory deliberately do NOT
  count as loads — only the SKILL.md entry document does — and the
  generated `skills-index.md` is the index, not a skill.
  """
  if tool_name != "Read" or not isinstance(input_data, dict):
    return ""
  raw = input_data.get("file_path")
  if not isinstance(raw, str) or not raw.strip():
    return ""
  path = raw.strip()
  if not os.path.isabs(path):
    path = os.path.join(cwd or "/", path)
  path = os.path.normpath(path)
  from app.config import get_settings
  skills_dir = os.path.normpath(
    os.path.join(get_settings().data_dir, "shared", "skills")
  )
  parent, filename = os.path.split(path)
  if parent == skills_dir and filename.endswith(".md"):
    from app.skills import GENERATED_INDEX_STEMS

    name = filename[: -len(".md")]
    return "" if name in GENERATED_INDEX_STEMS else name
  grandparent, dirname = os.path.split(parent)
  if grandparent == skills_dir and filename.upper() == "SKILL.MD" and dirname:
    return dirname
  return ""


def observe_skill_file_read(
  tool_name: str,
  input_data: Any,
  *,
  bc,
  chat_id: str,
  cwd: str,
  tool_use_id: str | None = None,
) -> None:
  """Fire-and-forget skill observability for skill-file Reads.

  Publishes the same targeted `skill_loaded` event + activity record the Skill
  tool path emits (see the dispatch below), so the activity log's
  most-used-skills cross-check sees Read-based loads too — before
  this, the cross-check endpoint returned empty every night because
  the agent never goes through the Skill tool. Never raises: a broken
  broadcast or a full disk must not block or fail the tool call being
  intercepted.
  """
  try:
    skill = _skill_file_read_name(tool_name, input_data, cwd)
    if not skill:
      return
    bc.publish({
      "type": "skill_loaded",
      "skill": skill,
      **({"tool_use_id": tool_use_id} if tool_use_id else {}),
    })
    activity.log_skill_load(chat_id, skill)
  except Exception:
    log.debug("skill_loaded read observability failed", exc_info=True)


# Injected when the owner picks the "ultracode" effort tier. Ultracode (xhigh
# effort + standing dynamic-workflow orchestration) is armed the DOCUMENTED way
# — the CLI's `ultracode` settings flag, passed below — NOT by putting the word
# "ultracode" in the prompt. That keyword trigger (`workflowKeywordTriggerEnabled`,
# default-on) is an interactive-CLI convenience and is brittle here: a stray
# "ultracode" token in injected memory/context arms the whole Workflow fleet on a
# turn the owner never opted into (the observed "$32 for a restaurant question").
# We disable the keyword trigger and drive ultracode purely by the flag, so this
# reminder carries only behavioural guidance and deliberately contains NO arming
# keyword. Claude's own background completion wakes the parent inside this same
# provider session; the runner preserves that follow-up result before teardown.
_ULTRACODE_REMINDER = (
  "\n\n<system-reminder>You have the Workflow tool for dynamic multi-agent "
  "orchestration this turn. Use it for substantial multi-step work; answer "
  "trivial turns directly. Claude's native completion notification returns you "
  "to this conversation after background work settles; synthesize that result "
  "before finishing. Native Workflow and Agent work is turn-local: do not "
  "finish until it has settled and you have synthesized it.</system-reminder>"
)

# The built-in WebSearch tool appends a standalone "REMINDER: You MUST include
# the sources above ..." line to every result, telling the model to end its
# answer with a hand-written "Sources:" list. Möbius already renders each
# result's links as source pills once per turn
# (tool_sources.sources_from_websearch_text -> MessageSources), so that list only
# duplicates them. Both this reminder and the tool's description are compiled
# into the Claude Code CLI and cannot be edited through the SDK — but the
# reminder rides in the tool OUTPUT, so a PostToolUse hook can drop it at the
# source with updatedToolOutput rather than layering a counter-instruction on top
# of it. (The description's softer nudge cannot be reached this way; if it ever
# leaks a Sources list on its own we can revisit.)
_WEBSEARCH_SOURCES_NAG_MARKER = "REMINDER:"


def _strip_websearch_sources_nag(tool_response: Any) -> tuple[Any, bool]:
  """Return ``(new_response, changed)`` with the trailing sources REMINDER gone.

  Only the reminder line is removed; the "Web search results for query" prefix
  and the ``Links:[...]`` array pill extraction parses are left intact, so the
  results and their pills are unaffected. The response SHAPE is mirrored (str in
  -> str out, list in -> list out) so the CLI accepts the replacement instead of
  rejecting a schema mismatch and silently keeping the original.
  """

  def _strip_text(text: str) -> tuple[str, bool]:
    if not isinstance(text, str):
      return text, False
    idx = text.rfind("\n" + _WEBSEARCH_SOURCES_NAG_MARKER)
    if idx == -1 and text.startswith(_WEBSEARCH_SOURCES_NAG_MARKER):
      idx = 0
    if idx == -1 or "source" not in text[idx:].lower():
      return text, False
    return text[:idx].rstrip(), True

  if isinstance(tool_response, str):
    return _strip_text(tool_response)
  if isinstance(tool_response, list):
    new_items: list[Any] = []
    changed = False
    for item in tool_response:
      if isinstance(item, str):
        new_text, item_changed = _strip_text(item)
        new_items.append(new_text)
        changed = changed or item_changed
      elif isinstance(item, dict) and isinstance(item.get("text"), str):
        new_text, item_changed = _strip_text(item["text"])
        if item_changed:
          item = {**item, "text": new_text}
          changed = True
        new_items.append(item)
      else:
        new_items.append(item)
    return new_items, changed
  return tool_response, False


def _merge_post_tool_use_outputs(outputs: list[dict[str, Any]]) -> dict[str, Any]:
  """One PostToolUse answer carrying what each after-tool step decided.

  A refusal to continue wins, with its reason. Added context from several
  steps is kept in their order, separated by a blank line, and a replaced
  tool output (only the WebSearch step makes one) passes through unchanged.
  """
  merged: dict[str, Any] = {"continue_": True}
  contexts: list[str] = []
  replaced_output = None
  for output in outputs:
    if not isinstance(output, dict):
      continue
    if output.get("continue_") is False and merged["continue_"]:
      merged["continue_"] = False
      if "stopReason" in output:
        merged["stopReason"] = output["stopReason"]
    specific = output.get("hookSpecificOutput")
    if not isinstance(specific, dict):
      continue
    if specific.get("additionalContext"):
      contexts.append(specific["additionalContext"])
    if "updatedToolOutput" in specific:
      replaced_output = specific
  if contexts or replaced_output is not None:
    specific = {"hookEventName": "PostToolUse"}
    if replaced_output is not None:
      specific["updatedToolOutput"] = replaced_output["updatedToolOutput"]
    if contexts:
      specific["additionalContext"] = "\n\n".join(contexts)
    merged["hookSpecificOutput"] = specific
  return merged


def _precompact_log_trigger(hook_input: object) -> str | None:
  """The compaction trigger ('auto' | 'manual') from a PreCompact payload.

  Defensive: a non-dict or malformed payload (SDK shape drift) reads as None, so
  the observability hook can never raise into the SDK's own compaction path.
  """
  if isinstance(hook_input, dict):
    trigger = hook_input.get("trigger")
    if isinstance(trigger, str):
      return trigger
  return None


async def run_claude_sdk_turn(
  *,
  user_message: str,
  session_id: str | None,
  base_env: dict[str, str],
  cwd: str,
  chat_id: str,
  skill_text: str,
  bc,
  session_start_context: str = "",
  agent_settings: dict | None = None,
  skills_enabled: bool = False,
  run_policy=None,
  connector_plan=None,
  coordination_enabled: bool = True,
  provider_id: str = "claude",
  compaction_refresh=None,
  fork_from: dict | None = None,
  run_generation: int | None = None,
  app_room=None,
  owner_turn: bool = False,
) -> RunnerResult:
  """Runs one Claude SDK turn and translates SDK messages to Möbius events.

  Args:
    user_message: Fully prepared user prompt for this turn.
    session_id: Existing Claude session to resume, or None on first turn.
    fork_from: On a branch's first turn (no ``session_id``), the source
      ``{"session_id", "at"}``: the turn starts in a new session forked from
      that one at entry ``at`` (chat_branches.claude_fork_point).
    base_env: Environment passed through to the Claude subprocess.
    cwd: Working directory for the SDK run.
    chat_id: Möbius chat identifier used for registries.
    skill_text: Möbius skill/system prompt text, passed as the system
      prompt on every turn (including resumes).
    session_start_context: One-time context for a fresh session's first
      turn (chat.py's startup context), placed after the system prompt's
      cache boundary (`_claude_system_prompt`). The
      session's next turn resumes without it, which a process started with
      it cannot do, so such a process is never kept (claude_warm).
    run_generation: The chat run generation this turn was admitted for. A
      Stop or delete during startup supersedes it, and the turn then ends
      before sending its prompt instead of running unseen.
    bc: Chat broadcast object with a publish(event) method.
    skills_enabled: When True, also load the session folder's own Claude
      settings (`claude_setting_sources`) and the skills it and the owner carry
      (`native_skill_options`). Möbius's skills do not depend on it: every
      session gets them as `<available_skills>`.
    connector_plan: Detached owner-managed MCP configuration built before the
      request session was released. It is plain data and never queries SQLite.
    app_room: The ``agent_roles.Room`` a confined app agent runs in, or None.

  Returns:
    A dict containing the resulting session ID, final cost, and error.
  """
  current_session_id = session_id
  cost_usd: float | None = None
  # Whether any frame of this attempt was remote model output (RunnerResult).
  provider_responded = False
  # The handle for the client currently streaming this turn. Declared in the
  # turn scope because the hooks below are built before `_run_once` constructs
  # it, and the card-end hook must reach the live handle to own the turn's end.
  active_client: ActiveClaudeClient | None = None
  native_work: NativeContinuationTracker | None = None
  # Generated deliverables use a chat-private directory, so provenance does
  # not depend on serializing unrelated chats that share cwd=/data.
  from app.config import get_settings
  generated_data_dir = get_settings().data_dir
  generated_dir = generated_files.output_dir(
    generated_data_dir, chat_id, create=True,
  )
  base_env = dict(base_env)
  base_env["MOBIUS_COORDINATION_ENABLED"] = (
    "1" if coordination_enabled else "0"
  )
  base_env["MOBIUS_GENERATED_DIR"] = str(generated_dir)
  # A top-level owner turn runs in a process that may be kept for the chat's
  # next turn, or in the one its previous turn left (claude_warm). Helpers
  # share their own hosts, and an app room is one process for one run.
  warm_mode = (
    claude_warm.enabled() and run_policy is None and app_room is None
    and provider_id == "claude" and not session_start_context
  )
  # Set when a kept process failed before it took this turn's prompt; the turn
  # then runs once more in a new process.
  warm_lost_before_prompt = False
  session_compacted = False

  # Keep the SDK callback for tool policy and skill-read observability.
  # The pinned SDK owns input stream lifetime for permission callbacks.
  # Native owner-question tools are disabled on every launch, including resumes.
  async def can_use_tool(
    tool_name: str,
    input_data: dict[str, Any],
    context,
  ) -> PermissionResultAllow | PermissionResultDeny:
    if tool_name in _CLAUDE_NATIVE_SCHEDULING_TOOLS:
      return PermissionResultDeny(
        message=(
          "Provider-native scheduling is unavailable. Await finite work in "
          "this turn, or let the top-level chat use Möbius Waiting before it "
          "ends. A delegated child must return the condition to its parent."
        )
      )
    if tool_name in _CLAUDE_NATIVE_OWNER_INPUT_TOOLS:
      return PermissionResultDeny(
        message="Use the Möbius owner_input tool instead."
      )
    if run_policy is not None:
      top_level_controls = {
        "create_goal", "update_goal", "get_goal",
      }
      if tool_name in top_level_controls:
        return PermissionResultDeny(
          message="Delegated child tasks cannot manage the parent Goal."
        )
      return PermissionResultAllow(updated_input=input_data)
    # Auto-approve the other tools, preserving the trust-the-agent posture.
    # _CLAUDE_AUTO_ALLOWED_TOOLS names the common ones so they skip this
    # callback; skill-file Reads are observed after the tool instead.
    return PermissionResultAllow(updated_input=input_data)

  # The Claude SDK fires PreCompact before it auto- or manually compacts the
  # running session. Möbius does not influence that memory-management action;
  # it publishes that compacting started, so the chat shows it for the many
  # seconds it takes (the later compact_boundary message settles it, see
  # claude_events), then logs it for operators too. The hook also fires for a
  # native helper's compaction without naming the helper, whose end may never
  # reach this stream, so while one runs only the end is shown.
  # Returns continue_=True — the established "observe and proceed" shape in this
  # file — so compaction is never blocked.
  async def precompact_hook(
    hook_input: dict[str, Any],
    tool_use_id: str | None,
    context: dict[str, Any],
  ) -> dict[str, Any]:
    del tool_use_id, context
    nonlocal session_compacted
    # The process is not kept for the next turn after compacting (claude_warm).
    session_compacted = True
    if active_client is not None and not hook_input.get("agent_id"):
      active_client.progress.compaction_started()
    trigger = _precompact_log_trigger(hook_input)
    if compaction_refresh is not None:
      compaction_refresh.mark_compacted()
    log.info(
      "Claude context compacting for chat %s (trigger=%s)",
      chat_id, trigger,
    )
    if hook_input.get("agent_id") or (
      native_work is not None and native_work.helpers_running
    ):
      return {"continue_": True}
    try:
      event = {"type": "context_compacting", "provider": "claude"}
      if trigger is not None:
        event["trigger"] = trigger
      bc.publish(event)
    except Exception:
      # Visibility must never interfere with the provider's own compaction.
      log.warning(
        "Claude context-compaction marker failed for chat %s",
        chat_id,
        exc_info=True,
      )
    return {"continue_": True}

  # Fires after every WebSearch result. Strips the CLI's appended
  # "REMINDER: ... sources ..." line at the source (see
  # _strip_websearch_sources_nag) so the model is not told to append a duplicate
  # hand-written "Sources:" list on top of the shell's pills. No-ops — leaving
  # the original output untouched — when there is nothing to strip.
  async def websearch_sources_hook(
    hook_input: dict[str, Any],
    tool_use_id: str | None,
    context: dict[str, Any],
  ) -> dict[str, Any]:
    del tool_use_id, context
    new_response, changed = _strip_websearch_sources_nag(
      hook_input.get("tool_response")
    )
    if not changed:
      return {"continue_": True}
    return {
      "continue_": True,
      "hookSpecificOutput": {
        "hookEventName": "PostToolUse",
        "updatedToolOutput": new_response,
      },
    }

  # In a shared project's agent workspace, publishes what the tool changed
  # and tells the agent which files others changed since its last tool call,
  # so its next step reads them again instead of working from what it read
  # before (agent_workspaces.step_note).
  async def project_changes_hook(
    hook_input: dict[str, Any],
    tool_use_id: str | None,
    context: dict[str, Any],
  ) -> dict[str, Any]:
    del tool_use_id, context
    if hook_input.get("agent_id"):
      return {"continue_": True}
    from app import agent_workspaces
    if agent_workspaces.active(chat_id) is None:
      return {"continue_": True}
    try:
      # Reading a file, or editing it in place, works on what it holds now:
      # the next write of it is not from an older version it remembered.
      tool, given = hook_input.get("tool_name"), hook_input.get("tool_input") or {}
      if tool in ("Read", "Edit", "MultiEdit", "NotebookEdit") and isinstance(given, dict):
        path = given.get("file_path") or given.get("notebook_path")
        if isinstance(path, str):
          await asyncio.to_thread(agent_workspaces.note_read, chat_id, path)
      note = await agent_workspaces.step_note(chat_id)
    except Exception:
      log.warning("project changes note failed for chat %s", chat_id, exc_info=True)
      note = None
    if not note:
      return {"continue_": True}
    return {"continue_": True, "hookSpecificOutput": {
      "hookEventName": "PostToolUse", "additionalContext": note,
    }}

  async def context_after_compaction_hook(
    hook_input: dict[str, Any],
    tool_use_id: str | None,
    context: dict[str, Any],
  ) -> dict[str, Any]:
    del tool_use_id, context
    if compaction_refresh is None or hook_input.get("agent_id"):
      return {"continue_": True}
    restored = await compaction_refresh.take()
    if not restored:
      return {"continue_": True}
    return {"continue_": True, "hookSpecificOutput": {
      "hookEventName": "PostToolUse", "additionalContext": restored,
    }}

  # The bundled CLI runs SessionStart hooks with source "compact" inside its
  # compaction, for automatic, reactive and manual compaction of the root
  # agent (never a subagent's), and adds their additionalContext to the
  # messages the compacted turn continues from, so the very next model
  # request carries it. The Python SDK's HookEvent type does not list
  # SessionStart, but the CLI accepts the callback (verified against SDK
  # 0.2.181 / CLI 2.1.323 with a mock API: PreCompact, then this callback,
  # then the continuation request carrying its text). PostToolUse above stays
  # as the fallback; the refresher delivers once either way. The CLI spills
  # additionalContext over about 10,000 characters to a file and shows a 2 KB
  # preview, which is why the restored text leads with where each part is
  # read whole.
  async def context_after_compaction_session_start_hook(
    hook_input: dict[str, Any],
    tool_use_id: str | None,
    context: dict[str, Any],
  ) -> dict[str, Any]:
    del tool_use_id, context
    nonlocal session_compacted
    if hook_input.get("source") != "compact" or hook_input.get("agent_id"):
      return {"continue_": True}
    # Not kept for the next turn after compacting (claude_warm).
    session_compacted = True
    if compaction_refresh is None:
      return {"continue_": True}
    # Its arrival is itself the compaction signal, as with Codex's hook.
    compaction_refresh.mark_compacted()
    restored = await compaction_refresh.take()
    if not restored:
      return {"continue_": True}
    return {"continue_": True, "hookSpecificOutput": {
      "hookEventName": "SessionStart", "additionalContext": restored,
    }}

  # Fires after every root-agent tool result and ENDS THE TURN when that result
  # is this turn's turn-ending receipt (a helper's ask_parent or a saved key
  # or removal card).
  # `continue_: False` refuses the next model request while the receipt is
  # still inside the CLI, so the response is cut at the receipt and no text
  # after it can be generated — instead of racing an interrupt against
  # generation the receipt already started. Möbius never
  # filters what a provider does emit; this removes the cause, not the evidence.
  #
  # Observed terminal for the cut (SDK 0.2.153): subtype "success",
  # is_error False, stop_reason "tool_use", terminal_reason "hook_stopped",
  # result "". The `stopReason` string is not rendered anywhere and the session
  # stays resumable, which is how the answer continues the chat.
  async def turn_end_hook(
    hook_input: dict[str, Any],
    tool_use_id: str | None,
    context: dict[str, Any],
  ) -> dict[str, Any]:
    del tool_use_id, context
    if hook_input.get("tool_name") not in _CLAUDE_TURN_END_TOOLS:
      return {"continue_": True}
    # `agent_id` is present only inside a Task-spawned child. Refusing to
    # continue there would end the CHILD, not the owner's turn, so a child's
    # card stays with the sink's `begin_finish_after_owner_card` fallback.
    if hook_input.get("agent_id"):
      return {"continue_": True}
    receipt_id = turn_end_receipt_id(hook_input.get("tool_response"))
    if receipt_id is None:
      return {"continue_": True}
    # Only a receipt this turn actually recorded ends this turn: a tool that
    # merely printed an old one is unknown to the sink.
    ends_turn = getattr(bc, "ends_turn", None)
    if not callable(ends_turn) or not ends_turn(receipt_id):
      return {"continue_": True}
    if active_client is None or not active_client.claim_owner_card_end():
      # Stop or another card already owns the cut.
      return {"continue_": True}
    log.info(
      "Claude turn ended at confirmed result chat_id=%s receipt_id=%s",
      chat_id, receipt_id,
    )
    return {
      "continue_": False,
      "stopReason": "Recorded question or saved card ends the turn.",
    }

  # Per-chat model/effort overrides flow in via `agent_settings`
  # (merged in chat.py from global defaults + Chat.agent_settings_json).
  # Both are session-wide on the SDK but Möbius spawns one `query()`
  # per turn, so passing them here applies to *this* turn — which is
  # exactly the "apply on next turn" semantics the slash picker promises.
  from app.providers import _model_belongs_to_other_provider, model_supports_effort
  _model = (agent_settings or {}).get("model") or None
  _effort = (agent_settings or {}).get("effort") or None
  # A saved or global default effort must not reach a model that rejects the
  # parameter (the picker hides the control, but defaults still carry one).
  from app.config import get_settings
  if not await model_supports_effort(
    get_settings().data_dir, _model, provider_id=provider_id,
  ):
    _effort = None
  # The "ultracode" tier maps to xhigh effort for the SDK flag (which only
  # accepts low/medium/high/xhigh/max) and arms the Workflow-tool
  # orchestration via the keyword trigger appended to this turn's prompt.
  _ultracode = _effort == "ultracode" and run_policy is None
  if _effort == "ultracode":
    _effort = "xhigh"
  turn_message = user_message + _ULTRACODE_REMINDER if _ultracode else user_message
  # Cross-provider mismatch defense (mirrors codex_sdk_runner). Admission and
  # effective settings normally reject this before the SDK boundary. Keep the
  # boundary strict too: a legacy/corrupt value must never become an implicit
  # provider-chosen model. This runner also serves app Messages providers, so
  # validate against the active provider rather than a hardcoded 'claude'.
  if _model and _model_belongs_to_other_provider(_model, provider_id):
    raise ValueError(
      f"Selected model {_model!r} does not belong to provider {provider_id!r}."
    )
  # The visible-answer check (see `answer_check.reason`) runs at each
  # hand-back: just before the root agent saves a key card (`request_key`) or
  # a removal card, the owner cards saved mid-turn, and when it ends its turn
  # (owner-input requests are shown only after this end-of-turn check). Before
  # a card it declines that one tool call, so the agent can add what is
  # missing and call the card again; at the end it returns the turn. After it
  # speaks, it considers only blocks that arrived since (plus all visible
  # text), so an unchanged retry or continuation passes and a
  # second miss is caught, before a card or at the end, up to
  # answer_check.MAX_REMINDERS per turn. That cap, not the CLI's
  # `stop_hook_active`, bounds how often a Stop is returned. A steer starts a
  # fresh block list, which the identity check below treats as new. A Stop or
  # a saved card owns the turn's end, so neither is reopened.
  answer_check_reminders = 0
  # (block list, blocks covered by the last reminder, thinking covered by any
  # check that spoke). The after-step note shares the thinking pointer, so one
  # swallowed draft is pointed out once, after a step or at the end.
  answer_check_reviewed: tuple[object, int, int] = (None, 0, 0)
  # What a hold before a key request or removal card replaced (its block
  # list, the blocks reviewed in it before, and the reminder count), restored
  # when it returns.
  answer_check_before_card_hold: tuple[object, int, int] | None = None
  answer_check_media_dir = os.path.normpath(
    str(chat_media_dir(get_settings().data_dir, chat_id))
  )

  def _answer_check_pointers(blocks: object) -> tuple[int, int]:
    reviewed_list, reviewed_through, thinking_through = answer_check_reviewed
    return (reviewed_through, thinking_through) if blocks is reviewed_list else (0, 0)

  def _answer_check_evidence() -> object:
    """This segment's blocks as a check should see them after earlier ones spoke."""
    blocks = getattr(bc, "assistant_blocks", None)
    return answer_check.unreviewed_evidence(blocks, *_answer_check_pointers(blocks))

  def _answer_check_spoke(*, reminder: bool) -> None:
    nonlocal answer_check_reviewed
    blocks = getattr(bc, "assistant_blocks", None)
    end = len(blocks) if isinstance(blocks, list) else 0
    reviewed_through = end if reminder else _answer_check_pointers(blocks)[0]
    answer_check_reviewed = (blocks, reviewed_through, end)

  def _answer_check_forget_card_hold() -> None:
    """Undo a card call's hold so later checks see what it covered."""
    nonlocal answer_check_reviewed, answer_check_reminders, answer_check_before_card_hold
    if answer_check_before_card_hold is None:
      return
    held_blocks, held_through, held_reminders = answer_check_before_card_hold
    answer_check_before_card_hold = None
    blocks, _, thinking_through = answer_check_reviewed
    if blocks is held_blocks:
      # The thinking pointer stays: a draft already pointed out is not raised again.
      answer_check_reviewed = (blocks, held_through, thinking_through)
    answer_check_reminders = held_reminders

  def _answer_check_since_last_reminder(
    *, key_request: bool = False, removal_card: bool = False,
    last_assistant_message: object = None,
  ) -> str | None:
    nonlocal answer_check_reminders, answer_check_before_card_hold
    if (
      answer_check_reminders >= answer_check.MAX_REMINDERS
      or active_client is None
      or not active_client.accepts_native_prompt
    ):
      return None
    reason = answer_check.reason(
      _answer_check_evidence(),
      chat_id=chat_id,
      media_dir=answer_check_media_dir,
      key_request=key_request,
      removal_card=removal_card,
      reminded=answer_check_reminders > 0,
      last_assistant_message=last_assistant_message,
    )
    if reason is None:
      return None
    if (key_request or removal_card) and answer_check_before_card_hold is None:
      blocks = getattr(bc, "assistant_blocks", None)
      answer_check_before_card_hold = (
        blocks, _answer_check_pointers(blocks)[0], answer_check_reminders,
      )
    answer_check_reminders += 1
    _answer_check_spoke(reminder=True)
    log.info(
      "Claude visible-answer check spoke chat_id=%s key_request=%s reminder=%d",
      chat_id, key_request, answer_check_reminders,
    )
    return reason

  async def visible_answer_hook(
    hook_input: dict[str, Any],
    tool_use_id: str | None,
    context: dict[str, Any],
  ) -> dict[str, Any]:
    del tool_use_id, context
    reason = _answer_check_since_last_reminder(
      last_assistant_message=hook_input.get("last_assistant_message"),
    )
    if reason is None:
      return {"continue_": True}
    return {"decision": "block", "reason": reason}

  async def visible_answer_before_card_hook(
    hook_input: dict[str, Any],
    tool_use_id: str | None,
    context: dict[str, Any],
  ) -> dict[str, Any]:
    del tool_use_id, context
    # Registered for _ANSWER_CHECK_CARD_TOOLS only. A delegated child's card
    # goes to its parent agent, not the owner.
    if hook_input.get("agent_id"):
      return {"continue_": True}
    if hook_input.get("tool_name") == _ANSWER_CHECK_REMOVAL_TOOL:
      reason = _answer_check_since_last_reminder(removal_card=True)
    else:
      # A successful save publishes this closing message with its card. Count
      # it as pending visible text, without publishing it before the save.
      tool_input = hook_input.get("tool_input")
      message = tool_input.get("message") if isinstance(tool_input, dict) else None
      reason = _answer_check_since_last_reminder(
        key_request=True, last_assistant_message=message,
      )
    if reason is None:
      return {"continue_": True}
    return {"continue_": True, "hookSpecificOutput": {
      "hookEventName": "PreToolUse",
      "permissionDecision": "deny",
      "permissionDecisionReason": reason,
    }}

  # A refused card call (an MCP error result) reaches PostToolUseFailure,
  # never PostToolUse, and the turn goes on, so its hold is forgotten here.
  async def card_call_failed_hook(
    hook_input: dict[str, Any],
    tool_use_id: str | None,
    context: dict[str, Any],
  ) -> dict[str, Any]:
    del tool_use_id, context
    if not hook_input.get("agent_id"):
      _answer_check_forget_card_hold()
    return {"continue_": True}

  async def message_before_tool_hook(
    hook_input: dict[str, Any],
    tool_use_id: str | None,
    context: dict[str, Any],
  ) -> dict[str, Any]:
    del context
    tool_use_id = hook_input.get("tool_use_id") or tool_use_id
    if (
      active_client is None or not tool_use_id or hook_input.get("agent_id")
      or await active_client.admit_tool(ToolUseBlock(
        tool_use_id, hook_input.get("tool_name") or "", hook_input.get("tool_input") or {},
      ))
    ):
      return {"continue_": True}
    return {"continue_": True, "hookSpecificOutput": {
      "hookEventName": "PreToolUse",
      "permissionDecision": "deny",
      "permissionDecisionReason": (
        "Not run: a new message from the partner arrived first. Read it, then "
        "make this call again if it is still needed."
      ),
    }}

  # After each work step, words the model wrote as thinking just before it
  # get a note that rides on the step's result instead of blocking it.
  async def visible_answer_after_step_hook(
    hook_input: dict[str, Any],
    tool_use_id: str | None,
    context: dict[str, Any],
  ) -> dict[str, Any]:
    del tool_use_id, context
    if hook_input.get("tool_name") in _ANSWER_CHECK_CARD_TOOLS and not hook_input.get("agent_id"):
      # The call returned. A saved card has ended the turn, so nothing reads
      # this; an answer given at once lets the turn go on.
      _answer_check_forget_card_hold()
    if (
      hook_input.get("agent_id")
      or hook_input.get("tool_name") in _ANSWER_CHECK_CARD_TOOLS
      or active_client is None
      or not active_client.accepts_native_prompt
    ):
      return {"continue_": True}
    note = answer_check.after_step_reason(_answer_check_evidence())
    if note is None:
      return {"continue_": True}
    _answer_check_spoke(reminder=False)
    log.info("Claude visible-answer check spoke after a step chat_id=%s", chat_id)
    return {"continue_": True, "hookSpecificOutput": {
      "hookEventName": "PostToolUse", "additionalContext": note,
    }}

  # The CLI sends each registered hook its own copy of the call's input and
  # whole result, and every copy is parsed on the backend's shared loop. One
  # callback per tool result runs every after-tool step in their former
  # registration order and merges what they say.
  after_tool_steps = (
    websearch_sources_hook,
    context_after_compaction_hook,
    project_changes_hook,
    turn_end_hook,
    visible_answer_after_step_hook,
  )

  async def after_tool_hook(
    hook_input: dict[str, Any],
    tool_use_id: str | None,
    context: dict[str, Any],
  ) -> dict[str, Any]:
    tool_name = hook_input.get("tool_name")
    if active_client is not None:
      active_client.follow_folder(hook_input)
    if run_policy is None:
      # Skill files load by Read (see `observe_skill_file_read`).
      observe_skill_file_read(
        tool_name, hook_input.get("tool_input"), bc=bc, chat_id=chat_id,
        cwd=cwd, tool_use_id=hook_input.get("tool_use_id") or tool_use_id,
      )
    outputs = []
    for step in after_tool_steps:
      if step is websearch_sources_hook and tool_name != "WebSearch":
        continue
      try:
        outputs.append(await step(hook_input, tool_use_id, context))
      except Exception:
        # These steps stay permissive: a failed one must not turn a completed
        # tool (even a saved card) into an error result.
        log.warning(
          "Claude after-tool step %s failed chat_id=%s",
          step.__name__, chat_id, exc_info=True,
        )
    return _merge_post_tool_use_outputs(outputs)

  async def queued_prompt_hook(hook_input, tool_use_id, context):
    """A queued prompt cannot start new work after Stop or a turn-ending receipt."""
    del tool_use_id, context
    if active_client is not None:
      active_client.follow_folder(hook_input)
      if not active_client.accepts_native_prompt:
        return {"continue_": False, "stopReason": "This Möbius turn has ended."}
    return {"continue_": True}

  async def _run_once(turn_files: ExitStack, *, allow_reuse: bool) -> RunnerResult:
    nonlocal current_session_id, cost_usd, active_client, provider_responded
    nonlocal native_work
    nonlocal warm_lost_before_prompt
    # Most recent provider rate-limit reset time seen this attempt (from any
    # RateLimitEvent). Threaded into the terminal result so a 429/limit kill
    # can park until the STRUCTURED reset time rather than parsing the error
    # string (design §2.4). Lives HERE, in the attempt scope where it is
    # assigned — an outer-scope init would be shadowed by that assignment and
    # read unbound on turns with no rate-limit event.
    rate_limit_resets_at = None
    # Capture the CLI subprocess's stderr. The SDK transport only pipes
    # stderr when a callback is registered; without one, a CLI that dies
    # before emitting a structured result surfaces the SDK's generic
    # placeholder ("Command failed ... Check stderr output for details")
    # with zero diagnostic content. Bounded so a chatty CLI can't balloon
    # memory; each line truncated. Used only to enrich an opaque failure
    # (see the except below).
    stderr_tail: deque[str] = deque(maxlen=50)

    def _capture_stderr(line: str) -> None:
      if line:
        stderr_tail.append(line.rstrip("\n")[:500])

    callbacks = claude_warm.TurnCallbacks(
      can_use_tool=can_use_tool,
      user_prompt_submit=queued_prompt_hook,
      before_card=visible_answer_before_card_hook,
      before_platform_write=platform_write_hook(chat_id),
      before_movable_tool=message_before_tool_hook,
      after_tool=after_tool_hook,
      after_card_failure=card_call_failed_hook,
      precompact=precompact_hook,
      session_start=context_after_compaction_session_start_hook,
      stop=visible_answer_hook,
      stderr=_capture_stderr,
    )
    warm = warm_mode
    app_tool_catalogue = None
    if warm:
      try:
        app_tool_catalogue = await asyncio.to_thread(_app_tool_catalogue)
      except Exception:
        log.warning("App tool catalogue unavailable; Claude turn runs unkept chat_id=%s",
                    chat_id, exc_info=True)
        warm = False
    process_env = base_env
    if warm:
      from app import helper_hosts
      process_env, turn_env = _warm_process_env(base_env)
      turn_env_file = helper_hosts.TurnEnvFile(
        Path(turn_env.get("TMPDIR") or generated_data_dir),
        turn_env.get(RUN_MARKER_ENV, ""), turn_env,
      )
      turn_files.callback(turn_env_file.remove)
      callbacks.before_tool_identity = _turn_identity_hook(str(turn_env_file.path))
    sdk_callbacks = claude_warm.HookRouter(callbacks) if warm else callbacks

    native_skills = (
      native_skill_options(cwd, base_env) if skills_enabled and app_room is None else {}
    )
    options_kwargs = {
      # A room reaches the chat's deliverables inbox too (Room.outbox).
      "system_prompt": _claude_system_prompt(
        skill_text, session_start_context,
        generated_files.delivery_instruction(generated_dir),
      ),
      "resume": session_id if session_id is not None else None,
      "cwd": cwd,
      "env": process_env,
      # Skills may intentionally load user/project settings, but MCP servers
      # remain platform-owned. Keep the two concerns independent so enabling
      # native skills cannot silently add an unreviewed server beside the
      # explicit Möbius control and connector set below.
      "strict_mcp_config": True,
      "setting_sources": claude_setting_sources(skills_enabled and app_room is None),
      "include_partial_messages": True,
      "max_buffer_size": _CLAUDE_SDK_MAX_BUFFER_SIZE,
      # can_use_tool owns permission decisions. Pin the mode: newer bundled
      # CLIs start in auto mode when none is given, whose classifier then
      # judges (and can block) tool calls before this callback runs.
      # Delegated turns override this with acceptEdits below.
      "permission_mode": "default",
      "can_use_tool": sdk_callbacks.can_use_tool,
      # Workflows belong to the owner's top effort tier only.
      "tools": [
        *CLAUDE_BUILTIN_TOOLS,
        *(("Workflow",) if _ultracode else ()),
        *(("Skill",) if native_skills else ()),
      ],
      **native_skills,
      "allowed_tools": list(_CLAUDE_AUTO_ALLOWED_TOOLS),
      "disallowed_tools": [
        *_CLAUDE_BUILTIN_HELPER_TOOLS,
        *_CLAUDE_NATIVE_SCHEDULING_TOOLS,
        *_CLAUDE_NATIVE_OWNER_INPUT_TOOLS,
      ],
      "cli_path": _claude_cli_path(),
      "stderr": sdk_callbacks.stderr,
      "hooks": _sdk_hooks(sdk_callbacks, turn_identity=warm),
    }
    if run_policy is not None:
      options_kwargs["disallowed_tools"].extend([
        "create_goal", "update_goal", "get_goal",
      ])
      restricted_options = {}
      if run_policy is not None:
        restricted_options.update({
        "permission_mode": "acceptEdits",
        })
      options_kwargs.update(restricted_options)
    if app_room is not None:
      # The room limits a confined agent, and Möbius serves its web: Claude's
      # own page fetch runs inside the room, which has no internet.
      options_kwargs["cli_path"] = app_room.claude_launcher(_CLAUDE_CLI)
      options_kwargs["disallowed_tools"] += [
        "WebFetch", *(() if app_room.web else ("WebSearch",)),
      ]
    if _model:
      options_kwargs["model"] = _model
    thinking_config = _claude_thinking_config(_model)
    if thinking_config is not None:
      options_kwargs["thinking"] = thinking_config
    if _effort:
      options_kwargs["effort"] = _effort
    if session_id is None and fork_from is not None:
      options_kwargs["resume"] = fork_from["session_id"]
      options_kwargs["fork_session"] = True
      options_kwargs["resume_session_at"] = fork_from["at"]
    # Arm ultracode via its documented `ultracode` settings flag; on every other
    # turn set the documented `disableWorkflows` flag so a stray "ultracode" token
    # in injected memory/context can't arm the Workflow fleet on a turn the owner
    # did not opt into (the observed "$32 for a restaurant question"). Both keys
    # are documented + stable in the Claude Code settings reference — unlike the
    # binary-only `workflowKeywordTriggerEnabled`, which we deliberately avoid.
    # Passed via --settings as inline JSON.
    _cli_settings = {"ultracode": True} if _ultracode else {"disableWorkflows": True}
    options_kwargs["extra_args"] = {
      "settings": json.dumps(_cli_settings), "replay-user-messages": None,
    }

    # A process kept from this chat's previous turn serves this one when
    # nothing it fixed at its start differs (claude_warm).
    warm_process: claude_warm.WarmProcess | None = None
    warm_outcome = "off"
    if warm:
      config = claude_warm.config_fingerprint({
        "options": {
          key: value for key, value in options_kwargs.items()
          if key not in _PER_TURN_OPTIONS
        },
        "system_prompt": hashlib.sha256(
          options_kwargs["system_prompt"].encode("utf-8"),
        ).hexdigest(),
        "env": process_env,
        "connectors": _connector_identity(connector_plan),
        "app_tools": app_tool_catalogue,
        "cli": _cli_identity(options_kwargs["cli_path"]),
        "coordination_enabled": coordination_enabled,
      })
      warm_outcome = "retry after a kept process failed"
      if allow_reuse:
        warm_process, warm_outcome = claude_warm.POOL.take(
          chat_id, config=config, session_id=session_id,
        )
    reused = warm_process is not None
    if not reused:
      # This turn starts a new process, so one kept for the chat is obsolete,
      # also when this turn's own process will not be kept (a fresh session's
      # first turn). It may still be writing the session this turn resumes.
      claude_warm.POOL.evict(chat_id, "not reused")
      await await_claude_release(chat_id=chat_id)

    # A dict-valued SDK mcp_servers option is serialized directly into the CLI
    # argv. Keep credentials out of /proc/cmdline by handing Claude an anonymous
    # 0600 config file path instead. After connect(), replace that fd with
    # /dev/null but keep its number reserved until teardown: simply closing it
    # would let the argv-visible path alias an unrelated descriptor later.
    # The system-prompt file shares this stack; it carries no credential, so
    # it is not retired. A kept process owns these files for its lifetime.
    startup_file_stack = warm_process.files if reused else ExitStack()
    connector_config_handle = None
    # Durable delegated children need the same provider-neutral network tools as
    # their parent.
    control_server_enabled = True
    from app.platform_tools import PROJECT_ENV, expected_control_tool_names
    if reused:
      client = warm_process.client
      warm_process.router.bind(callbacks)
    else:
      try:
        from app.connectors import claude_mcp_config_handle
        from app.platform_tools import claude_control_servers
        if app_room is not None:
          # A room cannot open this server's file descriptors, and its control
          # tools carry no credential, so their configuration travels inline.
          control_server_enabled = app_room.offers_tools
          options_kwargs["mcp_servers"] = claude_control_servers(
            enabled=control_server_enabled,
          )
        else:
          control_servers = claude_control_servers(enabled=control_server_enabled)
          if warm and CONTROL_SERVER_NAME in control_servers:
            control_servers[CONTROL_SERVER_NAME]["env"] = _warm_control_server_env(
              startup_file_stack, app_tool_catalogue,
            )
          connector_config_handle = startup_file_stack.enter_context(
            claude_mcp_config_handle(connector_plan, extra_servers=control_servers)
          )
          if connector_config_handle:
            options_kwargs["mcp_servers"] = connector_config_handle.path
      except Exception:
        startup_file_stack.close()
        startup_file_stack = ExitStack()
        # Without its control server the process is not one to keep.
        warm = False
        log.warning(
          "Claude MCP connection injection skipped chat_id=%s",
          chat_id,
          exc_info=True,
        )
      try:
        if app_room is None:
          # A room agent gets its prompt as text: the room cannot open this
          # server's file descriptors, and it carries no credential.
          options_kwargs["system_prompt"] = {
            "type": "file",
            "path": startup_file_stack.enter_context(
              _system_prompt_file(options_kwargs["system_prompt"])
            ),
          }
        if warm:
          from app import helper_hosts
          # Names the process for boot cleanup after a server crash, and
          # tells the control server its identity comes per call.
          options_kwargs["env"] = {
            **process_env,
            helper_hosts.HOST_MARKER_ENV: helper_hosts.host_marker(
              helper_hosts.setup_digest("claude-owner", chat_id),
            ),
          }
        options = ClaudeAgentOptions(**options_kwargs)
        client = ClaudeSDKClient(options)
      except Exception:
        startup_file_stack.close()
        raise
      if warm:
        warm_process = claude_warm.WarmProcess(
          chat_id=chat_id, config=config, client=client,
          files=startup_file_stack, router=sdk_callbacks,
        )
        claude_warm.POOL.adopt(warm_process)

    active_client = ActiveClaudeClient(
      client, chat_id=chat_id, run_marker=base_env.get(RUN_MARKER_ENV), sink=bc,
      run_generation=run_generation,
      model=_model, cwd=cwd,
    )
    if reused:
      # Known already: a Stop during the control-tools check can end it.
      active_client.set_process_group_id(warm_process.process_group_id)
    if not registry.register(active_client, run_generation=run_generation):
      active_client.mark_finished()
      log.info("Claude turn superseded before registration chat_id=%s", chat_id)
      if reused:
        claude_warm.POOL.discard(warm_process, "superseded")
      else:
        if warm_process is not None:
          claude_warm.POOL.forget(warm_process)
        startup_file_stack.close()
      return prompt_not_sent_result(current_session_id)
    # The root result reached while native helpers still owe a follow-up. Its
    # cost and usage are already spent, so any exit before the follow-up keeps
    # them.
    helper_result: dict[str, Any] | None = None
    awaiting_helper = False
    native_work = None
    # Whether Claude sent anything for this turn: a kept process that fails
    # before that never took the prompt, so the turn may run again anew.
    turn_started = False
    # A clean result that leaves the process fit to keep (see the finally).
    clean_result = False
    # A process whose control tools never became ready is not kept: its next
    # turn would only wait for them again.
    control_degraded = False

    def _kept_process_lost(why: object) -> RunnerResult | None:
      nonlocal warm_lost_before_prompt
      if not reused or turn_started or active_client.interrupt_requested:
        return None
      warm_lost_before_prompt = True
      log.warning(
        "Kept Claude process failed before taking the prompt chat_id=%s: %s",
        chat_id, why,
      )
      return prompt_not_sent_result(current_session_id)

    oom_kills_before = cgroup_oom_kill_count()
    unwinding = False
    try:
      try:
        try:
          with tracing.span("claude.connect", {
            "mobius.claude.process": "reused" if reused else "fresh",
            "mobius.claude.warm": warm_outcome,
          }):
            if not reused:
              await asyncio.wait_for(client.connect(), timeout=30.0)
          active_client.mark_connected()
          with tracing.span("claude.control_mcp_ready", {
            "mobius.claude.process": "reused" if reused else "fresh",
          }):
            # A room waits only for its control tools; other apps' tools
            # come and go with those apps.
            control_configured = control_server_enabled and (
              reused or connector_config_handle is not None
              if app_room is None else bool(app_room.control_tools)
            )
            control_ready_error = await _await_control_mcp_ready(
              client,
              enabled=control_configured,
              expected_tool_names=(
                None if not control_configured
                else app_room.control_tools if app_room is not None
                else expected_control_tool_names(
                  top_level=run_policy is None,
                  coordination_enabled=coordination_enabled,
                  in_project=PROJECT_ENV in base_env,
                )
              ),
            )
          if control_ready_error:
            if reused:
              raise RuntimeError(f"control tools not ready: {control_ready_error}")
            control_degraded = True
            log.warning(
              "Claude control MCP unavailable before query chat_id=%s: %s",
              chat_id,
              control_ready_error,
            )
        finally:
          # Keep the anonymous config readable until the local control MCP has
          # completed its initialize + tools/list handshake. Then destroy its
          # contents before query() gives the model a shell or process-
          # inspection tool, while reserving the argv-visible fd number so it
          # cannot alias another live descriptor.
          if connector_config_handle is not None:
            connector_config_handle.retire()
      except asyncio.TimeoutError:
        bc.publish({
          "type": "error",
          "message": "Claude SDK failed to start (connect timeout)",
        })
        return {
          "session_id": current_session_id,
          "cost_usd": None,
          "error": "connect timeout",
        }
      if reused:
        process_group_id = warm_process.process_group_id
      else:
        process_group_id = _claude_process_group_id(client)
        if warm_process is not None:
          warm_process.process_group_id = process_group_id
      # A kept process serves owner and automatic turns alike, so each turn
      # sets the out-of-memory preference its own commands inherit.
      lower_process_group_priority(
        process_group_id,
        logger=log,
        label="Claude CLI",
        oom_score_adj=agent_oom_score_adj(owner_turn=owner_turn),
      )
      active_client.set_process_group_id(process_group_id)
      if not active_client.accepts_native_prompt:
        # Stopped or superseded while connecting: end here, through the
        # normal teardown, without a model request.
        log.info("Claude turn superseded before its prompt chat_id=%s", chat_id)
        return prompt_not_sent_result(current_session_id)
      await client.query(_one_message(_user_message(turn_message)))
      active_client.mark_ready()
      # Answers given while this turn was starting.
      active_client.offer_waiting_answers()
      # Startup timing: from the query to Claude's first message of any kind,
      # and to its first model output (stream or assistant message).
      first_message_span = tracing.start_span("claude.wait_first_message")
      first_output_span = tracing.start_span("claude.wait_first_output")

      # Provider-native finite work can finish after its spawning turn, or even
      # immediately before that turn's ResultMessage. Keep its exact
      # continuation boundary across provider responses so neither ordering is
      # reaped before Claude's parent reacts.
      native_work = NativeContinuationTracker()
      active_client.native_work = native_work
      # Root AssistantMessage usage is per model call, unlike the terminal
      # ResultMessage aggregate. Keep the latest call across retries, steers,
      # and native background follow-ups so context occupancy stays exact.
      usage_state: dict[str, Any] = {}
      while True:
        async for sdk_msg in client.receive_response():
          turn_started = True
          if first_message_span is not None:
            tracing.annotate(first_message_span, {"mobius.message_type": type(sdk_msg).__name__})
            tracing.end_span(first_message_span)
            first_message_span = None
          if first_output_span is not None and isinstance(sdk_msg, (StreamEvent, AssistantMessage)):
            tracing.end_span(first_output_span)
            first_output_span = None
          if is_provider_response(sdk_msg):
            provider_responded = True
          # Persist the session id ONLY from ROOT conversation messages.
          # SystemMessage and its subclasses — notably HookEventMessage,
          # which the codex plugin's SessionStart hook emits on every
          # resumed turn — carry a PHANTOM session id that gets a
          # `session-env/<id>` dir but never a transcript `.jsonl`.
          # Persisting that phantom overwrites Chat.session_id with an id
          # the CLI cannot resume, so the next turn dies "No conversation
          # found". Only StreamEvent/Assistant/User/Result carry the
          # resumable id (the same types dispatch advances the session from).
          # Native child-agent sidechains use those same classes but carry
          # parent_tool_use_id; they must not repoint the chat at a child
          # session or contribute content to the root row.
          if isinstance(
            sdk_msg,
            (StreamEvent, AssistantMessage, UserMessage, ResultMessage),
          ) and is_root_conversation_message(sdk_msg):
            incoming_session_id = getattr(sdk_msg, "session_id", None)
            if incoming_session_id and incoming_session_id != current_session_id:
              await _persist_session_id(chat_id, incoming_session_id)
          await active_client.consume_steer(sdk_msg, bc)
          # Before `observe`, which may send a held message: that one did not
          # cut this response.
          cut_for_steer = (
            isinstance(sdk_msg, ResultMessage)
            and active_client.ended_phase_for_steer(sdk_msg)
          )
          active_client.observe(sdk_msg)
          if isinstance(sdk_msg, RateLimitEvent):
            _resets = getattr(sdk_msg.rate_limit_info, "resets_at", None)
            if _resets is not None:
              rate_limit_resets_at = _resets
          current_session_id, terminal = dispatch_sdk_message(
            sdk_msg,
            bc,
            current_session_id,
            native_work=native_work,
            usage_state=usage_state,
            cut_label=active_client.cut_tool_label,
          )
          if terminal is None:
            continue
          if (
            isinstance(sdk_msg, ResultMessage)
            and native_work.is_inherited_notification_result(
              sdk_msg.num_turns, sdk_msg.is_error,
            )
            and not active_client.interrupt_requested
          ):
            # A resumed session answered a task its previous process left
            # unsettled before reading this turn's query. That empty result is
            # not this turn's answer; keep reading the same stream for it,
            # unless a Stop arrived meanwhile (the CLI dropped that interrupt
            # because nothing was generating yet), so this result ends it.
            break
          if (
            isinstance(sdk_msg, ResultMessage)
            and active_client.turn_cut_owned
            and (
              sdk_msg.stop_reason == "interrupt"
              # Newer SDKs name an interrupt by its terminal reason even when
              # the last model stop_reason was not `interrupt`.
              or sdk_msg.terminal_reason in (
                "aborted_streaming", "aborted_tools",
              )
              # A card end lands while the card's tool is the last action, so
              # the CLI's terminal carries stop_reason `tool_use`/null (observed
              # `terminal_reason: "hook_stopped"` for the PostToolUse cut, and
              # its own `[ede_diagnostic]` for the fallback interrupt), never
              # `interrupt`. We ended this turn, so classify it by our own
              # ownership flag rather than the provider's stop_reason, or a raw
              # "Execution interrupted." error leaks as a red block after the
              # card.
              or active_client.owner_card_end
            )
          ):
            # Our own cut is not a failure (see `_interrupt_owner`). A
            # Stop writes its own pause note through the stop flow.
            terminal["error"] = None
            if active_client.owner_card_end:
              # A turn-ending receipt is the turn's NATURAL terminal: the
              # answer resumes the chat, so this is a clean
              # completion — never a resumable "Paused" (which would auto-offer
              # Resume and race the pending-question wait).
              terminal["terminal_status"] = "completed"
            else:
              terminal["terminal_status"] = "interrupted"
          if cut_for_steer:
            terminal["error"] = None
          cost_usd = terminal.get("cost_usd")
          clean_result = not terminal.get("error")
          if rate_limit_resets_at is not None:
            terminal.setdefault("rate_limit_resets_at", rate_limit_resets_at)
          # Observe every provider result even when steered input also keeps
          # the turn open: native task delivery has its own result bookkeeping.
          native_pending = native_work.observe_result()
          if not terminal.get("error") and active_client.accepts_native_prompt:
            steer_pending = await active_client.settle_response()
            if (steer_pending or native_pending) and active_client.accepts_native_prompt:
              # Native queues own these follow-ups, never duplicate query().
              helper_result = terminal
              awaiting_helper = native_pending
              usage_state["earlier_phases_usage"] = terminal.get("usage")
              break
          if cut_for_steer:
            # The turn ends before the message was read (a Stop, or its write
            # failed): the reply it cut is not whole.
            terminal["terminal_status"] = "interrupted"
          active_client.close_admission()
          return terminal
        else:
          # EOF is not delivery. Leave unconsumed rows queued for the next
          # explicit/normal continuation instead of replaying uncertain work.
          break

      # Reached only when the stream ended with no result for the current
      # phase (before the first result, or while native work is outstanding). That is an error exit, not a clean turn: return it
      # error-shaped so chat.py publishes it and finalize() persists a durable
      # error block instead of a silent clean $0 "done".
      clean_result = False
      if (lost := _kept_process_lost("stream ended")) is not None:
        return lost
      if active_client.interrupt_requested:
        # A graceful interrupt may close the response stream without its usual
        # ResultMessage. The local ownership flag is enough here: there is no
        # provider error to suppress, only the resultless end caused by Stop.
        log.warning(
          "Claude response stream ended after our own stop chat_id=%s",
          chat_id,
        )
        return {
          "session_id": current_session_id,
          "cost_usd": cost_usd,
          "usage": _helper_phase_spend(helper_result)["usage"],
          "error": None,
          "terminal_status": "interrupted",
        }
      if awaiting_helper:
        # The reply is already saved; only the helper's report back was lost.
        return {
          **_helper_phase_spend(helper_result),
          "session_id": current_session_id,
          "error": _HELPER_REPORT_LOST,
        }
      return {
        "session_id": current_session_id,
        "cost_usd": cost_usd,
        "usage": _helper_phase_spend(helper_result)["usage"],
        "error": (
          "The response ended unexpectedly before it finished "
          "(the agent stopped without returning a result). Please try again."
        ),
      }
    except ProcessError as exc:
      clean_result = False
      if (lost := _kept_process_lost(exc)) is not None:
        return lost
      if (
        active_client.interrupt_requested
        and _claude_process_was_force_stopped(exc)
      ):
        # force_stop() SIGTERMs the verified private CLI process group when a
        # graceful interrupt times out. Keep the classification constrained to
        # the public TERM/KILL exit codes; an unrelated failure that races Stop
        # remains visible to the owner.
        log.warning(
          "Claude process exited during our own stop chat_id=%s: %s",
          chat_id,
          exc,
        )
        return {
          **_helper_phase_spend(helper_result),
          "session_id": current_session_id,
          "error": None,
          "terminal_status": "interrupted",
        }
      return {
        **_helper_phase_spend(helper_result),
        "session_id": current_session_id,
        "error": _process_error_with_stderr_tail(exc, stderr_tail),
        "oom_killed": (
          not isinstance(exc, ResultError)
          and process_was_oom_killed(
            exc.exit_code, oom_kills_before=oom_kills_before,
          )
        ),
      }
    except Exception as exc:
      clean_result = False
      if (lost := _kept_process_lost(exc)) is not None:
        return lost
      return {
        **_helper_phase_spend(helper_result),
        "session_id": current_session_id,
        "error": str(exc),
      }
    except BaseException:
      # Cancellation: nothing downstream will save or publish this turn, so
      # its process is closed in the foreground below.
      unwinding = True
      raise
    finally:
      # Each awaited step below runs to its end: a cancellation landing in one
      # is held until the unregister, disconnect and reap have all run.
      teardown = settled.Teardown(log, f"chat_id={chat_id}")
      active_client.close_admission()
      queue_withdrawn = False

      async def withdraw_native_queue() -> None:
        nonlocal queue_withdrawn
        queue_withdrawn = await active_client.cancel_native_queue()

      queue_cancel_failed = not await teardown.step(
        withdraw_native_queue(), "Claude native queue cancellation",
      )
      # A failed receipt seal ends the turn with an explicit error. Preserve
      # proven consumption before final file events so the pending row cannot
      # be blindly replayed, and later output stays on its correct side. Never
      # manufacture delivery for unacknowledged stdin writes.
      from app.chat_queue import get_lock

      async def seal_consumed_input() -> None:
        async with get_lock(chat_id):
          if registry.current_generation(chat_id) == active_client._run_generation:
            await _seal_steer_split(bc, active_client, chat_id)

      await teardown.step(seal_consumed_input(), "Claude consumed-input seal")
      await teardown.step(
        generated_files.publish_inbox_files(
          bc,
          data_dir=generated_data_dir,
          chat_id=chat_id,
        ),
        "generated-file capture",
        level=logging.DEBUG,
      )
      def ended_on_its_own() -> bool:
        return not (
          unwinding or queue_cancel_failed or active_client.interrupt_requested
        )

      room_to_park = False
      if (
        ended_on_its_own() and warm_process is not None and clean_result
        # A withdrawn queue, a compaction or a task still running can each
        # make the CLI act again after this turn: such a process is not kept.
        and not queue_withdrawn and not session_compacted and not control_degraded
        and native_work is not None and not native_work.left_tasks_running
        and current_session_id
      ):
        async def check_room_to_park() -> None:
          nonlocal room_to_park
          room_to_park = await claude_warm.resources_allow_parking()

        # Still registered, so a Stop or restart drain during the check finds
        # this turn and waits for its process to close; a cancellation here
        # must not skip the release below.
        await teardown.step(
          check_room_to_park(), "Claude parking resource check",
          level=logging.WARNING,
        )
      current_handle = registry.get_handle(chat_id, RunnerKind.CLAUDE_SDK)
      if current_handle is active_client:
        registry.unregister(chat_id, RunnerKind.CLAUDE_SDK)
      kept = False
      # A Stop that claimed the turn during the check keeps nothing.
      if room_to_park and ended_on_its_own() and teardown.cancel is None:
        try:
          kept = _keep_warm_process(
            warm_process, active_client, session_id=current_session_id,
          )
        except Exception:
          log.warning("Keeping the Claude process failed chat_id=%s", chat_id,
                      exc_info=True)
      if kept:
        # The process stays for the chat's next turn; only this turn's own
        # commands end. The next turn waits for that like for a release.
        _release_in_background(
          chat_id, set(), settled.run_settled(
            terminate_run_processes, base_env.get(RUN_MARKER_ENV),
            logger=log, label="Claude turn",
          ),
        )
        # Only a kept process is asked: one about to close would hold up the
        # chat's next turn until it answered.
        _learn_default_compact_window_in_background(
          client, _model, process_env, reused=reused,
        )
        active_client.mark_finished()
        teardown.finish()
      elif ended_on_its_own():
        if warm_process is not None:
          claude_warm.POOL.forget(warm_process)
        # The turn ended on its own: its reply is complete, so chat.py can
        # save it and publish `done` while the process exits. The same chat's
        # next turn waits for this release (await_claude_release).
        _release_in_background(
          chat_id, {current_session_id, session_id},
          _release_claude_process(
            client, startup_file_stack, chat_id=chat_id,
            reap=active_client.terminate_owned_processes,
          ),
        )
        active_client.mark_finished()
        teardown.finish()
      else:
        if warm_process is not None:
          claude_warm.POOL.forget(warm_process)
        try:
          # Only a failed queue withdrawal forfeits graceful EOF: otherwise the
          # SDK retires its hooks and can execute rejected input during its
          # session-flush grace. Normal completion keeps that flush unchanged.
          if queue_cancel_failed:
            await active_client.terminate_owned_processes()
        finally:
          try:
            await _release_claude_process(
              client, startup_file_stack, chat_id=chat_id,
              reap=active_client.terminate_owned_processes,
              on_exit=active_client.mark_finished,
              reason="stopped" if active_client.interrupt_requested else "turn ended",
            )
          finally:
            teardown.finish()

  with ExitStack() as turn_files:
    result = await _run_once(turn_files, allow_reuse=True)
    if warm_lost_before_prompt:
      # The kept process failed before it took this prompt, so nothing of
      # this turn ran: run it once in a new process.
      warm_lost_before_prompt = False
      result = await _run_once(turn_files, allow_reuse=False)
  if provider_responded:
    result["provider_responded"] = True
  # CLI 2.1.277+ restores the earlier session's cost on resume, and the source
  # session's on a fork. The durable metrics owner has the prior snapshot and
  # derives the additive turn cost from how this session started.
  result["cost_scope"] = "session"
  if session_id is not None:
    result["session_start"] = {"kind": "resumed", "session_id": session_id}
  elif fork_from is not None:
    result["session_start"] = {"kind": "forked", "session_id": fork_from["session_id"]}
  else:
    result["session_start"] = {"kind": "fresh"}
  return result
