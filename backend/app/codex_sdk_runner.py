"""Codex SDK turn runner for Möbius.

Codex's `TurnHandle.steer()` is the product win that motivated this
module. Unlike Claude's serial SDK flow, Codex exposes a live turn
handle that can accept in-band user steering while the current turn is
still running. Möbius can keep its existing queued-message behavior for
Claude while upgrading Codex chats to true mid-turn injection.

Codex reads a steer at once while the model streams, but a request without a
first byte or a direct command call is one step until it returns. When a
person's message would wait for that, the reply is handed over
(`ActiveCodexTurn.notifications`): the provider turn is interrupted, which
leaves its commands running, and the same Möbius turn goes on in a new provider
turn that starts with the message. If the model then ends the reply beside such
a command, it is told once before the reply ends.

This module runs one Codex SDK turn, translates streamed SDK
notifications into Möbius broadcast events, relies on the SDK's
default auto-approval behavior, and stores the live `ActiveCodexTurn`
in the shared runner registry, keyed by `(chat_id, RunnerKind.CODEX_SDK)`,
so Stop and queued-message steering can reach it.

Owner questions have one lifecycle: the provider-neutral Möbius
`owner_input` control records them without ending the turn, a durable card
shows them when the turn ends, and an answer starts exactly one continuation.
Codex's provider-native `request_user_input` tool is deliberately
disabled at tool registration, because it waits inside the current provider
turn and cannot safely share that terminal-card contract. The legacy approval
handler remains installed only as a compatibility guard for a resumed
provider session that already knows the old tool; new turns never
advertise it.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import concurrent.futures as _cf
import enum
import functools
import io
import logging
import tomllib
import shlex
import json
import os
import shutil
import time
import uuid
from collections.abc import AsyncIterator, Awaitable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Literal

from PIL import Image
from pydantic import BaseModel

from app import chat_steering, generated_files, settled, viewed_images
from app.chat_branches import with_resumed_context
from app.codex_sdk_contract import (
  app_server_exit_code,
  app_server_pid,
  control_client,
  install_approval_handler,
)

from app.codex_events import (
  _thinking_event,
  _codex_thinking_segment_id,
  _extract_rate_limit_reset,
  _rate_limit_credits_depleted,
  _model_dump,
  _reasoning_summary_setting,
  _stamp_tool_use_id,
  _stamp_notification_item_id,
  _subagent_lifecycle_event,
  _thread_started_lifecycle_event,
  _record_private_lifecycle,
  CodexHelperRows,
  read_codex_helper_tools,
  _collab_reactivation_events,
  _collab_completion_events,
  _thread_status_lifecycle_event,
  _record_collab_child_links,
  _tool_start_event,
  _tool_completed_events,
  _enum_wire_value,
  _codex_user_error,
  _agent_message_phase,
  _codex_terminal_error,
  _codex_size_failure,
  _observe_skill_reads,
  _file_change_patch_summary,
  _file_change_edit_preview,
)
from app.process_groups import (
  RUN_MARKER_ENV,
  agent_oom_score_adj,
  lower_process_group_priority,
  terminate_agent_processes,
)
from app.providers import CODEX_NATIVE_HELPERS_OFF, get_skill_path
from app.question_bridge import (
  QuestionOverlapError,
  QuestionPersistenceError,
  park_question,
)
from app.runtime_types import RunnerResult, prompt_not_sent_result
from app.usage_metrics import (
  codex_call_input_tokens,
  codex_cost_usd,
  context_usage_event,
  normalize_codex_usage,
)
from app.runner_registry import RunnerKind, registry
from app.memory_observability import (
  cgroup_oom_kill_count,
  process_was_oom_killed,
  record_memory_checkpoint_once,
)

log = logging.getLogger("moebius.chat")

# The SDK implements every async protocol wait with ``asyncio.to_thread``.
# A turn parked on request_user_input can hold that worker for hours; enough
# parked chats therefore exhaust Python's small process-wide default executor
# and prevent a new Codex client from even starting. Give each SDK client a
# small owned pool: one worker may block on notifications while control/close
# retain independent progress, and unrelated application work never queues
# behind parked turns.
_CODEX_CALL_EXECUTOR_WORKERS = 3
_PROCESS_GROUP_CAPTURE_SPIN_SECONDS = 0.1
_PROCESS_GROUP_CAPTURE_POLL_SECONDS = 0.01
# How often a running Codex helper row re-reads its child rollout for the
# owner-facing "currently doing" line. The read is a small tail of one file.
HELPER_PROGRESS_INTERVAL_S = 3.0
MAX_GENERATED_IMAGE_PIXELS = 32_000_000


def _ensure_codex_home(env: dict[str, str], data_dir: str) -> None:
  """Supply the configured-data fallback without overriding provider setup."""
  env.setdefault("CODEX_HOME", str(Path(data_dir) / "cli-auth" / "codex"))


def _generated_png_bytes(result: str) -> tuple[bytes, dict[str, int]]:
  """Decode a native image result, proving it is one bounded, decodable PNG.

  PNG is the provider's format: Codex's image-generation extension saves each
  result as ``.png`` and shows it as ``data:image/png;base64`` (codex-cli
  0.162). Anything else is refused rather than stored under a wrong type.
  Returns the bytes and their pixel size.
  """
  limit = generated_files.MAX_RECORDED_BYTES
  try:
    if len(result) > ((limit + 2) // 3) * 4:
      raise ValueError("generated image exceeds the deliverable size limit")
    content = base64.b64decode(result, validate=True)
    if len(content) > limit:
      raise ValueError("generated image exceeds the deliverable size limit")
    with Image.open(io.BytesIO(content), formats=["PNG"]) as image:
      # Size comes from the header; check it before decoding any pixels. An
      # animated PNG is rejected because load() decodes only its first frame.
      if (
        not 0 < image.width * image.height <= MAX_GENERATED_IMAGE_PIXELS
        or getattr(image, "n_frames", 1) != 1
      ):
        raise ValueError("generated image is not one bounded frame")
      image.verify()  # Chunk checksums and a complete file, without pixels.
    with Image.open(io.BytesIO(content), formats=["PNG"]) as image:
      image.load()
      size = {"width": image.width, "height": image.height}
  except (TypeError, ValueError, OSError, SyntaxError, EOFError, Image.DecompressionBombError) as exc:
    raise ValueError(f"generated image result is not a valid bounded PNG: {exc}") from exc
  return content, size


def _stage_codex_generated_image(
  data_dir: str, chat_id: str, result: str,
) -> tuple[str, dict[str, int]]:
  """Write a proven PNG into the inbox; return its name and pixel size."""
  content, size = _generated_png_bytes(result)
  name = f"generated-image-{uuid.uuid4().hex}.png"
  generated_files.add_inbox_file(data_dir, chat_id, name, content)
  return name, size


class ImageDelivery(enum.Enum):
  """What the tool step can truthfully say once a native image completes."""

  SHOWN = "shown"
  # Staged but not yet published, and an attempt can still succeed: a commit
  # timed out and may yet land, or the chat still has room. The turn-end
  # settlement retries it and rewrites the step with the final outcome.
  PENDING = "pending"
  # Nothing to show and nothing queued: the result is not a usable PNG, or
  # the chat has no room, in which case any staged copy is discarded.
  NOT_ATTACHED = "not_attached"


_IMAGE_DELIVERY_OUTPUT = {
  ImageDelivery.SHOWN: ("Image generated.", 0),
  ImageDelivery.PENDING: (
    "Image generated. Attaching it has not finished yet; Möbius tries again "
    "when this turn ends.",
    0,
  ),
  ImageDelivery.NOT_ATTACHED: (
    "The image was generated, but Möbius could not attach it.",
    1,
  ),
}


async def _image_can_still_attach(sink) -> bool:
  """Whether an unpublished capture has a real chance before the turn ends."""
  return sink.generated_file_commit_unresolved() or await sink.generated_file_capacity() > 0


async def _deliver_codex_generated_image(
  sink, data_dir: str, chat_id: str, result: str,
  *, tool_use_id: str, staged: dict[str, dict[str, object]],
) -> ImageDelivery:
  """Attach a native image through the deliverable inbox.

  Use the typed result bytes, never the provider's saved path inside the
  protected credentials tree. Each staged name is recorded in ``staged`` with
  its tool step and size, so a capture that the turn-end settlement recovers
  still lands beside that step in a correctly sized frame.
  """
  name = None
  published: set[str] = set()
  try:
    # Never stage bytes that cannot become an attachment. A full reading
    # behind a timed-out commit is not final: that commit may free nothing,
    # but it may also be the only thing in the way.
    if not await _image_can_still_attach(sink):
      return ImageDelivery.NOT_ATTACHED
    name, size = await asyncio.to_thread(
      _stage_codex_generated_image, data_dir, chat_id, result,
    )
    staged[name] = {"source_tool_use_id": tool_use_id, **size}
    published = await generated_files.publish_inbox_files(
      sink, data_dir=data_dir, chat_id=chat_id, names=[name],
      known_attributes=staged,
    )
  except (OSError, ValueError):
    log.warning("Codex generated-image capture failed chat_id=%s", chat_id, exc_info=True)
    if name is None:
      return ImageDelivery.NOT_ATTACHED
  if name in published:
    return ImageDelivery.SHOWN
  if await _image_can_still_attach(sink):
    return ImageDelivery.PENDING
  # A full chat cannot take it this turn or the next: never leave it queued.
  await asyncio.to_thread(generated_files.discard_inbox_file, data_dir, chat_id, name)
  staged.pop(name, None)
  return ImageDelivery.NOT_ATTACHED


async def _settle_pending_codex_images(
  sink, data_dir: str, chat_id: str,
  *, staged: dict[str, dict[str, object]], pending_steps: set[str],
) -> None:
  """Give every step that promised a turn-end retry its final outcome.

  Settle timed-out commits, retry only the pending captures, then rewrite
  each such step: shown if its picture is now attached, otherwise discard the
  capture and say it could not be attached. A capture whose commit is still
  unresolved (the writer is unavailable) keeps its pending step; Finalize
  settles that commit.
  """
  pending = {
    name: attributes["source_tool_use_id"] for name, attributes in staged.items()
    if attributes.get("source_tool_use_id") in pending_steps
  }
  if not pending:
    return
  try:
    await sink.settle_uncertain_generated_files()
  except Exception:
    log.warning("generated-image commit settlement failed chat_id=%s", chat_id, exc_info=True)
  try:
    published = await generated_files.publish_inbox_files(
      sink, data_dir=data_dir, chat_id=chat_id, names=list(pending),
      known_attributes=staged,
    )
  except (OSError, ValueError):
    log.warning("generated-image retry failed chat_id=%s", chat_id, exc_info=True)
    published = set()
  unresolved = sink.generated_file_commit_unresolved()
  for name, tool_use_id in pending.items():
    if name in published:
      outcome = ImageDelivery.SHOWN
    elif unresolved:
      continue
    elif await asyncio.to_thread(generated_files.discard_inbox_file, data_dir, chat_id, name):
      outcome = ImageDelivery.NOT_ATTACHED
    else:
      # Only a committed publication consumes the inbox copy.
      outcome = ImageDelivery.SHOWN
    staged.pop(name, None)
    content, exit_code = _IMAGE_DELIVERY_OUTPUT[outcome]
    sink.publish({
      "type": "tool_output", "tool_use_id": tool_use_id, "content": content,
      "output_complete": True, "output_exit_code": exit_code,
    })


def _process_group_capture_delay(elapsed: float) -> float:
  """Yield eagerly during normal startup, then back off a wedged poller."""
  if elapsed < _PROCESS_GROUP_CAPTURE_SPIN_SECONDS:
    return 0
  return _PROCESS_GROUP_CAPTURE_POLL_SECONDS

# Möbius supplies the complete behavioral constitution through the thread's
# base_instructions. These overrides prevent user/project Codex configuration
# from silently adding a second instruction stack. Permission, tool, app, and
# environment blocks remain Codex-owned because they describe the runtime
# surface rather than agent behavior.
_CODEX_PROMPT_CONTROL_OVERRIDES = [
  'instructions=""',
  'developer_instructions=""',
  "project_doc_max_bytes=0",
]


def _codex_config_overrides() -> list[str]:
  """Assemble the Codex ``CodexConfig.config_overrides`` for a turn.

  Prompt-control overrides are unconditional: per-chat ``base_instructions``
  owns behavior, while config files and project instruction documents must not
  grow a provider-specific second constitution.

  Owner questions are deliberately absent here: the Möbius control MCP's
  durable ``owner_input`` is the sole owner-facing question capability.

  Helpers are Möbius's too: agents delegate with ``spawn_agent`` on the
  Möbius control server, whose helpers run on any provider, outlive the turn,
  and share a helper host (see ``helper_hosts``). Codex's own helper tools are
  therefore switched off; ``CODEX_NATIVE_HELPERS_OFF`` names the settings this
  requires.
  """
  overrides = list(_CODEX_PROMPT_CONTROL_OVERRIDES)
  # Disabling only default_mode_request_user_input leaves the native tool
  # registered for Plan mode. Disable its inventory entry in every mode.
  overrides.append("tools.experimental_request_user_input.enabled=false")
  # One provider turn per Möbius admission; never enable a competing loop.
  overrides.append("features.goals=false")
  overrides += CODEX_NATIVE_HELPERS_OFF
  # Codex lists skills by name alone unless this is off (0.179 turned it on).
  # The description is what says when to read a skill, and this list replaces
  # Möbius's own (chat._build_provider_skills_block).
  overrides.append("features.omit_skill_descriptions=false")
  return overrides


def _codex_owner_card_hook_override() -> str:
  """Hold saved-card/question tools at a hook until our turn interrupt is acked.

  PostToolUse's continue:false substitutes tool feedback; it does not end
  Codex's model loop. The synchronous hook instead rendezvous with the
  run-bound card owner before Codex can start its next model request.
  """
  import sys
  script = Path(__file__).resolve().parents[1] / "scripts" / "codex_owner_card_hook.py"
  command = shlex.join([sys.executable, str(script)])
  matcher = "^(Bash|mcp__mobius_control__.*)$"
  return (
    'hooks.PostToolUse=[{matcher=' + json.dumps(matcher)
    + ',hooks=[{type="command",command=' + json.dumps(command)
    + ',timeout=15}]}]'
  )


def _codex_goal_brief_hook_override() -> str:
  """Restore the turn's context in the same turn, right after Codex compacts.

  Codex runs SessionStart hooks matching source "compact" after compaction,
  including automatic compaction mid-turn, and gives their additionalContext
  to the immediate continuation request. The hook adds no model call. It
  carries the Goal brief and, on a top-level turn, the open owner requests
  (app/compaction_context.py). Its spill limit is off so they stay inline,
  as at turn start.
  """
  import sys
  script = Path(__file__).resolve().parents[1] / "scripts" / "codex_goal_brief_hook.py"
  command = shlex.join([sys.executable, str(script)])
  return (
    'hooks.SessionStart=[{matcher="^compact$",hooks=[{type="command",command='
    + json.dumps(command) + ',timeout=15,additionalContextLimit=0}]}]'
  )


def _codex_platform_hook_overrides() -> list[str]:
  """Both owner cards and delegated questions end their producing turn."""
  return [_codex_goal_brief_hook_override(), _codex_owner_card_hook_override()]


async def _codex_platform_hook_thread_config(
  codex, sdk, cwd, config, hook_overrides, *, optional=(),
):
  """Trust only our platform hooks, for this thread, without config writes.

  Codex owns the definition hash. Read it instead of duplicating its hashing
  algorithm, and match each exact invocation-owned definition before granting
  that hash session-scoped trust. Other discovered hooks keep their own trust.
  Codex never runs an untrusted hook, so trust is what installs one for the
  thread. ``hook_overrides`` must be found (owner cards end top-level turns);
  an ``optional`` hook (the compaction restore) that cannot be discovered is
  left untrusted, and the turn runs without in-turn restore.
  """
  try:
    listing = await control_client(codex).request(
      "hooks/list", {"cwds": [cwd]}, response_model=sdk["HooksListResponse"],
    )
  except Exception:
    if hook_overrides:
      raise
    log.warning("Codex hook discovery failed; no in-turn compaction restore",
                exc_info=True)
    return config
  # Newer SDKs wrap each hook variant in HookMetadata.root; older ones
  # expose the command hook directly.
  discovered = [
    getattr(hook, "root", hook)
    for entry in listing.data for hook in entry.hooks
  ]
  state = {}
  required = set(hook_overrides)
  for override in [*hook_overrides, *optional]:
    ((event, groups),) = tomllib.loads(override)["hooks"].items()
    expected = groups[0]
    wire_event = event[0].lower() + event[1:]
    matches = [
      hook for hook in discovered
      if _enum_wire_value(hook.source) == "sessionFlags"
      and _enum_wire_value(hook.handler_type) == "command"
      and _enum_wire_value(hook.event_name) == wire_event
      and hook.command == expected["hooks"][0]["command"]
      and hook.matcher == expected["matcher"]
      and hook.timeout_sec == expected["hooks"][0]["timeout"]
    ]
    if len(matches) != 1:
      if override in required:
        raise RuntimeError(f"Codex did not discover the platform {event} hook.")
      log.warning("Codex did not discover the platform %s hook; skipping it", event)
      continue
    state[matches[0].key] = {"trusted_hash": matches[0].current_hash}
  from copy import deepcopy
  result = deepcopy(config or {})
  # Thread config uses CLI dotted paths; replacing the whole hooks table
  # would erase the definitions installed by the launch flags.
  result["hooks.state"] = state
  return result


def _codex_app_server_launch_args(
  codex_bin: str | None,
  config_overrides: list[str],
) -> list[str] | None:
  """Build an app-server command isolated in its own Unix session.

  The Python SDK starts Codex with a plain ``subprocess.Popen`` and, on
  ``close()``, terminates only that one PID.  Tool commands are descendants of
  the app-server; if a shell exits while one of its children is still running,
  that child is re-parented to PID 1 and survives both the tool result and the
  SDK close.  A memory-hungry survivor can therefore outlive its chat and push
  the whole platform cgroup into OOM.

  ``setsid`` makes the app-server the leader of a private process group/session
  without requiring a change in the upstream SDK.  The terminal cleanup below
  can then signal exactly that group, never uvicorn or another concurrent chat.
  Return ``None`` outside the Linux/container runtime so local SDK resolution
  keeps its existing fallback behavior.
  """
  setsid_bin = shutil.which("setsid")
  if not codex_bin or not setsid_bin:
    return None
  args = [setsid_bin, codex_bin]
  for override in config_overrides:
    args.extend(["--config", override])
  args.extend(["app-server", "--listen", "stdio://"])
  return args


def _codex_process_group_id(
  codex: Any,
  *,
  log_unisolated: bool = True,
) -> int | None:
  """Return the isolated app-server PGID, or ``None`` if not provable.

  The SDK does not expose its child PID publicly.  We already target its sync
  client for the documented approval-handler slot, so keep this second private
  access in one defensive helper.  Refuse a group that is not led by the SDK
  process: on an old/non-``setsid`` launch that group can be uvicorn's own.
  """
  pid = app_server_pid(codex)
  if pid is None:
    return None
  try:
    pgid = os.getpgid(pid)
  except (OSError, ProcessLookupError):
    return None
  if pgid != pid or pgid == os.getpgrp():
    if not log_unisolated:
      return None
    log.error(
      "Codex app-server process group is not isolated pid=%s pgid=%s; "
      "descendant cleanup disabled",
      pid,
      pgid,
    )
    return None
  return pgid


class _CodexCallExecutor:
  """Per-client worker pool for the SDK's blocking sync protocol surface."""

  def __init__(
    self, chat_id: str, workers: int = _CODEX_CALL_EXECUTOR_WORKERS,
  ) -> None:
    self._executor = _cf.ThreadPoolExecutor(
      max_workers=workers,
      thread_name_prefix=f"mobius-codex-{chat_id[:8]}",
    )

  async def call(self, fn, /, *args, **kwargs):
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(
      self._executor,
      functools.partial(fn, *args, **kwargs),
    )

  def close(self) -> None:
    # AsyncCodex.__aexit__ has already closed the transport before this owner
    # is released. ``wait=False`` keeps an unexpected SDK waiter from ever
    # blocking the FastAPI event loop during terminal cleanup.
    self._executor.shutdown(wait=False, cancel_futures=True)


