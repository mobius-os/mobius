"""SDK-bump contract tests for the Codex AskUserQuestion bridge.

The bridge (`codex_sdk_runner._install_request_user_input_handler`)
monkey-patches `<AsyncCodex instance>._client._sync._approval_handler`.
Its startup check raises if the attribute is missing on the live
instance — a loud failure. What it does NOT catch:

  1. A future SDK that keeps the attribute name but ignores assignment
     (silent no-op via descriptor / __slots__). The model's
     AskUserQuestion calls would fall through to the SDK's default
     approval handler, the question card would never render, and the
     user would see a wedged turn — detectable only when a real user
     hits a clarifying question.

  2. The chain `_client._sync` itself being restructured (e.g. the SDK
     removes the sync-bridge accessor in favor of a different shape).
     The runner's attribute access would then raise AttributeError at
     startup, but only on the first chat that uses Codex.

These tests catch (1) and (2) at build time so a Codex SDK bump
(pinned in the Dockerfile to a specific commit SHA, but bumpable)
fails CI loudly rather than producing a silent runtime regression.
They do not catch the SDK renaming the JSON-RPC method
(`item/tool/requestUserInput`), which would wedge a turn the same way.

Earlier version of these tests probed `codex._client._sync` as a
module import and `CodexClient` as a class — neither matches what
the runner actually accesses. As a result both tests silently SKIPPED
in CI (the module didn't exist; pytest.importorskip swallowed it),
giving zero coverage of the contract they were named for. The current
file exercises the live instance path the runner actually uses.

See CLAUDE.md "Codex `_approval_handler` patch — known fragility" for
the broader context.
"""

import contextlib
import functools
import inspect
import json
import os
import shutil
import signal
import subprocess
import threading

import pytest


def _make_sync_handle():
  """Constructs the live object the runner patches.

  Mirrors what `_install_request_user_input_handler` reaches for:
  `AsyncCodex()._client._sync`. No network or subprocess — just
  instance construction. Skips cleanly if the SDK isn't installed
  (keeps the test useful on slim CI containers).
  """
  openai_codex = pytest.importorskip("openai_codex")
  ac = openai_codex.AsyncCodex()
  return ac._client._sync


def _make_async_handle():
  """Return the live async-client instance whose call bridge we replace."""
  openai_codex = pytest.importorskip("openai_codex")
  return openai_codex.AsyncCodex()._client


def test_codex_approval_handler_attribute_exists():
  """`_approval_handler` must exist on the live `_client._sync` object.

  If a SDK bump removes/renames it, `_install_request_user_input_handler`
  raises at the startup hasattr check — but only on the first Codex
  turn after deploy. This test surfaces the breakage at build time.
  """
  sync = _make_sync_handle()
  assert hasattr(sync, "_approval_handler"), (
    "openai_codex no longer exposes _approval_handler on "
    "AsyncCodex()._client._sync. The AskUserQuestion bridge in "
    "codex_sdk_runner.py will refuse to install at startup. Inspect "
    "the new SDK surface for the renamed hook and update "
    "_install_request_user_input_handler accordingly."
  )


def test_codex_approval_handler_assignment_takes_effect():
  """Monkey-patching `_approval_handler` must actually replace the slot.

  If a future SDK locks the attribute via __slots__, a property, or a
  descriptor that ignores plain assignment, our patch installs
  successfully but the original handler keeps running — the bridge
  silently no-ops. Verify the assignment is read-back-the-same on the
  live instance the runner targets.
  """
  sync = _make_sync_handle()
  original = sync._approval_handler
  sentinel = object()
  try:
    sync._approval_handler = sentinel
    assert sync._approval_handler is sentinel, (
      "Assignment to _approval_handler on AsyncCodex()._client._sync "
      "did not take effect — the SDK likely added a descriptor, "
      "__slots__, or property that blocks our bridge. The "
      "AskUserQuestion bridge would silently no-op; users would see "
      "wedged turns on clarifying questions."
    )
  finally:
    sync._approval_handler = original