def _install_codex_call_executor(
  codex_context: Any,
  chat_id: str,
  workers: int = _CODEX_CALL_EXECUTOR_WORKERS,
) -> _CodexCallExecutor | None:
  """Route one AsyncCodex client's sync bridge off the default executor.

  Unit-test fakes intentionally omit the private ``_client._call_sync`` seam;
  they have no blocking SDK protocol and need no executor. The production SDK
  is pinned and this is the same wrapper-internal chain already guarded by the
  approval-handler and process-identity contract helpers.
  """
  client = getattr(codex_context, "_client", None)
  if client is None or not callable(getattr(client, "_call_sync", None)):
    return None
  owner = _CodexCallExecutor(chat_id, workers)
  try:
    client._call_sync = owner.call
  except (AttributeError, TypeError):
    owner.close()
    log.warning(
      "Codex SDK async client does not allow an owned call executor; "
      "falling back to its default executor chat_id=%s",
      chat_id,
      exc_info=True,
    )
    return None
  return owner


async def _enter_codex_context_owned(
  codex_context: Any,
) -> tuple[Any, asyncio.CancelledError | None]:
  """Enter AsyncCodex without abandoning its threaded startup on cancel.

  The pinned SDK implements ``AsyncCodexClient.start()`` as a blocking sync
  call offloaded to a worker. Cancelling ``__aenter__`` therefore cancels only
  the awaiter; the owned worker can continue through ``Popen`` and
  publish ``_proc`` after the cancelled runner has already returned. Keep the
  complete enter operation in a runner-owned task, shield it through every
  caller cancellation, and hand the cancellation back to the caller only once
  startup has either completed or failed. That keeps PGID capture alive for
  the entire interval in which the worker can create a process.
  """
  enter_task = asyncio.create_task(codex_context.__aenter__())
  deferred_cancel: asyncio.CancelledError | None = None
  while not enter_task.done():
    try:
      await asyncio.shield(enter_task)
    except asyncio.CancelledError as exc:
      if enter_task.cancelled():
        break
      deferred_cancel = deferred_cancel or exc
    except BaseException:
      # The owned task has reached a terminal failure. Reconcile it below so
      # a caller cancellation already deferred by this loop takes precedence
      # over the later startup error instead of leaking that error as a normal
      # RunnerResult.
      break
  try:
    entered = enter_task.result()
  except asyncio.CancelledError:
    if deferred_cancel is not None:
      raise deferred_cancel
    raise
  except BaseException as exc:
    if deferred_cancel is not None:
      raise deferred_cancel from exc
    raise
  return entered, deferred_cancel


@contextlib.asynccontextmanager
async def _codex_client_scope(
  codex_context, helper_host_key, sdk, config,
  *, oom_kills_before: int | None, observe_exit: Callable[[bool], None],
):
  """Yield ``(client, entry_cancel, helper_host)`` for one turn.

  Without a host key the turn owns a private app-server exactly as before.
  With one it leases the shared helper host for this parent and setup; the
  host outlives the turn and is never closed or signalled here.
  """
  if helper_host_key is None:
    codex, entry_cancel = await _enter_codex_context_owned(codex_context)
    async with _EnteredCodexContext(codex_context, codex) as codex:
      try:
        yield codex, entry_cancel, None
      finally:
        # SDK close can SIGKILL and discard _proc. Observe the original
        # process outcome before cleanup can manufacture different evidence.
        observe_exit(process_was_oom_killed(
          app_server_exit_code(codex), oom_kills_before=oom_kills_before,
        ))
    return
  from app import helper_hosts
  async with helper_hosts.MANAGER.lease(
    helper_host_key,
    lambda: helper_hosts.CodexHelperHost(helper_host_key, sdk=sdk, config=config),
  ) as host:
    try:
      yield host.client, None, host
    finally:
      observe_exit(host.exit_evidence.was_oom_killed(oom_kills_before))


class _EnteredCodexContext:
  """Own exit for an AsyncCodex context whose enter is already owned.

  The pinned SDK delegates close to a blocking worker call (routed through the
  per-client executor above). An ordinary await lets a second caller
  cancellation cancel that awaiter while its worker is still queued or
  running, allowing process-group reap and runner return to overtake the SDK's
  direct-child ``wait()``. Keep the complete exit in a runner-owned task and
  defer every repeated cancellation until it finishes.
  """

  def __init__(self, context: Any, entered: Any) -> None:
    self._context = context
    self._entered = entered

  async def __aenter__(self) -> Any:
    return self._entered

  async def __aexit__(self, exc_type, exc, traceback) -> Any:
    exit_task = asyncio.create_task(
      self._context.__aexit__(exc_type, exc, traceback)
    )
    deferred_cancel: asyncio.CancelledError | None = None
    while not exit_task.done():
      try:
        await asyncio.shield(exit_task)
      except asyncio.CancelledError as cancel_exc:
        if exit_task.cancelled():
          break
        deferred_cancel = deferred_cancel or cancel_exc
      except BaseException:
        # Reconcile the terminal exit failure below. In particular, a caller
        # cancellation that was already unwinding the context must not be
        # replaced by a later SDK-close error.
        break
    try:
      result = exit_task.result()
    except asyncio.CancelledError as exit_cancel:
      caller_cancel = (
        exc if isinstance(exc, asyncio.CancelledError) else deferred_cancel
      )
      if caller_cancel is not None:
        raise caller_cancel from exit_cancel
      raise
    except BaseException as exit_exc:
      caller_cancel = (
        exc if isinstance(exc, asyncio.CancelledError) else deferred_cancel
      )
      if caller_cancel is not None:
        raise caller_cancel from exit_exc
      raise
    if deferred_cancel is not None:
      raise deferred_cancel
    return result


async def _capture_codex_process_group_during_start(
  codex: Any,
  stop: asyncio.Event,
) -> int | None:
  """Capture the isolated PGID while ``AsyncCodex.__aenter__`` initializes.

  ``__aenter__`` starts the subprocess and then performs a separate async SDK
  initialize request. If that request fails, the SDK closes the direct Popen
  and clears ``_proc`` before propagating the error. Polling concurrently from
  before entry captures the group in that window, so the outer runner finally
  can still reap a descendant the SDK direct-PID close left behind.

  During the tiny pre-exec window the child still has uvicorn's group. The
  identity helper therefore runs silently until ``setsid`` makes PID == PGID;
  it never returns or signals the shared group.
  """
  started_at = time.monotonic()
  while not stop.is_set():
    pgid = _codex_process_group_id(codex, log_unisolated=False)
    if pgid is not None:
      return pgid
    # Preserve zero-delay polling during the narrow Popen→initialize window:
    # an initialization failure can clear the only child PID after one loop
    # turn. If startup remains unresolved beyond that normal window, back off
    # so a wedged client cannot spin Uvicorn's event loop at 100% CPU.
    delay = _process_group_capture_delay(
      time.monotonic() - started_at,
    )
    await asyncio.sleep(delay)
  return _codex_process_group_id(codex, log_unisolated=False)


def _terminate_codex_processes(pgid: int | None, run_marker: str | None) -> bool:
  """End one Codex turn's app-server group and every command it started.

  Codex runs each shell command in its own session, outside the app-server's
  group, so the run token those commands inherited is what finds them after an
  abrupt app-server death. See ``process_groups.terminate_agent_processes``.
  """
  return terminate_agent_processes(
    pgid,
    run_marker=run_marker,
    logger=log,
    label="Codex descendant",
  )


class _BridgeError(Exception):
  """Signals the sync AskUserQuestion handler to return an error response
  to Codex rather than continuing with empty or fabricated answers.

  Module-level so test code and any future bridge paths can catch it by
  name without importing from inside a closure.
  """


class _SteerOverlapError(_BridgeError):
  """A user steer won admission before request_user_input registered.

  The Codex SDK has one stdout reader thread. It handles server requests
  synchronously, while ``AsyncTurnHandle.steer`` waits in another worker for
  that same reader to route its response. Parking the reader on a new question
  during steer would therefore deadlock the steer acknowledgement. Rejecting
  the not-yet-published tool call lets the reader route the already-admitted
  user steer; no durable question or owner answer is discarded.
  """


async def _persist_session_id(db, chat_id: str, session_id: str | None) -> None:
  """Best-effort early persistence for provider resume continuity.

  Advances two records from the same sighting: the CURRENT-session pointer on
  the chat row (via the single-writer actor, since it lives on the hot Chat
  row), and the append-only ``chat_session_links`` map (via
  ``record_session_link_async``, which commits on its own short-lived session in
  a worker thread — never the runner's ``db``, which chat.py closes before the
  long run). This funnel runs on BOTH a fresh ``thread_start`` and a
  ``thread_resume``: the caller sets ``thread.id`` from either path before
  invoking it, so the codex thread id is recorded (and re-sighted idempotently
  on resume) with no second call site. The link record is what survives the
  provider switch / session reset that later NULLs ``Chat.session_id``. Mirrors
  ``claude_sdk_runner._persist_session_id``. Out-of-band callers such as the
  nightly Reflection runner pass ``db=None`` because their synthetic chat id
  has no durable Chat row; they must not enter these chat-only write paths.
  """
  if db is None or not chat_id or not session_id:
    return
  try:
    from app.chat_writer import PersistSessionId, await_ack, get_writer
    from app.session_links import record_session_link_async
    ack = get_writer().submit(
      PersistSessionId(chat_id=chat_id, session_id=session_id)
    )
    await await_ack(ack)
    await record_session_link_async("codex", session_id, chat_id)
  except Exception:
    log.warning(
      "Codex session id persistence failed chat_id=%s session_id=%s",
      chat_id,
      session_id,
      exc_info=True,
    )


@dataclass
class _CodexSteerAttempt:
  """One admitted, durably-reserved Codex steering delivery."""

  message: str
  user_msgs: list[dict]
  consume_pending_cids: list[str]
  task: asyncio.Task[None] | None = None
  commit_started: bool = False
  settled: bool = False
  failure_published: bool = False
  # Codex has had time to read it and has not.
  overdue: bool = False


# How long Codex gets to read a person's message by itself. Unless a tool holds
# its current step it does so almost at once.
_STEER_READ_SECONDS = 0.5

# Thread items an interrupt cannot lose. Anything else but a command is work
# that an interrupt would cancel, so a handover waits for it.
_CODEX_PASSIVE_ITEMS = frozenset({
  "agentMessage", "hookPrompt", "plan", "reasoning", "sleep", "userMessage",
})

_CODEX_COMMAND_MOVED = (
  "\n[Moved to the background, so that a new message could be read.]"
)


class _BackgroundTerminals(BaseModel):
  """`thread/backgroundTerminals/list`; the SDK has no type for it."""

  data: list[dict[str, Any]]


async def _live_command_sessions(codex: Any, thread_id: str) -> set[str] | None:
  """The thread's running command sessions, or None when Codex cannot say."""
  try:
    listing = await control_client(codex).request(
      "thread/backgroundTerminals/list", {"threadId": thread_id},
      response_model=_BackgroundTerminals,
    )
  except Exception:
    log.warning("Codex command sessions unavailable thread=%s", thread_id, exc_info=True)
    return None
  return {str(entry.get("processId")) for entry in listing.data}


def _handover_message(
  messages: list[str], sessions: set[str], ended: set[str],
) -> str:
  """What a new provider turn starts with after a handover.

  Codex records the cut call as aborted by the user, so the note says what
  really became of its command: ``sessions`` run on, ``ended`` just finished.
  """
  note = "Möbius paused your last step only so that you could read this now; nobody stopped you."
  if sessions:
    note += (
      f" Your command still runs, as session {', '.join(sorted(sessions))}. Do not "
      "start it again. Read its output with write_stdin (no characters) on that "
      "session, and collect the result you need before you finish: it ends with "
      "this reply."
    )
  if ended:
    note += (
      f" Your command in session {', '.join(sorted(ended))} was not stopped: it "
      "finished meanwhile. Check what it did before running it again."
    )
  if not sessions and not ended:
    note += " Continue where you were."
  return "\n\n".join([*messages, f"[{note}]"])


def _uncollected_message(sessions: set[str]) -> str:
  """What a reply that ends beside a command it was waiting for goes on with."""
  return (
    f"[Möbius: your command still runs, as session {', '.join(sorted(sessions))}, "
    "and stops when this reply ends. If its result matters, wait for it now with "
    "write_stdin (no characters) and report it. Otherwise say briefly that you "
    "are leaving it.]"
  )


class ActiveCodexTurn:
  """Stop + steer handle registered for SDK-backed Codex turns.

  Wraps the live `(thread, turn_handle)` pair so callers can either steer
  (via `.turn`) or interrupt (via `.interrupt()`). The interrupt method
  signals `turn.interrupt()` upstream — which per the SDK is signal-only
  (`v2_all.py:4260-4264` returns an empty `TurnInterruptResponse`) — then
  awaits `_finished`, which the runner resolves once its notification
  loop drains the resulting `TurnCompletedNotification(status=interrupted)`.
  Same shape as Claude's `ActiveClaudeClient`.
  """

  def __init__(
    self,
    thread: Any,
    turn: Any,
    chat_id: str,
    process_group_id: int | None = None,
    sink: Any | None = None,
    run_marker: str | None = None,
    shared_host: bool = False,
    compaction_refresh: Any | None = None,
    model: str | None = None,
  ):
    self.chat_id = chat_id
    self.model = model
    self._compaction_refresh = compaction_refresh
    self.kind = RunnerKind.CODEX_SDK
    self.thread = thread
    self.turn = turn
    self._sink = sink
    self._process_group_id = process_group_id
    # Names this turn's commands, which live outside the app-server's group.
    self._run_marker = run_marker
    # On a shared helper host the process group is the host's: a hard stop
    # interrupts this turn and ends only its own marked commands.
    self._shared_host = shared_host
    # A retained PGID must never be signalled twice: after the first kill the
    # kernel may eventually reuse that number for an unrelated process group.
    self._force_stop_started = False
    # Admission flag shared with request_user_input on the runner loop. Set
    # synchronously before turn.steer's first await so a not-yet-registered
    # question cannot park the SDK reader ahead of the steer acknowledgement.
    self._steer_in_flight = False
    self._steer_attempt: _CodexSteerAttempt | None = None
    self._offers: set[asyncio.Task[None]] = set()
    # Set synchronously before interrupt()'s first await. The SDK reports both
    # user-requested stops and unexpected provider interruption with the same
    # TurnStatus.interrupted value; this local fact is what lets terminal
    # validation distinguish them without treating a deliberate Stop as an
    # error.
    self._interrupt_requested = False
    # Set synchronously by begin_finish_after_owner_card(). A turn-ending
    # receipt (a recorded helper question or a saved key card) ends the turn
    # on our initiative — like Stop, terminal validation must read it as "we
    # did this to ourselves" (a clean TurnStatus.interrupted, not a provider
    # failure) — but it is NOT Stop: it never clears the pending queue or bumps the chat
    # generation, because the chat is meant to resume from the answer.
    self._owner_card_requested = False
    self._owner_card_interrupt_task: asyncio.Task[None] | None = None
    # What this provider turn is running, and the messages it has not read.
    self._commands: dict[str, str | None] = {}
    self._other_work: set[str] = set()
    self._unread: list[_CodexSteerAttempt] = []
    # Command sessions a handover left running, until the reply first ends.
    # Codex reports their own end only to the provider turn that started them.
    self._moved_sessions: set[str] = set()
    self._handover: asyncio.Task[None] | None = None
    # Closed between provider turns: a message sent then belongs to the next.
    self._turn_open = asyncio.Event()
    self._turn_open.set()
    self._finished: asyncio.Future[None] = (
      asyncio.get_running_loop().create_future()
    )

  @property
  def steer_in_flight(self) -> bool:
    return self._steer_in_flight

  @property
  def is_steerable(self) -> bool:
    """Whether this registered handle exposes a live Codex turn."""
    return (
      self.turn is not None
      and not self._finished.done()
      and not self._interrupt_requested
      and not self._owner_card_requested
    )

  @property
  def interrupt_requested(self) -> bool:
    return self._interrupt_requested

  async def context_after_compaction(self, thread_id: str) -> str:
    """The fresh restorable context for this thread's post-compaction hook.

    Codex runs the hook only after it compacts, so the call is itself the
    compaction signal: mark the need and take it, once per compaction. If the
    hook fails, the next turn's context, read_goal and owner_input list
    cover it.
    """
    if (
      str(getattr(self.thread, "id", "")) != thread_id
      or self._finished.done()
      or self._interrupt_requested
    ):
      raise LookupError("This Codex turn does not own that thread or is ending.")
    if self._compaction_refresh is None:
      return ""
    self._compaction_refresh.mark_compacted()
    return await self._compaction_refresh.take()

  @property
  def owner_card_requested(self) -> bool:
    """Whether a turn-ending receipt ended this turn on our side."""
    return self._owner_card_requested

  def begin_finish_after_owner_card(self) -> Awaitable[None] | None:
    """End the turn after a turn-ending receipt (a recorded helper question
    or a saved key card) is delivered.

    The event sink calls this only after Codex emits the completed receipt
    tool result. Interrupt the live turn now to stop further generation. Events
    already emitted while that interrupt takes effect still drain through the
    sink and remain visible and durable.
    Distinct from Stop: it marks only `_owner_card_requested`
    (folded into `stop_requested()` so terminal validation treats the resulting
    TurnStatus.interrupted as a clean, error-free completion) and never runs
    Stop's queue-clear / generation-bump, so the recorded answer resumes the
    chat normally. Claim ownership synchronously before returning the interrupt
    awaitable: a terminal already queued behind the tool result must classify
    this as our clean end even before the event loop runs that awaitable.
    """
    if (
      self._finished.done()
      or self._interrupt_requested
      or self._owner_card_requested
      or self.turn is None
    ):
      return None
    self._owner_card_requested = True
    self._owner_card_interrupt_task = asyncio.create_task(self._interrupt_after_owner_card())
    return self.wait_for_owner_card_end()

  async def wait_for_owner_card_end(self) -> None:
    """A post-tool hook also joins an interrupt the receipt already started."""
    if self._owner_card_interrupt_task is not None:
      await asyncio.shield(self._owner_card_interrupt_task)

  async def _interrupt_after_owner_card(self) -> None:
    try:
      await self.turn.interrupt()
    except Exception as exc:
      log.warning("codex owner-card interrupt raised: %s", exc)
      raise

  async def interrupt(self) -> None:
    """Signals the live turn and waits for runner-side drain.

    The `_finished` wait has no bound of its own: ``stop(timeout)`` is the
    only budget, so a wedged runner makes ``stop`` time out and report the
    turn as not stopped.
    """
    self._interrupt_requested = True
    self._reject_pending_steer()
    try:
      await self.turn.interrupt()
    except Exception as exc:
      log.warning("codex interrupt() raised: %s", exc)
    await asyncio.shield(self._finished)

  async def clear_goal(self) -> None:
    """Stop this attempt; the platform writer owns Goal dismissal."""
    self._interrupt_requested = True
    self._reject_pending_steer()
    await self.turn.interrupt()
    await asyncio.wait_for(asyncio.shield(self._finished), timeout=5.0)

  async def stop(self, timeout: float = 2.0) -> bool:
    """Interrupts the active turn and waits up to `timeout` seconds."""
    try:
      await asyncio.wait_for(self.interrupt(), timeout=timeout)
      return True
    except asyncio.CancelledError:
      raise
    except asyncio.TimeoutError:
      log.warning(
        "Codex SDK stop timed out chat_id=%s", self.chat_id,
      )
      return False
    except Exception:
      log.exception(
        "Codex SDK stop failed chat_id=%s", self.chat_id,
      )
      return False

  async def force_stop(self, timeout: float = 5.0) -> bool:
    """One-shot hard stop for this turn's verified private process group."""
    self._reject_pending_steer()
    if not self._force_stop_started:
      if self._process_group_id is None and not self._run_marker:
        return False
      self._force_stop_started = True
      if self._shared_host:
        # Möbius ends this turn deliberately; a clean stop, not a failure.
        self._interrupt_requested = True
        with contextlib.suppress(Exception):
          await asyncio.wait_for(self.turn.interrupt(), timeout=2.0)
      await asyncio.to_thread(
        _terminate_codex_processes, self._process_group_id, self._run_marker,
      )
    try:
      await asyncio.wait_for(
        asyncio.shield(self._finished), timeout=max(0.0, timeout),
      )
      return True
    except asyncio.CancelledError:
      raise
    except asyncio.TimeoutError:
      log.warning(
        "Codex SDK hard stop did not finish chat_id=%s", self.chat_id,
      )
      return False

  def mark_finished(self) -> None:
    """Resolves the stop waiter once the runner is fully drained."""
    self._reject_pending_steer()
    if not self._finished.done():
      self._finished.set_result(None)

  def _steer_broadcast(self):
    raw_bc = getattr(self._sink, "bc", None)
    if raw_bc is not None and callable(getattr(raw_bc, "publish", None)):
      return raw_bc
    from app.broadcast import get_broadcast
    return get_broadcast(self.chat_id)

  def _reject_pending_steer(
    self,
    attempt: _CodexSteerAttempt | None = None,
    *,
    after_commit_failure: bool = False,
  ) -> None:
    """Release one uncommitted steer back to the durable pending queue."""
    attempt = attempt or self._steer_attempt
    if attempt is None or attempt.settled:
      return
    # Once the transcript cut has begun under the queue lock, it owns the row:
    # Stop waits behind that lock and must observe the consumed queue rather
    # than simultaneously restoring/resending the same cid.
    if attempt.commit_started and not after_commit_failure:
      return
    attempt.settled = True
    if attempt.failure_published:
      return
    attempt.failure_published = True
    raw_bc = self._steer_broadcast()
    if raw_bc is None:
      return
    from app.chat_event_sink import steer_delivery_failed_event
    raw_bc.publish(
      steer_delivery_failed_event(attempt.consume_pending_cids)
    )

  async def _commit_steer_cut(
    self, attempt: _CodexSteerAttempt,
  ) -> None:
    """Persist + publish the accepted cut through the turn's owning sink."""
    from app.chat_event_sink import commit_steer_cut
    await commit_steer_cut(
      self.chat_id,
      attempt.user_msgs,
      attempt.consume_pending_cids,
      sink=self._sink,
    )

  async def notifications(
    self,
    start_turn: Callable[[str, Any], Awaitable[Any]],
    live_sessions: Callable[[], Awaitable[set[str] | None]],
  ) -> AsyncIterator[Any]:
    """This reply's notifications, across every provider turn it takes.

    `start_turn(message, ended_turn)` starts the provider turn that continues
    the reply; the ending of the one before it is not reported.
    """
    while True:
      async for notification in self.turn.stream():
        self._observe(notification)
        if (
          getattr(notification, "method", None) == "turn/completed"
          and await self._continue_reply(
            notification.payload.turn, start_turn, live_sessions,
          )
        ):
          break
        yield notification
      else:
        return

  def _observe(self, notification: Any) -> None:
    method = getattr(notification, "method", None)
    if method not in ("item/started", "item/completed"):
      return
    item = notification.payload.item
    item = getattr(item, "root", item)
    item_id, kind = getattr(item, "id", None), getattr(item, "type", None)
    if method == "item/completed":
      self._commands.pop(item_id, None)
      self._other_work.discard(item_id)
    elif kind == "userMessage":
      text = "".join(
        getattr(getattr(part, "root", part), "text", None) or ""
        for part in item.content
      )
      read = next((a for a in self._unread if a.message == text), None)
      if read is not None:
        self._unread.remove(read)
    elif kind == "commandExecution":
      self._commands[item_id] = getattr(item, "process_id", None)
    elif kind not in _CODEX_PASSIVE_ITEMS:
      self._other_work.add(item_id)
    self._hand_over_if_due()

  def _message_overdue(self, attempt: _CodexSteerAttempt) -> None:
    attempt.overdue = True
    self._hand_over_if_due()

  def _hand_over_if_due(self) -> None:
    """Interrupt for an unread message once that stops no work."""
    if (
      self._turn_open.is_set()
      and self.is_steerable
      # One still being accepted would be both resent and put back in the queue.
      and not self._steer_in_flight
      and not self._other_work
      # Only a command with its own session outlives an interrupt.
      and all(self._commands.values())
      and any(attempt.overdue for attempt in self._unread)
    ):
      self._turn_open.clear()
      self._handover = asyncio.create_task(self._interrupt_for_message())

  async def _interrupt_for_message(self) -> None:
    try:
      await self.turn.interrupt()
    except Exception as exc:
      # The turn ended first (it read the message), or Codex keeps the message
      # and reads it at its next step.
      log.info("Codex handover not needed chat_id=%s: %s", self.chat_id, exc)
      if self._handover is asyncio.current_task():
        self._handover = None
        for attempt in self._unread:
          attempt.overdue = False
        self._turn_open.set()

  async def _continue_reply(self, ended_turn: Any, start_turn, live_sessions) -> bool:
    """Go on in a new provider turn after a handover, or once when the reply
    ends beside a command it had been waiting for."""
    status = _enum_wire_value(getattr(ended_turn, "status", None))
    handed_over = self._handover is not None and status == "interrupted"
    self._handover = None
    self._turn_open.clear()
    try:
      if not self.is_steerable or not (
        handed_over or (status == "completed" and self._moved_sessions)
      ):
        return False
      held = {pid for pid in self._commands.values() if pid}
      moved = self._moved_sessions | held
      live = await live_sessions() if moved else set()
      moved = moved if live is None else moved & live
      if handed_over:
        # The new turn cannot report how these end, so their steps close here.
        for item_id in self._commands:
          self._sink.publish({
            "type": "tool_output", "content": _CODEX_COMMAND_MOVED,
            "output_delta": True, "tool_use_id": item_id,
          })
          self._sink.publish({"type": "tool_end", "tool_use_id": item_id})
        self._commands.clear()
        self._moved_sessions = moved
        # An interrupted turn drops every message it had not read.
        message = _handover_message(
          [a.message for a in self._unread], moved, held - moved,
        )
      else:
        self._moved_sessions = set()
        if not moved:
          return False
        message = _uncollected_message(moved)
      if not self.is_steerable:
        # Stop arrived meanwhile; its messages stay the ended turn's to settle.
        return False
      self.turn = await start_turn(message, ended_turn)
      self._unread.clear()
      self._other_work.clear()
    finally:
      self._turn_open.set()
    if not self.is_steerable:
      # Stop arrived while the new turn was starting and missed it.
      try:
        await self.turn.interrupt()
      except Exception as exc:
        log.warning("codex interrupt() after a handover raised: %s", exc)
    return True

  async def _deliver_steer(
    self, attempt: _CodexSteerAttempt,
  ) -> None:
    """Settle provider delivery away from the HTTP request and queue lock."""
    try:
      await self._turn_open.wait()
      self._unread.append(attempt)
      await self.turn.steer(attempt.message)
      if (
        attempt.settled
        or self._finished.done()
        or self._interrupt_requested
        or registry.get_handle(self.chat_id, RunnerKind.CODEX_SDK) is not self
      ):
        self._reject_pending_steer(attempt)
        return

      # Only the short durable cut takes the queue lock. Provider I/O above can
      # wait forever without blocking Send or Stop. Recheck after acquisition:
      # Stop bumps/clears first when it wins, while a cut that wins consumes the
      # cid before Stop decides which queued rows to resend.
      from app import chat_queue
      async with chat_queue.get_lock(self.chat_id):
        if (
          attempt.settled
          or self._finished.done()
          or self._interrupt_requested
          or registry.get_handle(
            self.chat_id, RunnerKind.CODEX_SDK,
          ) is not self
        ):
          self._reject_pending_steer(attempt)
          return
        attempt.commit_started = True
        try:
          await self._commit_steer_cut(attempt)
        except Exception:
          log.exception(
            "Codex steer cut failed chat_id=%s; row remains queued",
            self.chat_id,
          )
          self._reject_pending_steer(
            attempt, after_commit_failure=True,
          )
          return
        attempt.settled = True
      if chat_steering.from_person(attempt.user_msgs):
        asyncio.get_running_loop().call_later(
          _STEER_READ_SECONDS, self._message_overdue, attempt,
        )
    except asyncio.CancelledError:
      self._reject_pending_steer(attempt)
      raise
    except (AttributeError, TypeError):
      self._reject_pending_steer(attempt)
    except Exception as exc:
      if _is_closed_turn_error(exc):
        log.info(
          "Codex steer reached a closed turn chat_id=%s", self.chat_id,
        )
      else:
        log.warning(
          "Codex steer delivery failed chat_id=%s: %s",
          self.chat_id, exc,
        )
      self._reject_pending_steer(attempt)
    finally:
      if attempt.failure_published and attempt in self._unread:
        self._unread.remove(attempt)
      if self._steer_attempt is attempt:
        self._steer_attempt = None
        self._steer_in_flight = False
      self._hand_over_if_due()
      if attempt.settled and not attempt.failure_published:
        # Codex takes one at a time: an answer given meanwhile waits its turn.
        self.offer_waiting_answers()

  def offer_waiting_answers(self) -> None:
    offer = asyncio.create_task(chat_steering.offer_waiting_answers(self.chat_id))
    self._offers.add(offer)
    offer.add_done_callback(self._offers.discard)

  async def finish_steer_before_turn_end(self) -> None:
    """Settle a committing cut or reject a still-provider-pending attempt."""
    attempt = self._steer_attempt
    if attempt is None or attempt.settled:
      return
    if not attempt.commit_started:
      self._reject_pending_steer(attempt)
      # The provider control RPC may be the very thing that wedged. Once the
      # owning turn is ending there is no future acknowledgement worth
      # retaining, so release its task too; otherwise each recovered turn could
      # leave one permanently suspended task behind.
      if attempt.task is not None and not attempt.task.done():
        attempt.task.cancel()
      return
    if attempt.task is not None:
      await asyncio.shield(attempt.task)

  async def steer(
    self,
    message: str,
    user_msgs: list[dict] | None = None,
    consume_pending_cids: list[str] | None = None,
  ) -> bool:
    """Admit a durable steer and settle its provider RPC in the background."""
    if not self.is_steerable:
      return False
    rows = [dict(row) for row in list(user_msgs or [])]
    consume = list(consume_pending_cids or [])
    if not rows or not consume:
      # A provider delivery without its durable queue identity cannot be
      # settled exactly once after this request returns.
      return False

    current = self._steer_attempt
    if current is not None and not current.settled:
      # Ambiguous HTTP retries may re-admit the same cids. The first attempt
      # already owns them; report accepted without delivering twice.
      if set(consume).issubset(set(current.consume_pending_cids)):
        return True
      return False

    attempt = _CodexSteerAttempt(
      message=message,
      user_msgs=rows,
      consume_pending_cids=consume,
    )
    self._steer_attempt = attempt
    self._steer_in_flight = True
    attempt.task = asyncio.create_task(self._deliver_steer(attempt))
    # Let the owned task enter the provider call before acknowledging
    # admission. This is one event-loop turn, not a provider wait: a wedged RPC
    # remains detached while immediate failures can publish their queue
    # restoration promptly.
    await asyncio.sleep(0)
    return True