def test_codex_async_call_bridge_assignment_takes_effect():
  """The per-chat executor must be installable on the pinned SDK instance."""
  client = _make_async_handle()
  original = client._call_sync

  async def replacement(_fn, /, *_args, **_kwargs):
    return "owned-executor"

  try:
    client._call_sync = replacement
    assert client._call_sync is replacement, (
      "Assignment to AsyncCodex()._client._call_sync did not take effect. "
      "Parked notification waits would fall back to asyncio's shared default "
      "executor and can take the shell and new chats offline."
    )
  finally:
    client._call_sync = original


def test_request_user_input_bridge_has_no_user_answer_timeout():
  """The Codex bridge must honor the AskUserQuestion no-timeout contract.

  A bounded ``Future.result(timeout=...)`` turns a slow human answer into an
  artificial expiry and makes the agent end the turn before the user can
  approve. Stop/cancel remains the explicit escape hatch.
  """
  import inspect
  from app import codex_sdk_runner

  source = inspect.getsource(codex_sdk_runner._install_request_user_input_handler)
  assert "fut.result()" in source
  assert "fut.result(timeout=" not in source
  assert "_BRIDGE_USER_ANSWER_TIMEOUT" not in source


def test_subagent_activity_is_natively_modeled_and_dispatched():
  """Persisted completion activity parses natively and reaches dispatch."""
  import inspect

  pytest.importorskip("openai_codex")
  from openai_codex.generated import v2_all
  schema = json.dumps(v2_all.ThreadItem.model_json_schema())
  assert getattr(v2_all, "SubAgentActivityThreadItem", None) is not None, (
    "The Codex SDK no longer exposes SubAgentActivityThreadItem. If upstream "
    "renamed/dropped it, resuming a thread with sub-agent history may raise "
    "again — decide the new handling before accepting the bump."
  )
  assert "subAgentActivity" in schema

  assert v2_all.SubAgentActivityKind("completed").value == "completed"
  completed = v2_all.SubAgentActivityThreadItem.model_validate({
    "type": "subAgentActivity",
    "id": "activity-1",
    "kind": "completed",
    "agentThreadId": "thread-1",
    "agentPath": "/root/reviewer",
  })
  assert completed.kind.value == "completed"
  with pytest.raises(ValueError):
    v2_all.SubAgentActivityThreadItem.model_validate({
      "type": "subAgentActivity",
      "id": "activity-2",
      "kind": "unknown-future-kind",
      "agentThreadId": "thread-2",
      "agentPath": "/root/reviewer",
    })

  from app import codex_sdk_runner

  sdk = codex_sdk_runner._sdk_imports()
  assert sdk["SubAgentActivityThreadItem"] is v2_all.SubAgentActivityThreadItem

  # The item is classified explicitly at the dispatch sites, not dropped by
  # fall-through.
  assert "SubAgentActivityThreadItem" in inspect.getsource(
    codex_sdk_runner._tool_start_event
  )
  assert "SubAgentActivityThreadItem" in inspect.getsource(
    codex_sdk_runner._tool_completed_events
  )


def test_context_compaction_item_is_available_to_the_runner():
  """Pin the canonical item lifecycle that makes Codex compaction visible.

  Current app-server v2 emits ``contextCompaction`` through item completion
  and suppresses the deprecated ``thread/compacted`` notification. A runtime
  bump that drops or renames this generated item must fail here rather than
  silently removing every compaction marker from the chat timeline.
  """
  pytest.importorskip("openai_codex")
  from openai_codex.generated import v2_all
  from app import codex_sdk_runner

  schema = json.dumps(v2_all.ThreadItem.model_json_schema())
  assert getattr(v2_all, "ContextCompactionThreadItem", None) is not None
  assert "contextCompaction" in schema
  assert codex_sdk_runner._sdk_imports()["ContextCompactionThreadItem"] is (
    v2_all.ContextCompactionThreadItem
  )


def test_native_image_view_item_is_wired_to_tool_dispatch():
  """Codex image inspection must not disappear from the visible transcript."""
  import inspect

  pytest.importorskip("openai_codex")
  from openai_codex.generated import v2_all
  from app import codex_sdk_runner

  assert getattr(v2_all, "ImageViewThreadItem", None) is not None
  assert codex_sdk_runner._sdk_imports()["ImageViewThreadItem"] is (
    v2_all.ImageViewThreadItem
  )
  assert "ImageViewThreadItem" in inspect.getsource(
    codex_sdk_runner._tool_start_event
  )
  assert "ImageViewThreadItem" in inspect.getsource(
    codex_sdk_runner._tool_completed_events
  )