_CODEX_MISSING_SESSION_PREFIXES = ("thread not found:", "no rollout found")


def _codex_session_missing(exc: BaseException) -> bool:
  """True when Codex rejected a thread id because it no longer exists."""
  message = str(getattr(exc, "message", exc))
  return message.startswith(_CODEX_MISSING_SESSION_PREFIXES)


async def _codex_thread_goal(client: Any, sdk: dict[str, Any], thread_id: str):
  """Read a persisted goal before thread/resume can auto-start it."""
  response = await client.request(
    "thread/goal/get",
    {"threadId": thread_id},
    response_model=sdk["ThreadGoalGetResponse"],
  )
  return response.goal


async def _fork_codex_thread(codex, sdk, fork_from: dict, thread_options: dict):
  """A new thread holding ``fork_from["session_id"]`` through its turn ``fork_from["at"]``.

  The SDK's ``thread_fork`` cannot name a last turn yet, so this sends the
  app-server request itself, as backend/scripts/fork_session.py does, with the
  wire forms of the same ``thread_options`` a new thread starts with. The
  SDK's own option-to-wire mapping (``_approval_mode``, ``_sandbox``) is
  private, so the few modes an owner thread uses are spelled out here; an
  option without a wire form raises, and the caller starts fresh instead.
  Personality is inherited from the source thread; a native goal the source
  thread saved is the source's, so it is cleared before any turn can start it,
  as the resume path clears a retired one.
  """
  from openai_codex import AsyncThread

  client = control_client(codex)

  approval = {
    sdk["ApprovalMode"].auto_review: {"approvalPolicy": "on-request", "approvalsReviewer": "auto_review"},
    sdk["ApprovalMode"].deny_all: {"approvalPolicy": "never"},
  }[thread_options["approval_mode"]]
  sandbox = {sdk["Sandbox"].full_access: "danger-full-access"}[thread_options["sandbox"]]
  params = {
    "lastTurnId": fork_from["at"],
    # Only the fork's id is used; skip returning its copied history.
    "excludeTurns": True,
    **approval,
    "sandbox": sandbox,
    "baseInstructions": thread_options.get("base_instructions"),
    "developerInstructions": thread_options.get("developer_instructions"),
    "config": thread_options.get("config"),
    "cwd": thread_options.get("cwd"),
    "model": thread_options.get("model"),
  }
  forked = await client.thread_fork(
    fork_from["session_id"], {k: v for k, v in params.items() if v is not None},
  )
  if await _codex_thread_goal(client, sdk, forked.thread.id) is not None:
    await client.thread_goal_clear(forked.thread.id)
  return AsyncThread(codex, forked.thread.id)


def _sdk_imports() -> dict[str, Any]:
  """Imports the SDK lazily so this module stays importable without it.

  The current upstream git refs are packaging-broken, so Möbius keeps
  the import inside the runtime path for now. Docker import verification
  can still succeed while dispatch wiring catches up to a real install.

  We intentionally import notification and item types from
  `openai_codex.generated.v2_all`, which is a private/generated path.
  The upstream stable surface does not yet expose these typed classes
  publicly. This is brittle: an SDK bump can rename or move them
  freely, so the contract suite imports these symbols at test time and
  catches breakage before an SDK update reaches the runner.
  """
  from openai_codex import ApprovalMode, AsyncCodex, Sandbox
  from openai_codex.client import CodexConfig
  from openai_codex.errors import (
    CodexRpcError,
    InvalidRequestError,
    TransportClosedError,
  )
  from openai_codex.types import Personality, ReasoningEffort, ReasoningSummary
  from openai_codex.generated.v2_all import (
    AgentMessageDeltaNotification,
    AgentMessageThreadItem,
    CommandExecutionOutputDeltaNotification,
    CommandExecutionThreadItem,
    CollabAgentToolCallThreadItem,
    ContextCompactedNotification,
    ContextCompactionThreadItem,
    DynamicToolCallThreadItem,
    ErrorNotification,
    FileChangePatchUpdatedNotification,
    FileChangeThreadItem,
    ImageGenerationThreadItem,
    ImageViewThreadItem,
    HooksListResponse,
    ItemCompletedNotification,
    ItemGuardianApprovalReviewCompletedNotification,
    ItemGuardianApprovalReviewStartedNotification,
    ItemStartedNotification,
    MessagePhase,
    McpToolCallThreadItem,
    AccountRateLimitsUpdatedNotification,
    ReasoningSummaryTextDeltaNotification,
    ReasoningTextDeltaNotification,
    SubAgentActivityThreadItem,
    ThreadStartedNotification,
    ThreadStatusChangedNotification,
    ThreadTokenUsageUpdatedNotification,
    ThreadGoalGetResponse,
    ThreadGoalStatus,
    TurnCompletedNotification,
    TurnStatus,
    WebSearchThreadItem,
  )
  # The pinned SDK includes the complete collab, sub-agent, status, and
  # rate-limit surface above. Import it as one contract: accepting
  # an older partial SDK here would only defer an image mismatch into missing
  # lifecycle events at runtime. test_codex_sdk_contract locks the symbols and
  # fields that this runner consumes.

  return {
    "CollabAgentToolCallThreadItem": CollabAgentToolCallThreadItem,
    "SubAgentActivityThreadItem": SubAgentActivityThreadItem,
    "ThreadStartedNotification": ThreadStartedNotification,
    "ThreadStatusChangedNotification": ThreadStatusChangedNotification,
    "AccountRateLimitsUpdatedNotification": (
      AccountRateLimitsUpdatedNotification
    ),
    "AgentMessageDeltaNotification": AgentMessageDeltaNotification,
    "AgentMessageThreadItem": AgentMessageThreadItem,
    "HooksListResponse": HooksListResponse,
    "ApprovalMode": ApprovalMode,
    "AsyncCodex": AsyncCodex,
    "CodexConfig": CodexConfig,
    "CodexRpcError": CodexRpcError,
    "InvalidRequestError": InvalidRequestError,
    "CommandExecutionOutputDeltaNotification": (
      CommandExecutionOutputDeltaNotification
    ),
    "CommandExecutionThreadItem": CommandExecutionThreadItem,
    "ContextCompactedNotification": ContextCompactedNotification,
    "ContextCompactionThreadItem": ContextCompactionThreadItem,
    "DynamicToolCallThreadItem": DynamicToolCallThreadItem,
    "ErrorNotification": ErrorNotification,
    "FileChangePatchUpdatedNotification": FileChangePatchUpdatedNotification,
    "FileChangeThreadItem": FileChangeThreadItem,
    "ImageGenerationThreadItem": ImageGenerationThreadItem,
    "ImageViewThreadItem": ImageViewThreadItem,
    "Personality": Personality,
    "ReasoningEffort": ReasoningEffort,
    "ReasoningSummary": ReasoningSummary,
    "Sandbox": Sandbox,
    "ItemCompletedNotification": ItemCompletedNotification,
    "ItemGuardianApprovalReviewCompletedNotification": (
      ItemGuardianApprovalReviewCompletedNotification
    ),
    "ItemGuardianApprovalReviewStartedNotification": (
      ItemGuardianApprovalReviewStartedNotification
    ),
    "ItemStartedNotification": ItemStartedNotification,
    "MessagePhase": MessagePhase,
    "McpToolCallThreadItem": McpToolCallThreadItem,
    "ReasoningSummaryTextDeltaNotification": (
      ReasoningSummaryTextDeltaNotification
    ),
    "ReasoningTextDeltaNotification": ReasoningTextDeltaNotification,
    "ThreadTokenUsageUpdatedNotification": (
      ThreadTokenUsageUpdatedNotification
    ),
    "ThreadGoalGetResponse": ThreadGoalGetResponse,
    "ThreadGoalStatus": ThreadGoalStatus,
    "TransportClosedError": TransportClosedError,
    "TurnCompletedNotification": TurnCompletedNotification,
    "TurnStatus": TurnStatus,
    "WebSearchThreadItem": WebSearchThreadItem,
  }


# Owner-facing wording for an unexpected session death. The exception's
# stderr_tail (Rust logs, apply_patch diagnostics, sandbox warnings) is
# developer forensics, not owner content — it is preserved in the server log,
# never leaked into the transcript as an uncopyable wall of internals.
_TRANSPORT_DEATH_MESSAGE = (
  "The agent’s session ended unexpectedly and this turn stopped. Your work so "
  "far is saved — send a message to continue where it left off."
)


def _is_transport_death(exc: BaseException) -> bool:
  """Returns True when the app-server connection itself died.

  Strictly the transport: the SDK's own TransportClosedError, or an RPC
  error the app-server raised about a closed/dead channel. Deliberately
  excludes plain RuntimeErrors, because the runner reraises every
  non-retryable provider ErrorNotification as `RuntimeError(message)` —
  an MCP server "is not running" is a provider fault to report, not a
  dead pipe.

  The transport class comes from `_sdk_imports()` and is matched with
  isinstance, not by class name: this predicate decides whether an error
  reaches the owner at all, so it must be bound to the real symbol (and
  must match its subclasses) rather than to anything that happens to
  share a name.
  """
  sdk: dict[str, Any] | None = None
  try:
    sdk = _sdk_imports()
  except ImportError:
    # ImportError, not ModuleNotFoundError: an SDK that renames or drops
    # TransportClosedError fails the `from ... import` the same way a missing
    # package does, and this predicate runs INSIDE the turn's except handler —
    # raising here would mask the very exception it was asked to classify.
    sdk = None
  if sdk is None:
    # Without the SDK no turn can have started, so no transport of ours can
    # have died. Matching on a class name alone would be worse than useless
    # here: it would let any look-alike be mistaken for the real thing.
    return False
  if isinstance(exc, sdk["TransportClosedError"]):
    return True
  # InvalidParamsError is a subclass of CodexRpcError, so matching the base
  # class alone already covers it.
  if isinstance(exc, sdk["CodexRpcError"]):
    text = str(exc).lower()
    return "closed" in text or "not running" in text or "broken pipe" in text
  return False