def test_native_image_view_path_is_plain_text_before_sse_replay():
  """The SDK's root-model path must not poison every stream reconnect."""
  import json

  pytest.importorskip("openai_codex")
  from openai_codex.generated import v2_all
  from app import codex_sdk_runner

  item = v2_all.ImageViewThreadItem(
    id="image-1",
    path="/data/chats/chat-1/media/diagram.png",
    type="imageView",
  )
  event = codex_sdk_runner._tool_start_event(
    item, {"ImageViewThreadItem": v2_all.ImageViewThreadItem},
  )

  assert event == {
    "type": "tool_start",
    "tool": "ViewImage",
    "input": "/data/chats/chat-1/media/diagram.png",
  }
  assert json.loads(json.dumps(event)) == event


def test_lifecycle_notification_fields_and_status_enums_are_pinned():
  """Fail loudly if the generated lifecycle surface drifts under the runner."""
  pytest.importorskip("openai_codex")
  from openai_codex.generated import v2_all

  assert set(v2_all.ItemStartedNotification.model_fields) >= {
    "item", "started_at_ms", "thread_id", "turn_id",
  }
  assert (v2_all.ItemStartedNotification.model_fields["started_at_ms"].alias
          == "startedAtMs")
  assert set(v2_all.ItemCompletedNotification.model_fields) >= {
    "item", "completed_at_ms", "thread_id", "turn_id",
  }
  assert (v2_all.ItemCompletedNotification.model_fields["completed_at_ms"].alias
          == "completedAtMs")
  assert set(v2_all.ThreadStartedNotification.model_fields) == {"thread"}
  assert set(v2_all.ThreadStatusChangedNotification.model_fields) == {
    "status", "thread_id",
  }
  assert set(v2_all.CollabAgentToolCallThreadItem.model_fields) >= {
    "id", "tool", "sender_thread_id", "receiver_thread_ids", "agents_states",
  }
  collab_schema = json.dumps(v2_all.CollabAgentState.model_json_schema())
  for status in ("completed", "errored", "interrupted", "shutdown"):
    assert status in collab_schema
  thread_schema = json.dumps(v2_all.ThreadStatus.model_json_schema())
  for status in ("active", "idle", "systemError", "notLoaded"):
    assert status in thread_schema
  assert {item.value for item in v2_all.CollabAgentTool} >= {
    "spawnAgent", "sendInput", "resumeAgent",
  }
  assert {item.value for item in v2_all.SubAgentActivityKind} >= {
    "started", "interacted", "interrupted", "completed",
  }


def test_web_search_results_are_native_to_the_pinned_sdk():
  """The exact SDK pin must carry result URLs without a runtime schema patch."""
  pytest.importorskip("openai_codex")
  from openai_codex.generated import v2_all

  assert "results" in v2_all.WebSearchThreadItem.model_fields
  payload = v2_all.ItemCompletedNotification.model_validate({
    "completedAtMs": 1,
    "threadId": "thread-1",
    "turnId": "turn-1",
    "item": {
      "id": "search-1",
      "type": "webSearch",
      "query": "Möbius parity",
      "results": [{
        "title": "Structured search result",
        "url": "https://example.test/result",
      }],
    },
  })
  item = payload.item.root
  assert getattr(item, "results") == [{
    "title": "Structured search result",
    "url": "https://example.test/result",
  }]
  from app.codex_events import _web_search_sources

  assert _web_search_sources(item) == [{
    "title": "Structured search result",
    "url": "https://example.test/result",
  }]


def test_cache_write_usage_is_native_to_the_pinned_sdk():
  """The exact SDK pin must carry cache-write usage as a typed field."""
  pytest.importorskip("openai_codex")
  from openai_codex.generated import v2_all
  from app import codex_sdk_runner

  assert "cache_write_input_tokens" in v2_all.TokenUsageBreakdown.model_fields
  breakdown = {
    "inputTokens": 100,
    "cachedInputTokens": 10,
    "cacheWriteInputTokens": 60,
    "outputTokens": 20,
    "reasoningOutputTokens": 5,
    "totalTokens": 120,
  }
  payload = v2_all.ThreadTokenUsageUpdatedNotification.model_validate({
    "threadId": "thread-1",
    "turnId": "turn-1",
    "tokenUsage": {
      "last": breakdown,
      "total": breakdown,
      "modelContextWindow": 1_050_000,
    },
  })
  last = payload.token_usage.last
  assert last.cache_write_input_tokens == 60
  assert codex_sdk_runner.normalize_codex_usage(
    payload.token_usage,
    payload.token_usage,
  )["cache_creation_input_tokens"] == 60