def _is_closed_turn_error(exc: BaseException) -> bool:
  """Returns True when the live turn handle is already closed/dead.

  Wider than `_is_transport_death`: a steer against a finished turn also
  surfaces as a plain RuntimeError, and there the cost of a false positive
  is only a refused steer.
  """
  if _is_transport_death(exc):
    return True
  if isinstance(exc, RuntimeError):
    text = str(exc).lower()
    return "closed" in text or "not running" in text or "broken pipe" in text
  return False


# JSON-RPC method the Codex app-server sends when the model invokes the
# `request_user_input` tool. Confirmed via probe3.py (the abbreviated
# `tool/requestUserInput` string in the upstream README is incomplete —
# the wire prepends `item/`). If a future SDK bump renames this, the
# AskUserQuestion bridge will silently regress (model's question will
# fall through to the default approval handler, which returns `{}` and
# the turn will likely fail). Lock this in with a contract test against
# the installed SDK's surface.
_REQUEST_USER_INPUT_METHOD = "item/tool/requestUserInput"


def _install_request_user_input_handler(
  codex: Any,
  *,
  loop: asyncio.AbstractEventLoop,
  chat_id: str,
  bc: Any,
  pending_questions: dict,
  db: Any,
) -> None:
  """Wires Möbius's question-bridge into `codex._client._sync._approval_handler`.

  As of openai-codex 0.142.5, `CodexClient.approval_handler` is a
  documented constructor argument on the sync client. Neither
  `AsyncCodex` nor `AsyncCodexClient` accept it in their
  constructors, so we still set the attribute on the underlying sync
  client after construction, targeting the same callable slot the
  public constructor argument populates. See the module docstring for
  the full reasoning on why we don't drop `AsyncCodex` and construct
  `CodexClient` directly.

  The handler runs on the SDK's sync worker thread, so anything that
  touches asyncio state (the future, the broadcast, the DB session)
  must be marshaled onto the runner's loop via
  `asyncio.run_coroutine_threadsafe`.

  For non-`request_user_input` approval methods, defers to the SDK's
  default handler (auto-accept commandExecution / fileChange), which
  preserves the trust-the-agent posture documented in CLAUDE.md.
  """
  async def park_codex_question(questions_payload: list[dict]) -> dict:
    """Run provider-specific admission around the shared question park."""
    # Admission is atomic on the runner loop: steer_into_active_turn marks the
    # ActiveCodexTurn before its first await, and this coroutine also runs on
    # that loop. If the user steer won, fail this not-yet-persisted tool call
    # instead of parking the SDK's sole reader thread before it can route the
    # steer response. A question that registered first is protected by the
    # route's questions.is_waiting gate and remains answerable.
    active = registry.get_handle(chat_id, RunnerKind.CODEX_SDK)
    if isinstance(active, ActiveCodexTurn) and active.steer_in_flight:
      raise _SteerOverlapError(
        "Question superseded by steering input; continue with the new input."
      )

    try:
      return await park_question(
        chat_id=chat_id,
        questions=questions_payload,
        bc=bc,
        pending_questions=pending_questions,
      )
    except QuestionPersistenceError as exc:
      log.error(
        "AskUserQuestion save-before-broadcast failed chat_id=%s: %s",
        chat_id, exc,
      )
      raise _BridgeError("could not save the question") from exc
    except (asyncio.CancelledError, _cf.CancelledError) as exc:
      raise _BridgeError("cancelled") from exc

  def handler(method: str, params: dict | None) -> dict:
    if method != _REQUEST_USER_INPUT_METHOD:
      # Replicate the SDK's default auto-accept for the two known
      # approval methods (mirrors CodexClient._default_approval_handler
      # in openai_codex.client). We inline rather than delegate so the
      # bridge stays decoupled from the SDK's internal layout — a
      # future SDK rename won't break this fallback.
      if method == "item/commandExecution/requestApproval":
        return {"decision": "accept"}
      if method == "item/fileChange/requestApproval":
        return {"decision": "accept"}
      return {}

    # Strict payload validation: a malformed requestUserInput payload
    # (missing `questions` key, wrong type, items lacking `id`/`text`)
    # used to silently return empty answers. Silent acceptance hides a
    # real SDK shape change behind a model that keeps fabricating
    # answers. Surface it as a tool-call error so Codex aborts instead.
    if not isinstance(params, dict):
      err = (
        "invalid requestUserInput payload: expected object params, "
        f"got {type(params).__name__}"
      )
      log.error("Codex bridge: %s chat_id=%s", err, chat_id)
      return {"error": {"message": err}}
    if "questions" not in params:
      err = "invalid requestUserInput payload: missing 'questions' key"
      log.error("Codex bridge: %s chat_id=%s", err, chat_id)
      return {"error": {"message": err}}
    questions = params.get("questions")
    if not isinstance(questions, list):
      err = (
        "invalid requestUserInput payload: 'questions' must be a list, "
        f"got {type(questions).__name__}"
      )
      log.error("Codex bridge: %s chat_id=%s", err, chat_id)
      return {"error": {"message": err}}
    if not questions:
      # Empty list (vs missing key): accept and proceed.
      return {"answers": {}}
    for idx, q in enumerate(questions):
      if not isinstance(q, dict):
        err = (
          f"invalid requestUserInput payload: questions[{idx}] not an "
          f"object, got {type(q).__name__}"
        )
        log.error("Codex bridge: %s chat_id=%s", err, chat_id)
        return {"error": {"message": err}}
      if not q.get("id"):
        err = (
          f"invalid requestUserInput payload: questions[{idx}] missing "
          f"'id'"
        )
        log.error("Codex bridge: %s chat_id=%s", err, chat_id)
        return {"error": {"message": err}}
      # The wire field for the question text varies (`question` on the
      # public schema, `text` in some upstream samples); accept either.
      if not (q.get("question") or q.get("text") or q.get("header")):
        err = (
          f"invalid requestUserInput payload: questions[{idx}] missing "
          f"'question'/'text'/'header'"
        )
        log.error("Codex bridge: %s chat_id=%s", err, chat_id)
        return {"error": {"message": err}}

    # Bridge from sync (this thread) to async (runner loop). It deliberately
    # has no user-answer timeout: an AskUserQuestion is a human pause point, and
    # only an answer, Stop/cancel, or a real bridge failure should resolve it.
    # On failures, translate to a JSON-RPC-shaped error so Codex actually fails
    # the tool call instead of continuing with empty answers (B2, B5).
    try:
      fut = asyncio.run_coroutine_threadsafe(
        park_codex_question(questions), loop,
      )
    except RuntimeError as exc:
      # Loop closed between handler install and invocation.
      log.error(
        "Codex bridge: asyncio loop unavailable for chat_id=%s: %s",
        chat_id, exc,
      )
      return {"error": {"message": "Möbius bridge unavailable."}}

    try:
      text_keyed = fut.result()
    except _SteerOverlapError as exc:
      log.info(
        "Codex bridge: question lost steer admission race chat_id=%s", chat_id,
      )
      return {"error": {"message": str(exc)}}
    except QuestionOverlapError as exc:
      log.warning(
        "Codex bridge: overlap rejected chat_id=%s: %s", chat_id, exc,
      )
      return {"error": {"message": str(exc)}}
    except (asyncio.CancelledError, _cf.CancelledError):
      log.info("Codex bridge: cancelled chat_id=%s", chat_id)
      return {"error": {"message": "Interrupted by Stop."}}
    except Exception as exc:
      log.exception(
        "Codex request_user_input bridge failed chat_id=%s: %s",
        chat_id, exc,
      )
      return {"error": {"message": str(exc)}}

    # B3: walk questions by INDEX and map by id, falling back to text
    # match. The previous text-only map silently collided when two
    # questions shared text or when q.question was empty. Möbius's UI
    # currently POSTs `{question_text: label}`; we look up by both
    # the canonical text (`question` field) and the header so the
    # bridge survives UI changes that prefer one or the other.
    answers_by_qid: dict[str, dict] = {}
    for q in questions:
      qid = q.get("id")
      if not qid:
        continue  # malformed question, skip
      label = None
      for key in (q.get("question"), q.get("header"), q.get("id")):
        if key and key in text_keyed:
          label = text_keyed[key]
          break
      if label is None:
        continue
      # Schema expects `answers: list[str]` — Möbius UI is
      # single-choice today so we wrap the single label in a list.
      answers_by_qid[qid] = {
        "answers": [label] if isinstance(label, str) else list(label)
      }
    return {"answers": answers_by_qid}

  if not install_approval_handler(codex, handler):
    log.warning(
      "Codex SDK has no _client._sync chain — request_user_input "
      "bridge NOT installed for chat_id=%s (likely a unit-test fake).",
      chat_id,
    )
    return
  log.debug(
    "Codex request_user_input bridge installed chat_id=%s", chat_id,
  )


def _install_delegated_approval_handler(codex: Any, *, chat_id: str) -> None:
  """Decline any sandbox-bypass request from a delegated child.

  Delegations use ``ApprovalMode.deny_all``, so the app-server should resolve
  escalation internally without calling its client. Keep this handler as the
  fail-closed side of that contract: the Python SDK's default callback accepts
  both request types, which would turn a future wire regression into an
  unsandboxed child.
  """
  def handler(method: str, _params: dict | None) -> dict:
    if method in {
      "item/commandExecution/requestApproval",
      "item/fileChange/requestApproval",
    }:
      return {"decision": "decline"}
    return {}

  if not install_approval_handler(codex, handler):
    log.warning(
      "Codex SDK has no _client._sync chain — delegated approval guard "
      "NOT installed for chat_id=%s (likely a unit-test fake).",
      chat_id,
    )


def _publish_codex_context_compaction(
  bc: Any,
  chat_id: str,
  event_type: Literal["context_compacting", "context_compacted"],
) -> None:
  """Make provider-native compaction visible without affecting the turn."""
  log.info("Codex %s for chat %s", event_type, chat_id)
  try:
    bc.publish({
      "type": event_type,
      "provider": "codex",
    })
  except Exception:
    # Visibility must never interfere with the provider's own compaction or
    # the rest of its turn.
    log.warning(
      "Codex context-compaction marker failed for chat %s",
      chat_id,
      exc_info=True,
    )