def test_turn_terminal_status_and_message_phase_contracts_are_pinned():
  """The runner must not confuse a terminal envelope with a final answer."""
  pytest.importorskip("openai_codex")
  from openai_codex.generated import v2_all

  assert {item.value for item in v2_all.TurnStatus} == {
    "completed", "interrupted", "failed", "inProgress",
  }
  assert {item.value for item in v2_all.MessagePhase} == {
    "commentary", "partial_answer", "final_answer",
  }
  assert v2_all.Turn.model_fields["status"].annotation is v2_all.TurnStatus
  phase_annotation = v2_all.AgentMessageThreadItem.model_fields["phase"].annotation
  assert v2_all.MessagePhase in getattr(phase_annotation, "__args__", ())


@pytest.mark.parametrize(
  "phases, succeeds",
  [
    (["partial_answer"], False),
    (["final_answer", "partial_answer"], False),
    (["partial_answer", "final_answer"], True),
  ],
)
def test_native_partial_answer_never_substitutes_for_a_final_answer(phases, succeeds):
  """Accept the SDK's new phase without weakening last-message completion."""
  from openai_codex.generated import v2_all
  from app import codex_sdk_runner
  from app.codex_events import _codex_terminal_error

  sdk = codex_sdk_runner._sdk_imports()
  turn = v2_all.Turn.model_validate({
    "id": "turn-partial",
    "status": "completed",
    "items": [
      {
        "id": f"message-{index}",
        "type": "agentMessage",
        "text": "An answer fragment.",
        "phase": phase,
      }
      for index, phase in enumerate(phases)
    ],
  })
  error, status, last_phase = _codex_terminal_error(
    turn, sdk,
    interrupt_requested=False,
    completed_message_phases=["final_answer"],
  )
  assert (error is None) is succeeds
  assert status == "completed"
  assert last_phase == phases[-1]
  with pytest.raises(ValueError):
    v2_all.MessagePhase("unknown-future-phase")


def test_reasoning_effort_enum_tolerates_unknown_efforts():
  """Lock in the forgiving ReasoningEffort enum that unblocked models()/resume.

  The 0.144.x generated enum was strict (none/minimal/low/medium/high/xhigh)
  and rejected efforts the CLI advertises for newer models (e.g. gpt-5.6-sol's
  `max`/`ultra`), breaking codex.models() and ThreadResumeResponse validation.
  rust-v0.145.0-alpha.13 made it a forgiving `str, Enum` with a `_missing_`
  hook. If a future SDK reverts to a strict enum, this fails loudly.
  """
  pytest.importorskip("openai_codex")
  from openai_codex.types import ReasoningEffort

  for value in ("high", "xhigh", "max", "ultra", "persistent", "some-future-effort"):
    assert ReasoningEffort(value).value == value


def test_transport_closed_error_is_still_exposed_by_the_sdk():
  """_is_transport_death decides whether an error reaches the owner at all.

  It binds to this class by isinstance, and a stop that SIGTERMs the turn's
  process group is reclassified as a clean interrupt only when the raised
  exception is one. If a future SDK renames or drops the symbol, the runner
  would stop recognizing its own teardown and go back to publishing a raw
  provider error over the pause note — so fail here first.
  """
  pytest.importorskip("openai_codex")
  from openai_codex.errors import CodexError, TransportClosedError

  assert issubclass(TransportClosedError, CodexError)
  # Not a RuntimeError: the runner relies on that to keep provider
  # ErrorNotifications (reraised as plain RuntimeErrors) out of this branch.
  assert not issubclass(TransportClosedError, RuntimeError)