async def _run_codex_sdk_turn(
  *,
  user_message: str,
  session_id: str | None,
  base_env: dict[str, str],
  cwd: str,
  chat_id: str,
  bc,
  pending_questions: dict,
  db,
  agent_settings: dict | None = None,
  system_prompt: str | None = None,
  resumed_context: str | None = None,
  fork_from: dict | None = None,
  should_abort: Callable[[], bool] | None = None,
  retire_native_goal: bool = False,
  run_policy=None,
  connector_plan=None,
  provider_id: str = "codex",
  provider_config_overrides: list[str] | None = None,
  data_dir: str | None = None,
  coordination_enabled: bool = True,
  helper_host_key=None,
  compaction_refresh=None,
  app_room=None,
  owner_turn: bool = False,
) -> RunnerResult:
  """Runs one Codex SDK turn and publishes Möbius-shaped events.

  Args:
    user_message: Fully prepared user prompt for this turn.
    session_id: Existing Codex thread id, or None for a new thread.
    base_env: Environment for the SDK app-server process.
    cwd: Working directory for the Codex thread.
    chat_id: Möbius chat identifier for registries.
    bc: Chat broadcast used for `bc.publish(event)`.
    pending_questions: Shared AskUserQuestion registry owned by
      chat.py — keyed by chat_id. Used by the request_user_input
      bridge to park on a future while the user answers.
    db: SQLAlchemy session for durable-chat persistence paths, or None for an
      out-of-band turn with no Chat row (for example nightly Reflection).
    connector_plan: Detached owner-managed MCP configuration built before the
      request session was released. It is plain data and never queries SQLite.
    data_dir: Explicit durable-data root for an out-of-band caller. Normal
      server turns omit it and use application settings; scheduled callers can
      supply it without needing the server's complete settings environment.

  Returns:
    Dict with `session_id`, `cost_usd`, and `error`.
  """
  record_memory_checkpoint_once(
    "codex_first_runner_enter",
    chat_id=chat_id,
    resuming=session_id is not None,
  )
  sdk = _sdk_imports()
  if data_dir is None:
    from app.config import get_settings as _get_settings

    data_dir = _get_settings().data_dir
  runtime_data_dir = data_dir
  generated_dir = generated_files.output_dir(
    runtime_data_dir, chat_id, create=True,
  )
  record_memory_checkpoint_once("codex_first_sdk_loaded", chat_id=chat_id)
  # chat.py always pre-merges the per-chat overrides on top of the
  # global file defaults; treat a missing dict as empty rather than
  # re-reading the file here. Standalone callers (tests) pass `{}`.
  if agent_settings is None:
    agent_settings = {}
  # The per-chat picker writes the `model` key.
  model = agent_settings.get("model")
  # Admission and effective settings normally reject a cross-provider model
  # before this boundary. Stay strict for legacy/corrupt callers too: silently
  # substituting a provider model makes the picker contract untruthful. This
  # runner also serves the mobius provider (provider_runtime_kind == codex_sdk),
  # so validate against the active provider_id rather than a hardcoded 'codex' —
  # otherwise a legitimate mobius model would be rejected as cross-provider.
  from app.providers import (
    _model_belongs_to_other_provider, get_provider, registered_provider,
  )
  if model and _model_belongs_to_other_provider(model, provider_id):
    raise ValueError(
      f"Selected model {model!r} does not belong to provider {provider_id!r}."
    )

  # Reasoning effort comes from Codex's live per-model catalog. The generated
  # enum implements `_missing_`, so newer wire values such as max/ultra survive
  # even before codegen grows named members. Pass through the string and let
  # the SDK convert; a genuinely invalid value degrades to the model default.
  effort_str = agent_settings.get("effort")
  effort = None
  if effort_str:
    try:
      effort = sdk["ReasoningEffort"](effort_str)
    except (ValueError, KeyError):
      log.warning(
        "Codex: unknown effort %r — passing turn without effort override",
        effort_str,
      )

  reasoning_summary = (
    None if provider_id == "mobius" else _reasoning_summary_setting(sdk)
  )

  # Compute the constitution snapshot for BOTH thread_start and thread_resume.
  # chat.py passes the SAME immutable per-chat system_prompt snapshot on every
  # turn (never live core.md), so re-supplying it on resume cannot drift a chat
  # off its frozen prompt. The Claude runner re-sends its system prompt every
  # turn because the transport otherwise wipes it; the Codex SDK now accepts
  # base_instructions on thread_resume too (rust-v0.145.0-alpha.13+), so doing
  # the same keeps an established Codex thread anchored to its constitution even
  # after a server-side compaction, instead of trusting the thread's original
  # instructions to survive.
  base_instructions: str | None = None
  if system_prompt is not None:
    base_instructions = system_prompt
  elif session_id is None:
    # Fresh-thread fallback ONLY: read the live skill file when no snapshot was
    # supplied. On resume we never read it — production always passes the
    # per-chat snapshot, so a legacy resume caller without one should neither
    # trigger a file read nor override the thread's existing instructions.
    skill = get_skill_path()
    if skill is not None:
      try:
        base_instructions = skill.read_text(encoding="utf-8")
      except OSError:
        base_instructions = None
  # A confined app agent's room reaches the deliverables inbox too (Room.outbox).
  deliverable_instruction = generated_files.delivery_instruction(generated_dir)
  base_instructions = (
    f"{base_instructions.rstrip()}\n\n{deliverable_instruction}\n"
    if base_instructions else deliverable_instruction + "\n"
  )

  env = dict(base_env)
  env["MOBIUS_COORDINATION_ENABLED"] = (
    "1" if coordination_enabled else "0"
  )
  env["MOBIUS_GENERATED_DIR"] = str(generated_dir)
  # Derive the CODEX_HOME fallback from the configured data_dir rather than a
  # hardcoded /data literal (the only CODEX_HOME site that was not
  # DATA_DIR-derived — a relocated DATA_DIR would otherwise split provider
  # telemetry/auth). In practice CodexProvider.build_env already sets this; the
  # setdefault only matters when base_env omits it.
  _ensure_codex_home(env, runtime_data_dir)

  # Remote MCP connections are materialized in chat.py while its DB session is
  # still live. Secrets use Codex's env indirection rather than thread config or
  # argv; the thread receives only env-variable names. Snapshot construction is
  # the optional-capability failure boundary; this runner trusts the typed,
  # detached plan rather than silently masking internal contract violations.
  connector_thread_config = None
  if connector_plan is not None:
    env.update(connector_plan.codex_env)

  # config_overrides always isolates the prompt stack, then carries native goal
  # and multi-agent flags. Owner questions belong exclusively to the durable
  # Möbius control MCP configured above.
  codex_bin = shutil.which("codex")
  delegated = run_policy is not None
  restricted = delegated
  from app.app_tools import live_app_tools
  from app.platform_tools import PROJECT_ENV, codex_turn_mcp_config
  # A turn may bring its own provider settings (a Möbius models snapshot).
  provider_overrides = (
    provider_config_overrides if provider_config_overrides is not None
    else get_provider(provider_id, data_dir=runtime_data_dir).codex_config_overrides()
  )
  config_overrides = _codex_config_overrides()
  if app_room is not None:
    # A confined app agent: only its declared control tools, no platform
    # hooks but those a project copy and a compaction need, and the model
    # reached through the gateway (agent_roles.Room).
    connector_thread_config = codex_turn_mcp_config(
      None, control_enabled=app_room.offers_tools,
      app_agent_tools=app_room.control_tools, app_tool_names=app_room.app_tools,
    )
    config_overrides.extend(app_room.codex_overrides(provider_overrides))
    if app_room.works_in_copy:
      config_overrides.append(_codex_owner_card_hook_override())
    if compaction_refresh is not None:
      config_overrides.append(_codex_goal_brief_hook_override())
    if codex_bin is None:
      raise RuntimeError("Codex is not installed, so this app's agent cannot start.")
    launch_args = app_room.codex_launch_args(codex_bin, config_overrides)
  else:
    connector_thread_config = codex_turn_mcp_config(
      connector_plan,
      control_enabled=True,
      top_level=not delegated,
      coordination_enabled=coordination_enabled,
      in_project=PROJECT_ENV in env,
      app_tool_names=tuple(
        tool.exposed_name for tool in (live_app_tools(db) if db is not None else ())
      ),
      app_tools_on_demand=not registered_provider(provider_id).searches_tools(model),
    )
    config_overrides.extend(provider_overrides)
    config_overrides.extend(_codex_platform_hook_overrides())
    # Keep the app-server in its own process group for turn-end cleanup.
    launch_args = _codex_app_server_launch_args(
      codex_bin,
      config_overrides,
    )
  config_kwargs: dict[str, Any] = dict(
    codex_bin=codex_bin,
    cwd=cwd,
    env=env,
    config_overrides=config_overrides,
  )
  if launch_args is not None:
    config_kwargs["launch_args_override"] = launch_args
  else:
    log.warning(
      "Codex app-server process-group isolation unavailable; "
      "descendant cleanup is best-effort only"
    )
  # Shared helper host: the process environment belongs to every helper in
  # it, so this turn's identity moves into its own thread settings and a
  # private env file (see helper_hosts).
  turn_env_file = None
  if helper_host_key is not None:
    from app import helper_hosts
    host_env, turn_env = helper_hosts.split_env(env)
    host_env[helper_hosts.HOST_MARKER_ENV] = helper_hosts.host_marker(helper_host_key.digest)
    thread_env_links = Path(runtime_data_dir) / "run" / "codex-thread-env" / helper_host_key.digest
    host_env[helper_hosts.THREAD_ENV_LINKS_ENV] = str(thread_env_links)
    config_kwargs["env"] = host_env
    turn_env_file = helper_hosts.TurnEnvFile(
      Path(turn_env.get("TMPDIR") or runtime_data_dir),
      turn_env.get(RUN_MARKER_ENV, ""),
      turn_env,
    )
    connector_thread_config = helper_hosts.codex_turn_thread_config(
      connector_thread_config, turn_env=turn_env, env_file=turn_env_file,
    )
  config = sdk["CodexConfig"](**config_kwargs)

  thread = None
  turn = None
  active_turn: ActiveCodexTurn | None = None
  current_session_id = session_id
  completed_turn: Any | None = None
  completed_message_phases: list[str | None] = []
  # Codex can abandon an in-progress AgentMessage and immediately start a
  # replacement item without completing the first one. Keep that provider
  # lifecycle identity until another item makes the first message deliberate,
  # so the replacement can discard only the orphaned partial text.
  open_agent_message_item_id: str | None = None
  abandoned_agent_message_item_ids: set[str] = set()
  first_token_usage: Any | None = None
  final_token_usage: Any | None = None
  call_token_usages: list[Any] = []
  # Set only from this turn's own model output (see RunnerResult). The turn
  # stream is routed to this turn, so a resumed thread's history is not it.
  provider_responded = False
  process_group_id: int | None = None
  task_host_open = False
  task_host_tool_use_id: str | None = None
  helper_rows: CodexHelperRows | None = None
  helper_progress_task: asyncio.Task | None = None
  # Command output deltas are normally repeated as `aggregated_output` on the
  # completed item. Retain them only for the lifetime of this turn so a Codex
  # path that omits that aggregate can still publish one authoritative result.
  command_output_deltas: dict[str, list[str]] = {}
  completed_image_ids: set[str] = set()
  # Inbox name -> its ImageGen step and size, for the turn-end publication.
  staged_images: dict[str, dict[str, object]] = {}
  # ImageGen steps that promised a turn-end retry; settlement rewrites them.
  pending_image_steps: set[str] = set()
  helper_host = None
  codex_context = (
    sdk["AsyncCodex"](config=config) if helper_host_key is None else None
  )
  codex_call_executor = (
    _install_codex_call_executor(codex_context, chat_id)
    if codex_context is not None else None
  )
  process_group_capture_stop: asyncio.Event | None = None
  process_group_capture_task: asyncio.Task[int | None] | None = None
  if launch_args is not None and codex_context is not None:
    process_group_capture_stop = asyncio.Event()
    process_group_capture_task = asyncio.create_task(
      _capture_codex_process_group_during_start(
        codex_context, process_group_capture_stop,
      )
    )

  def abort_requested() -> bool:
    return bool(should_abort and should_abort())

  def stop_requested() -> bool:
    """True when Möbius, not the provider, ended this turn.

    The single definition of "we did this to ourselves", shared by terminal
    validation (which sees a clean TurnStatus.interrupted) and the except
    path (which sees the transport die mid-stream because force_stop killed
    the turn's process group). Both need the same fact.

    Includes the superseded-generation abort: a newer turn taking over this
    chat is still Möbius ending this one. That leg can be true before
    `active_turn` exists, which is deliberate — a teardown during startup is
    no more the provider's fault than one mid-stream.

    Also includes a turn-ending receipt (a recorded helper question or a saved
    key card): that too is Möbius, not the provider, ending the turn, so its
    TurnStatus.interrupted is a clean completion rather than a failure. Unlike
    Stop, the receipt path does not clear the pending queue or bump the
    generation — the chat resumes from the recorded answer.
    """
    return bool(
      (active_turn is not None and active_turn.interrupt_requested)
      or (active_turn is not None and active_turn.owner_card_requested)
      or abort_requested()
    )

  def with_usage(result: RunnerResult) -> RunnerResult:
    """Attaches what the turn spent, and whether the provider answered it,
    however it ended."""
    if provider_responded:
      result["provider_responded"] = True
    if final_token_usage is not None:
      result["usage"] = _model_dump(final_token_usage)
      metrics = normalize_codex_usage(
        first_token_usage,
        final_token_usage,
        call_token_usages,
      )
      result["usage_metrics"] = metrics
      # Codex reports tokens but no dollar cost; derive it from the rate card so
      # a Codex chat records real spend like a Claude chat instead of always
      # $0. Only overrides the caller's None when a priced model + usage exist.
      cost = codex_cost_usd(model, metrics)
      if cost is not None:
        result["cost_usd"] = cost
        metrics["cost_estimate"] = "rate_card"
    return result

  def aborted_result() -> RunnerResult:
    return {
      "session_id": current_session_id,
      "cost_usd": None,
      "error": None,
    }

  oom_kills_before = cgroup_oom_kill_count()
  process_oom_killed = False

  def observe_process_exit(oom_killed: bool) -> None:
    nonlocal process_oom_killed
    process_oom_killed = oom_killed

  try:
    async with _codex_client_scope(
      codex_context, helper_host_key, sdk, config,
      oom_kills_before=oom_kills_before, observe_exit=observe_process_exit,
    ) as (codex, entry_cancel, helper_host):
      goal_client = control_client(codex) if session_id and retire_native_goal else None
      record_memory_checkpoint_once(
        "codex_first_client_connected",
        chat_id=chat_id,
      )
      if helper_host is None:
        process_group_id = _codex_process_group_id(codex)
        lower_process_group_priority(
          process_group_id,
          logger=log,
          label="Codex app-server",
          oom_score_adj=agent_oom_score_adj(owner_turn=owner_turn),
        )
      if process_group_capture_stop is not None:
        process_group_capture_stop.set()
      # Do NOT await the capture task here. Cancellation immediately after
      # __aenter__ would propagate through an ordinary await and cancel the
      # task that owns our initialization-failure PGID. The outer finally is
      # its sole joiner and shields that join before reaping the group.
      if entry_cancel is not None:
        raise entry_cancel
      # Launch flags define every platform hook (a shared helper host is
      # keyed without per-turn facts); this thread trusts only the ones it
      # uses. Every turn needs its recorded-result end hook; a lazy Goal
      # refresher also covers coordinator promotion after provider entry.
      # A room has no turn-ending result: asking the owner
      # (owner_input) never ends a turn, and it has no helper or key request.
      # An agent in its own copy of a project needs the same hook for its step
      # after each command (agent_workspaces): nothing else brings in what
      # others changed before the next one.
      required_hooks = (
        [_codex_owner_card_hook_override()]
        if app_room is None or app_room.works_in_copy else []
      )
      brief_hooks = (
        [_codex_goal_brief_hook_override()]
        if compaction_refresh is not None else []
      )
      if required_hooks or brief_hooks:
        connector_thread_config = await _codex_platform_hook_thread_config(
          codex, sdk, cwd, connector_thread_config, required_hooks,
          optional=brief_hooks,
        )
      # Keep the old request_user_input bridge on the sync CodexClient's
      # approval_handler attribute. `approval_handler` is a public
      # sync-client constructor argument as of openai-codex 0.142.5;
      # neither AsyncCodex nor AsyncCodexClient accept it, so we
      # set it on `codex._client._sync` after construction. Staying
      # on AsyncCodex (instead of dropping to CodexClient to pass
      # the kwarg natively) keeps ~100 lines of SDK glue out of this
      # module.
      # New turns do not advertise the provider-native tool; durable owner
      # questions use the Möbius owner_input MCP control. If a resumed
      # provider session already knows the old tool, the app-server sends an
      # `item/tool/requestUserInput`
      # JSON-RPC request to our handler; we park on the shared
      # `_pending_questions` future (same registry Claude uses), publish
      # a `question` event to the SSE wire (same UI), and translate the
      # user's answer back into the Codex response shape. For other
      # approval methods (commandExecution / fileChange), defer to the
      # SDK's default auto-accept behavior so we keep our trust-the-agent
      # posture.
      #
      # Threading note: approval_handler runs on the SDK's sync JSON-RPC
      # worker thread, NOT this asyncio loop. We use
      # asyncio.run_coroutine_threadsafe to bridge into the loop where
      # the pending-question future lives, and block the worker on the
      # resulting concurrent.futures.Future. That keeps the JSON-RPC
      # round-trip blocked (correct — the app-server is waiting for our
      # response) while letting asyncio handle the user's answer POST.
      if delegated and helper_host is None:
        _install_delegated_approval_handler(codex, chat_id=chat_id)
      elif not restricted:
        _install_request_user_input_handler(
          codex,
          loop=asyncio.get_running_loop(),
          chat_id=chat_id,
          bc=bc,
          pending_questions=pending_questions,
          db=db,
        )

      # Ordinary owner turns use the SDK's `ApprovalMode.auto_review`, which
      # maps to `approvalPolicy=on_request` with an automatic reviewer.
      # Delegations deny provider-side escalation.
      approval_mode = (
        sdk["ApprovalMode"].deny_all
        if delegated
        else sdk["ApprovalMode"].auto_review
      )

      # Codex's own filesystem-restricted policies need bubblewrap, whose user
      # namespace the Docker default seccomp profile blocks. Möbius's
      # trusted helpers use the ordinary full-access provider setting.
      _sandbox = sdk["Sandbox"].full_access
      # Upgrade existing native goals before resume: Möbius now owns intent
      # and schedules exactly one provider turn per admitted attempt. Clearing
      # the obsolete provider controller preserves conversation history.
      if session_id is not None and retire_native_goal:
        try:
          persisted_goal = await _codex_thread_goal(goal_client, sdk, session_id)
          if persisted_goal is not None:
            await goal_client.thread_goal_clear(session_id)
        except sdk["InvalidRequestError"] as exc:
          if not _codex_session_missing(exc):
            raise

      thread_options = dict(
        approval_mode=approval_mode,
        sandbox=_sandbox,
        base_instructions=base_instructions,
        developer_instructions="",
        config=connector_thread_config,
        cwd=cwd,
        model=model,
        personality=sdk["Personality"].none,
      )
      thread = None
      if session_id is not None:
        # Möbius uses only the returned handle's id + turn(): it never
        # re-renders resumed history. include_turns=False (excludeTurns) asks
        # Codex for thread metadata only, so a long chat's every past turn is
        # no longer serialized, sent and validated before each new turn.
        # Model context is unaffected; only the response's history is omitted.
        try:
          thread = await codex.thread_resume(
            session_id, include_turns=False, **thread_options,
          )
        except sdk["InvalidRequestError"] as exc:
          # Codex rejects a thread whose rollout file is gone (cleaned up to
          # reclaim disk, or a phantom id). That is a lost session, not a
          # failed turn: start a fresh thread, and the id-mismatch handling
          # below reseeds it from the chat's own transcript (or, for a
          # delegated write run, stops for review) exactly as when Codex
          # itself hands back a different thread.
          if not _codex_session_missing(exc):
            raise
          log.warning(
            "Codex session %s has no rollout for chat %s; starting a fresh "
            "thread", session_id, chat_id,
          )
      if session_id is None and fork_from is not None:
        # A branch's first turn: continue from an exact copy of the source
        # thread through the chosen reply's turn (chat_branches.codex_fork_point).
        try:
          thread = await _fork_codex_thread(codex, sdk, fork_from, thread_options)
        except Exception as exc:
          log.warning(
            "Codex branch fork of %s failed for chat %s (%s); starting fresh "
            "with the copied history", fork_from["session_id"], chat_id, exc,
          )
          user_message = with_resumed_context(user_message, resumed_context)
      if thread is None:
        thread = await codex.thread_start(**thread_options)
      record_memory_checkpoint_once(
        "codex_first_thread_ready",
        chat_id=chat_id,
        resumed=session_id is not None,
      )

      if turn_env_file is not None:
        turn_env_file.link_thread(thread_env_links, str(thread.id))
      current_session_id = thread.id
      if abort_requested():
        log.info("Codex turn aborted before turn setup chat_id=%s", chat_id)
        return prompt_not_sent_result(current_session_id)
      if session_id is not None and current_session_id != session_id:
        # The requested Codex session is gone (rollout cleaned up, or a phantom
        # id) — Codex returned a fresh thread instead of resuming. Rather than
        # dead-end the chat, reseed like the Claude runner: continue on the fresh
        # thread with the chat's own prior history prepended, so recovery is
        # invisible to the user. Crucially the loss is NOT masked — a warning log
        # plus a durable `codex_session_reseed` activity event (Reflection reads
        # /data/logs/activity.jsonl) record that it happened, so the recovery is
        # silent to the user, not to operators. A genuine resume ERROR still
        # raises upstream and surfaces; only this "different thread returned"
        # case (a lost session) reseeds.
        if delegated:
          from app.delegations import REVIEW_REQUIRED_MARKER
          return {
            "session_id": current_session_id,
            "cost_usd": None,
            "error": (
              f"{REVIEW_REQUIRED_MARKER}: The delegated write session could "
              "not be resumed after restart. Its durable history is intact, "
              "but Möbius will not replay write work automatically. Review "
              "the child history and start a new task if another pass is needed."
            ),
          }
        log.warning(
          "Codex session lost for chat %s (requested=%s actual=%s); reseeding "
          "from DB transcript",
          chat_id,
          session_id,
          current_session_id,
        )
        try:
          from app import activity
          activity.log_event(
            "codex_session_reseed",
            chat_id=chat_id,
            requested_session=session_id,
            replacement_session=current_session_id,
            reseeded=bool(resumed_context),
          )
        except Exception:
          log.debug(
            "codex session reseed activity log failed chat_id=%s",
            chat_id, exc_info=True,
          )
        user_message = with_resumed_context(user_message, resumed_context)
      bc.publish({
        "type": "session_init",
        "session_id": current_session_id,
      })

      # Codex records each view's model-bound image in the rollout after the
      # view item completes; bind those views once the turn has completed.
      view_mark = await asyncio.to_thread(
        viewed_images.TurnMark.capture, env["CODEX_HOME"], current_session_id,
      )
      image_view_ids: list[str] = []

      async def start_turn(message: str) -> Any:
        return await thread.turn(
          message, cwd=cwd, model=model, effort=effort, summary=reasoning_summary,
        )

      async def bind_image_views(ended_turn: Any) -> None:
        if not image_view_ids:
          return
        snapshots = await asyncio.to_thread(
          viewed_images.bind_turn_views,
          runtime_data_dir, chat_id, view_mark, image_view_ids,
          turn_id=getattr(ended_turn, "id", None),
        )
        for view_id, snapshot in snapshots.items():
          bc.publish({
            "type": "viewed_image",
            "tool_use_id": view_id,
            "viewed_image_media": snapshot,
          })
        image_view_ids.clear()

      async def continue_in_new_turn(message: str, ended_turn: Any) -> Any:
        nonlocal open_agent_message_item_id
        await bind_image_views(ended_turn)
        completed_message_phases.clear()
        open_agent_message_item_id = None
        return await start_turn(message)

      turn = await start_turn(user_message)
      if abort_requested():
        try:
          await turn.interrupt()
        except Exception:
          log.warning(
            "Codex stale turn interrupt failed chat_id=%s",
            chat_id,
            exc_info=True,
          )
        log.info("Codex turn aborted before stream registration chat_id=%s", chat_id)
        return aborted_result()
      active_turn = ActiveCodexTurn(
        thread,
        turn,
        chat_id=chat_id,
        process_group_id=process_group_id,
        sink=bc,
        run_marker=base_env.get(RUN_MARKER_ENV),
        shared_host=helper_host is not None,
        compaction_refresh=compaction_refresh,
        model=model,
      )
      registry.register(active_turn)
      # Answers given while this turn was starting.
      active_turn.offer_waiting_answers()
      record_memory_checkpoint_once(
        "codex_first_turn_ready",
        chat_id=chat_id,
      )

      # Persist the session id AFTER registering the live turn: this is a
      # best-effort write (the actor persist + the append-only session-link
      # record), and Stop/steer reachability must never wait on it — mirrors the
      # Claude runner, which also registers before persisting. It runs after the
      # stale-resume check above so a rejected (mismatched) session is never
      # recorded.
      await _persist_session_id(db, chat_id, current_session_id)

      known_child_ids: set[str] = set()
      active_activation_by_child: dict[str, str] = {}
      last_activation_by_child: dict[str, str] = {}
      activation_by_call_child: dict[tuple[str, str], str] = {}
      activation_counts: dict[str, int] = {}
      task_host_tool_use_id = (
        f"codex-agents:{getattr(turn, 'id', None) or id(turn)}"
      )

      helper_rows = CodexHelperRows(task_host_tool_use_id)

      async def publish_helper_progress() -> None:
        # The parent stream never carries a child's tool calls; its rollout
        # does. Each pass reads only the rows still running.
        while True:
          await asyncio.sleep(HELPER_PROGRESS_INTERVAL_S)
          running = helper_rows.running_children()
          if not running:
            continue
          tools = await asyncio.to_thread(read_codex_helper_tools, running)
          for event in helper_rows.progress_events(tools):
            bc.publish(event)

      def ensure_task_host() -> None:
        nonlocal task_host_open, helper_progress_task
        if task_host_open:
          return
        bc.publish({
          "type": "tool_start",
          "tool": "Task",
          "input": "Working in the background",
          "tool_use_id": task_host_tool_use_id,
        })
        task_host_open = True
        helper_progress_task = asyncio.create_task(publish_helper_progress())

      def record_task_lifecycle(
        lifecycle: dict[str, Any] | None,
      ) -> None:
        _record_private_lifecycle(bc, lifecycle)
        events = helper_rows.public_events(lifecycle)
        if not events:
          return
        ensure_task_host()
        for event in events:
          bc.publish(event)

      # Structured rate-limit state, mirroring the Claude runner. Captured from
      # AccountRateLimitsUpdatedNotification during the turn so a Codex quota
      # kill parks with the provider's REAL reset time (read by
      # chat._limit_park_fields) and is detected structurally via
      # api_error_status=429 — instead of the 30-minute error-text fallback.
      rate_limit_resets_at: int | None = None
      rate_limit_reached = False
      credits_depleted = False

      async for notification in active_turn.notifications(
        continue_in_new_turn,
        lambda: _live_command_sessions(codex, current_session_id),
      ):
        payload = notification.payload

        if isinstance(payload, sdk["AgentMessageDeltaNotification"]):
          item_id = str(getattr(payload, "item_id", None) or "")
          if item_id and item_id in abandoned_agent_message_item_ids:
            continue
          if payload.delta:
            provider_responded = True
            event = {"type": "text", "content": payload.delta}
            if item_id:
              event["text_item_id"] = item_id
            bc.publish(event)
          continue

        # Reasoning deltas are Codex's analog of Claude's thinking_delta:
        # both publish the same `thinking` event so the provider-agnostic
        # frontend renders the collapsed "Thinking…" trace either way.
        # Codex emits one of two visible reasoning delta streams depending on
        # SDK/app-server version and summary config: item/reasoning/textDelta
        # or item/reasoning/summaryTextDelta. We request `auto` summaries for
        # the richest public API surface, but handle both SDK event names so a
        # version bump does not silently drop the trace.
        if isinstance(
          payload,
          (
            sdk["ReasoningTextDeltaNotification"],
            sdk["ReasoningSummaryTextDeltaNotification"],
          ),
        ):
          if payload.delta:
            provider_responded = True
            bc.publish(_thinking_event(
              payload.delta,
              _codex_thinking_segment_id(payload),
            ))
          continue

        if isinstance(
          payload,
          sdk["CommandExecutionOutputDeltaNotification"],
        ):
          if payload.delta:
            # A delta is the next piece of output, not the text so far; the
            # marker tells the reducers to append it rather than replace.
            event = {
              "type": "tool_output", "content": payload.delta,
              "output_delta": True,
            }
            _stamp_notification_item_id(event, payload)
            tool_use_id = event.get("tool_use_id")
            if isinstance(tool_use_id, str):
              command_output_deltas.setdefault(tool_use_id, []).append(
                payload.delta,
              )
            bc.publish(event)
          continue

        if isinstance(payload, sdk["ItemStartedNotification"]):
          item = payload.item.root if hasattr(payload.item, "root") else payload.item
          if isinstance(item, sdk["AgentMessageThreadItem"]):
            provider_responded = True
            item_id = str(getattr(item, "id", None) or "")
            event = {"type": "text_boundary"}
            if (
              open_agent_message_item_id
              and item_id
              and item_id != open_agent_message_item_id
            ):
              event["replace_text_item_id"] = open_agent_message_item_id
              abandoned_agent_message_item_ids.add(
                open_agent_message_item_id,
              )
            open_agent_message_item_id = item_id or None
            bc.publish(event)
            continue
          # A tool/reasoning item between two assistant messages makes the
          # earlier text a deliberate separate block, even if the provider
          # omitted its completion notification.
          open_agent_message_item_id = None
          if isinstance(item, sdk["ContextCompactionThreadItem"]):
            _publish_codex_context_compaction(bc, chat_id, "context_compacting")
            continue
          if isinstance(item, sdk["CollabAgentToolCallThreadItem"]):
            # One provider-neutral Task block hosts every helper activation in
            # this turn. Codex may announce ThreadStarted before or after its
            # collab item, so opening it here is a fallback while the lifecycle
            # path below can also open it on demand.
            provider_responded = True
            ensure_task_host()
          else:
            event = _tool_start_event(item, sdk)
            if event is not None:
              # Every tool item classified here is a call the model requested;
              # user messages, hook prompts and compaction markers are not.
              provider_responded = True
              _stamp_tool_use_id(event, item)
              bc.publish(event)
          _observe_skill_reads(item, sdk, bc=bc, chat_id=chat_id)
          # A spawn's child thread ids first appear on its collab item; record
          # the session->chat link now so the child rollout stays attributed
          # even if we never resume it directly.
          await _record_collab_child_links(item, sdk, chat_id=chat_id)
          for lifecycle in _collab_reactivation_events(
            item, sdk, root_thread_id=current_session_id,
            occurred_at=getattr(payload, "started_at_ms", None),
            active=active_activation_by_child, known=known_child_ids,
            activation_by_call_child=activation_by_call_child,
            last_activation_by_child=last_activation_by_child,
          ):
            record_task_lifecycle(lifecycle)
          child_id = str(getattr(item, "agent_thread_id", None) or "")
          kind = getattr(getattr(item, "kind", None), "value", None)
          kind = kind or str(getattr(item, "kind", ""))
          activation = (active_activation_by_child.get(child_id)
                        or last_activation_by_child.get(child_id))
          if child_id and kind == "started":
            known_child_ids.add(child_id)
            activation = activation or str(getattr(item, "id", None) or child_id)
            active_activation_by_child[child_id] = activation
            last_activation_by_child[child_id] = activation
          lifecycle = _subagent_lifecycle_event(
            item, sdk, provider_session_id=current_session_id,
            occurred_at=getattr(payload, "started_at_ms", None),
            provider_activation_id=activation,
          )
          record_task_lifecycle(lifecycle)
          if lifecycle is not None and lifecycle.get("event_type") == "agent_terminal":
            activation = str(lifecycle.get("provider_activation_id") or "")
            if activation:
              last_activation_by_child[child_id] = activation
            if active_activation_by_child.get(child_id) == activation:
              active_activation_by_child.pop(child_id, None)
          continue

        if isinstance(payload, sdk["FileChangePatchUpdatedNotification"]):
          edit_preview = _file_change_edit_preview(payload.changes)
          if edit_preview:
            first = _model_dump(payload.changes[0]) if payload.changes else {}
            event = {
              "type": "tool_input",
              "input": first.get("path", "") if isinstance(first, dict) else "",
              "edit_preview": edit_preview,
            }
            _stamp_notification_item_id(event, payload)
            bc.publish(event)
          summary = _file_change_patch_summary(
            payload.changes, status="inProgress",
          )
          if summary:
            event = {"type": "tool_output", "content": summary}
            _stamp_notification_item_id(event, payload)
            bc.publish(event)
          continue

        if isinstance(payload, sdk["ItemCompletedNotification"]):
          item = payload.item.root if hasattr(payload.item, "root") else payload.item
          image_delivery_output = None
          image_generation_cls = sdk.get("ImageGenerationThreadItem")
          if image_generation_cls is not None and isinstance(item, image_generation_cls):
            if item.id in completed_image_ids:
              continue  # A repeated completion must not attach a second image.
            completed_image_ids.add(item.id)
            if item.status == "completed" and item.failure is None:
              delivery = await _deliver_codex_generated_image(
                bc, runtime_data_dir, chat_id, item.result,
                tool_use_id=item.id, staged=staged_images,
              )
              if delivery is ImageDelivery.PENDING:
                pending_image_steps.add(item.id)
              if delivery is not ImageDelivery.SHOWN:
                image_delivery_output = _IMAGE_DELIVERY_OUTPUT[delivery]
          if isinstance(item, sdk["ContextCompactionThreadItem"]):
            _publish_codex_context_compaction(bc, chat_id, "context_compacted")
            continue
          if isinstance(item, sdk["AgentMessageThreadItem"]):
            item_id = str(getattr(item, "id", None) or "")
            if item_id and item_id in abandoned_agent_message_item_ids:
              abandoned_agent_message_item_ids.discard(item_id)
              continue
            completed_message_phases.append(_agent_message_phase(item, sdk))
            if item_id and item_id == open_agent_message_item_id:
              open_agent_message_item_id = None
          if not isinstance(item, sdk["CollabAgentToolCallThreadItem"]):
            streamed_command_output = None
            if isinstance(item, sdk["CommandExecutionThreadItem"]):
              item_id = str(getattr(item, "id", None) or "")
              deltas = command_output_deltas.pop(item_id, []) if item_id else []
              if deltas and not getattr(item, "aggregated_output", None):
                streamed_command_output = "".join(deltas)
            for event in _tool_completed_events(
              item, sdk, streamed_command_output=streamed_command_output,
            ):
              if image_delivery_output and event["type"] == "tool_output":
                event["content"], event["output_exit_code"] = image_delivery_output
              image_view_cls = sdk.get("ImageViewThreadItem")
              if image_view_cls is not None and isinstance(item, image_view_cls):
                if event.get("type") == "tool_end" and getattr(item, "id", None):
                  image_view_ids.append(item.id)
                # Bind the completed view to its bytes without retaining a
                # copy. An empty value prevents later same-name substitution.
                event["viewed_image_sha256"] = await asyncio.to_thread(
                  generated_files.viewed_inbox_sha256,
                  runtime_data_dir, chat_id, getattr(item, "path", ""),
                ) or ""
              _stamp_tool_use_id(event, item)
              bc.publish(event)
          # Also record child links here (idempotent) in case receiver_thread_ids
          # only populates on completion — a missed link silently loses the
          # attribution this recording exists to provide.
          await _record_collab_child_links(item, sdk, chat_id=chat_id)
          for lifecycle in _collab_completion_events(
            item, sdk, root_thread_id=current_session_id,
            occurred_at=getattr(payload, "completed_at_ms", None),
            active=active_activation_by_child, known=known_child_ids,
            activation_by_call_child=activation_by_call_child,
            last_activation_by_child=last_activation_by_child,
          ):
            record_task_lifecycle(lifecycle)
          continue

        if isinstance(payload, sdk["ThreadTokenUsageUpdatedNotification"]):
          if first_token_usage is None:
            first_token_usage = payload.token_usage
          final_token_usage = payload.token_usage
          # ``last`` is the exact upstream Responses completion. Attribute only
          # notifications owned by this turn so a resume-time replay from an
          # earlier turn cannot be charged again.
          if (
            str(getattr(payload, "turn_id", ""))
            == str(getattr(active_turn.turn, "id", ""))
          ):
            last_call = getattr(payload.token_usage, "last", None)
            call_token_usages.append(last_call)
            bc.publish(context_usage_event(
              provider_id,
              codex_call_input_tokens(last_call),
              getattr(payload.token_usage, "model_context_window", None),
            ))
          continue

        if isinstance(
          payload,
          sdk["ItemGuardianApprovalReviewStartedNotification"],
        ):
          continue

        if isinstance(
          payload,
          sdk["ItemGuardianApprovalReviewCompletedNotification"],
        ):
          continue

        if isinstance(payload, sdk["ContextCompactedNotification"]):
          # Compatibility for older app-server releases. Current v2 servers
          # expose compaction as a ContextCompactionThreadItem instead.
          _publish_codex_context_compaction(bc, chat_id, "context_compacted")
          continue

        if isinstance(payload, sdk["AccountRateLimitsUpdatedNotification"]):
          snapshot = getattr(payload, "rate_limits", None)
          _reset, _reached = _extract_rate_limit_reset(snapshot)
          if _rate_limit_credits_depleted(snapshot):
            credits_depleted = True
          if _reset is not None:
            rate_limit_resets_at = _reset
          if _reached:
            rate_limit_reached = True
          continue

        if isinstance(payload, sdk["ThreadStartedNotification"]):
          # Never emit session_init (that would repoint the chat to the child),
          # but preserve the child thread's exact spawn time + immediate parent
          # as a normalized lifecycle fact for Workflows.
          lifecycle = _thread_started_lifecycle_event(
            payload, root_thread_id=current_session_id,
            parent_provider_activation_id=(
              active_activation_by_child.get(str(
                getattr(getattr(payload, "thread", None), "parent_thread_id", None)
              )) or last_activation_by_child.get(str(
                getattr(getattr(payload, "thread", None), "parent_thread_id", None)
              ))
            ),
          )
          if lifecycle is not None:
            child_id = str(lifecycle["provider_agent_id"])
            known_child_ids.add(child_id)
            activation = active_activation_by_child.setdefault(
              child_id, str(lifecycle["provider_activation_id"]),
            )
            last_activation_by_child[child_id] = activation
            lifecycle["provider_activation_id"] = activation
            record_task_lifecycle(lifecycle)
          continue

        if isinstance(payload, sdk["ThreadStatusChangedNotification"]):
          record_task_lifecycle(_thread_status_lifecycle_event(
            payload, root_thread_id=current_session_id,
            active=active_activation_by_child, known=known_child_ids,
            activation_counts=activation_counts,
            last_activation_by_child=last_activation_by_child,
          ))
          continue

        if isinstance(payload, sdk["TurnCompletedNotification"]):
          completed_turn = payload.turn
          await bind_image_views(completed_turn)
          break

        if (
          notification.method == "error"
          and isinstance(payload, sdk["ErrorNotification"])
        ):
          message = getattr(payload.error, "message", None)
          if getattr(payload, "will_retry", False):
            log.warning(
              "Codex turn error will retry for chat %s: %s",
              chat_id,
              message or "Codex error",
            )
            continue
          size_failure = _codex_size_failure(payload.error)
          if size_failure:
            return with_usage({
              "session_id": current_session_id,
              "cost_usd": None,
              "error": str(message or "The provider rejected the request size."),
              **size_failure,
            })
          # When a preceding AccountRateLimitsUpdatedNotification told us a quota
          # window actually reached its cap, surface a STRUCTURED limit terminal
          # rather than raising: api_error_status=429 lets classify_provider_error
          # detect the kill without string-matching, and the captured reset epoch
          # gives an exact park/resume time. This is the Codex analog of Claude's
          # api_error_status/resets_at terminal. Absent that structured signal we
          # keep raising, so chat.py's existing error-text detection is unchanged.
          if rate_limit_reached:
            limit_result: RunnerResult = with_usage({
              "session_id": current_session_id,
              "cost_usd": None,
              "error": str(message or "Codex usage limit reached."),
              "api_error_status": 429,
            })
            if rate_limit_resets_at is not None:
              limit_result["rate_limit_resets_at"] = rate_limit_resets_at
            if credits_depleted:
              limit_result["credits_depleted"] = True
            return limit_result
          raise RuntimeError(str(message or "Codex error"))

      error_text, terminal_status, final_message_phase = _codex_terminal_error(
        completed_turn,
        sdk,
        interrupt_requested=stop_requested(),
        completed_message_phases=completed_message_phases,
      )
      result: RunnerResult = with_usage({
        "session_id": current_session_id,
        "cost_usd": None,
        "error": _codex_user_error(error_text),
      })
      if terminal_status is not None:
        result["terminal_status"] = terminal_status
      if error_text:
        result.update(_codex_size_failure(getattr(completed_turn, "error", None)))
      if final_message_phase is not None:
        result["final_message_phase"] = final_message_phase
      # Carry any reset the SDK reported this turn, so a limit surfaced in the
      # terminal (rather than as an ErrorNotification) still parks on real time.
      if rate_limit_resets_at is not None:
        result.setdefault("rate_limit_resets_at", rate_limit_resets_at)
      return result
  except Exception as exc:
    if _is_transport_death(exc):
      if stop_requested():
        # Our own teardown, seen from the inside. A stop interrupts the turn;
        # when that times out the escalation SIGTERMs the turn's private
        # process group, so the transport dies mid-stream instead of
        # delivering turn/completed. That is our requested interruption, not a
        # provider failure, so it must stay out of the owner-facing transcript.
        #
        # Usually expected after escalation, but WARNING is deliberate: a real
        # app-server crash can coincide with a requested stop and has the same
        # transport shape. The dying words are the only forensic evidence left
        # once the owner-facing error is suppressed.
        log.warning(
          "Codex transport closed by our own stop chat_id=%s: %s", chat_id, exc,
        )
        return with_usage({
          "session_id": current_session_id,
          "cost_usd": None,
          "error": None,
          "terminal_status": _enum_wire_value(sdk["TurnStatus"].interrupted),
        })
      # An unexpected death with no stop pending is still a real failure, but
      # str(exc) is the raw "closed stdout. stderr_tail=..." dump. Log it in
      # full here (the caller logs the owner-facing string, which is now the
      # clean message) and hand the owner one honest, copyable line.
      log.error(
        "Codex transport closed unexpectedly chat_id=%s: %s", chat_id, exc,
      )
      return with_usage({
        "session_id": current_session_id,
        "cost_usd": None,
        "error": _TRANSPORT_DEATH_MESSAGE,
        "oom_killed": process_oom_killed,
      })
    return with_usage({
      "session_id": current_session_id,
      "cost_usd": None,
      "error": _codex_user_error(str(exc)),
    })
  finally:
    teardown = settled.Teardown(log, f"chat_id={chat_id}")
    # A cancellation landing in any step below is deferred, so it cannot skip
    # the reap, unregister and executor close that follow.
    await teardown.step(
      _settle_pending_codex_images(
        bc, runtime_data_dir, chat_id,
        staged=staged_images, pending_steps=pending_image_steps,
      ),
      "generated-image settlement",
      level=logging.DEBUG,
    )
    await teardown.step(
      generated_files.publish_inbox_files(
        bc,
        data_dir=runtime_data_dir,
        chat_id=chat_id,
        known_attributes=staged_images,
      ),
      "generated-file capture",
      level=logging.DEBUG,
    )
    if helper_progress_task is not None:
      helper_progress_task.cancel()
    if task_host_open and task_host_tool_use_id is not None:
      # A provider error/interrupt may skip terminal child notifications.
      # Close every still-live chip honestly before closing its Task host.
      if helper_rows is not None:
        for event in helper_rows.stranded_events():
          bc.publish(event)
      bc.publish({
        "type": "tool_end",
        "tool_use_id": task_host_tool_use_id,
      })
    if process_group_capture_stop is not None:
      process_group_capture_stop.set()
    if process_group_capture_task is not None:
      while not process_group_capture_task.done():
        try:
          await asyncio.shield(process_group_capture_task)
        except asyncio.CancelledError as exc:
          if process_group_capture_task.cancelled():
            break
          # A caller cancellation landed during the shielded join. Keep
          # waiting for the runner-owned task so initialization-failure cleanup
          # cannot lose the only observed PGID.
          teardown.defer(exc)
      try:
        captured_during_start = process_group_capture_task.result()
        if process_group_id is None:
          process_group_id = captured_during_start
          lower_process_group_priority(
            process_group_id,
            logger=log,
            label="Codex app-server",
            oom_score_adj=agent_oom_score_adj(owner_turn=owner_turn),
          )
      except asyncio.CancelledError:
        # A task owned only by this runner should not be cancelled, but a
        # proven PGID captured synchronously after __aenter__ still permits
        # safe cleanup. Never let its CancelledError skip that cleanup.
        log.warning("Codex process-group capture task was cancelled")
      except Exception as exc:
        log.warning("Codex process-group capture failed: %s", exc)
    current = registry.get_handle(chat_id, RunnerKind.CODEX_SDK)
    group_already_terminated = False
    if isinstance(current, ActiveCodexTurn) and current is active_turn:
      group_already_terminated = current._force_stop_started
      # A committing cut owns its durable queue row. Finish that bounded
      # writer settlement before honoring cancellation so the wrapper's
      # terminal Finalize cannot race it and reorder Q1/A1/Q2.
      await teardown.step(
        current.finish_steer_before_turn_end(), "Codex steer settlement",
      )
      registry.unregister(chat_id, RunnerKind.CODEX_SDK)
      current.mark_finished()
    if helper_host is not None:
      # Unload this helper's thread (its tool servers exit with it) before
      # ending its leftover commands; the host itself stays up.
      await teardown.step(
        helper_host.unload_thread(current_session_id), "helper thread unload",
      )
      if not helper_host.alive:
        from app import helper_hosts
        await teardown.step(
          helper_hosts.MANAGER.discard(helper_host), "helper host discard",
        )
    if turn_env_file is not None:
      turn_env_file.remove()
    # AsyncCodex.close() terminates only its direct Popen PID. Reap the
    # isolated group and every command this run started in its own session
    # after that context exit, so a tool child cannot be re-parented to
    # container init and consume CPU/RAM after the turn. The worker finishes
    # its bounded TERM/KILL sequence before any cancellation is raised, and
    # neither a cancellation nor a failure skips the executor close.
    run_marker = base_env.get(RUN_MARKER_ENV)
    if (
      (process_group_id is not None or run_marker)
      and not group_already_terminated
    ):
      await teardown.step(
        asyncio.to_thread(_terminate_codex_processes, process_group_id, run_marker),
        "process reap",
      )
    if codex_call_executor is not None:
      codex_call_executor.close()
    teardown.finish()