def test_native_goal_resume_sdk_contract_is_pinned():
  """Fail at build time if Codex moves the goal lifecycle Möbius relies on."""
  pytest.importorskip("openai_codex")
  from openai_codex import AsyncCodex
  from openai_codex._goal import (
    _AsyncGoalNotificationStream,
    _GoalOperationState,
  )
  from openai_codex.errors import InvalidRequestError
  from openai_codex.generated.v2_all import (
    ThreadGoalGetResponse,
    ThreadGoalStatus,
  )

  client = AsyncCodex()._client
  for method in (
    "request",
    "register_goal_operation",
    "unregister_goal_operation",
    "start_goal_operation",
    "next_goal_notification",
    "cancel_goal_operation",
    "thread_goal_clear",
    "thread_goal_set",
    "turn_steer",
  ):
    assert callable(getattr(client, method, None)), (
      f"openai_codex removed AsyncCodex._client.{method}; update the native "
      "goal adapter before accepting this SDK bump"
    )
  assert _AsyncGoalNotificationStream is not None
  assert issubclass(InvalidRequestError, Exception)
  assert list(inspect.signature(_AsyncGoalNotificationStream).parameters)[:4] == [
    "state", "next_notification", "unregister", "cancel_goal",
  ]
  state = _GoalOperationState(thread_id="contract-thread")
  for method in (
    "active_turn",
    "wait_for_start",
    "finish",
    "wake_notification_reader",
  ):
    assert callable(getattr(state, method, None))
  assert hasattr(state, "_condition")
  assert hasattr(state, "_failure")
  assert set(ThreadGoalGetResponse.model_fields) == {"goal"}
  assert {status.value for status in ThreadGoalStatus} == {
    "active", "paused", "blocked", "usageLimited", "budgetLimited", "complete",
  }


def test_native_image_generation_contract_is_imported_and_translated():
  v = pytest.importorskip('openai_codex.generated.v2_all')
  from app import codex_sdk_runner

  sdk = codex_sdk_runner._sdk_imports()
  assert sdk['ImageGenerationThreadItem'] is v.ImageGenerationThreadItem
  assert set(v.ImageGenerationThreadItem.model_fields) >= {
    'id', 'status', 'result', 'revised_prompt', 'saved_path', 'failure',
  }
  item = v.ImageGenerationThreadItem(
    id='image-call', type='imageGeneration', status='completed',
    result='private-base64-not-for-chat', savedPath='/private/image.png',
  )
  assert codex_sdk_runner._tool_start_event(item, sdk)['tool'] == 'ImageGen'
  events = codex_sdk_runner._tool_completed_events(item, sdk)
  assert events[0]['output_exit_code'] == 0
  assert 'private' not in json.dumps(events)
  assert events[-1] == {'type': 'tool_end'}


def test_image_prompt_known_only_at_completion_becomes_the_bounded_step_input():
  v = pytest.importorskip('openai_codex.generated.v2_all')
  from app import codex_sdk_runner

  sdk = codex_sdk_runner._sdk_imports()
  started = v.ImageGenerationThreadItem(
    id='image-call', type='imageGeneration', status='in_progress', result='',
  )
  assert codex_sdk_runner._tool_start_event(started, sdk)['input'] == ''
  prompt = 'A red fox curled up in   fresh snow. ' * 12
  completed = v.ImageGenerationThreadItem(
    id='image-call', type='imageGeneration', status='completed', result='',
    revisedPrompt=prompt,
  )
  backfill = codex_sdk_runner._tool_completed_events(completed, sdk)[0]
  assert backfill['type'] == 'tool_input'
  # Whitespace collapses and the alt text stays a description, not a page.
  assert len(backfill['input']) == 200 and backfill['input'].endswith('…')
  assert backfill['input'].startswith('A red fox curled up in fresh snow.')


def _codex_on_a_scratch_home(tmp_path):
  """The installed Codex, and an environment that holds no sign-in: nothing
  but PATH is inherited, because Codex uses an API key it finds there."""
  codex_bin = shutil.which("codex")
  if codex_bin is None or shutil.which("setsid") is None:
    pytest.skip("needs the Codex CLI and setsid")
  home = tmp_path / "codex-home"
  home.mkdir(exist_ok=True)
  return codex_bin, {"PATH": os.environ["PATH"], "HOME": str(home), "CODEX_HOME": str(home)}