async def run_codex_sdk_turn(
  *,
  user_message: str,
  session_id: str | None,
  base_env: dict[str, str],
  cwd: str,
  chat_id: str,
  bc,
  pending_questions: dict,
  db,
  agent_settings: dict | None = None,
  system_prompt: str | None = None,
  resumed_context: str | None = None,
  fork_from: dict | None = None,
  should_abort: Callable[[], bool] | None = None,
  retire_native_goal: bool = False,
  run_policy=None,
  connector_plan=None,
  provider_id: str = "codex",
  provider_config_overrides: list[str] | None = None,
  data_dir: str | None = None,
  coordination_enabled: bool = True,
  helper_host_key=None,
  compaction_refresh=None,
  app_room=None,
  owner_turn: bool = False,
) -> RunnerResult:
  """Hold cross-process rollout ownership around one strict Codex call.

  Keep the public boundary explicit so provider-only arguments passed to the
  wrong runner are visible to static tooling. A contract test keeps this
  wrapper aligned with the inner runner as either evolves.
  """
  from app.codex_session_lock import acquire_codex_session_activity_async

  if data_dir is None:
    from app.config import get_settings

    data_dir = get_settings().data_dir

  from app.provider_usage import spending_allowance

  ownership = await acquire_codex_session_activity_async(data_dir)
  try:
    async with contextlib.AsyncExitStack() as runtime:
      # Ends before the chat reports the turn done, when open gauges reread.
      runtime.enter_context(spending_allowance(provider_id, data_dir))
      if provider_id == "mobius":
        from app.providers import mobius_runtime_snapshot
        agent_settings = dict(agent_settings or {})
        snapshot = await runtime.enter_async_context(mobius_runtime_snapshot(
          data_dir, agent_settings.get("model"), agent_settings.get("effort"),
        ))
        if not snapshot.model:
          return {**prompt_not_sent_result(session_id),
                  "error": "This Möbius model is unavailable. Refresh models and choose a current model."}
        if helper_host_key is not None:
          from app.helper_hosts import setup_digest
          helper_host_key = replace(helper_host_key, setup=setup_digest(
            helper_host_key.setup, snapshot.declaration,
          ))
        agent_settings.update(model=snapshot.model, effort=snapshot.effort)
        base_env = {**base_env, "MOBIUS_AGENT_MODEL": snapshot.model}
        provider_config_overrides = snapshot.config_overrides
      return await _run_codex_sdk_turn(
        user_message=user_message,
        session_id=session_id,
        base_env=base_env,
        cwd=cwd,
        chat_id=chat_id,
        bc=bc,
        pending_questions=pending_questions,
        db=db,
        agent_settings=agent_settings,
        system_prompt=system_prompt,
        resumed_context=resumed_context,
        fork_from=fork_from,
        should_abort=should_abort,
        retire_native_goal=retire_native_goal,
        run_policy=run_policy,
        connector_plan=connector_plan,
        provider_id=provider_id,
        provider_config_overrides=provider_config_overrides,
        data_dir=data_dir,
        coordination_enabled=coordination_enabled,
        helper_host_key=helper_host_key,
        compaction_refresh=compaction_refresh,
        app_room=app_room,
        owner_turn=owner_turn,
      )
  finally:
    ownership.release()
    from app.file_cache import reclaim_provider_cache
    await reclaim_provider_cache("codex")


async def steer_into_active_turn(
  chat_id: str,
  message: str,
  user_msgs: list[dict] | None = None,
  consume_pending_cids: list[str] | None = None,
) -> bool:
  """Admit a durably-reserved message into the active Codex turn.

  Args:
    chat_id: Möbius chat identifier to look up in the registry.
    message: Text to inject into the in-flight turn.
    user_msgs: Durable queued rows to move into the transcript after provider
      acknowledgement.
    consume_pending_cids: Stable ids of those queued rows.

  Returns:
    True when the live handle accepted ownership of provider settlement.
  """
  current = registry.get_handle(chat_id, RunnerKind.CODEX_SDK)
  if not isinstance(current, ActiveCodexTurn):
    return False
  return await current.steer(
    message, user_msgs, consume_pending_cids,
  )