def _start_codex(tmp_path, overrides):
  """Launch the app-server as a chat turn does: its reply to the handshake and
  what it logged. No model is called."""
  from app.codex_sdk_runner import _codex_app_server_launch_args

  codex_bin, env = _codex_on_a_scratch_home(tmp_path)
  log = tmp_path / "codex.log"
  with log.open("w") as stderr, subprocess.Popen(
    _codex_app_server_launch_args(codex_bin, overrides),
    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr,
    text=True, cwd=tmp_path, env=env,
  ) as server:
    # The launch command leads its own process group; stop all of it.
    stop = functools.partial(os.killpg, server.pid, signal.SIGKILL)
    hung = threading.Timer(60, stop)
    hung.start()
    try:
      # Input stays open until the reply: Codex drops a request it has not
      # answered when its input closes.
      with contextlib.suppress(BrokenPipeError):
        server.stdin.write(json.dumps({"id": 1, "method": "initialize", "params": {
          "clientInfo": {"name": "mobius-contract", "version": "1"},
        }}) + "\n")
        server.stdin.flush()
      reply = server.stdout.readline()
    finally:
      hung.cancel()
      with contextlib.suppress(ProcessLookupError):
        stop()
  return reply, log.read_text(encoding="utf-8")


def _mobius_model_overrides(tmp_path):
  from app.providers import get_provider

  codex_bin, env = _codex_on_a_scratch_home(tmp_path)
  catalog = tmp_path / "catalog.json"
  catalog.write_text(subprocess.run(
    [codex_bin, "debug", "models", "--bundled"], env=env,
    capture_output=True, text=True, timeout=60, check=True,
  ).stdout, encoding="utf-8")
  return get_provider("mobius").codex_config_overrides(catalog)


def _app_model_overrides(tmp_path, monkeypatch):
  from app import providers

  monkeypatch.setattr(providers.AppModelProvider, "_runtime_home", lambda self, _data_dir: tmp_path)
  provider = providers.AppModelProvider(4242, {
    "name": "Example", "default_model": "example/flash",
    "models": [{"id": "example/flash", "label": "Flash"}],
  })
  providers._write_responses_catalog(provider._catalog_path(), provider.declaration)
  return provider.codex_config_overrides()


def _confined_agent_overrides(tmp_path):
  from app.agent_roles import AgentRole, Room
  from app.codex_sdk_runner import _codex_goal_brief_hook_override, _codex_owner_card_hook_override

  room = Room.for_run(
    AgentRole("tools", ("web",), "Looks things up."), chat_dir=tmp_path,
    scratch=tmp_path, storage_dir=tmp_path, outbox=tmp_path,
  )
  return [
    *room.codex_overrides([]),
    _codex_owner_card_hook_override(), _codex_goal_brief_hook_override(),
  ]


@pytest.mark.parametrize("launch", [
  "chat", "mobius_chat", "app_model_chat", "confined_agent", "tools_off",
])
def test_codex_starts_with_every_setting_mobius_passes(launch, tmp_path, monkeypatch):
  """Codex refuses to start on one setting it does not know, so a release that
  renames or drops any of these stops every turn, not just that feature."""
  from app.codex_sdk_runner import _codex_config_overrides, _codex_platform_hook_overrides
  from app.providers import CODEX_NATIVE_HELPERS_OFF, CODEX_TOOLS_OFF

  if launch == "tools_off":
    overrides = [*CODEX_NATIVE_HELPERS_OFF, *CODEX_TOOLS_OFF]
  elif launch == "confined_agent":
    overrides = [*_codex_config_overrides(), *_confined_agent_overrides(tmp_path)]
  else:
    overrides = [*_codex_config_overrides(), *_codex_platform_hook_overrides()]
    if launch == "mobius_chat":
      overrides += _mobius_model_overrides(tmp_path)
    elif launch == "app_model_chat":
      overrides += _app_model_overrides(tmp_path, monkeypatch)
  reply, log = _start_codex(tmp_path, overrides)
  assert '"userAgent"' in reply, log


def test_codex_refuses_to_start_on_a_setting_it_does_not_know(tmp_path):
  # What makes the test above able to fail. If Codex goes back to ignoring
  # unknown settings, a renamed switch turns silently into a no-op instead.
  reply, log = _start_codex(tmp_path, ["features.mobius_no_such_feature=false"])
  assert reply == ""
  assert "mobius_no_such_feature" in log
