from app.chat_writer import create_chat
import asyncio
import contextlib
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from enum import Enum
from types import SimpleNamespace

import pytest

from app import (
  codex_events,
  codex_sdk_runner,
  connectors as connector_core,
  models,
  platform_tools,
)
from app.agent_lifecycle import normalize_chat_event
from app.database import SessionLocal
from app.runner_registry import RunnerKind, registry


@pytest.fixture(autouse=True)
def platform_hook_discovery(monkeypatch):
  """Supply hook discovery for lifecycle fakes without skipping trust checks.

  These tests fake threads and turns, not the app-server discovery transport.
  The dedicated hook modules exercise missing, foreign and untrusted hooks.
  """
  import tomllib
  original = codex_sdk_runner._codex_platform_hook_thread_config

  async def discover(codex, sdk, cwd, config, required, *, optional=()):
    hooks = []
    for override in [*required, *optional]:
      ((event, groups),) = tomllib.loads(override)["hooks"].items()
      group = groups[0]
      hooks.append(SimpleNamespace(
        source="sessionFlags", handler_type="command",
        event_name=event[0].lower() + event[1:],
        command=group["hooks"][0]["command"], matcher=group["matcher"],
        timeout_sec=group["hooks"][0]["timeout"],
        key=event, current_hash=f"test-{event}",
      ))

    class Client:
      async def request(self, method, params, response_model):
        assert method == "hooks/list" and params == {"cwds": [cwd]}
        return SimpleNamespace(data=[SimpleNamespace(hooks=hooks)])

    return await original(
      SimpleNamespace(_client=Client()), {"HooksListResponse": object},
      cwd, config, required, optional=optional,
    )

  monkeypatch.setattr(codex_sdk_runner, "_codex_platform_hook_thread_config", discover)


def test_codex_home_fallback_follows_data_dir_without_overriding_provider_env():
  missing = {}
  codex_sdk_runner._ensure_codex_home(missing, "/srv/mobius-data")
  assert missing == {"CODEX_HOME": "/srv/mobius-data/cli-auth/codex"}

  explicit = {"CODEX_HOME": "/provider-owned/codex"}
  codex_sdk_runner._ensure_codex_home(explicit, "/srv/mobius-data")
  assert explicit == {"CODEX_HOME": "/provider-owned/codex"}


# Mirrors the installed SDK:
# - ErrorNotification: /usr/local/lib/python3.12/site-packages/openai_codex/generated/v2_all.py:6958
# - CodexRpcError: /usr/local/lib/python3.12/site-packages/openai_codex/errors.py:24
# - InvalidParamsError: /usr/local/lib/python3.12/site-packages/openai_codex/errors.py:40

try:
  from openai_codex.errors import (
    TransportClosedError as _SdkTransportClosedError,
  )
except ImportError:  # pragma: no cover - SDK is an optional install
  # openai-codex is installed in its own Docker step, not via
  # requirements.txt, so this module must still import without it. The real
  # symbol's continued existence is pinned by test_codex_sdk_contract, which
  # is where its disappearance should be reported.
  class _SdkTransportClosedError(Exception):
    pass


class _FakeBroadcast:
  def __init__(self):
    self.events: list[dict] = []
    self.lifecycle_events: list[dict] = []

  def publish(self, event: dict) -> None:
    self.events.append(event)

  def record_lifecycle(self, event: dict) -> None:
    self.lifecycle_events.append(event)


class _FakeSteerSink:
  def __init__(self):
    self.bc = _FakeBroadcast()
    self.cuts: list[tuple[list[dict], list[str]]] = []

  async def commit_steer_cut(self, user_msgs, consume_pending_cids):
    self.cuts.append((list(user_msgs), list(consume_pending_cids)))
    return {
      "stored_messages": list(user_msgs),
      "pending": [],
    }


class _FakeCodexConfig:
  def __init__(self, **kwargs):
    self.kwargs = kwargs


class _FakeApprovalMode:
  auto_review = "auto_review"
  deny_all = "deny_all"


class _FakeSandbox:
  read_only = "read-only"
  workspace_write = "workspace-write"
  full_access = "full-access"


class _FakeReasoningEffort:
  """Callable enum stand-in so `ReasoningEffort(str)` works in tests."""
  def __call__(self, value):
    return value


class _FakeReasoningSummary:
  """Callable enum/model stand-in so `ReasoningSummary(str)` works in tests."""
  def __call__(self, value):
    return value


class _FakeMessagePhase(Enum):
  commentary = "commentary"
  final_answer = "final_answer"


class _FakeTurnStatus(Enum):
  completed = "completed"
  interrupted = "interrupted"
  failed = "failed"
  in_progress = "inProgress"


class _FakeThreadGoalStatus(Enum):
  active = "active"
  paused = "paused"
  blocked = "blocked"
  usage_limited = "usageLimited"
  budget_limited = "budgetLimited"
  complete = "complete"


class _FakeGoalState:
  def __init__(self, thread_id: str, notifications=None, *, started=False):
    self.thread_id = thread_id
    self.logical_turn_id = "goal-turn" if started else None
    self._current_turn_id = "physical-turn" if started else None
    self.notifications = list(notifications or [])
    self.finished = False
    self.woken = False
    self.status = None

  def start(self):
    self.logical_turn_id = "goal-turn"
    self._current_turn_id = "physical-turn"

  def wait_for_start(self, _timeout: float):
    return self.logical_turn_id

  def current_turn(self):
    return self._current_turn_id

  def active_turn(self, *, after=None):
    if self.finished:
      return None
    if self._current_turn_id != after:
      return self._current_turn_id
    return None

  def finish(self):
    self.finished = True
    self._current_turn_id = None

  def wake_notification_reader(self):
    self.woken = True


class _FakeAsyncGoalNotificationStream:
  def __init__(
    self, state, _next_notification, unregister, _cancel_goal,
  ):
    self.state = state
    self.unregister = unregister

  async def __aiter__(self):
    for notification in self.state.notifications:
      yield notification
    self.unregister()


class _FakeGoalClient:
  def __init__(self, goal=None):
    self.goal = goal
    self.state: _FakeGoalState | None = None
    self.register_calls: list[str] = []
    self.start_calls: list[tuple[str, str]] = []
    self.set_calls: list[tuple[str, _FakeThreadGoalStatus]] = []
    self.clear_calls: list[str] = []
    self.steer_calls: list[tuple[str, str, str]] = []
    self.cancel_calls: list[_FakeGoalState] = []
    self.unregister_calls: list[_FakeGoalState] = []

  async def request(self, method, params, *, response_model):
    assert method == "thread/goal/get"
    assert params == {"threadId": "thread-1"}
    assert response_model is not None
    return SimpleNamespace(goal=self.goal)

  def register_goal_operation(self, thread_id):
    self.register_calls.append(thread_id)
    self.state = _FakeGoalState(thread_id)
    self.state.status = self.goal.status
    return self.state

  async def start_goal_operation(self, thread_id, objective):
    self.start_calls.append((thread_id, objective))
    self.state = _FakeGoalState(
      thread_id, _goal_completion_notifications(), started=True,
    )
    return self.state, self.state.logical_turn_id

  async def thread_goal_set(self, thread_id, *, status=None, objective=None):
    assert objective is None
    self.set_calls.append((thread_id, status))
    assert self.state is not None
    self.state.start()
    self.state.notifications = _goal_completion_notifications()
    return SimpleNamespace()

  async def thread_goal_clear(self, thread_id):
    self.clear_calls.append(thread_id)
    self.goal = None
    return SimpleNamespace(cleared=True)

  async def turn_steer(self, thread_id, expected_turn_id, message):
    self.steer_calls.append((thread_id, expected_turn_id, message))

  async def next_goal_notification(self, _state):
    raise AssertionError("fake goal stream reads its state directly")

  async def cancel_goal_operation(self, state):
    self.cancel_calls.append(state)

  def unregister_goal_operation(self, state):
    self.unregister_calls.append(state)


def _goal_completion_notifications():
  completed = SimpleNamespace(id="goal-turn", usage=None, error=None)
  return [SimpleNamespace(
    method="turn/completed",
    payload=_FakeTurnCompletedNotification(completed),
  )]


class _FakeTurnCompletedNotification:
  def __init__(self, turn):
    self.turn = turn


class _FakeTurnHandle:
  def __init__(
    self,
    notifications=None,
    steer_exc: Exception | None = None,
    interrupt_exc: Exception | None = None,
    stream_exc: Exception | None = None,
    turn_id: str | None = None,
  ):
    if turn_id is not None:
      # The SDK's AsyncTurnHandle carries the accepted turn's stable id.
      self.id = turn_id
    self._notifications = notifications or []
    self._steer_exc = steer_exc
    self._interrupt_exc = interrupt_exc
    self._stream_exc = stream_exc
    self.steered: list[str] = []
    self.interrupt_calls = 0

  async def stream(self):
    for notification in self._notifications:
      yield notification
    if self._stream_exc is not None:
      raise self._stream_exc

  async def steer(self, message: str):
    if self._steer_exc is not None:
      raise self._steer_exc
    self.steered.append(message)

  async def interrupt(self):
    self.interrupt_calls += 1
    if self._interrupt_exc is not None:
      raise self._interrupt_exc


class _FakeThread:
  def __init__(self, thread_id: str, turn_handle: _FakeTurnHandle):
    self.id = thread_id
    self._turn_handle = turn_handle
    self.turn_args = None
    self.turn_kwargs = None

  async def turn(self, *args, **kwargs):
    self.turn_args = args
    self.turn_kwargs = kwargs
    return self._turn_handle


def _fake_sdk(async_codex_cls):
  class _Dummy:  # pragma: no cover - identity only
    pass

  class _FakeErrorNotification:
    def __init__(
      self,
      error,
      thread_id: str,
      turn_id: str,
      will_retry: bool,
    ):
      self.error = error
      self.thread_id = thread_id
      self.turn_id = turn_id
      self.will_retry = will_retry

  class _FakeInvalidParamsError(RuntimeError):
    def __init__(self, code: int, message: str, data=None):
      super().__init__(f"JSON-RPC error {code}: {message}")
      self.code = code
      self.message = message
      self.data = data

  class _FakeInvalidRequestError(RuntimeError):
    def __init__(self, code: int, message: str, data=None):
      super().__init__(f"JSON-RPC error {code}: {message}")
      self.code = code
      self.message = message
      self.data = data

  class _FakeCodexRpcError(RuntimeError):
    def __init__(self, code: int, message: str, data=None):
      super().__init__(f"JSON-RPC error {code}: {message}")
      self.code = code
      self.message = message
      self.data = data

  class _FakePersonality:
    none = "none"

  return {
    "AccountRateLimitsUpdatedNotification": _Dummy,
    "AgentMessageDeltaNotification": _Dummy,
    "AgentMessageThreadItem": _Dummy,
    "ApprovalMode": _FakeApprovalMode,
    "AsyncCodex": async_codex_cls,
    "AsyncGoalNotificationStream": _FakeAsyncGoalNotificationStream,
    "CodexConfig": _FakeCodexConfig,
    "CodexRpcError": _FakeCodexRpcError,
    "CommandExecutionOutputDeltaNotification": _Dummy,
    "CommandExecutionThreadItem": _Dummy,
    "CollabAgentToolCallThreadItem": _Dummy,
    "ContextCompactedNotification": _Dummy,
    "ContextCompactionThreadItem": _Dummy,
    "DynamicToolCallThreadItem": _Dummy,
    "ErrorNotification": _FakeErrorNotification,
    "FileChangePatchUpdatedNotification": _Dummy,
    "FileChangeThreadItem": _Dummy,
    "ImageViewThreadItem": type("_FakeImageViewThreadItem", (), {}),
    "InvalidParamsError": _FakeInvalidParamsError,
    "InvalidRequestError": _FakeInvalidRequestError,
    "Personality": _FakePersonality,
    "ReasoningEffort": _FakeReasoningEffort(),
    "ReasoningSummary": _FakeReasoningSummary(),
    "Sandbox": _FakeSandbox,
    "SubAgentActivityThreadItem": _Dummy,
    "ThreadStartedNotification": _Dummy,
    "ThreadStatusChangedNotification": _Dummy,
    "ItemCompletedNotification": _Dummy,
    "ItemGuardianApprovalReviewCompletedNotification": _Dummy,
    "ItemGuardianApprovalReviewStartedNotification": _Dummy,
    "ItemStartedNotification": _Dummy,
    "MessagePhase": _FakeMessagePhase,
    "McpToolCallThreadItem": _Dummy,
    "ReasoningSummaryTextDeltaNotification": _Dummy,
    "ReasoningTextDeltaNotification": _Dummy,
    "ThreadTokenUsageUpdatedNotification": _Dummy,
    "ThreadGoalGetResponse": type("ThreadGoalGetResponse", (), {}),
    "ThreadGoalStatus": _FakeThreadGoalStatus,
    "TransportClosedError": _SdkTransportClosedError,
    "TurnCompletedNotification": _FakeTurnCompletedNotification,
    "TurnStatus": _FakeTurnStatus,
    "WebSearchThreadItem": _Dummy,
  }


def test_stamp_tool_use_id_uses_stable_item_id():
  # Every Codex ThreadItem carries a stable `id` (same id on ItemStarted /
  # ItemCompleted for one tool call); _stamp_tool_use_id threads it onto the
  # tool event so a large output can be reduced + fetched by id (contract rule
  # 6). A fake without an id is left unstamped, so event shape is unchanged.
  from types import SimpleNamespace

  event = {"type": "tool_output", "content": "x"}
  codex_sdk_runner._stamp_tool_use_id(event, SimpleNamespace(id="item_42"))
  assert event["tool_use_id"] == "item_42"

  untagged = {"type": "tool_output", "content": "x"}
  codex_sdk_runner._stamp_tool_use_id(untagged, SimpleNamespace())
  assert "tool_use_id" not in untagged

  null_id = {"type": "tool_output", "content": "x"}
  codex_sdk_runner._stamp_tool_use_id(null_id, SimpleNamespace(id=None))
  assert "tool_use_id" not in null_id


def test_tool_completed_events_emit_output_before_end():
  class CommandExecutionThreadItem:
    def __init__(self, output: str, exit_code: int = 0):
      self.aggregated_output = output
      self.exit_code = exit_code

  sdk = {"CommandExecutionThreadItem": CommandExecutionThreadItem}
  sdk.update({
    "FileChangeThreadItem": type("FileChangeThreadItem", (), {}),
    "McpToolCallThreadItem": type("McpToolCallThreadItem", (), {}),
    "DynamicToolCallThreadItem": type("DynamicToolCallThreadItem", (), {}),
    "WebSearchThreadItem": type("WebSearchThreadItem", (), {}),
  })

  events = codex_sdk_runner._tool_completed_events(
    CommandExecutionThreadItem("hello\n"),
    sdk,
  )

  assert events == [
    {
      "type": "tool_output", "content": "hello",
      "output_complete": True, "output_exit_code": 0,
    },
    {"type": "tool_end"},
  ]

  assert codex_sdk_runner._tool_completed_events(
    CommandExecutionThreadItem("", exit_code=7), sdk,
  ) == [
    {
      "type": "tool_output", "content": "",
      "output_complete": True, "output_exit_code": 7,
    },
    {"type": "tool_end"},
  ]

  assert codex_sdk_runner._tool_completed_events(
    CommandExecutionThreadItem(""),
    sdk,
    streamed_command_output="first chunk\nsecond chunk\n",
  ) == [
    {
      "type": "tool_output", "content": "first chunk\nsecond chunk",
      "output_complete": True, "output_exit_code": 0,
    },
    {"type": "tool_end"},
  ]


@pytest.mark.parametrize("status", ["completed", "failed"])
def test_mcp_completion_preserves_result_body_even_when_tool_refuses(status):
  """Real SDK failures may have result.content but no transport error."""
  v2 = pytest.importorskip("openai_codex.generated.v2_all")
  result = {"content": [{"type": "text", "text":
    "Task edits were saved, but no open claims are held by this Goal."}]}
  item = v2.McpToolCallThreadItem.model_validate({
    "type": "mcpToolCall", "id": "goal-refusal", "server": "mobius_control",
    "tool": "update_goal", "arguments": {"complete": "Verified"},
    "status": status, "error": None, "result": result,
  })
  sdk = {name: getattr(v2, name) for name in (
    "CommandExecutionThreadItem", "FileChangeThreadItem", "McpToolCallThreadItem",
  )}
  events = codex_events._tool_completed_events(item, sdk)
  assert events[-1] == {"type": "tool_end"}
  output = events[0]
  assert output["output_complete"] is True
  assert output["output_exit_code"] == (1 if status == "failed" else 0)
  assert "Task edits were saved" in output["content"]


def test_mcp_transport_error_is_preserved_without_a_result():
  v2 = pytest.importorskip("openai_codex.generated.v2_all")
  item = v2.McpToolCallThreadItem.model_validate({
    "type": "mcpToolCall", "id": "transport-error", "server": "mobius_control",
    "tool": "update_goal", "arguments": {}, "status": "failed",
    "error": {"message": "Connection closed"}, "result": None,
  })
  sdk = {name: getattr(v2, name) for name in (
    "CommandExecutionThreadItem", "FileChangeThreadItem", "McpToolCallThreadItem",
  )}
  output = codex_events._tool_completed_events(item, sdk)[0]
  assert output["output_exit_code"] == 1
  assert "Connection closed" in output["content"]


def test_dynamic_tool_completion_marks_its_authoritative_result():
  class DynamicToolCallThreadItem:
    def __init__(self, status="completed"):
      self.content_items = [{"type": "text", "text": "done"}]
      self.status = status

  sdk = {
    "CommandExecutionThreadItem": type("CommandExecutionThreadItem", (), {}),
    "FileChangeThreadItem": type("FileChangeThreadItem", (), {}),
    "McpToolCallThreadItem": type("McpToolCallThreadItem", (), {}),
    "DynamicToolCallThreadItem": DynamicToolCallThreadItem,
    "WebSearchThreadItem": type("WebSearchThreadItem", (), {}),
  }
  assert codex_sdk_runner._tool_completed_events(
    DynamicToolCallThreadItem(), sdk,
  ) == [
    {
      "type": "tool_output",
      "content": '[\n  {\n    "type": "text",\n    "text": "done"\n  }\n]',
      "output_complete": True,
    },
    {"type": "tool_end"},
  ]
  assert codex_sdk_runner._tool_completed_events(
    DynamicToolCallThreadItem("failed"), sdk,
  )[0]["output_exit_code"] == 1


def test_native_image_view_item_uses_shared_view_image_activity():
  class ImageViewThreadItem:
    id = "image-1"
    path = "/data/chats/chat-1/media/diagram.png"

  sdk = {
    "ImageViewThreadItem": ImageViewThreadItem,
    "CommandExecutionThreadItem": type("CommandExecutionThreadItem", (), {}),
    "FileChangeThreadItem": type("FileChangeThreadItem", (), {}),
    "McpToolCallThreadItem": type("McpToolCallThreadItem", (), {}),
    "DynamicToolCallThreadItem": type("DynamicToolCallThreadItem", (), {}),
    "WebSearchThreadItem": type("WebSearchThreadItem", (), {}),
  }

  item = ImageViewThreadItem()
  assert codex_sdk_runner._tool_start_event(item, sdk) == {
    "type": "tool_start",
    "tool": "ViewImage",
    "input": "/data/chats/chat-1/media/diagram.png",
  }
  assert codex_sdk_runner._tool_completed_events(item, sdk) == [
    {"type": "tool_end"},
  ]


def test_websearch_completed_events_emit_sources_when_exposed():
  class WebSearchThreadItem:
    def __init__(self):
      self.results = [{
        "title": "Docs",
        "url": "https://example.com/docs",
        "snippet": "Search hit",
      }]

  sdk = {
    "CommandExecutionThreadItem": type("CommandExecutionThreadItem", (), {}),
    "FileChangeThreadItem": type("FileChangeThreadItem", (), {}),
    "McpToolCallThreadItem": type("McpToolCallThreadItem", (), {}),
    "DynamicToolCallThreadItem": type("DynamicToolCallThreadItem", (), {}),
    "WebSearchThreadItem": WebSearchThreadItem,
  }

  events = codex_sdk_runner._tool_completed_events(
    WebSearchThreadItem(), sdk,
  )

  assert events == [
    {"type": "tool_sources", "sources": [{
      "title": "Docs",
      "url": "https://example.com/docs",
      "snippet": "Search hit",
    }]},
    {"type": "tool_end"},
  ]


def test_websearch_completed_events_noop_when_sdk_exposes_no_sources():
  class WebSearchThreadItem:
    query = "latest news"
    action = None

  sdk = {
    "CommandExecutionThreadItem": type("CommandExecutionThreadItem", (), {}),
    "FileChangeThreadItem": type("FileChangeThreadItem", (), {}),
    "McpToolCallThreadItem": type("McpToolCallThreadItem", (), {}),
    "DynamicToolCallThreadItem": type("DynamicToolCallThreadItem", (), {}),
    "WebSearchThreadItem": WebSearchThreadItem,
  }

  events = codex_sdk_runner._tool_completed_events(
    WebSearchThreadItem(), sdk,
  )

  # The real query lands on completion, so it is backfilled as tool_input even
  # when the SDK exposed no result sources.
  assert events == [
    {"type": "tool_input", "input": "latest news"},
    {"type": "tool_end"},
  ]


def test_websearch_completed_events_backfill_query_and_sources():
  class WebSearchThreadItem:
    query = "site:nodejs.org Node.js 24 LTS"
    results = [{"title": "Node", "url": "https://nodejs.org/x"}]

  sdk = {
    "CommandExecutionThreadItem": type("CommandExecutionThreadItem", (), {}),
    "FileChangeThreadItem": type("FileChangeThreadItem", (), {}),
    "McpToolCallThreadItem": type("McpToolCallThreadItem", (), {}),
    "DynamicToolCallThreadItem": type("DynamicToolCallThreadItem", (), {}),
    "WebSearchThreadItem": WebSearchThreadItem,
  }

  events = codex_sdk_runner._tool_completed_events(WebSearchThreadItem(), sdk)

  # Query backfill comes first, then sources, then end.
  assert events[0] == {
    "type": "tool_input", "input": "site:nodejs.org Node.js 24 LTS"}
  assert events[-1] == {"type": "tool_end"}
  assert {"type": "tool_sources", "sources": [
    {"title": "Node", "url": "https://nodejs.org/x"}]} in events


@pytest.mark.parametrize("action_type", ["openPage", "findInPage"])
def test_websearch_completed_events_extract_current_sdk_action_url(action_type):
  """The pinned SDK exposes visited source URLs on action.root, not results."""
  class WebSearchThreadItem:
    query = "Node.js releases"
    action = SimpleNamespace(root=SimpleNamespace(
      type=action_type,
      url="https://nodejs.org/en/blog/release/v24.0.0",
    ))

  sdk = {
    "CommandExecutionThreadItem": type("CommandExecutionThreadItem", (), {}),
    "FileChangeThreadItem": type("FileChangeThreadItem", (), {}),
    "McpToolCallThreadItem": type("McpToolCallThreadItem", (), {}),
    "DynamicToolCallThreadItem": type("DynamicToolCallThreadItem", (), {}),
    "WebSearchThreadItem": WebSearchThreadItem,
  }

  events = codex_sdk_runner._tool_completed_events(WebSearchThreadItem(), sdk)

  assert {"type": "tool_sources", "sources": [{
    "title": "https://nodejs.org/en/blog/release/v24.0.0",
    "url": "https://nodejs.org/en/blog/release/v24.0.0",
  }]} in events


def test_steer_closed_turn_releases_reserved_row_without_dropping_handle(
  monkeypatch,
):
  sdk = _fake_sdk(async_codex_cls=object)

  async def _scenario():
    sink = _FakeSteerSink()
    active_turn = codex_sdk_runner.ActiveCodexTurn(
      object(),
      _FakeTurnHandle(
        steer_exc=sdk["InvalidParamsError"](-32602, "turn is not running"),
      ),
      chat_id="chat-1",
      sink=sink,
    )
    registry.register(active_turn)
    accepted = await active_turn.steer(
      "ping",
      [{"role": "user", "content": "ping", "cid": "ping-cid"}],
      ["ping-cid"],
    )
    while active_turn.steer_in_flight:
      await asyncio.sleep(0)
    return accepted, sink, active_turn

  monkeypatch.setattr(codex_sdk_runner, "_sdk_imports", lambda: sdk)
  accepted, sink, active = asyncio.run(_scenario())
  assert accepted is True
  assert sink.cuts == []
  assert sink.bc.events == [{
    "type": "steer_delivery_failed",
    "consume_pending_cids": ["ping-cid"],
  }]
  # The runner lifecycle still owns unregistering the live handle. A failed
  # side-channel steer must not make Stop lose reachability to the main turn.
  assert registry.get_handle("chat-1", RunnerKind.CODEX_SDK) is active
  registry.unregister("chat-1", RunnerKind.CODEX_SDK)


def test_steer_provider_error_is_reported_as_queued_delivery_failure():
  async def _scenario():
    sink = _FakeSteerSink()
    active = codex_sdk_runner.ActiveCodexTurn(
      object(),
      _FakeTurnHandle(steer_exc=RuntimeError("real failure")),
      chat_id="chat-1",
      sink=sink,
    )
    registry.register(active)
    accepted = await active.steer(
      "ping",
      [{"role": "user", "content": "ping", "cid": "ping-cid"}],
      ["ping-cid"],
    )
    while active.steer_in_flight:
      await asyncio.sleep(0)
    registry.unregister("chat-1", RunnerKind.CODEX_SDK)
    return accepted, sink

  accepted, sink = asyncio.run(_scenario())
  assert accepted is True
  assert sink.cuts == []
  assert sink.bc.events[-1]["type"] == "steer_delivery_failed"


def test_steer_cut_failure_releases_reserved_row():
  class _FailingSink(_FakeSteerSink):
    async def commit_steer_cut(self, user_msgs, consume_pending_cids):
      del user_msgs, consume_pending_cids
      raise RuntimeError("writer unavailable")

  async def _scenario():
    sink = _FailingSink()
    active = codex_sdk_runner.ActiveCodexTurn(
      object(), _FakeTurnHandle(), chat_id="cut-failure", sink=sink,
    )
    registry.register(active)
    try:
      assert await active.steer(
        "ping",
        [{"role": "user", "content": "ping", "cid": "ping-cid"}],
        ["ping-cid"],
      ) is True
      while active.steer_in_flight:
        await asyncio.sleep(0)
      assert sink.bc.events == [{
        "type": "steer_delivery_failed",
        "consume_pending_cids": ["ping-cid"],
      }]
    finally:
      registry.unregister("cut-failure", RunnerKind.CODEX_SDK)

  asyncio.run(_scenario())


def test_concurrent_steer_is_refused_while_ack_is_pending():
  """Only the steer that atomically won admission reaches the provider."""
  async def _scenario() -> None:
    entered = asyncio.Event()
    release = asyncio.Event()

    class _BlockingTurn(_FakeTurnHandle):
      async def steer(self, message: str):
        self.steered.append(message)
        entered.set()
        await release.wait()

    turn = _BlockingTurn()
    sink = _FakeSteerSink()
    active = codex_sdk_runner.ActiveCodexTurn(
      object(), turn, chat_id="atomic-steer", sink=sink,
    )
    registry.register(active)
    try:
      assert await active.steer(
        "first",
        [{"role": "user", "content": "first", "cid": "first-cid"}],
        ["first-cid"],
      ) is True
      await asyncio.wait_for(entered.wait(), timeout=1)
      assert active.steer_in_flight
      settlement = active._steer_attempt.task
      assert await active.steer(
        "second",
        [{"role": "user", "content": "second", "cid": "second-cid"}],
        ["second-cid"],
      ) is False
      assert turn.steered == ["first"]

      release.set()
      await asyncio.wait_for(settlement, timeout=1)
      assert not active.steer_in_flight
      assert sink.cuts == [(
        [{"role": "user", "content": "first", "cid": "first-cid"}],
        ["first-cid"],
      )]
    finally:
      registry.unregister("atomic-steer", RunnerKind.CODEX_SDK)

  asyncio.run(_scenario())


def test_turn_teardown_cancels_a_never_acknowledged_steer():
  async def _scenario():
    entered = asyncio.Event()

    class _NeverAckTurn:
      async def steer(self, _message):
        entered.set()
        await asyncio.Event().wait()

    sink = _FakeSteerSink()
    active = codex_sdk_runner.ActiveCodexTurn(
      object(), _NeverAckTurn(), chat_id="teardown-steer", sink=sink,
    )
    registry.register(active)
    try:
      assert await active.steer(
        "first",
        [{"role": "user", "content": "first", "cid": "first-cid"}],
        ["first-cid"],
      ) is True
      await asyncio.wait_for(entered.wait(), timeout=1)
      task = active._steer_attempt.task

      await active.finish_steer_before_turn_end()
      await asyncio.sleep(0)

      assert task.cancelled()
      assert sink.cuts == []
      assert sink.bc.events == [{
        "type": "steer_delivery_failed",
        "consume_pending_cids": ["first-cid"],
      }]
    finally:
      registry.unregister("teardown-steer", RunnerKind.CODEX_SDK)

  asyncio.run(_scenario())


def _item(method, kind, item_id="run", **fields):
  return SimpleNamespace(method=f"item/{method}", payload=SimpleNamespace(
    item=SimpleNamespace(id=item_id, type=kind, **fields),
  ))


def _turn_completed(status):
  return SimpleNamespace(method="turn/completed", payload=SimpleNamespace(
    turn=SimpleNamespace(id="turn", status=status),
  ))


def _handover_run(
  monkeypatch, before, *, rows, after=(), ended="interrupted", live=frozenset(),
):
  """Steer once ``before`` has streamed; return the turn, its events and restarts.

  The first provider turn ends when it is interrupted, or on its own shortly
  after everything in ``after`` has streamed.
  """
  monkeypatch.setattr(codex_sdk_runner, "_STEER_READ_SECONDS", 0.01)

  class _Turn(_FakeTurnHandle):
    def __init__(self):
      super().__init__()
      self.interrupted = asyncio.Event()

    async def interrupt(self):
      await super().interrupt()
      self.interrupted.set()

    async def stream(self):
      for notification in before:
        yield notification
      assert await active.steer("use blue", rows, ["one"])
      await asyncio.sleep(0.05)
      for notification in after:
        assert not self.interrupted.is_set()
        yield notification
      try:
        await asyncio.wait_for(self.interrupted.wait(), 0.1)
        yield _turn_completed(ended)
      except TimeoutError:
        yield _turn_completed("completed")

  async def main():
    nonlocal active
    first = _Turn()
    sink, starts, seen = _FakeSteerSink(), [], []
    sink.publish = sink.bc.publish
    active = codex_sdk_runner.ActiveCodexTurn(object(), first, chat_id="handover", sink=sink)
    registry.register(active)

    async def start_turn(message, _ended_turn):
      starts.append(message)
      return _FakeTurnHandle([_turn_completed("completed")])

    async def live_sessions():
      return set(live)

    try:
      async for notification in active.notifications(start_turn, live_sessions):
        seen.append(notification)
    finally:
      registry.unregister("handover", RunnerKind.CODEX_SDK)
      active.mark_finished()
    return first, starts, seen, sink.bc.events

  active = None
  return asyncio.run(main())


_PERSON = [{"role": "user", "content": "use blue", "cid": "one"}]
_COMMAND = _item("started", "commandExecution", process_id="41")


def test_unread_message_hands_a_reply_over_past_its_running_command(monkeypatch):
  first, starts, seen, events = _handover_run(
    monkeypatch, [_COMMAND], rows=_PERSON, live={"41", "7"},
  )
  assert first.interrupt_calls == 1
  message, reminder = starts
  assert message.startswith("use blue\n") and "session 41." in message
  # The model answered beside its running command: told once, then it may end.
  assert "use blue" not in reminder and "session 41," in reminder
  # The first provider turn's ending stays inside; the reply ends once.
  assert [n.payload.turn.status for n in seen if n.method == "turn/completed"] == ["completed"]
  assert events[-1] == {"type": "tool_end", "tool_use_id": "run"}


def test_command_that_ended_meanwhile_is_not_called_running(monkeypatch):
  _first, starts, _seen, _events = _handover_run(monkeypatch, [_COMMAND], rows=_PERSON)
  [message] = starts
  assert "use blue" in message and "still runs" not in message
  # Codex tells the model it was aborted; run again, it would run twice.
  assert "session 41 was not stopped: it finished meanwhile" in message


def test_stop_between_provider_turns_starts_no_new_one(monkeypatch):
  async def main():
    active = codex_sdk_runner.ActiveCodexTurn(
      object(), _FakeTurnHandle(), chat_id="handover-stop", sink=_FakeBroadcast(),
    )
    active._commands["run"] = "41"
    active._handover = asyncio.create_task(asyncio.sleep(0))

    async def stopped_meanwhile():
      active._interrupt_requested = True
      return {"41"}

    async def start_turn(_message, _ended_turn):
      raise AssertionError("a stopped reply must not go on")

    ended = _turn_completed("interrupted").payload.turn
    return await active._continue_reply(ended, start_turn, stopped_meanwhile)

  assert asyncio.run(main()) is False


@pytest.mark.parametrize("before, after, rows", [
  ([_COMMAND], [], [{**_PERSON[0], "hidden": True}]),
  # Without a session of its own the command would end with the interrupt.
  ([_item("started", "commandExecution", process_id=None)], [], _PERSON),
  # An app tool would be cancelled, alone or beside a command.
  ([_item("started", "mcpToolCall", "app")], [], _PERSON),
  ([_COMMAND, _item("started", "mcpToolCall", "app")], [], _PERSON),
  ([_COMMAND, _item("started", "contextCompaction", "compact")], [], _PERSON),
], ids=["not from a person", "command without a session", "app tool", "command and app tool", "compaction"])
def test_reply_is_not_handed_over(monkeypatch, before, after, rows):
  first, starts, _seen, _events = _handover_run(monkeypatch, before, after=after, rows=rows)
  assert (first.interrupt_calls, starts) == (0, [])


def test_read_message_needs_no_handover(monkeypatch):
  monkeypatch.setattr(codex_sdk_runner, "_STEER_READ_SECONDS", 0.2)
  read = _item("started", "userMessage", "u", content=[SimpleNamespace(text="use blue")])

  async def main():
    turn = _FakeTurnHandle()
    active = codex_sdk_runner.ActiveCodexTurn(
      object(), turn, chat_id="handover-read", sink=_FakeSteerSink(),
    )
    registry.register(active)
    try:
      active._observe(_COMMAND)
      assert await active.steer("use blue", _PERSON, ["one"])
      active._observe(read)
      await asyncio.sleep(0.3)
    finally:
      registry.unregister("handover-read", RunnerKind.CODEX_SDK)
      active.mark_finished()
    return turn

  assert asyncio.run(main()).interrupt_calls == 0


def test_answer_on_the_requests_block_is_read_like_a_message(monkeypatch):
  _first, starts, _seen, _events = _handover_run(
    monkeypatch, [_COMMAND], rows=[{**_PERSON[0], "hidden": True, "owner_answers": ["a"]}],
  )
  assert len(starts) == 1


def test_app_tool_beside_a_command_delays_the_handover_until_it_ends(monkeypatch):
  first, starts, _seen, _events = _handover_run(
    monkeypatch, [_COMMAND, _item("started", "mcpToolCall", "app")],
    after=[_item("completed", "mcpToolCall", "app")], rows=_PERSON,
  )
  assert first.interrupt_calls == 1 and len(starts) == 1


def test_message_survives_a_continuation_that_cannot_start(monkeypatch):
  monkeypatch.setattr(codex_sdk_runner, "_STEER_READ_SECONDS", 0)

  class _Turn(_FakeTurnHandle):
    async def stream(self):
      yield _COMMAND
      assert await active.steer("use blue", _PERSON, ["one"])
      async with asyncio.timeout(5):
        while not self.interrupt_calls:
          await asyncio.sleep(0.01)
      yield _turn_completed("interrupted")

  async def main():
    nonlocal active
    sink = _FakeSteerSink()
    sink.publish = sink.bc.publish
    active = codex_sdk_runner.ActiveCodexTurn(
      object(), _Turn(), chat_id="handover-fails", sink=sink,
    )
    async def no_sessions():
      return None
    async def start_turn(_message, _ended_turn):
      raise RuntimeError("no turn")
    registry.register(active)
    try:
      with pytest.raises(RuntimeError, match="no turn"):
        async for _ in active.notifications(start_turn, no_sessions):
          pass
      assert [a.message for a in active._unread] == ["use blue"]
      assert active._turn_open.is_set()
    finally:
      registry.unregister("handover-fails", RunnerKind.CODEX_SDK)
      active.mark_finished()

  active = None
  asyncio.run(main())


def test_reply_that_ends_by_itself_during_a_handover_is_not_restarted(monkeypatch):
  _first, starts, seen, _events = _handover_run(
    monkeypatch, [_COMMAND], rows=_PERSON, ended="completed",
  )
  assert starts == []
  assert seen[-1].payload.turn.status == "completed"


def test_question_losing_steer_admission_race_never_parks():
  """The sole SDK reader must not park before routing a steer response."""
  class _Bc:
    run_token = None

    async def publish_question(self, _event):
      raise AssertionError("losing question must not persist or broadcast")

  class _SyncClient:
    _approval_handler = None

  class _Inner:
    _sync = _SyncClient()

  class _FakeCodex:
    _client = _Inner()

  async def _scenario() -> None:
    active = codex_sdk_runner.ActiveCodexTurn(
      object(), _FakeTurnHandle(), chat_id="steer-question-race",
    )
    active._steer_in_flight = True
    registry.register(active)
    pending: dict = {}
    try:
      codex_sdk_runner._install_request_user_input_handler(
        _FakeCodex(),
        loop=asyncio.get_running_loop(),
        chat_id="steer-question-race",
        bc=_Bc(),
        pending_questions=pending,
        db=None,
      )
      result = await asyncio.to_thread(
        _FakeCodex._client._sync._approval_handler,
        "item/tool/requestUserInput",
        {"questions": [{"id": "q1", "question": "Proceed?"}]},
      )
      assert result == {"error": {"message": (
        "Question superseded by steering input; continue with the new input."
      )}}
      assert pending == {}
    finally:
      active._steer_in_flight = False
      registry.unregister("steer-question-race", RunnerKind.CODEX_SDK)

  asyncio.run(_scenario())


def test_active_codex_turn_interrupt_waits_for_runner_finish():
  async def _scenario() -> None:
    turn = _FakeTurnHandle()
    active_turn = codex_sdk_runner.ActiveCodexTurn(
      object(), turn, chat_id="chat-1"
    )
    assert active_turn.interrupt_requested is False
    task = asyncio.create_task(active_turn.interrupt())
    await asyncio.sleep(0)
    assert turn.interrupt_calls == 1
    assert active_turn.interrupt_requested is True
    assert task.done() is False
    active_turn.mark_finished()
    await asyncio.wait_for(task, timeout=1)

  asyncio.run(_scenario())


def test_active_codex_turn_delivered_card_finish_is_a_clean_non_stop_end():
  """A continuation owner-input card ends the turn on our initiative, so the
  resulting TurnStatus.interrupted must read as a clean completion — but it is
  NOT Stop. It marks only `owner_card_requested` (never `interrupt_requested`),
  so Stop's queue-clear / generation-bump never runs and the chat resumes from
  the owner's saved answer. Signal-only: it interrupts the live turn without
  waiting for drain, and does not re-fire if the card path is entered twice."""
  async def _scenario() -> None:
    turn = _FakeTurnHandle()
    active = codex_sdk_runner.ActiveCodexTurn(
      object(), turn, chat_id="chat-owner-card",
    )
    assert active.owner_card_requested is False
    assert active.is_steerable is True

    interrupt = active.begin_finish_after_owner_card()
    # Ownership is synchronous even though the provider signal is not.
    assert active.owner_card_requested is True
    # A card end is ours, but not a Stop.
    assert active.interrupt_requested is False
    # Once the card owns the end, the turn is no longer steerable.
    assert active.is_steerable is False
    assert turn.interrupt_calls == 0
    await interrupt
    assert turn.interrupt_calls == 1
    # Idempotent — a second entry does not double-interrupt.
    duplicate = active.begin_finish_after_owner_card()
    assert duplicate is None
    assert turn.interrupt_calls == 1

  asyncio.run(_scenario())


def test_active_codex_turn_owner_card_finish_defers_to_stop():
  """When a Stop already owns the turn, a racing card commit must not interrupt
  again or claim card ownership — Stop's teardown wins."""
  async def _scenario() -> None:
    turn = _FakeTurnHandle()
    active = codex_sdk_runner.ActiveCodexTurn(
      object(), turn, chat_id="chat-card-vs-stop",
    )
    active._interrupt_requested = True  # Stop owns the turn.
    duplicate = active.begin_finish_after_owner_card()
    assert duplicate is None
    assert turn.interrupt_calls == 0
    assert active.owner_card_requested is False

  asyncio.run(_scenario())


def test_active_codex_turn_clear_stops_one_attempt_and_waits_for_finish():
  class GoalTurn(_FakeTurnHandle):
    def __init__(self):
      super().__init__()
      self.clear_calls = 0

    async def clear_goal(self):
      self.clear_calls += 1

  async def _scenario() -> None:
    turn = GoalTurn()
    active = codex_sdk_runner.ActiveCodexTurn(
      object(), turn, chat_id="chat-goal-clear",
    )
    task = asyncio.create_task(active.clear_goal())
    await asyncio.sleep(0)
    assert turn.clear_calls == 0
    assert turn.interrupt_calls == 1
    assert active.interrupt_requested is True
    assert task.done() is False
    active.mark_finished()
    await asyncio.wait_for(task, timeout=1)

  asyncio.run(_scenario())


def test_active_codex_turn_interrupt_logs_and_still_waits(caplog):
  async def _scenario() -> None:
    turn = _FakeTurnHandle(interrupt_exc=RuntimeError("interrupt failed"))
    active_turn = codex_sdk_runner.ActiveCodexTurn(
      object(), turn, chat_id="chat-1"
    )
    task = asyncio.create_task(active_turn.interrupt())
    await asyncio.sleep(0)
    assert turn.interrupt_calls == 1
    assert task.done() is False
    active_turn.mark_finished()
    await asyncio.wait_for(task, timeout=1)

  with caplog.at_level("WARNING", logger="moebius.chat"):
    asyncio.run(_scenario())

  assert "codex interrupt() raised: interrupt failed" in caplog.text


def test_active_codex_stop_timeout_preserves_runner_completion_future():
  async def _scenario() -> None:
    active = codex_sdk_runner.ActiveCodexTurn(
      object(), _FakeTurnHandle(), chat_id="timeout-identity",
    )

    assert await active.stop(timeout=0.01) is False
    assert active._finished.done() is False
    active.mark_finished()
    assert active._finished.done() is True

  asyncio.run(_scenario())


def test_active_codex_force_stop_signals_group_only_once(monkeypatch):
  calls: list[int] = []
  monkeypatch.setattr(
    codex_sdk_runner,
    "_terminate_codex_processes",
    lambda pgid, _run_marker: calls.append(pgid) or True,
  )

  async def _scenario() -> None:
    active = codex_sdk_runner.ActiveCodexTurn(
      object(),
      _FakeTurnHandle(),
      chat_id="hard-stop",
      process_group_id=4321,
    )
    first = asyncio.create_task(active.force_stop(timeout=1))
    while not calls:
      await asyncio.sleep(0)
    active.mark_finished()
    assert await first is True
    assert await active.force_stop(timeout=1) is True

  asyncio.run(_scenario())
  assert calls == [4321]


def test_is_closed_turn_error_matches_sdk_rpc_errors(monkeypatch):
  sdk = _fake_sdk(async_codex_cls=object)
  monkeypatch.setattr(codex_sdk_runner, "_sdk_imports", lambda: sdk)

  invalid_params = sdk["InvalidParamsError"](-32602, "turn is not running")
  rpc_error = sdk["CodexRpcError"](-32000, "turn closed")

  assert codex_sdk_runner._is_closed_turn_error(invalid_params) is True
  assert codex_sdk_runner._is_closed_turn_error(rpc_error) is True


def test_is_closed_turn_error_does_not_treat_arbitrary_oserror_as_closed():
  assert codex_sdk_runner._is_closed_turn_error(OSError("disk full")) is False


def test_is_transport_death_rejects_provider_runtime_error_about_not_running(
  monkeypatch,
):
  """The narrow predicate is the whole reason the two exist separately.

  The runner reraises every non-retryable provider ErrorNotification as a
  plain `RuntimeError(message)`, and those messages routinely say "is not
  running". _is_closed_turn_error accepts that text because the only cost
  of a false positive there is a refused steer; the except-path
  reclassification must not, or a stop racing a genuine MCP failure would
  swallow the only report the owner ever gets. Widening the guard back to
  _is_closed_turn_error fails here.
  """
  sdk = _fake_sdk(async_codex_cls=object)
  monkeypatch.setattr(codex_sdk_runner, "_sdk_imports", lambda: sdk)

  provider_fault = RuntimeError("MCP server 'x' is not running")

  assert codex_sdk_runner._is_transport_death(provider_fault) is False
  assert codex_sdk_runner._is_closed_turn_error(provider_fault) is True


def test_is_transport_death_binds_to_the_sdk_class_not_to_its_name():
  """Uses the installed SDK, because the binding is what is under test.

  isinstance against the symbol `_sdk_imports()` exposes means a genuine
  subclass matches and a same-named impostor does not — neither of which a
  class-name comparison could get right.
  """
  pytest.importorskip("openai_codex")

  class _MoreSpecificTransportError(_SdkTransportClosedError):
    pass

  impostor = type("TransportClosedError", (Exception,), {})

  assert codex_sdk_runner._is_transport_death(
    _MoreSpecificTransportError("closed stdout")
  ) is True
  assert codex_sdk_runner._is_transport_death(
    impostor("closed stdout")
  ) is False


def test_run_codex_sdk_turn_resume_mismatch_reseeds_without_error(monkeypatch):
  # A resume that returns a different thread id (a lost session) now reseeds and
  # continues instead of erroring. Even with NO prior-history context to inject,
  # it must not dead-end: it rides the fresh thread and publishes session_init,
  # never an error. (Companion to the reseed+record test, which covers the
  # history-injection and activity-event side.)
  completed_turn = SimpleNamespace(id="turn-m", usage=None, error=None)
  notifications = [
    SimpleNamespace(
      method="turn/completed",
      payload=_FakeTurnCompletedNotification(completed_turn),
    ),
  ]
  mismatched_thread = _FakeThread("actual-thread", _FakeTurnHandle(notifications))

  class FakeAsyncCodex:
    def __init__(self, config=None):
      self.config = config

    async def __aenter__(self):
      return self

    async def __aexit__(self, _exc_type, _exc, _tb):
      return None

    async def thread_resume(self, *_args, **_kwargs):
      return mismatched_thread

  monkeypatch.setattr(
    codex_sdk_runner,
    "_sdk_imports",
    lambda: _fake_sdk(FakeAsyncCodex),
  )

  bc = _FakeBroadcast()
  result = asyncio.run(
    codex_sdk_runner.run_codex_sdk_turn(
      user_message="hello",
      session_id="requested-thread",
      base_env={},
      cwd="/tmp",
      chat_id="chat-1",
      bc=bc,
      pending_questions={},
      db=None,
    )
  )

  assert result["session_id"] == "actual-thread"
  assert result["error"] is None
  assert {"type": "session_init", "session_id": "actual-thread"} in bc.events
  assert not any(e.get("type") == "error" for e in bc.events)


def test_run_codex_sdk_turn_resume_skips_skill_lookup(monkeypatch):
  completed_turn = SimpleNamespace(id="turn-1", usage=None, error=None)
  notifications = [
    SimpleNamespace(
      method="turn/completed",
      payload=_FakeTurnCompletedNotification(completed_turn),
    )
  ]
  resumed_thread = _FakeThread("requested-thread", _FakeTurnHandle(notifications))

  class FakeAsyncCodex:
    def __init__(self, config=None):
      self.config = config

    async def __aenter__(self):
      return self

    async def __aexit__(self, _exc_type, _exc, _tb):
      return None

    async def thread_resume(self, *_args, **_kwargs):
      return resumed_thread

  monkeypatch.setattr(
    codex_sdk_runner,
    "_sdk_imports",
    lambda: _fake_sdk(FakeAsyncCodex),
  )
  monkeypatch.setattr(
    codex_sdk_runner,
    "get_skill_path",
    lambda: pytest.fail("get_skill_path() should not run on resume"),
  )

  bc = _FakeBroadcast()
  result = asyncio.run(
    codex_sdk_runner.run_codex_sdk_turn(
      user_message="hello",
      session_id="requested-thread",
      base_env={},
      cwd="/tmp",
      chat_id="chat-1",
      bc=bc,
      pending_questions={},
      db=None,
    )
  )

  assert result == {
    "session_id": "requested-thread",
    "cost_usd": None,
    "error": None,
  }
  assert bc.events == [{
    "type": "session_init",
    "session_id": "requested-thread",
  }]
  assert registry.get_handle("chat-1", RunnerKind.CODEX_SDK) is None


def test_new_goal_uses_one_ordinary_provider_attempt(monkeypatch):
  ordinary_turn = _FakeTurnHandle(_goal_completion_notifications())
  thread = _FakeThread("thread-1", ordinary_turn)

  class FakeAsyncCodex:
    last = None

    def __init__(self, config=None):
      self.config = config
      self._client = _FakeGoalClient()
      type(self).last = self

    async def __aenter__(self):
      return self

    async def __aexit__(self, _exc_type, _exc, _tb):
      return None

    async def thread_start(self, **_kwargs):
      return thread

  monkeypatch.setattr(
    codex_sdk_runner, "_sdk_imports", lambda: _fake_sdk(FakeAsyncCodex),
  )

  result = asyncio.run(codex_sdk_runner.run_codex_sdk_turn(
    user_message="/goal Repair every failing test",
    session_id=None,
    base_env={},
    cwd="/tmp",
    chat_id="chat-goal",
    bc=_FakeBroadcast(),
    pending_questions={},
    db=None,
  ))

  assert result["error"] is None
  assert FakeAsyncCodex.last._client.start_calls == []
  assert thread.turn_args[0] == "/goal Repair every failing test"


def test_legacy_active_goal_is_retired_before_resume(monkeypatch):
  goal = SimpleNamespace(status=_FakeThreadGoalStatus.active)
  ordinary_turn = _FakeTurnHandle(_goal_completion_notifications())
  thread = _FakeThread("thread-1", ordinary_turn)

  class FakeAsyncCodex:
    last = None

    def __init__(self, config=None):
      self.config = config
      self._client = _FakeGoalClient(goal)
      type(self).last = self

    async def __aenter__(self):
      return self

    async def __aexit__(self, _exc_type, _exc, _tb):
      return None

    async def thread_resume(self, thread_id, **kwargs):
      assert self._client.clear_calls == [thread_id]
      assert self._client.register_calls == []
      # Möbius uses only the resumed handle, so it never asks Codex to
      # serialize the thread's past turns.
      assert kwargs["include_turns"] is False
      return thread

  monkeypatch.setattr(
    codex_sdk_runner, "_sdk_imports", lambda: _fake_sdk(FakeAsyncCodex),
  )

  result = asyncio.run(codex_sdk_runner.run_codex_sdk_turn(
    user_message="continue",
    session_id="thread-1",
    base_env={},
    cwd="/tmp",
    chat_id="chat-goal",
    bc=_FakeBroadcast(),
    pending_questions={},
    db=None,
    retire_native_goal=True,
  ))

  client = FakeAsyncCodex.last._client
  assert result["error"] is None
  assert client.register_calls == []
  assert client.clear_calls == ["thread-1"]
  assert client.set_calls == []
  assert client.steer_calls == []
  assert thread.turn_args is not None


def test_missing_goal_thread_keeps_existing_fresh_thread_recovery(monkeypatch):
  ordinary_turn = _FakeTurnHandle(_goal_completion_notifications())
  replacement_thread = _FakeThread("thread-2", ordinary_turn)
  sdk_holder = {}

  class MissingGoalThreadClient(_FakeGoalClient):
    async def request(self, method, params, *, response_model):
      assert method == "thread/goal/get"
      raise sdk_holder["sdk"]["InvalidRequestError"](
        -32600, "thread not found: thread-1",
      )

  class FakeAsyncCodex:
    last = None

    def __init__(self, config=None):
      self.config = config
      self._client = MissingGoalThreadClient()
      type(self).last = self

    async def __aenter__(self):
      return self

    async def __aexit__(self, _exc_type, _exc, _tb):
      return None

    async def thread_resume(self, _thread_id, **_kwargs):
      return replacement_thread

  sdk_holder["sdk"] = _fake_sdk(FakeAsyncCodex)
  monkeypatch.setattr(
    codex_sdk_runner, "_sdk_imports", lambda: sdk_holder["sdk"],
  )

  result = asyncio.run(codex_sdk_runner.run_codex_sdk_turn(
    user_message="continue",
    session_id="thread-1",
    base_env={},
    cwd="/tmp",
    chat_id="chat-goal",
    bc=_FakeBroadcast(),
    pending_questions={},
    db=None,
    retire_native_goal=True,
  ))

  client = FakeAsyncCodex.last._client
  assert result["error"] is None
  assert result["session_id"] == "thread-2"
  assert client.start_calls == []
  assert replacement_thread.turn_args is not None


def test_legacy_paused_goal_yields_to_one_attempt_with_owner_message(monkeypatch):
  goal = SimpleNamespace(status=_FakeThreadGoalStatus.paused)
  ordinary_turn = _FakeTurnHandle(_goal_completion_notifications())
  thread = _FakeThread("thread-1", ordinary_turn)

  class FakeAsyncCodex:
    last = None

    def __init__(self, config=None):
      self.config = config
      self._client = _FakeGoalClient(goal)
      type(self).last = self

    async def __aenter__(self):
      return self

    async def __aexit__(self, _exc_type, _exc, _tb):
      return None

    async def thread_resume(self, thread_id, **_kwargs):
      assert self._client.clear_calls == [thread_id]
      assert self._client.register_calls == []
      return thread

  monkeypatch.setattr(
    codex_sdk_runner, "_sdk_imports", lambda: _fake_sdk(FakeAsyncCodex),
  )

  result = asyncio.run(codex_sdk_runner.run_codex_sdk_turn(
    user_message="Use the smaller durable design",
    session_id="thread-1",
    base_env={},
    cwd="/tmp",
    chat_id="chat-goal",
    bc=_FakeBroadcast(),
    pending_questions={},
    db=None,
    retire_native_goal=True,
  ))

  client = FakeAsyncCodex.last._client
  assert result["error"] is None
  assert client.set_calls == []
  assert client.steer_calls == []
  assert thread.turn_args[0] == "Use the smaller durable design"
  assert thread.turn_args is not None


def test_ordinary_turn_does_not_reactivate_a_historical_paused_goal(
  monkeypatch,
):
  goal = SimpleNamespace(status=_FakeThreadGoalStatus.paused)
  ordinary_turn = _FakeTurnHandle(_goal_completion_notifications())
  thread = _FakeThread("thread-1", ordinary_turn)

  class FakeAsyncCodex:
    last = None

    def __init__(self, config=None):
      self.config = config
      self._client = _FakeGoalClient(goal)
      type(self).last = self

    async def __aenter__(self):
      return self

    async def __aexit__(self, _exc_type, _exc, _tb):
      return None

    async def thread_resume(self, _thread_id, **_kwargs):
      assert self._client.register_calls == []
      return thread

  monkeypatch.setattr(
    codex_sdk_runner, "_sdk_imports", lambda: _fake_sdk(FakeAsyncCodex),
  )

  result = asyncio.run(codex_sdk_runner.run_codex_sdk_turn(
    user_message="Can you explain the result?",
    session_id="thread-1",
    base_env={},
    cwd="/tmp",
    chat_id="chat-goal",
    bc=_FakeBroadcast(),
    pending_questions={},
    db=None,
  ))

  client = FakeAsyncCodex.last._client
  assert result["error"] is None
  assert client.register_calls == []
  assert client.set_calls == []
  assert client.steer_calls == []
  assert thread.turn_args is not None
  assert thread.turn_args[0] == "Can you explain the result?"








def test_run_codex_sdk_turn_reports_all_model_calls_in_turn(monkeypatch):
  class TokenUsageUpdated:
    def __init__(self, token_usage):
      self.token_usage = token_usage

  class Usage:
    def __init__(self, last, total):
      self.last = SimpleNamespace(**last)
      self.total = SimpleNamespace(**total)
      self.model_context_window = 200_000

    def model_dump(self, **_kwargs):
      return {
        "last": vars(self.last),
        "total": vars(self.total),
        "modelContextWindow": self.model_context_window,
      }

  first = Usage(
    last={
      "input_tokens": 200, "cached_input_tokens": 100,
      "output_tokens": 100, "reasoning_output_tokens": 50,
      "total_tokens": 300,
    },
    total={
      "input_tokens": 1_000, "cached_input_tokens": 400,
      "output_tokens": 100, "reasoning_output_tokens": 50,
      "total_tokens": 1_100,
    },
  )
  final = Usage(
    last={
      "input_tokens": 300, "cached_input_tokens": 150,
      "output_tokens": 100, "reasoning_output_tokens": 50,
      "total_tokens": 400,
    },
    total={
      "input_tokens": 1_700, "cached_input_tokens": 800,
      "output_tokens": 200, "reasoning_output_tokens": 100,
      "total_tokens": 1_900,
    },
  )
  completed_turn = SimpleNamespace(id="turn-1", usage=None, error=None)
  notifications = [
    SimpleNamespace(
      method="thread/tokenUsage/updated",
      payload=TokenUsageUpdated(first),
    ),
    SimpleNamespace(
      method="thread/tokenUsage/updated",
      payload=TokenUsageUpdated(final),
    ),
    SimpleNamespace(
      method="turn/completed",
      payload=_FakeTurnCompletedNotification(completed_turn),
    ),
  ]
  thread = _FakeThread("thread-usage", _FakeTurnHandle(notifications))

  class FakeAsyncCodex:
    def __init__(self, config=None):
      self.config = config

    async def __aenter__(self):
      return self

    async def __aexit__(self, _exc_type, _exc, _tb):
      return None

    async def thread_start(self, *_args, **_kwargs):
      return thread

  sdk = _fake_sdk(FakeAsyncCodex)
  sdk["ThreadTokenUsageUpdatedNotification"] = TokenUsageUpdated
  monkeypatch.setattr(codex_sdk_runner, "_sdk_imports", lambda: sdk)

  result = asyncio.run(codex_sdk_runner.run_codex_sdk_turn(
    user_message="measure this turn",
    session_id=None,
    base_env={},
    cwd="/tmp",
    chat_id="chat-usage",
    bc=_FakeBroadcast(),
    pending_questions={},
    db=None,
  ))

  assert result["usage"]["total"]["total_tokens"] == 1_900
  assert result["usage_metrics"]["calculation"] == "thread_delta"
  assert result["usage_metrics"]["input_tokens"] == 900
  assert result["usage_metrics"]["total_tokens"] == 1_100


def test_run_codex_sdk_turn_resume_validation_error_now_propagates(monkeypatch, caplog):
  # Inverse of the old subAgentActivity resume test. The SDK now models
  # subAgentActivity natively, so thread_resume no longer raises on that
  # history and the compatibility fallback is gone. As a result, any resume
  # validation error is a REAL failure again: it must surface as an error
  # result, never be swallowed into a fake success + session_init.
  class ResumeValidationError(Exception):
    pass

  class FakeAsyncCodex:
    def __init__(self, config=None):
      self.config = config

    async def __aenter__(self):
      return self

    async def __aexit__(self, _exc_type, _exc, _tb):
      return None

    async def thread_resume(self, *_args, **_kwargs):
      raise ResumeValidationError("264 validation errors for ThreadResumeResponse")

  monkeypatch.setattr(
    codex_sdk_runner, "_sdk_imports", lambda: _fake_sdk(FakeAsyncCodex),
  )

  bc = _FakeBroadcast()
  with caplog.at_level("WARNING", logger="moebius.chat"):
    result = asyncio.run(
      codex_sdk_runner.run_codex_sdk_turn(
        user_message="continue",
        session_id="requested-thread",
        base_env={},
        cwd="/tmp",
        chat_id="chat-1",
        bc=bc,
        pending_questions={},
        db=None,
      )
    )

  assert result["session_id"] == "requested-thread"
  assert result["error"] is not None
  assert "ThreadResumeResponse" in result["error"]
  # No session_init: the turn never reached a successful resume.
  assert bc.events == []
  # The removed fallback's warning must not reappear.
  assert "rejected subAgentActivity history" not in caplog.text


def test_subagent_activity_item_dispatch_stays_out_of_tool_stream():
  # The native subAgentActivity marker is classified explicitly at both
  # dispatch sites as a no-op: it opens and closes no Möbius tool block (the
  # live delegation rides CollabAgentToolCallThreadItem's Task events instead).
  class SubAgentActivityThreadItem:
    def __init__(self):
      self.kind = "started"
      self.agent_path = "/root/scout"
      self.agent_thread_id = "thread-1"

  sdk = {"SubAgentActivityThreadItem": SubAgentActivityThreadItem}
  item = SubAgentActivityThreadItem()

  assert codex_sdk_runner._tool_start_event(item, sdk) is None
  assert codex_sdk_runner._tool_completed_events(item, sdk) == []

  started = codex_sdk_runner._subagent_lifecycle_event(
    item, sdk, provider_session_id="root-thread", occurred_at=123_000,
    provider_activation_id="activation-1",
  )
  assert started["type"] == "agent_lifecycle"
  assert started["provider"] == "codex"
  assert started["provider_session_id"] == "root-thread"
  assert started["provider_agent_id"] == "thread-1"
  assert started["event_type"] == "agent_started"
  assert started["state"] == "running"
  assert started["agent_type"] == "/root/scout"
  assert "summary" not in started
  assert started["occurred_at"] == 123_000
  assert started["provider_activation_id"] == "activation-1"

  item.kind = "completed"
  completed = codex_sdk_runner._subagent_lifecycle_event(
    item, sdk, provider_session_id="root-thread", occurred_at=124_000,
    provider_activation_id="activation-1",
  )
  assert completed["event_type"] == "agent_terminal"
  assert completed["state"] == "done"

  item.kind = "interrupted"
  assert codex_sdk_runner._subagent_lifecycle_event(
    item, sdk, provider_session_id="root-thread",
  )["event_type"] == "agent_terminal"


def test_codex_lifecycle_reactivation_and_terminal_state_mapping():
  class CollabItem:
    pass

  class AgentState:
    def __init__(self, status, message=None):
      self.status = status
      self.message = message

  sdk = {"CollabAgentToolCallThreadItem": CollabItem}
  item = CollabItem()
  item.id = "call-resume"
  item.tool = "resumeAgent"
  item.sender_thread_id = "root-thread"
  item.receiver_thread_ids = ["child-thread"]
  item.prompt = "Read the confidential acquisition plan"
  item.agents_states = {}
  active = {}
  known = set()
  by_call = {}
  last = {}

  starts = codex_sdk_runner._collab_reactivation_events(
    item, sdk, root_thread_id="root-thread", occurred_at=123_000,
    active=active, known=known,
    activation_by_call_child=by_call, last_activation_by_child=last,
  )
  assert len(starts) == 1
  assert starts[0]["provider_activation_id"] == "call-resume:child-thread"
  assert starts[0]["parent_kind"] == "main"
  assert starts[0]["occurred_at"] == 123_000
  assert "summary" not in starts[0]
  normalized = normalize_chat_event(
    chat_id="chat", chat_run_id="run", event=starts[0],
  )
  assert normalized["summary"] is None
  assert "confidential acquisition" not in repr(normalized)
  assert active == {"child-thread": "call-resume:child-thread"}

  item.agents_states = {
    "child-thread": AgentState("completed", "Review complete"),
  }
  terminals = codex_sdk_runner._collab_completion_events(
    item, sdk, root_thread_id="root-thread", occurred_at=125_000,
    active=active, known=known,
    activation_by_call_child=by_call, last_activation_by_child=last,
  )
  assert len(terminals) == 1
  assert terminals[0]["state"] == "done"
  assert terminals[0]["provider_activation_id"] == "call-resume:child-thread"
  assert terminals[0]["occurred_at"] == 125_000
  assert active == {}


def test_codex_thread_status_closes_known_child_and_ignores_root():
  class StatusPayload:
    def __init__(self, thread_id, status):
      self.thread_id = thread_id
      self.status = SimpleNamespace(root=SimpleNamespace(type=status))

  active = {"child": "activation-1"}
  known = {"child"}
  counts = {}
  last = {}
  done = codex_sdk_runner._thread_status_lifecycle_event(
    StatusPayload("child", "idle"), root_thread_id="root",
    active=active, known=known, activation_counts=counts,
    last_activation_by_child=last,
  )
  assert done["event_type"] == "agent_terminal"
  assert done["state"] == "done"
  assert done["provider_activation_id"] == "activation-1"
  assert active == {}
  assert codex_sdk_runner._thread_status_lifecycle_event(
    StatusPayload("root", "idle"), root_thread_id="root",
    active={"root": "bad"}, known={"root"}, activation_counts={},
    last_activation_by_child={},
  ) is None


def test_codex_late_completion_targets_its_call_without_closing_new_activation():
  class CollabItem:
    pass

  class AgentState:
    def __init__(self, status):
      self.status = status
      self.message = None

  class StatusPayload:
    def __init__(self, status):
      self.thread_id = "child"
      self.status = SimpleNamespace(root=SimpleNamespace(type=status))

  sdk = {"CollabAgentToolCallThreadItem": CollabItem}
  active, by_call, last, counts = {}, {}, {}, {}
  known = set()

  def call(call_id, operation="resumeAgent"):
    item = CollabItem()
    item.id = call_id
    item.tool = operation
    item.sender_thread_id = "root"
    item.receiver_thread_ids = ["child"]
    item.prompt = "Continue"
    item.agents_states = {}
    return item

  call_a = call("call-a")
  start_a = codex_sdk_runner._collab_reactivation_events(
    call_a, sdk, root_thread_id="root", occurred_at=100,
    active=active, known=known, activation_by_call_child=by_call,
    last_activation_by_child=last,
  )
  assert start_a[0]["provider_activation_id"] == "call-a:child"

  # Status is a useful observed terminal, but the call association survives so
  # a later exact completion can still refine this same activation.
  observed_done = codex_sdk_runner._thread_status_lifecycle_event(
    StatusPayload("idle"), root_thread_id="root", active=active, known=known,
    activation_counts=counts, last_activation_by_child=last,
  )
  assert observed_done["provider_activation_id"] == "call-a:child"
  assert active == {}

  call_b = call("call-b")
  start_b = codex_sdk_runner._collab_reactivation_events(
    call_b, sdk, root_thread_id="root", occurred_at=200,
    active=active, known=known, activation_by_call_child=by_call,
    last_activation_by_child=last,
  )
  assert start_b[0]["provider_activation_id"] == "call-b:child"
  call_a.agents_states = {"child": AgentState("errored")}
  late_a = codex_sdk_runner._collab_completion_events(
    call_a, sdk, root_thread_id="root", occurred_at=250,
    active=active, known=known, activation_by_call_child=by_call,
    last_activation_by_child=last,
  )
  assert late_a[0]["provider_activation_id"] == "call-a:child"
  assert late_a[0]["state"] == "failed"
  assert active == {"child": "call-b:child"}


def test_codex_input_to_running_child_is_progress_and_nested_spawn_uses_current_parent():
  class CollabItem:
    pass

  sdk = {"CollabAgentToolCallThreadItem": CollabItem}
  active = {"child": "resume-b:child"}
  known = {"child"}
  by_call, last = {}, {"child": "resume-b:child"}
  item = CollabItem()
  item.id = "send-input"
  item.tool = "sendInput"
  item.sender_thread_id = "root"
  item.receiver_thread_ids = ["child"]
  item.prompt = "One more check"
  assert codex_sdk_runner._collab_reactivation_events(
    item, sdk, root_thread_id="root", occurred_at=300,
    active=active, known=known, activation_by_call_child=by_call,
    last_activation_by_child=last,
  ) == []
  assert active == {"child": "resume-b:child"}
  assert by_call[("send-input", "child")] == "resume-b:child"

  payload = SimpleNamespace(thread=SimpleNamespace(
    id="grandchild", parent_thread_id="child", agent_role="reviewer",
    agent_nickname=None, preview="Confidential customer list", created_at=301,
  ))
  nested = codex_sdk_runner._thread_started_lifecycle_event(
    payload, root_thread_id="root",
    parent_provider_activation_id=active["child"],
  )
  assert nested["parent_kind"] == "agent"
  assert nested["parent_provider_activation_id"] == "resume-b:child"
  assert "summary" not in nested
  normalized = normalize_chat_event(
    chat_id="chat", chat_run_id="run", event=nested,
  )
  assert normalized["summary"] is None
  assert "Confidential customer list" not in repr(normalized)


def test_codex_lifecycle_maps_to_shared_task_chip_contract():
  started = {
    "event_type": "agent_spawned",
    "provider_agent_id": "child",
    "provider_activation_id": "thread-started:child",
    "agent_type": "researcher",
    "state": "running",
  }
  done = {
    **started,
    "event_type": "agent_terminal",
    "state": "done",
    "summary": "Found the cause",
  }
  assert codex_events._public_task_event(
    started, tool_use_id="host-1",
  ) == {
    "type": "task_start",
    "task_id": "thread-started:child",
    "description": "researcher",
    "task_type": "codex_agent",
    "tool_use_id": "host-1",
  }
  assert codex_events._public_task_event(
    done, tool_use_id="host-1",
  ) == {
    "type": "task_done",
    "task_id": "thread-started:child",
    "status": "done",
    "summary": "Found the cause",
    "tool_use_id": "host-1",
  }


def test_run_codex_sdk_turn_dispatches_lifecycle_sequence_with_late_exact_fact(
  monkeypatch,
):
  class CollabItem:
    def __init__(self, item_id, tool, receivers, states=None):
      self.id = item_id
      self.tool = tool
      self.sender_thread_id = "root"
      self.receiver_thread_ids = receivers
      self.agents_states = states or {}
      self.prompt = "Delegate"

  class AgentState:
    def __init__(self, status):
      self.status = status
      self.message = status

  class ItemStarted:
    def __init__(self, item, at):
      self.item = item
      self.started_at_ms = at

  class ItemCompleted:
    def __init__(self, item, at):
      self.item = item
      self.completed_at_ms = at

  class ThreadStarted:
    def __init__(self, thread):
      self.thread = thread

  class ThreadStatus:
    def __init__(self, thread_id, status):
      self.thread_id = thread_id
      self.status = SimpleNamespace(root=SimpleNamespace(type=status))

  class SubActivity:
    def __init__(self):
      self.id = "late-interrupt"
      self.kind = "interrupted"
      self.agent_path = "/root/child"
      self.agent_thread_id = "child"

  spawn = CollabItem("call-a", "spawnAgent", ["child"])
  resume = CollabItem("call-b", "resumeAgent", ["child"])
  late_spawn = CollabItem(
    "call-a", "spawnAgent", ["child"], {"child": AgentState("errored")},
  )
  done_resume = CollabItem(
    "call-b", "resumeAgent", ["child"], {"child": AgentState("completed")},
  )
  completed_turn = SimpleNamespace(id="turn-1", usage=None, error=None)
  notifications = [
    SimpleNamespace(method="item/started", payload=ItemStarted(spawn, 100)),
    SimpleNamespace(method="thread/started", payload=ThreadStarted(SimpleNamespace(
      id="child", parent_thread_id="root", agent_role="researcher",
      agent_nickname=None, preview="Research", created_at=101,
    ))),
    SimpleNamespace(method="thread/status/changed", payload=ThreadStatus("child", "idle")),
    SimpleNamespace(method="item/started", payload=ItemStarted(resume, 200)),
    SimpleNamespace(method="item/completed", payload=ItemCompleted(done_resume, 260)),
    SimpleNamespace(method="thread/started", payload=ThreadStarted(SimpleNamespace(
      id="grandchild", parent_thread_id="child", agent_role="reviewer",
      agent_nickname=None, preview="Review", created_at=270,
    ))),
    SimpleNamespace(method="item/started", payload=ItemStarted(SubActivity(), 275)),
    SimpleNamespace(method="item/completed", payload=ItemCompleted(late_spawn, 250)),
    SimpleNamespace(
      method="turn/completed", payload=_FakeTurnCompletedNotification(completed_turn),
    ),
  ]
  thread = _FakeThread("root", _FakeTurnHandle(notifications))

  class FakeAsyncCodex:
    def __init__(self, config=None):
      self.config = config

    async def __aenter__(self):
      return self

    async def __aexit__(self, _exc_type, _exc, _tb):
      return None

    async def thread_start(self, *_args, **_kwargs):
      return thread

  sdk = _fake_sdk(FakeAsyncCodex)
  sdk.update({
    "CollabAgentToolCallThreadItem": CollabItem,
    "ItemStartedNotification": ItemStarted,
    "ItemCompletedNotification": ItemCompleted,
    "ThreadStartedNotification": ThreadStarted,
    "ThreadStatusChangedNotification": ThreadStatus,
    "SubAgentActivityThreadItem": SubActivity,
  })
  monkeypatch.setattr(codex_sdk_runner, "_sdk_imports", lambda: sdk)

  async def no_links(*_args, **_kwargs):
    return None

  monkeypatch.setattr(codex_sdk_runner, "_record_collab_child_links", no_links)
  bus = _FakeBroadcast()
  result = asyncio.run(codex_sdk_runner.run_codex_sdk_turn(
    user_message="delegate", session_id=None, base_env={}, cwd="/tmp",
    chat_id="chat-sequence", bc=bus, pending_questions={}, db=None,
  ))

  assert result["error"] is None
  late = next(event for event in bus.lifecycle_events
              if event.get("source_event_id") == "call-a:child:errored")
  resumed = next(event for event in bus.lifecycle_events
                 if event.get("source_event_id") == "call-b:child:started")
  nested = next(event for event in bus.lifecycle_events
                if event.get("provider_agent_id") == "grandchild")
  completed = next(event for event in bus.lifecycle_events
                   if event.get("source_event_id") == "call-b:child:completed")
  interrupted = next(event for event in bus.lifecycle_events
                     if event.get("source_event_id") == "late-interrupt")
  assert late["provider_activation_id"] == "thread-started:child"
  assert resumed["provider_activation_id"] == "call-b:child"
  assert nested["parent_provider_activation_id"] == "call-b:child"
  assert completed["provider_activation_id"] == "call-b:child"
  assert interrupted["provider_activation_id"] == "call-b:child"
  assert all(event.get("type") != "agent_lifecycle" for event in bus.events)
  hosts = [
    event for event in bus.events
    if event.get("type") == "tool_start" and event.get("tool") == "Task"
  ]
  assert len(hosts) == 1
  host_id = hosts[0]["tool_use_id"]
  starts = {
    event["task_id"]
    for event in bus.events if event.get("type") == "task_start"
  }
  assert starts == {
    "thread-started:child",
    "call-b:child",
    "thread-started:grandchild",
  }
  assert any(
    event.get("type") == "task_done"
    and event.get("task_id") == "thread-started:child"
    and event.get("status") == "done"
    for event in bus.events
  )
  assert any(
    event.get("type") == "task_done"
    and event.get("task_id") == "thread-started:grandchild"
    and event.get("status") == "stopped"
    for event in bus.events
  )
  assert all(
    event.get("tool_use_id") == host_id
    for event in bus.events
    if event.get("type") in ("task_start", "task_done")
  )
  assert bus.events[-1] == {"type": "tool_end", "tool_use_id": host_id}


def test_run_codex_sdk_turn_aborts_after_turn_before_stream_registration(monkeypatch):
  completed_turn = SimpleNamespace(id="turn-1", usage=None, error=None)
  turn_handle = _FakeTurnHandle([
    SimpleNamespace(
      method="turn/completed",
      payload=_FakeTurnCompletedNotification(completed_turn),
    ),
  ])
  thread = _FakeThread("thread-1", turn_handle)

  class FakeAsyncCodex:
    def __init__(self, config=None):
      self.config = config

    async def __aenter__(self):
      return self

    async def __aexit__(self, _exc_type, _exc, _tb):
      return None

    async def thread_start(self, *_args, **_kwargs):
      return thread

  monkeypatch.setattr(
    codex_sdk_runner,
    "_sdk_imports",
    lambda: _fake_sdk(FakeAsyncCodex),
  )

  bc = _FakeBroadcast()
  result = asyncio.run(
    codex_sdk_runner.run_codex_sdk_turn(
      user_message="hello",
      session_id=None,
      base_env={},
      cwd="/tmp",
      chat_id="chat-1",
      bc=bc,
      pending_questions={},
      db=None,
      should_abort=lambda: thread.turn_args is not None,
    )
  )

  assert result == {
    "session_id": "thread-1",
    "cost_usd": None,
    "error": None,
  }
  assert turn_handle.interrupt_calls == 1
  assert registry.get_handle("chat-1", RunnerKind.CODEX_SDK) is None
  assert bc.events == [{
    "type": "session_init",
    "session_id": "thread-1",
  }]


def test_run_codex_sdk_turn_cleans_up_active_session_on_stream_exception(
  monkeypatch,
):
  class AgentMessageDeltaNotification:
    def __init__(self, delta: str):
      self.delta = delta

  turn_handle = _FakeTurnHandle(
    notifications=[
      SimpleNamespace(
        method="agent_message/delta",
        payload=AgentMessageDeltaNotification("partial"),
      )
    ],
    stream_exc=RuntimeError("stream blew up"),
  )
  thread = _FakeThread("thread-1", turn_handle)

  class FakeAsyncCodex:
    def __init__(self, config=None):
      self.config = config

    async def __aenter__(self):
      return self

    async def __aexit__(self, _exc_type, _exc, _tb):
      return None

    async def thread_start(self, *_args, **_kwargs):
      return thread

  sdk = _fake_sdk(FakeAsyncCodex)
  sdk["AgentMessageDeltaNotification"] = AgentMessageDeltaNotification
  monkeypatch.setattr(codex_sdk_runner, "_sdk_imports", lambda: sdk)
  mark_finished_calls: list[bool] = []
  original_mark_finished = codex_sdk_runner.ActiveCodexTurn.mark_finished

  def _mark_finished(self):
    mark_finished_calls.append(True)
    original_mark_finished(self)

  monkeypatch.setattr(
    codex_sdk_runner.ActiveCodexTurn,
    "mark_finished",
    _mark_finished,
  )

  bc = _FakeBroadcast()
  result = asyncio.run(
    codex_sdk_runner.run_codex_sdk_turn(
      user_message="hello",
      session_id=None,
      base_env={},
      cwd="/tmp",
      chat_id="chat-1",
      bc=bc,
      pending_questions={},
      db=None,
    )
  )

  assert result["error"] == "stream blew up"
  assert registry.get_handle("chat-1", RunnerKind.CODEX_SDK) is None
  assert mark_finished_calls == [True]


def test_codex_replacement_message_discards_unfinished_provider_item(monkeypatch):
  class AgentMessage:
    def __init__(self, item_id, text, phase):
      self.id = item_id
      self.text = text
      self.phase = phase

  class AgentMessageDelta:
    def __init__(self, item_id, delta):
      self.item_id = item_id
      self.delta = delta

  class ItemStarted:
    def __init__(self, item):
      self.item = item

  class ItemCompleted:
    def __init__(self, item):
      self.item = item

  abandoned = AgentMessage(
    "msg-abandoned", "I will publish those two commits",
    _FakeMessagePhase.commentary,
  )
  replacement = AgentMessage(
    "msg-replacement", "I will publish the two approved commits",
    _FakeMessagePhase.final_answer,
  )
  completed_turn = SimpleNamespace(
    id="turn-1", usage=None, error=None, status=_FakeTurnStatus.completed,
    items=[replacement],
  )
  notifications = [
    SimpleNamespace(payload=ItemStarted(abandoned)),
    SimpleNamespace(payload=AgentMessageDelta(
      abandoned.id, "I will publish those two commits",
    )),
    SimpleNamespace(payload=ItemStarted(replacement)),
    SimpleNamespace(payload=AgentMessageDelta(
      replacement.id, "I will publish the two approved commits",
    )),
    # Late notifications for the abandoned item must never resurrect it.
    SimpleNamespace(payload=AgentMessageDelta(abandoned.id, " (late)")),
    SimpleNamespace(payload=ItemCompleted(abandoned)),
    SimpleNamespace(payload=ItemCompleted(replacement)),
    SimpleNamespace(payload=_FakeTurnCompletedNotification(completed_turn)),
  ]
  thread = _FakeThread("thread-1", _FakeTurnHandle(notifications))

  class FakeAsyncCodex:
    def __init__(self, config=None):
      self.config = config

    async def __aenter__(self):
      return self

    async def __aexit__(self, _exc_type, _exc, _tb):
      return None

    async def thread_start(self, *_args, **_kwargs):
      return thread

  sdk = _fake_sdk(FakeAsyncCodex)
  sdk.update({
    "AgentMessageThreadItem": AgentMessage,
    "AgentMessageDeltaNotification": AgentMessageDelta,
    "ItemStartedNotification": ItemStarted,
    "ItemCompletedNotification": ItemCompleted,
  })
  monkeypatch.setattr(codex_sdk_runner, "_sdk_imports", lambda: sdk)

  bus = _FakeBroadcast()
  result = asyncio.run(codex_sdk_runner.run_codex_sdk_turn(
    user_message="ship", session_id=None, base_env={}, cwd="/tmp",
    chat_id="chat-replacement", bc=bus, pending_questions={}, db=None,
  ))

  assert result["error"] is None
  assert {
    "type": "text_boundary",
    "replace_text_item_id": abandoned.id,
  } in bus.events
  assert not any(
    event.get("text_item_id") == abandoned.id
    and event.get("type") == "text_final"
    for event in bus.events
  )
  assert not any(event.get("content") == " (late)" for event in bus.events)


@pytest.mark.parametrize(
  "event_kind",
  ["context_compaction_item", "legacy_notification"],
)
def test_run_codex_sdk_turn_publishes_marker_from_current_and_legacy_events(
  monkeypatch, event_kind,
):
  class ContextCompactionThreadItem:
    pass

  class ContextCompactedNotification:
    pass

  class ItemStartedNotification:
    def __init__(self, item):
      self.item = SimpleNamespace(root=item)

  class ItemCompletedNotification:
    def __init__(self, item):
      self.item = SimpleNamespace(root=item)

  if event_kind == "context_compaction_item":
    item = ContextCompactionThreadItem()
    events = [
      SimpleNamespace(method="item/started", payload=ItemStartedNotification(item)),
      SimpleNamespace(
        method="item/completed", payload=ItemCompletedNotification(item),
      ),
    ]
    expected = ["context_compacting", "context_compacted"]
  else:
    events = [SimpleNamespace(
      method="thread/compacted",
      payload=ContextCompactedNotification(),
    )]
    expected = ["context_compacted"]

  completed_turn = SimpleNamespace(id="turn-1", usage=None, error=None)
  turn_handle = _FakeTurnHandle([
    *events,
    SimpleNamespace(
      method="turn/completed",
      payload=_FakeTurnCompletedNotification(completed_turn),
    ),
  ])
  thread = _FakeThread("thread-1", turn_handle)

  class FakeAsyncCodex:
    def __init__(self, config=None):
      self.config = config

    async def __aenter__(self):
      return self

    async def __aexit__(self, _exc_type, _exc, _tb):
      return None

    async def thread_start(self, *_args, **_kwargs):
      return thread

  sdk = _fake_sdk(FakeAsyncCodex)
  sdk["ContextCompactedNotification"] = ContextCompactedNotification
  sdk["ContextCompactionThreadItem"] = ContextCompactionThreadItem
  sdk["ItemStartedNotification"] = ItemStartedNotification
  sdk["ItemCompletedNotification"] = ItemCompletedNotification
  monkeypatch.setattr(codex_sdk_runner, "_sdk_imports", lambda: sdk)

  bc = _FakeBroadcast()
  result = asyncio.run(codex_sdk_runner.run_codex_sdk_turn(
    user_message="hello",
    session_id=None,
    base_env={},
    cwd="/tmp",
    chat_id="chat-compaction",
    bc=bc,
    pending_questions={},
    db=None,
  ))

  assert result["error"] is None
  markers = [
    event for event in bc.events
    if str(event.get("type")).startswith("context_compact")
  ]
  assert markers == [{"type": kind, "provider": "codex"} for kind in expected]


class _KilledTransportError(_SdkTransportClosedError):
  """A subclass of the SDK's own TransportClosedError.

  Subclassing the real symbol rather than redeclaring its name is the point:
  the runner reclassifies on isinstance, so a look-alike would prove nothing
  and a genuine subclass would not match a name check. It is also not a
  RuntimeError, which keeps the narrow transport branch distinguishable from
  the looser bare-RuntimeError-text branch that belongs to
  _is_closed_turn_error alone.
  """


def _run_turn_whose_stream_dies(
  monkeypatch,
  exc: Exception,
  *,
  on_register=None,
  should_abort=None,
  notifications=None,
  sdk_patch=None,
  helper_host_key=None,
  turn_id=None,
):
  """Runs one turn whose stream raises `exc`, optionally mid-teardown.

  `on_register` fires against the handle the runner has just registered —
  the same window in which a real Stop reaches a live turn — so a test can
  mark the teardown as ours before the stream dies.
  `notifications` are delivered before the death, so a test can give the
  turn something to have spent; `sdk_patch` supplies the payload classes
  those notifications need to be recognized as.
  """
  turn_handle = _FakeTurnHandle(notifications, stream_exc=exc, turn_id=turn_id)
  thread = _FakeThread("thread-1", turn_handle)

  class FakeAsyncCodex:
    def __init__(self, config=None):
      self.config = config

    async def __aenter__(self):
      return self

    async def __aexit__(self, _exc_type, _exc, _tb):
      return None

    async def thread_start(self, *_args, **_kwargs):
      return thread

  sdk = _fake_sdk(FakeAsyncCodex)
  sdk.update(sdk_patch or {})
  monkeypatch.setattr(codex_sdk_runner, "_sdk_imports", lambda: sdk)

  if on_register is not None:
    original_register = registry.register

    def _register(handle):
      on_register(handle)
      return original_register(handle)

    monkeypatch.setattr(registry, "register", _register)

  bc = _FakeBroadcast()
  result = asyncio.run(
    codex_sdk_runner.run_codex_sdk_turn(
      user_message="hello",
      session_id=None,
      base_env={},
      cwd="/tmp",
      chat_id="chat-1",
      bc=bc,
      pending_questions={},
      db=None,
      helper_host_key=helper_host_key,
      **({"should_abort": should_abort} if should_abort else {}),
    )
  )
  return result, bc


def _mark_interrupted(handle):
  handle._interrupt_requested = True


@pytest.mark.parametrize("exit_code, before, after, expected", [
  (-9, 3, 4, True),
  (-9, 4, 4, False),
  (-15, 3, 4, False),
  (1, 3, 4, False),
  (None, 3, 4, False),
  (-9, None, 4, False),
])
def test_codex_process_death_carries_only_attempt_correlated_oom_evidence(
  monkeypatch, exit_code, before, after, expected,
):
  monkeypatch.setattr(codex_sdk_runner, "cgroup_oom_kill_count", lambda: before)
  monkeypatch.setattr("app.memory_observability.cgroup_oom_kill_count", lambda: after)
  monkeypatch.setattr(codex_sdk_runner, "app_server_exit_code", lambda _client: exit_code)
  result, _ = _run_turn_whose_stream_dies(
    monkeypatch, _KilledTransportError("closed stdout"),
  )
  assert result["oom_killed"] is expected
  assert result["error"] == codex_sdk_runner._TRANSPORT_DEATH_MESSAGE


@pytest.mark.parametrize("shared_host", [False, True])
def test_codex_oversized_provider_notification_is_not_laundered_into_memory_retry(
  monkeypatch, shared_host,
):
  from app import chat, helper_hosts

  monkeypatch.setattr(helper_hosts, "MANAGER", helper_hosts.HostManager())
  monkeypatch.setattr(helper_hosts, "app_server_exit_code", lambda _client: -9)
  monkeypatch.setattr(helper_hosts, "cgroup_oom_kill_count", lambda: 103)

  monkeypatch.setattr(codex_sdk_runner, "cgroup_oom_kill_count", lambda: 100)
  monkeypatch.setattr("app.memory_observability.cgroup_oom_kill_count", lambda: 103)
  monkeypatch.setattr(codex_sdk_runner, "app_server_exit_code", lambda _client: -9)
  sdk = _fake_sdk(None)
  message = '{"error":"request body is too large"}'
  result, bc = _run_turn_whose_stream_dies(
    monkeypatch, AssertionError("must stop at the provider error"),
    notifications=[SimpleNamespace(
      method="error",
      payload=sdk["ErrorNotification"](
        error=SimpleNamespace(message=message), thread_id="thread-1",
        turn_id="turn-1", will_retry=False,
      ),
    )],
    sdk_patch={"ErrorNotification": sdk["ErrorNotification"]},
    helper_host_key=(
      helper_hosts.HostKey("parent", "codex", "/tmp", "setup")
      if shared_host else None
    ),
  )
  assert result["error"] == message
  assert not result.get("oom_killed")
  assert chat._park_exit(bc, result, result["error"]) == {"parked": False, "oversized": True}
  event = bc.events[-1]
  assert "pause" not in event
  assert message in event["message"]
  assert "Retrying it unchanged will not help" in event["message"]


def test_codex_owner_stop_is_not_an_oom_recovery_even_when_counter_increases(
  monkeypatch,
):
  monkeypatch.setattr(codex_sdk_runner, "cgroup_oom_kill_count", lambda: 3)
  monkeypatch.setattr("app.memory_observability.cgroup_oom_kill_count", lambda: 4)
  monkeypatch.setattr(codex_sdk_runner, "app_server_exit_code", lambda _client: -9)
  result, _ = _run_turn_whose_stream_dies(
    monkeypatch, _KilledTransportError("closed stdout"),
    on_register=_mark_interrupted,
  )
  assert result["error"] is None
  assert not result.get("oom_killed")


@pytest.mark.asyncio
async def test_codex_exit_is_observed_before_sdk_cleanup_can_kill_the_process(
  monkeypatch,
):
  monkeypatch.setattr(
    codex_sdk_runner, "app_server_exit_code", lambda client: client.exit_code,
  )
  monkeypatch.setattr("app.memory_observability.cgroup_oom_kill_count", lambda: 4)
  observations = []

  class Context:
    exit_code = None

    async def __aenter__(self):
      return self

    async def __aexit__(self, *_args):
      self.exit_code = -9

  context = Context()
  with pytest.raises(_KilledTransportError):
    async with codex_sdk_runner._codex_client_scope(
      context, None, {}, None,
      oom_kills_before=3, observe_exit=observations.append,
    ):
      raise _KilledTransportError("closed stdout")
  assert observations == [False]
  assert context.exit_code == -9


@pytest.mark.asyncio
@pytest.mark.parametrize("cleanup", ["discard", "replacement", "close"])
@pytest.mark.parametrize("sibling_started_before_death", [False, True])
@pytest.mark.parametrize("exit_code,before,count,expected", [
  (-9, 3, 4, True),
  (-9, 4, 4, False),
  (-9, None, 4, False),
  (-9, 3, None, False),
  (-15, 3, 4, False),
  (None, 3, 4, False),
])
async def test_overlapping_codex_leases_keep_original_death_evidence(
  monkeypatch, cleanup, exit_code, before, count, expected,
  sibling_started_before_death,
):
  from app import helper_hosts

  manager = helper_hosts.HostManager()
  monkeypatch.setattr(helper_hosts, "MANAGER", manager)
  monkeypatch.setattr(helper_hosts, "cgroup_oom_kill_count", lambda: count)
  monkeypatch.setattr(
    codex_sdk_runner, "_install_codex_call_executor", lambda *_args: None,
  )
  monkeypatch.setattr(
    codex_sdk_runner, "_install_delegated_approval_handler", lambda *_a, **_k: None,
  )

  class Context:
    def __init__(self, config=None):
      self.code = None
      self._client = SimpleNamespace(_sync=SimpleNamespace(
        _proc=SimpleNamespace(poll=lambda: self.code),
      ))

    async def __aenter__(self):
      return self

    async def __aexit__(self, *_args):
      # Model both SDK hazards: intentional SIGKILL, then lost Popen evidence.
      self.code = -9
      self._client._sync._proc = None

  key = helper_hosts.HostKey("parent", "codex", "/tmp", "setup")
  observations = []

  def scope(baseline):
    return codex_sdk_runner._codex_client_scope(
      None, key, {"AsyncCodex": Context}, None,
      oom_kills_before=baseline, observe_exit=observations.append,
    )

  try:
    async with scope(before) as (client, _, host):
      sibling_baseline = before if sibling_started_before_death else count
      async with scope(sibling_baseline) as (_, _, sibling):
        assert sibling is host
        client.code = exit_code
        if cleanup == "close":
          await sibling.close()
          await sibling.close()
        elif cleanup == "replacement":
          # A live host is legitimately reusable; replacement needs a death.
          if exit_code is None:
            await host.close()
          async with scope(count) as (replacement, _, new_host):
            assert new_host is not host
            assert replacement is not client
          observations.clear()
      if cleanup == "discard":
        # The first runner has left its scope and discards the dead host
        # while the older runner is still unwinding its lease.
        await manager.discard(sibling)
      assert client._client._sync._proc is None
      # An unrelated later cgroup kill cannot rewrite this death snapshot.
      count = 100
      sibling_expected = expected if sibling_started_before_death else False
      assert observations == [sibling_expected]
    assert observations == [sibling_expected, expected]
  finally:
    await manager.close_all()


@pytest.mark.asyncio
@pytest.mark.parametrize("shared_host", [False, True])
async def test_codex_startup_without_process_evidence_does_not_report_oom(
  monkeypatch, shared_host,
):
  from app import helper_hosts

  monkeypatch.setattr(helper_hosts, "MANAGER", helper_hosts.HostManager())
  monkeypatch.setattr(helper_hosts, "cgroup_oom_kill_count", lambda: 4)
  monkeypatch.setattr(
    codex_sdk_runner, "_install_codex_call_executor", lambda *_args: None,
  )

  class Context:
    def __init__(self, config=None):
      pass

    async def __aenter__(self):
      raise _KilledTransportError("closed stdout")

  observations = []
  key = helper_hosts.HostKey("parent", "codex", "/tmp", "setup")
  with pytest.raises(_KilledTransportError):
    async with codex_sdk_runner._codex_client_scope(
      Context(), key if shared_host else None, {"AsyncCodex": Context}, None,
      oom_kills_before=3, observe_exit=observations.append,
    ):
      pytest.fail("Startup must fail")
  assert observations == []


def test_run_codex_sdk_turn_reports_self_requested_kill_as_interrupted(
  monkeypatch, caplog,
):
  """A stop we asked for must not read as a provider failure.

  A forced stop closes the transport before turn/completed. Reporting the
  resulting "closed stdout" as an error would blame Codex for our teardown.
  """
  result, bc = _run_turn_whose_stream_dies(
    monkeypatch,
    _KilledTransportError("Codex process closed stdout. stderr_tail="),
    on_register=_mark_interrupted,
  )

  assert result["error"] is None
  assert result["terminal_status"] == "interrupted"
  assert [e for e in bc.events if e.get("type") == "error"] == []
  assert registry.get_handle("chat-1", RunnerKind.CODEX_SDK) is None
  assert any(
    record.levelname == "WARNING"
    and "Codex transport closed by our own stop" in record.message
    and "closed stdout" in record.message
    for record in caplog.records
  )


def test_run_codex_sdk_turn_self_requested_kill_still_reports_usage(
  monkeypatch,
):
  """A stop we asked for is a clean interrupt, but the tokens still count.

  Usage delivered before the self-kill must survive the transport-death
  reclassification: the interrupted (error=None) exit routes through
  with_usage just like every other exit, so a stopped turn is not free in
  the budget ledger.
  """
  class TokenUsageUpdated:
    def __init__(self, token_usage):
      self.token_usage = token_usage

  class Usage:
    def __init__(self, total_tokens):
      self.last = SimpleNamespace(
        input_tokens=200, cached_input_tokens=100, output_tokens=100,
        reasoning_output_tokens=50, total_tokens=300,
      )
      self.total = SimpleNamespace(
        input_tokens=1_000, cached_input_tokens=400, output_tokens=100,
        reasoning_output_tokens=50, total_tokens=total_tokens,
      )
      self.model_context_window = 200_000

    def model_dump(self, **_kwargs):
      return {
        "last": vars(self.last),
        "total": vars(self.total),
        "modelContextWindow": self.model_context_window,
      }

  result, _bc = _run_turn_whose_stream_dies(
    monkeypatch,
    _KilledTransportError("Codex process closed stdout. stderr_tail="),
    on_register=_mark_interrupted,
    notifications=[
      SimpleNamespace(
        method="thread/tokenUsage/updated",
        payload=TokenUsageUpdated(Usage(1_100)),
      ),
    ],
    sdk_patch={"ThreadTokenUsageUpdatedNotification": TokenUsageUpdated},
  )

  assert result["error"] is None
  assert result["terminal_status"] == "interrupted"
  assert result["usage"]["total"]["total_tokens"] == 1_100
  assert "usage_metrics" in result
  assert len(result["usage_metrics"]["model_calls"]) == 1


class _ResponseDelta:
  def __init__(self, delta, item_id="item-1"):
    self.delta = delta
    self.item_id = item_id


class _ResponseItemStarted:
  def __init__(self, item):
    self.item = item


class _ResponseMcpToolCall:
  def __init__(self):
    self.id = "call-request-question"
    self.server = "mobius_control"
    self.tool = "request_question"
    self.arguments = {"question": "Which branch?"}


class _ResponseUserMessage:
  id = "user-echo"


class _ResponseTokenUsage:
  def __init__(self, turn_id):
    self.turn_id = turn_id
    self.token_usage = SimpleNamespace(
      last=SimpleNamespace(
        input_tokens=200, cached_input_tokens=100, output_tokens=100,
        reasoning_output_tokens=50, total_tokens=300,
      ),
      total=SimpleNamespace(
        input_tokens=200, cached_input_tokens=100, output_tokens=100,
        reasoning_output_tokens=50, total_tokens=300,
      ),
      model_context_window=200_000,
      model_dump=lambda **_kwargs: {},
    )


_RESPONSE_SDK = {
  "AgentMessageDeltaNotification": _ResponseDelta,
  "ReasoningTextDeltaNotification": type("_ReasoningDelta", (_ResponseDelta,), {}),
  "ItemStartedNotification": _ResponseItemStarted,
  "McpToolCallThreadItem": _ResponseMcpToolCall,
  "ThreadTokenUsageUpdatedNotification": _ResponseTokenUsage,
}


_STABLE_TURN_ID = "turn-stable-1"


@pytest.mark.parametrize("evidence", [
  "agent_text_delta", "reasoning_delta", "model_tool_call",
])
def test_codex_stop_after_model_output_reports_a_provider_response(
  monkeypatch, evidence,
):
  """A Stop can cut a turn the provider was already answering; that partial
  output (an owner card's tool call included) still proves availability."""
  payload = {
    "agent_text_delta": lambda: _ResponseDelta("Looking"),
    "reasoning_delta": lambda: _RESPONSE_SDK["ReasoningTextDeltaNotification"]("Plan"),
    "model_tool_call": lambda: _ResponseItemStarted(_ResponseMcpToolCall()),
  }[evidence]()
  result, _bc = _run_turn_whose_stream_dies(
    monkeypatch,
    _KilledTransportError("Codex process closed stdout. stderr_tail="),
    on_register=_mark_interrupted,
    notifications=[SimpleNamespace(method="item", payload=payload)],
    sdk_patch=_RESPONSE_SDK,
    turn_id=_STABLE_TURN_ID,
  )

  assert result["error"] is None
  assert result["terminal_status"] == "interrupted"
  assert result["provider_responded"] is True


@pytest.mark.parametrize("local_frames", [
  "none", "this_turn_usage", "replayed_earlier_turn_usage", "unknown_turn_usage",
  "empty_delta", "user_message_echo",
])
def test_codex_stop_before_model_output_reports_no_provider_response(
  monkeypatch, local_frames,
):
  """Submitted input that the provider never answered must not read as proof
  that an older quota limit is stale, whatever preceded Stop. Token usage is
  accounting, even when stamped with this turn's id: it keeps its metrics
  attribution but is not model output."""
  notifications = {
    "none": [],
    "this_turn_usage": [_ResponseTokenUsage(_STABLE_TURN_ID)],
    "replayed_earlier_turn_usage": [_ResponseTokenUsage("earlier-turn")],
    "unknown_turn_usage": [_ResponseTokenUsage("")],
    "empty_delta": [_ResponseDelta("")],
    "user_message_echo": [_ResponseItemStarted(_ResponseUserMessage())],
  }[local_frames]
  result, _bc = _run_turn_whose_stream_dies(
    monkeypatch,
    _KilledTransportError("Codex process closed stdout. stderr_tail="),
    on_register=_mark_interrupted,
    notifications=[SimpleNamespace(method="item", payload=p) for p in notifications],
    sdk_patch=_RESPONSE_SDK,
    turn_id=_STABLE_TURN_ID,
  )

  assert result["error"] is None
  assert result["terminal_status"] == "interrupted"
  assert "provider_responded" not in result
  if local_frames == "this_turn_usage":
    # Metrics attribution for this turn's own model call is unchanged.
    assert len(result["usage_metrics"]["model_calls"]) == 1


def test_codex_completed_turn_with_model_output_reports_a_provider_response(
  monkeypatch,
):
  completed_turn = SimpleNamespace(id=_STABLE_TURN_ID, usage=None, error=None)
  thread = _FakeThread("thread-1", _FakeTurnHandle([
    SimpleNamespace(method="item", payload=_ResponseDelta("Done.")),
    SimpleNamespace(method="item", payload=_ResponseTokenUsage(_STABLE_TURN_ID)),
    SimpleNamespace(
      method="turn/completed",
      payload=_FakeTurnCompletedNotification(completed_turn),
    ),
  ], turn_id=_STABLE_TURN_ID))

  class FakeAsyncCodex:
    def __init__(self, config=None):
      self.config = config

    async def __aenter__(self):
      return self

    async def __aexit__(self, _exc_type, _exc, _tb):
      return None

    async def thread_start(self, *_args, **_kwargs):
      return thread

  sdk = _fake_sdk(FakeAsyncCodex)
  sdk.update(_RESPONSE_SDK)
  monkeypatch.setattr(codex_sdk_runner, "_sdk_imports", lambda: sdk)
  result = asyncio.run(codex_sdk_runner.run_codex_sdk_turn(
    user_message="hello", session_id=None, base_env={}, cwd="/tmp",
    chat_id="chat-response-complete", bc=_FakeBroadcast(),
    pending_questions={}, db=None,
  ))

  assert result["error"] is None
  assert result["provider_responded"] is True


def test_codex_turn_model_call_publishes_live_context_occupancy(monkeypatch):
  """Each of this turn's model calls updates the composer's context gauge
  with the same figure the settled run records for its last call."""
  class TokenUsageUpdated:
    def __init__(self, token_usage):
      self.token_usage = token_usage

  usage = SimpleNamespace(
    last=SimpleNamespace(
      input_tokens=200, cached_input_tokens=100, output_tokens=100,
      reasoning_output_tokens=50, total_tokens=300,
    ),
    total=SimpleNamespace(
      input_tokens=1_000, cached_input_tokens=400, output_tokens=100,
      reasoning_output_tokens=50, total_tokens=1_100,
    ),
    model_context_window=200_000,
  )
  _result, bc = _run_turn_whose_stream_dies(
    monkeypatch,
    _KilledTransportError("Codex process closed stdout. stderr_tail="),
    on_register=_mark_interrupted,
    notifications=[
      SimpleNamespace(
        method="thread/tokenUsage/updated",
        payload=TokenUsageUpdated(usage),
      ),
    ],
    sdk_patch={"ThreadTokenUsageUpdatedNotification": TokenUsageUpdated},
  )

  assert [e for e in bc.events if e.get("type") == "context_usage"] == [{
    "type": "context_usage",
    "provider": "codex",
    "input_tokens": 200,
    "context_window": 200_000,
  }]


def test_run_codex_sdk_turn_unrequested_transport_death_stays_an_error(
  monkeypatch, caplog,
):
  """The same transport death with no stop pending is still a real failure.

  Only a teardown we asked for may be reclassified, so a provider-side crash
  stays an error. Its owner-facing text is the clean, copyable message rather
  than the raw "closed stdout. stderr_tail=..." dump; the full dying words are
  preserved in the server log for forensics.
  """
  result, _bc = _run_turn_whose_stream_dies(
    monkeypatch,
    _KilledTransportError("Codex process closed stdout. stderr_tail=boom"),
  )

  assert result["error"] == codex_sdk_runner._TRANSPORT_DEATH_MESSAGE
  assert "stderr_tail" not in result["error"]
  assert result.get("terminal_status") is None
  assert registry.get_handle("chat-1", RunnerKind.CODEX_SDK) is None
  assert any(
    record.levelname == "ERROR"
    and "closed unexpectedly" in record.message
    and "stderr_tail=boom" in record.message
    for record in caplog.records
  )


def test_run_codex_sdk_turn_non_transport_failure_during_stop_stays_an_error(
  monkeypatch,
):
  """A pending stop must not launder an unrelated bug into a clean stop.

  Without this, any defect that happens to fire inside a stop window
  returns "interrupted" with no error and no log line — invisible in both
  the transcript and chat.log.
  """
  result, _bc = _run_turn_whose_stream_dies(
    monkeypatch,
    ValueError("unexpected notification payload"),
    on_register=_mark_interrupted,
  )

  assert result["error"] == "unexpected notification payload"
  assert result.get("terminal_status") is None


def test_run_codex_sdk_turn_provider_fault_during_stop_keeps_its_error(
  monkeypatch,
):
  """A provider fault that merely looks closed-ish must still be reported.

  Non-retryable provider errors reach this except path as plain
  RuntimeErrors carrying the app-server's own words, and "is not running"
  is ordinary phrasing for a broken MCP server. Only the transport itself
  dying may be reclassified: if the guard is widened to
  _is_closed_turn_error, a stop in flight turns a real failure into a
  silent clean interrupt.
  """
  result, _bc = _run_turn_whose_stream_dies(
    monkeypatch,
    RuntimeError("MCP server 'x' is not running"),
    on_register=_mark_interrupted,
  )

  assert result["error"] == "MCP server 'x' is not running"
  assert result.get("terminal_status") is None


def test_run_codex_sdk_turn_failed_turn_still_reports_what_it_spent(
  monkeypatch,
):
  """Tokens burned before a crash are still tokens burned.

  Every other exit routes its usage through with_usage; the raw error exit
  used to drop it, so a turn that streamed for minutes and then died looked
  free in the budget ledger.
  """
  class TokenUsageUpdated:
    def __init__(self, token_usage):
      self.token_usage = token_usage

  class Usage:
    def __init__(self, total_tokens):
      self.last = SimpleNamespace(
        input_tokens=200, cached_input_tokens=100, output_tokens=100,
        reasoning_output_tokens=50, total_tokens=300,
      )
      self.total = SimpleNamespace(
        input_tokens=1_000, cached_input_tokens=400, output_tokens=100,
        reasoning_output_tokens=50, total_tokens=total_tokens,
      )
      self.model_context_window = 200_000

    def model_dump(self, **_kwargs):
      return {
        "last": vars(self.last),
        "total": vars(self.total),
        "modelContextWindow": self.model_context_window,
      }

  result, _bc = _run_turn_whose_stream_dies(
    monkeypatch,
    ValueError("unexpected notification payload"),
    notifications=[
      SimpleNamespace(
        method="thread/tokenUsage/updated",
        payload=TokenUsageUpdated(Usage(1_100)),
      ),
    ],
    sdk_patch={"ThreadTokenUsageUpdatedNotification": TokenUsageUpdated},
  )

  assert result["error"] == "unexpected notification payload"
  assert result["usage"]["total"]["total_tokens"] == 1_100
  # One update means no thread delta to compute, so the exact numbers are
  # normalize_codex_usage's business; what this test owns is that the error
  # exit carries the metrics at all.
  assert "usage_metrics" in result


def test_run_codex_sdk_turn_superseded_generation_kill_is_interrupted(
  monkeypatch,
):
  """A newer turn taking over the chat is also Möbius ending this one.

  This leg needs no ActiveCodexTurn at all, so it is the one that reaches
  a teardown during startup — pinned here so a later narrowing of
  stop_requested() to the interrupt flag alone goes red.
  """
  superseded = {"value": False}

  result, _bc = _run_turn_whose_stream_dies(
    monkeypatch,
    _KilledTransportError("Codex process closed stdout. stderr_tail="),
    on_register=lambda _handle: superseded.update(value=True),
    should_abort=lambda: superseded["value"],
  )

  assert result["error"] is None
  assert result["terminal_status"] == "interrupted"


def test_run_codex_sdk_turn_error_notification_will_retry_continues(monkeypatch):
  class AgentMessageDeltaNotification:
    def __init__(self, delta: str):
      self.delta = delta

  sdk = _fake_sdk(object)
  completed_turn = SimpleNamespace(id="turn-1", usage=None, error=None)
  notifications = [
    SimpleNamespace(
      method="error",
      payload=sdk["ErrorNotification"](
        error=SimpleNamespace(message="transient"),
        thread_id="thread-1",
        turn_id="turn-1",
        will_retry=True,
      ),
    ),
    SimpleNamespace(
      method="agent_message/delta",
      payload=AgentMessageDeltaNotification("still running"),
    ),
    SimpleNamespace(
      method="turn/completed",
      payload=_FakeTurnCompletedNotification(completed_turn),
    ),
  ]
  turn_handle = _FakeTurnHandle(notifications)
  thread = _FakeThread("thread-1", turn_handle)

  class FakeAsyncCodex:
    def __init__(self, config=None):
      self.config = config

    async def __aenter__(self):
      return self

    async def __aexit__(self, _exc_type, _exc, _tb):
      return None

    async def thread_start(self, *_args, **_kwargs):
      return thread

  sdk["AsyncCodex"] = FakeAsyncCodex
  sdk["AgentMessageDeltaNotification"] = AgentMessageDeltaNotification
  monkeypatch.setattr(codex_sdk_runner, "_sdk_imports", lambda: sdk)

  bc = _FakeBroadcast()
  result = asyncio.run(
    codex_sdk_runner.run_codex_sdk_turn(
      user_message="hello",
      session_id=None,
      base_env={},
      cwd="/tmp",
      chat_id="chat-1",
      bc=bc,
      pending_questions={},
      db=None,
    )
  )

  # The provider answered after its own retry, so the turn reports a response.
  assert result == {
    "session_id": "thread-1",
    "cost_usd": None,
    "error": None,
    "provider_responded": True,
  }
  assert bc.events == [
    {"type": "session_init", "session_id": "thread-1"},
    {"type": "text", "content": "still running"},
  ]
  assert registry.get_handle("chat-1", RunnerKind.CODEX_SDK) is None


def test_run_codex_sdk_turn_publishes_thinking_for_reasoning_deltas(
  monkeypatch,
):
  """Codex reasoning deltas surface as `thinking` events, like Claude.

  Both visible reasoning stream names (item/reasoning/textDelta and
  item/reasoning/summaryTextDelta) translate to the same provider-agnostic
  `thinking` event; an empty delta publishes nothing. The runner also asks
  Codex for an auto reasoning summary so the richest public summary stream is
  opted in.
  """
  class ReasoningTextDeltaNotification:
    def __init__(self, delta: str, item_id=None, content_index=None):
      self.delta = delta
      self.item_id = item_id
      self.content_index = content_index

  class ReasoningSummaryTextDeltaNotification:
    def __init__(self, delta: str, item_id=None, summary_index=None):
      self.delta = delta
      self.item_id = item_id
      self.summary_index = summary_index

  class AgentMessageDeltaNotification:
    def __init__(self, delta: str):
      self.delta = delta

  completed_turn = SimpleNamespace(id="turn-1", usage=None, error=None)
  notifications = [
    SimpleNamespace(
      method="item/reasoning/textDelta",
      payload=ReasoningTextDeltaNotification("plotting", "reason-1", 0),
    ),
    SimpleNamespace(
      method="item/reasoning/summaryTextDelta",
      payload=ReasoningSummaryTextDeltaNotification(" the route", "reason-1", 1),
    ),
    SimpleNamespace(
      method="item/reasoning/textDelta",
      payload=ReasoningTextDeltaNotification(""),
    ),
    SimpleNamespace(
      method="item/agentMessage/delta",
      payload=AgentMessageDeltaNotification("answer"),
    ),
    SimpleNamespace(
      method="turn/completed",
      payload=_FakeTurnCompletedNotification(completed_turn),
    ),
  ]
  thread = _FakeThread("thread-1", _FakeTurnHandle(notifications))

  class FakeAsyncCodex:
    def __init__(self, config=None):
      self.config = config

    async def __aenter__(self):
      return self

    async def __aexit__(self, _exc_type, _exc, _tb):
      return None

    async def thread_start(self, *_args, **_kwargs):
      return thread

  sdk = _fake_sdk(FakeAsyncCodex)
  sdk["AgentMessageDeltaNotification"] = AgentMessageDeltaNotification
  sdk["ReasoningTextDeltaNotification"] = ReasoningTextDeltaNotification
  sdk["ReasoningSummaryTextDeltaNotification"] = (
    ReasoningSummaryTextDeltaNotification
  )
  monkeypatch.setattr(codex_sdk_runner, "_sdk_imports", lambda: sdk)
  monkeypatch.setattr(codex_sdk_runner.time, "time", lambda: 3.25)

  bc = _FakeBroadcast()
  result = asyncio.run(
    codex_sdk_runner.run_codex_sdk_turn(
      user_message="hello",
      session_id=None,
      base_env={},
      cwd="/tmp",
      chat_id="chat-1",
      bc=bc,
      pending_questions={},
      db=None,
    )
  )

  assert result["error"] is None
  assert thread.turn_kwargs["summary"] == "auto"
  assert bc.events == [
    {"type": "session_init", "session_id": "thread-1"},
    {"type": "thinking", "content": "plotting", "ts": 3250,
     "segment_id": "codex:reason-1:content:0"},
    {"type": "thinking", "content": " the route", "ts": 3250,
     "segment_id": "codex:reason-1:summary:1"},
    {"type": "text", "content": "answer"},
  ]
  assert registry.get_handle("chat-1", RunnerKind.CODEX_SDK) is None


def test_run_codex_sdk_turn_persists_thread_id_before_terminal_result(
  monkeypatch,
):
  sdk = _fake_sdk(object)
  completed_turn = SimpleNamespace(id="turn-1", usage=None, error=None)
  turn_handle = _FakeTurnHandle([
    SimpleNamespace(
      method="turn/completed",
      payload=_FakeTurnCompletedNotification(completed_turn),
    ),
  ])
  thread = _FakeThread("thread-early", turn_handle)

  class FakeAsyncCodex:
    def __init__(self, config=None):
      self.config = config

    async def __aenter__(self):
      return self

    async def __aexit__(self, _exc_type, _exc, _tb):
      return None

    async def thread_start(self, *_args, **_kwargs):
      return thread

  sdk["AsyncCodex"] = FakeAsyncCodex
  monkeypatch.setattr(codex_sdk_runner, "_sdk_imports", lambda: sdk)

  db = SessionLocal()
  try:
    db.add(create_chat(
      id="chat-early",
      title="t",
      messages=[],
      pending_messages=[],
      provider="codex",
      session_id=None,
    ))
    db.commit()

    result = asyncio.run(
      codex_sdk_runner.run_codex_sdk_turn(
        user_message="hello",
        session_id=None,
        base_env={},
        cwd="/tmp",
        chat_id="chat-early",
        bc=_FakeBroadcast(),
        pending_questions={},
        db=db,
      )
    )

    assert result["session_id"] == "thread-early"
    db.expire_all()
    chat = db.query(models.Chat).filter(models.Chat.id == "chat-early").first()
    assert chat.session_id == "thread-early"
  finally:
    db.close()


def test_run_codex_sdk_turn_error_notification_fatal_raises(monkeypatch):
  sdk = _fake_sdk(object)
  notifications = [
    SimpleNamespace(
      method="error",
      payload=sdk["ErrorNotification"](
        error=SimpleNamespace(message="fatal error"),
        thread_id="thread-1",
        turn_id="turn-1",
        will_retry=False,
      ),
    )
  ]
  turn_handle = _FakeTurnHandle(notifications)
  thread = _FakeThread("thread-1", turn_handle)

  class FakeAsyncCodex:
    def __init__(self, config=None):
      self.config = config

    async def __aenter__(self):
      return self

    async def __aexit__(self, _exc_type, _exc, _tb):
      return None

    async def thread_start(self, *_args, **_kwargs):
      return thread

  sdk["AsyncCodex"] = FakeAsyncCodex
  monkeypatch.setattr(codex_sdk_runner, "_sdk_imports", lambda: sdk)

  result = asyncio.run(
    codex_sdk_runner.run_codex_sdk_turn(
      user_message="hello",
      session_id=None,
      base_env={},
      cwd="/tmp",
      chat_id="chat-1",
      bc=_FakeBroadcast(),
      pending_questions={},
      db=None,
    )
  )

  assert result["error"] is not None
  assert "fatal error" in result["error"]


def test_run_codex_sdk_turn_rejects_stream_exhaustion_without_terminal(
  monkeypatch,
):
  """A drained stream without TurnCompleted must not masquerade as success."""
  thread = _FakeThread("thread-1", _FakeTurnHandle([]))

  class FakeAsyncCodex:
    def __init__(self, config=None):
      self.config = config

    async def __aenter__(self):
      return self

    async def __aexit__(self, _exc_type, _exc, _tb):
      return None

    async def thread_start(self, *_args, **_kwargs):
      return thread

  monkeypatch.setattr(
    codex_sdk_runner,
    "_sdk_imports",
    lambda: _fake_sdk(FakeAsyncCodex),
  )

  result = asyncio.run(
    codex_sdk_runner.run_codex_sdk_turn(
      user_message="hello",
      session_id=None,
      base_env={},
      cwd="/tmp",
      chat_id="chat-1",
      bc=_FakeBroadcast(),
      pending_questions={},
      db=None,
    )
  )

  assert result["error"] == (
    "Codex turn stream ended without a turn/completed notification."
  )
  assert result.get("terminal_status") is None


@pytest.mark.parametrize(
  ("status", "sdk_error", "interrupt_requested", "expected"),
  [
    (
      _FakeTurnStatus.failed,
      None,
      False,
      "Codex turn failed without an error message.",
    ),
    (
      _FakeTurnStatus.interrupted,
      None,
      False,
      "Codex turn was interrupted unexpectedly.",
    ),
    (_FakeTurnStatus.interrupted, None, True, None),
    (_FakeTurnStatus.completed, None, False, None),
  ],
)
def test_codex_terminal_status_is_validated(
  status,
  sdk_error,
  interrupt_requested,
  expected,
):
  sdk = _fake_sdk(object)
  turn = SimpleNamespace(
    status=status,
    error=sdk_error,
    items=[],
  )
  message_phases = (
    [_FakeMessagePhase.final_answer.value]
    if status == _FakeTurnStatus.completed
    else []
  )

  error, terminal_status, final_phase = (
    codex_sdk_runner._codex_terminal_error(
      turn,
      sdk,
      interrupt_requested=interrupt_requested,
      completed_message_phases=message_phases,
    )
  )

  assert error == expected
  assert terminal_status == status.value
  assert final_phase == (
    _FakeMessagePhase.final_answer.value
    if status == _FakeTurnStatus.completed
    else None
  )


def test_chatgpt_model_rejection_explains_connection_and_recovery():
  error = (
    "{\"detail\":\"The 'gpt-5.6-sol' model is not supported when using "
    "Codex with a ChatGPT account.\"}"
  )

  message = codex_sdk_runner._codex_user_error(error)

  assert message == (
    "gpt-5.6-sol isn’t available for this ChatGPT account. Codex is "
    "connected, but this account’s current plan or model rollout does not "
    "include it. Choose another Codex model from this chat’s Model menu, "
    "then try again."
  )


def test_upstream_stream_stall_explains_the_stop_and_keeps_the_detail():
  error = (
    "stream disconnected before completion: Upstream error from "
    "InferenceNet: Inference stream timed out: No next token received for "
    "60000ms"
  )

  message = codex_sdk_runner._codex_user_error(error)

  assert message.startswith("The model stream stalled mid-answer")
  assert "send a message to continue" in message
  # The provider's exact words stay in the block so the failure is reportable.
  assert "No next token received for 60000ms" in message


def test_mobius_gateway_max_request_cost_points_to_mobius_you():
  # The gateway's 402 body names the maximum request cost; it does not prove
  # the account has no remaining credit.
  error = (
    "unexpected status 402 Payment Required: {\"error\":{\"message\":"
    "\"not enough credits for the maximum request cost\",\"type\":"
    "\"insufficient_credits\",\"code\":\"insufficient_credits\"}}"
  )

  from app.codex_events import MOBIUS_MAX_REQUEST_COST_MESSAGE

  message = codex_sdk_runner._codex_user_error(error)

  assert message == MOBIUS_MAX_REQUEST_COST_MESSAGE
  assert "[Open Settings](/shell/?settings=mobius-models)" in message


def test_unknown_codex_error_stays_verbatim():
  error = "upstream returned 503"
  assert codex_sdk_runner._codex_user_error(error) == error


def test_codex_completed_turn_without_agent_message_is_not_success():
  sdk = _fake_sdk(object)
  turn = SimpleNamespace(
    status=_FakeTurnStatus.completed,
    error=None,
    items=[],
  )

  error, terminal_status, final_phase = (
    codex_sdk_runner._codex_terminal_error(
      turn,
      sdk,
      interrupt_requested=False,
      completed_message_phases=[],
    )
  )

  assert error == "Codex turn completed without an agent final answer."
  assert terminal_status == "completed"
  assert final_phase is None


def test_codex_commentary_only_completion_is_not_a_final_answer():
  sdk = _fake_sdk(object)
  turn = SimpleNamespace(
    status=_FakeTurnStatus.completed,
    error=None,
    items=[],
  )

  error, terminal_status, final_phase = (
    codex_sdk_runner._codex_terminal_error(
      turn,
      sdk,
      interrupt_requested=False,
      completed_message_phases=[_FakeMessagePhase.commentary.value],
    )
  )

  assert error == (
    "Codex turn completed after commentary without a final answer."
  )
  assert terminal_status == "completed"
  assert final_phase == "commentary"


def test_codex_completed_turn_items_recover_a_dropped_message_notification():
  class AgentMessage:
    def __init__(self, phase):
      self.phase = phase

  sdk = _fake_sdk(object)
  sdk["AgentMessageThreadItem"] = AgentMessage
  turn = SimpleNamespace(
    status=_FakeTurnStatus.completed,
    error=None,
    items=[AgentMessage(_FakeMessagePhase.commentary)],
  )

  error, terminal_status, final_phase = (
    codex_sdk_runner._codex_terminal_error(
      turn,
      sdk,
      interrupt_requested=False,
      completed_message_phases=[],
    )
  )

  assert error == (
    "Codex turn completed after commentary without a final answer."
  )
  assert terminal_status == "completed"
  assert final_phase == "commentary"


def test_codex_completed_turn_items_override_notification_order():
  class AgentMessage:
    def __init__(self, phase):
      self.phase = phase

  sdk = _fake_sdk(object)
  sdk["AgentMessageThreadItem"] = AgentMessage
  turn = SimpleNamespace(
    status=_FakeTurnStatus.completed,
    error=None,
    items=[
      AgentMessage(_FakeMessagePhase.final_answer),
      AgentMessage(_FakeMessagePhase.commentary),
    ],
  )

  error, terminal_status, final_phase = (
    codex_sdk_runner._codex_terminal_error(
      turn,
      sdk,
      interrupt_requested=False,
      # A duplicated earlier notification must not rescue a non-final tail.
      completed_message_phases=[_FakeMessagePhase.final_answer.value],
    )
  )

  assert error == (
    "Codex turn completed after commentary without a final answer."
  )
  assert terminal_status == "completed"
  assert final_phase == "commentary"


def test_codex_earlier_final_followed_by_commentary_is_not_complete():
  sdk = _fake_sdk(object)
  turn = SimpleNamespace(
    status=_FakeTurnStatus.completed,
    error=None,
    items=[],
  )

  error, _, final_phase = codex_sdk_runner._codex_terminal_error(
    turn,
    sdk,
    interrupt_requested=False,
    completed_message_phases=[
      _FakeMessagePhase.final_answer.value,
      _FakeMessagePhase.commentary.value,
    ],
  )

  assert error == (
    "Codex turn completed after commentary without a final answer."
  )
  assert final_phase == "commentary"


@pytest.mark.parametrize("phase", [_FakeMessagePhase.final_answer.value, None])
def test_codex_explicit_and_legacy_final_messages_are_accepted(phase):
  sdk = _fake_sdk(object)
  turn = SimpleNamespace(
    status=_FakeTurnStatus.completed,
    error=None,
    items=[],
  )

  error, terminal_status, final_phase = (
    codex_sdk_runner._codex_terminal_error(
      turn,
      sdk,
      interrupt_requested=False,
      completed_message_phases=[
        _FakeMessagePhase.commentary.value,
        phase,
      ],
    )
  )

  assert error is None
  assert terminal_status == "completed"
  assert final_phase == phase


# ---------------------------------------------------------------------------
# skill_loaded observability — Codex mirror. Codex has no Read tool and
# no can_use_tool hook; skill loads surface as shell reads of
# /data/shared/skills/<name>.md in the command-execution item stream.
# ---------------------------------------------------------------------------

def test_skill_names_in_command_extracts_and_dedupes():
  cmd = (
    "cat /data/shared/skills/memory.md && "
    "sed -n 1,40p /data/shared/skills/building-apps.md; "
    "cat /data/shared/skills/memory.md"
  )
  names = codex_events._skill_names_in_command(cmd, "/data")
  assert names == ["memory", "building-apps"]


def test_skill_names_in_command_counts_entry_documents_not_resources():
  cmd = (
    "cat /data/.codex/skills/theming/SKILL.md && "
    "node /data/.codex/skills/impeccable/scripts/context.mjs "
    "--target frontend/src/components/ChatView/ChatView.jsx && "
    "cat /data/.codex/skills/impeccable/reference/optimize.md && "
    "cat .codex/skills/impeccable/reference/craft-floor.md"
  )
  names = codex_events._skill_names_in_command(cmd, "/data")
  assert names == ["theming"]


def test_skill_names_in_command_ignores_other_paths():
  fn = codex_events._skill_names_in_command
  assert fn("cat /data/shared/memory/index.md", "/data") == []
  assert fn("cat /elsewhere/shared/skills/memory.md", "/data") == []
  assert fn("cat /elsewhere/.codex/skills/theming/SKILL.md", "/data") == []
  assert fn("cat /data/shared/skills/notes.txt", "/data") == []
  assert fn("cat /data/.codex/skills/.mobius-managed.json", "/data") == []
  assert fn("", "/data") == []


def test_observe_skill_reads_publishes_targeted_receipt_and_activity(monkeypatch):
  import os

  from app import activity
  from app.config import get_settings

  logged: list[tuple] = []
  monkeypatch.setattr(
    activity, "log_skill_load",
    lambda chat_id, skill, ts=None: logged.append((chat_id, skill)),
  )

  class _Cmd:
    def __init__(self, command):
      self.command = command
      self.id = "cmd-skill-1"

  sdk = {"CommandExecutionThreadItem": _Cmd}
  bc = _FakeBroadcast()
  skills = os.path.join(get_settings().data_dir, "shared", "skills")
  item = _Cmd(f"cat {skills}/cron.md")
  codex_sdk_runner._observe_skill_reads(item, sdk, bc=bc, chat_id="cx-1")
  assert bc.events == [{
    "type": "skill_loaded", "skill": "cron",
    "tool_use_id": "cmd-skill-1",
  }]
  assert logged == [("cx-1", "cron")]

  # Non-command items and non-skill commands emit nothing.
  class _Other:
    command = f"cat {skills}/cron.md"

  codex_sdk_runner._observe_skill_reads(
    _Other(), sdk, bc=bc, chat_id="cx-1",
  )
  codex_sdk_runner._observe_skill_reads(
    _Cmd("ls /data"), sdk, bc=bc, chat_id="cx-1",
  )
  assert len(bc.events) == 1


def test_observe_skill_reads_never_raises(monkeypatch):
  """Fire-and-forget: a broken broadcast must not break the loop."""
  import os

  from app.config import get_settings

  class _Cmd:
    def __init__(self, command):
      self.command = command

  class _ExplodingBus:
    def publish(self, event):
      raise RuntimeError("wire down")

  sdk = {"CommandExecutionThreadItem": _Cmd}
  skills = os.path.join(get_settings().data_dir, "shared", "skills")
  codex_sdk_runner._observe_skill_reads(
    _Cmd(f"cat {skills}/memory.md"), sdk, bc=_ExplodingBus(),
    chat_id="cx-2",
  )


class _FakeCollabItem:
  """Stand-in CollabAgentToolCallThreadItem exposing only what the collab
  builders + child-link recorder read: id, tool.value, prompt, status.value,
  agents_states[*].message, and receiver_thread_ids. Instances are registered
  as the sdk["CollabAgentToolCallThreadItem"] class so isinstance dispatch fires."""

  def __init__(
    self,
    *,
    item_id="collab-1",
    tool="spawnAgent",
    prompt=None,
    status="completed",
    messages=None,
    receivers=None,
  ):
    self.id = item_id
    self.tool = SimpleNamespace(value=tool)
    self.prompt = prompt
    self.status = SimpleNamespace(value=status)
    self.agents_states = {
      f"child-{i}": SimpleNamespace(
        message=m, status=SimpleNamespace(value="completed"),
      )
      for i, m in enumerate(messages or [])
    }
    self.receiver_thread_ids = receivers or []


def test_tool_start_event_collab_wait_is_ordinary_background_activity():
  # VERIFIED live reality on codex 0.144.5: a delegation turn streams the collab
  # tool ONLY as the `wait` op, which carries no helper identity. The invariant
  # is that this remains ordinary Task activity and never opens task lifecycle.
  sdk = {"CollabAgentToolCallThreadItem": _FakeCollabItem}
  item = _FakeCollabItem(item_id="c-0", tool="wait", prompt=None)
  event = codex_sdk_runner._tool_start_event(item, sdk)
  assert event == {
    "type": "tool_start",
    "tool": "Task",
    "input": "Working in the background",
  }
  assert not event["type"].startswith("task_")


def test_tool_start_event_collab_prompt_remains_ordinary_activity():
  # Prompt-present path (a future SDK that surfaces the spawn op with a prompt,
  # or this test fake): keep the "<op>: <prompt>" form so the chip names the
  # delegated work. Not what fires today — the live wait op has no prompt.
  sdk = {"CollabAgentToolCallThreadItem": _FakeCollabItem}
  item = _FakeCollabItem(
    item_id="c-1", tool="spawnAgent", prompt="review the diff for races",
  )
  event = codex_sdk_runner._tool_start_event(item, sdk)
  assert event == {
    "type": "tool_start",
    "tool": "Task",
    "input": "spawnAgent: review the diff for races",
  }


def test_tool_start_event_collab_description_truncates_long_prompt():
  sdk = {"CollabAgentToolCallThreadItem": _FakeCollabItem}
  item = _FakeCollabItem(tool="spawnAgent", prompt="x" * 500)
  event = codex_sdk_runner._tool_start_event(item, sdk)
  assert len(event["input"]) == 120
  assert event["input"].startswith("spawnAgent: xxx")


def test_tool_completed_events_collab_summary_is_ordinary_tool_output():
  sdk = {"CollabAgentToolCallThreadItem": _FakeCollabItem}
  item = _FakeCollabItem(
    item_id="c-2", status="completed",
    messages=["found a bug", "wrote a test"],
  )
  events = codex_sdk_runner._tool_completed_events(item, sdk)
  assert events == [
    {"type": "tool_output", "content": "found a bug; wrote a test"},
    {"type": "tool_end"},
  ]
  assert all(not event["type"].startswith("task_") for event in events)


def test_tool_completed_events_collab_wait_is_ordinary_tool_end():
  # The invariant is that an empty runtime wait emits only the ordinary tool_end
  # and never manufactures a task_done with a per-helper status.
  sdk = {"CollabAgentToolCallThreadItem": _FakeCollabItem}
  item = _FakeCollabItem(item_id="c-3", status="failed", messages=[])
  events = codex_sdk_runner._tool_completed_events(item, sdk)
  assert events == [{"type": "tool_end"}]
  assert all(not event["type"].startswith("task_") for event in events)


def test_record_collab_child_links_attributes_spawned_children(db):
  # Locks the DEFENSIVE path: on codex 0.144.5 receiver_thread_ids is always
  # empty so this never fires in production, but a future SDK that populates it
  # on a spawn op must still attribute each child thread to this chat.
  db.add(create_chat(
    id="collab-chat", title="t", messages=[], pending_messages=[],
    provider="codex", session_id=None,
  ))
  db.commit()

  sdk = {"CollabAgentToolCallThreadItem": _FakeCollabItem}
  item = _FakeCollabItem(tool="spawnAgent", receivers=["child-A", "child-B"])
  asyncio.run(
    codex_sdk_runner._record_collab_child_links(
      item, sdk, chat_id="collab-chat",
    )
  )

  db.expire_all()
  a = db.get(models.ChatSessionLink, ("codex", "child-A"))
  b = db.get(models.ChatSessionLink, ("codex", "child-B"))
  assert a is not None and a.chat_id == "collab-chat"
  assert b is not None and b.chat_id == "collab-chat"


def test_record_collab_child_links_ignores_non_spawn_ops(db):
  # sendInput / resumeAgent reference a child already recorded at its spawn;
  # they must not mint a fresh first-sight row here (gate is spawn-only).
  db.add(create_chat(
    id="collab-chat-2", title="t", messages=[], pending_messages=[],
    provider="codex", session_id=None,
  ))
  db.commit()

  sdk = {"CollabAgentToolCallThreadItem": _FakeCollabItem}
  item = _FakeCollabItem(tool="sendInput", receivers=["child-A"])
  asyncio.run(
    codex_sdk_runner._record_collab_child_links(
      item, sdk, chat_id="collab-chat-2",
    )
  )

  assert db.get(models.ChatSessionLink, ("codex", "child-A")) is None


def test_persist_session_id_records_codex_link(db):
  # Item 1: the persistence funnel (run on both thread_start and thread_resume)
  # records the append-only codex session->chat link alongside the actor's
  # Chat.session_id write.
  db.add(create_chat(
    id="codex-persist", title="t", messages=[], pending_messages=[],
    provider="codex", session_id=None,
  ))
  db.commit()

  asyncio.run(
    codex_sdk_runner._persist_session_id(db, "codex-persist", "thread-xyz")
  )

  db.expire_all()
  link = db.get(models.ChatSessionLink, ("codex", "thread-xyz"))
  assert link is not None
  assert link.chat_id == "codex-persist"
  assert link.first_seen_at == link.last_seen_at


def test_persist_session_id_skips_synthetic_turn_without_db(monkeypatch, caplog):
  # Reflection invokes the shared Codex runner with a synthetic chat id and no
  # database session. It has no Chat row to update and must not initialize the
  # chat writer/session-link stack (which also requires the web app's secrets).
  from app import chat_writer, session_links

  def fail_writer_lookup():
    raise AssertionError("synthetic turn must not initialize the chat writer")

  async def fail_link_write(*_args, **_kwargs):
    raise AssertionError("synthetic turn must not record a chat session link")

  monkeypatch.setattr(chat_writer, "get_writer", fail_writer_lookup)
  monkeypatch.setattr(session_links, "record_session_link_async", fail_link_write)

  asyncio.run(
    codex_sdk_runner._persist_session_id(
      None, "reflection-nightly", "thread-synthetic",
    )
  )

  assert "Codex session id persistence failed" not in caplog.text


def test_codex_native_sub_agent_tools_stay_off_even_when_the_model_asks_for_them():
  """Möbius helpers replace Codex's own ``collaboration.*`` tools.

  Codex 0.157 lets a model catalog entry's ``multi_agent_version`` ("v2" for
  the bundled models) re-enable them despite both feature flags; only
  ``agents.enabled=false`` overrides the model, and the v2 feature outranks
  that switch, so both must be off.
  """
  ov = codex_sdk_runner._codex_config_overrides()
  assert "agents.enabled=false" in ov
  assert "features.multi_agent_v2.enabled=false" in ov
  assert "features.multi_agent=false" in ov
  assert not any("multi_agent_v2.enabled=true" in o for o in ov)
  assert not any(o.startswith("agents.enabled=true") for o in ov)


def test_codex_config_overrides_disable_competing_native_goal_runtime(monkeypatch):
  assert "features.goals=false" in codex_sdk_runner._codex_config_overrides()




def test_delegated_codex_approval_guard_fails_closed():
  sync = SimpleNamespace(_approval_handler=None)
  codex = SimpleNamespace(_client=SimpleNamespace(_sync=sync))

  codex_sdk_runner._install_delegated_approval_handler(
    codex, chat_id="delegated-child",
  )

  assert sync._approval_handler(
    "item/commandExecution/requestApproval", {"command": ["touch", "x"]},
  ) == {"decision": "decline"}
  assert sync._approval_handler(
    "item/fileChange/requestApproval", {"reason": "edit"},
  ) == {"decision": "decline"}
  assert sync._approval_handler("unknown/method", {}) == {}


@pytest.mark.parametrize(
  "scope, expected_sandbox, expected_approval",
  [
    (None, "full-access", "auto_review"),
    ("write", "full-access", "deny_all"),
  ],
)
@pytest.mark.parametrize("session_id", [None, "thread-policy"])
def test_codex_delegation_policy_reaches_the_provider_boundary(
  monkeypatch,
  scope,
  expected_sandbox,
  expected_approval,
  session_id,
):
  completed = SimpleNamespace(id="turn-policy", usage=None, error=None)
  thread = _FakeThread(
    "thread-policy",
    _FakeTurnHandle([SimpleNamespace(
      method="turn/completed",
      payload=_FakeTurnCompletedNotification(completed),
    )]),
  )
  captured = {}
  paths = {
    "codex": "/usr/local/bin/codex",
    "setsid": "/usr/bin/setsid",
  }
  monkeypatch.setattr(
    codex_sdk_runner.shutil, "which", lambda name: paths.get(name),
  )

  class FakeAsyncCodex:
    def __init__(self, config=None):
      captured["config"] = config

    async def __aenter__(self):
      return self

    async def __aexit__(self, *_args):
      return None

    async def thread_start(self, **kwargs):
      captured["thread"] = kwargs
      return thread

    async def thread_resume(self, requested, **kwargs):
      assert requested == "thread-policy"
      captured["thread"] = kwargs
      return thread

  monkeypatch.setattr(
    codex_sdk_runner, "_sdk_imports", lambda: _fake_sdk(FakeAsyncCodex),
  )
  policy = None if scope is None else SimpleNamespace()

  result = asyncio.run(codex_sdk_runner.run_codex_sdk_turn(
    user_message="inspect",
    session_id=session_id,
    base_env={},
    cwd="/tmp",
    chat_id=f"policy-{scope or 'owner'}",
    bc=_FakeBroadcast(),
    pending_questions={},
    db=None,
    run_policy=policy,
  ))

  overrides = captured["config"].kwargs["config_overrides"]
  assert "tools.experimental_request_user_input.enabled=false" in overrides
  assert captured["thread"]["sandbox"] == expected_sandbox
  assert captured["thread"]["approval_mode"] == expected_approval
  control = captured["thread"]["config"]["mcp_servers"]["mobius_control"]
  assert control["tools"] == {
    name: {"approval_mode": "approve"}
    for name in platform_tools.expected_control_tool_names(
      top_level=scope is None,
    )
  }
  assert not any("use_legacy_landlock" in override for override in overrides)
  launch = captured["config"].kwargs["launch_args_override"]
  assert "--landlock-access" not in launch
  assert launch[0] == "/usr/bin/setsid"
  assert launch[launch.index("/usr/local/bin/codex") - 1] == "/usr/bin/setsid"
  assert result["error"] is None


def test_codex_app_server_launch_args_preserve_overrides_under_setsid(
  monkeypatch,
):
  paths = {
    "setsid": "/usr/bin/setsid",
  }
  monkeypatch.setattr(
    codex_sdk_runner.shutil,
    "which",
    lambda name: paths.get(name),
  )

  args = codex_sdk_runner._codex_app_server_launch_args(
    "/usr/local/bin/codex",
    ["feature.one=true", "feature.two=false"],
  )

  assert args == [
    "/usr/bin/setsid",
    "/usr/local/bin/codex",
    "--config",
    "feature.one=true",
    "--config",
    "feature.two=false",
    "app-server",
    "--listen",
    "stdio://",
  ]


def test_codex_process_group_id_refuses_shared_uvicorn_group(monkeypatch):
  codex = SimpleNamespace(
    _client=SimpleNamespace(
      _sync=SimpleNamespace(_proc=SimpleNamespace(pid=4321)),
    ),
  )
  monkeypatch.setattr(codex_sdk_runner.os, "getpgid", lambda _pid: 4000)
  monkeypatch.setattr(codex_sdk_runner.os, "getpgrp", lambda: 4000)

  assert codex_sdk_runner._codex_process_group_id(codex) is None


def test_codex_call_executor_progresses_with_default_pool_saturated():
  async def scenario():
    loop = asyncio.get_running_loop()
    release = threading.Event()
    occupied = threading.Event()
    saturated = ThreadPoolExecutor(max_workers=1)
    replacement = ThreadPoolExecutor(max_workers=1)
    loop.set_default_executor(saturated)

    def occupy_default_worker():
      occupied.set()
      release.wait()

    blocker = loop.run_in_executor(None, occupy_default_worker)
    while not occupied.is_set():
      await asyncio.sleep(0)

    client = SimpleNamespace(_call_sync=lambda *_args, **_kwargs: None)
    codex = SimpleNamespace(_client=client)
    owner = codex_sdk_runner._install_codex_call_executor(
      codex, "chat-owned-executor",
    )
    try:
      assert owner is not None
      worker_name = await asyncio.wait_for(
        client._call_sync(lambda: threading.current_thread().name),
        timeout=1,
      )
      assert worker_name.startswith("mobius-codex-chat-own")
    finally:
      owner.close()
      release.set()
      await blocker
      loop.set_default_executor(replacement)
      saturated.shutdown(wait=True)

  asyncio.run(scenario())


def test_process_group_capture_poll_backs_off_after_startup_window():
  spin = codex_sdk_runner._PROCESS_GROUP_CAPTURE_SPIN_SECONDS
  assert codex_sdk_runner._process_group_capture_delay(spin / 2) == 0
  assert codex_sdk_runner._process_group_capture_delay(spin) == (
    codex_sdk_runner._PROCESS_GROUP_CAPTURE_POLL_SECONDS
  )
  assert codex_sdk_runner._PROCESS_GROUP_CAPTURE_POLL_SECONDS > 0


def test_codex_cleanup_ends_the_group_and_the_runs_own_commands(monkeypatch):
  calls = []
  monkeypatch.setattr(
    codex_sdk_runner,
    "terminate_agent_processes",
    lambda pgid, **kw: calls.append((pgid, kw["run_marker"])) or True,
  )

  assert codex_sdk_runner._terminate_codex_processes(4321, "run-1") is True
  assert calls == [(4321, "run-1")]


def test_run_codex_sdk_turn_reaps_isolated_descendants(monkeypatch):
  completed_turn = SimpleNamespace(id="turn-1", usage=None, error=None)
  notifications = [
    SimpleNamespace(
      method="turn/completed",
      payload=_FakeTurnCompletedNotification(completed_turn),
    )
  ]
  thread = _FakeThread("thread-1", _FakeTurnHandle(notifications))

  class FakeAsyncCodex:
    def __init__(self, config=None):
      self.config = config
      self._client = SimpleNamespace(
        _sync=SimpleNamespace(
          _proc=SimpleNamespace(pid=4321),
          _approval_handler=None,
        ),
      )

    async def __aenter__(self):
      return self

    async def __aexit__(self, _exc_type, _exc, _tb):
      return None

    async def thread_start(self, *_args, **_kwargs):
      return thread

  monkeypatch.setattr(
    codex_sdk_runner,
    "_sdk_imports",
    lambda: _fake_sdk(FakeAsyncCodex),
  )
  monkeypatch.setattr(codex_sdk_runner.shutil, "which", lambda name: {
    "codex": "/usr/local/bin/codex",
    "setsid": "/usr/bin/setsid",
  }.get(name))
  monkeypatch.setattr(codex_sdk_runner.os, "getpgid", lambda _pid: 4321)
  monkeypatch.setattr(codex_sdk_runner.os, "getpgrp", lambda: 9999)
  reaped = []
  monkeypatch.setattr(
    codex_sdk_runner,
    "_terminate_codex_processes",
    lambda pgid, _run_marker: reaped.append(pgid) or True,
  )
  monkeypatch.setattr(
    codex_sdk_runner,
    "_persist_session_id",
    lambda *_args, **_kwargs: asyncio.sleep(0),
  )

  result = asyncio.run(codex_sdk_runner.run_codex_sdk_turn(
    user_message="hello",
    session_id=None,
    base_env={},
    cwd="/tmp",
    chat_id="chat-process-group",
    bc=_FakeBroadcast(),
    pending_questions={},
    db=None,
  ))

  assert result["error"] is None
  assert reaped == [4321]


def test_run_codex_sdk_turn_reaps_group_when_initialization_fails(monkeypatch):
  class FakeAsyncCodex:
    def __init__(self, config=None):
      self.config = config
      self._client = SimpleNamespace(
        _sync=SimpleNamespace(_proc=None, _approval_handler=None),
      )

    async def __aenter__(self):
      # Model the pinned SDK's lifecycle: start() publishes _proc, initialize()
      # yields/fails, and close() clears _proc before __aenter__ re-raises.
      self._client._sync._proc = SimpleNamespace(pid=4321)
      await asyncio.sleep(0)
      self._client._sync._proc = None
      raise RuntimeError("initialize failed")

    async def __aexit__(self, _exc_type, _exc, _tb):
      return None

  monkeypatch.setattr(
    codex_sdk_runner,
    "_sdk_imports",
    lambda: _fake_sdk(FakeAsyncCodex),
  )
  monkeypatch.setattr(codex_sdk_runner.shutil, "which", lambda name: {
    "codex": "/usr/local/bin/codex",
    "setsid": "/usr/bin/setsid",
  }.get(name))
  monkeypatch.setattr(codex_sdk_runner.os, "getpgid", lambda _pid: 4321)
  monkeypatch.setattr(codex_sdk_runner.os, "getpgrp", lambda: 9999)
  reaped = []
  monkeypatch.setattr(
    codex_sdk_runner,
    "_terminate_codex_processes",
    lambda pgid, _run_marker: reaped.append(pgid) or True,
  )

  result = asyncio.run(codex_sdk_runner.run_codex_sdk_turn(
    user_message="hello",
    session_id=None,
    base_env={},
    cwd="/tmp",
    chat_id="chat-init-failure",
    bc=_FakeBroadcast(),
    pending_questions={},
    db=None,
  ))

  assert "initialize failed" in result["error"]
  assert reaped == [4321]


def test_run_codex_sdk_turn_cancel_after_entry_still_reaps_group(monkeypatch):
  owner_task = None

  class FakeAsyncCodex:
    def __init__(self, config=None):
      self.config = config
      self._client = SimpleNamespace(
        _sync=SimpleNamespace(
          _proc=SimpleNamespace(pid=4321),
          _approval_handler=None,
        ),
      )

    async def __aenter__(self):
      # Deliver cancellation at the first await after entry. The runner must
      # synchronously retain the PGID and must not cancel its capture-task
      # ownership while unwinding.
      asyncio.get_running_loop().call_soon(owner_task.cancel)
      return self

    async def __aexit__(self, _exc_type, _exc, _tb):
      return None

    async def thread_start(self, *_args, **_kwargs):
      await asyncio.sleep(0)
      raise AssertionError("cancellation should land before thread start")

  monkeypatch.setattr(
    codex_sdk_runner,
    "_sdk_imports",
    lambda: _fake_sdk(FakeAsyncCodex),
  )
  monkeypatch.setattr(codex_sdk_runner.shutil, "which", lambda name: {
    "codex": "/usr/local/bin/codex",
    "setsid": "/usr/bin/setsid",
  }.get(name))
  monkeypatch.setattr(codex_sdk_runner.os, "getpgid", lambda _pid: 4321)
  monkeypatch.setattr(codex_sdk_runner.os, "getpgrp", lambda: 9999)
  reaped = []
  monkeypatch.setattr(
    codex_sdk_runner,
    "_terminate_codex_processes",
    lambda pgid, _run_marker: reaped.append(pgid) or True,
  )

  async def scenario():
    nonlocal owner_task
    owner_task = asyncio.current_task()
    with pytest.raises(asyncio.CancelledError):
      await codex_sdk_runner.run_codex_sdk_turn(
        user_message="hello",
        session_id=None,
        base_env={},
        cwd="/tmp",
        chat_id="chat-cancel-after-entry",
        bc=_FakeBroadcast(),
        pending_questions={},
        db=None,
      )

  asyncio.run(scenario())

  assert reaped == [4321]


def test_run_codex_sdk_turn_cancel_during_threaded_start_waits_then_reaps(
  monkeypatch,
):
  """Cancellation cannot outrun the pinned SDK's asyncio.to_thread(start)."""
  worker_started = threading.Event()
  release_worker = threading.Event()

  class FakeAsyncCodex:
    def __init__(self, config=None):
      self.config = config
      self._client = SimpleNamespace(
        _sync=SimpleNamespace(_proc=None, _approval_handler=None),
      )

    async def __aenter__(self):
      def threaded_start():
        worker_started.set()
        assert release_worker.wait(timeout=2)
        self._client._sync._proc = SimpleNamespace(pid=4321)

      # Match the pinned SDK: cancelling this await does not stop the worker.
      await asyncio.to_thread(threaded_start)
      return self

    async def __aexit__(self, _exc_type, _exc, _tb):
      self._client._sync._proc = None
      return None

    async def thread_start(self, *_args, **_kwargs):
      raise AssertionError("deferred cancellation must land before thread start")

  monkeypatch.setattr(
    codex_sdk_runner,
    "_sdk_imports",
    lambda: _fake_sdk(FakeAsyncCodex),
  )
  monkeypatch.setattr(codex_sdk_runner.shutil, "which", lambda name: {
    "codex": "/usr/local/bin/codex",
    "setsid": "/usr/bin/setsid",
  }.get(name))
  monkeypatch.setattr(codex_sdk_runner.os, "getpgid", lambda _pid: 4321)
  monkeypatch.setattr(codex_sdk_runner.os, "getpgrp", lambda: 9999)
  reaped = []
  monkeypatch.setattr(
    codex_sdk_runner,
    "_terminate_codex_processes",
    lambda pgid, _run_marker: reaped.append(pgid) or True,
  )

  async def scenario():
    task = asyncio.create_task(codex_sdk_runner.run_codex_sdk_turn(
      user_message="hello",
      session_id=None,
      base_env={},
      cwd="/tmp",
      chat_id="chat-cancel-during-start",
      bc=_FakeBroadcast(),
      pending_questions={},
      db=None,
    ))
    while not worker_started.is_set():
      await asyncio.sleep(0)
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done()
    release_worker.set()
    with pytest.raises(asyncio.CancelledError):
      await task

  asyncio.run(scenario())

  assert reaped == [4321]


@pytest.mark.parametrize("cancel_count", [1, 2, 5])
def test_run_codex_sdk_turn_start_failure_preserves_deferred_cancellation(
  monkeypatch, cancel_count,
):
  """Caller cancellation wins after owned startup later fails internally."""
  startup_ready = None
  release_startup = None

  class FakeAsyncCodex:
    def __init__(self, config=None):
      self.config = config
      self._client = SimpleNamespace(
        _sync=SimpleNamespace(_proc=None, _approval_handler=None),
      )

    async def __aenter__(self):
      self._client._sync._proc = SimpleNamespace(pid=4321)
      startup_ready.set()
      await release_startup.wait()
      # Match an initialize failure after the SDK has closed/forgotten its
      # direct process. The concurrent capture task is now the only PGID owner.
      self._client._sync._proc = None
      raise RuntimeError("initialize failed after caller cancellation")

    async def __aexit__(self, _exc_type, _exc, _tb):
      raise AssertionError("a failed enter must not invoke __aexit__")

  monkeypatch.setattr(
    codex_sdk_runner,
    "_sdk_imports",
    lambda: _fake_sdk(FakeAsyncCodex),
  )
  monkeypatch.setattr(codex_sdk_runner.shutil, "which", lambda name: {
    "codex": "/usr/local/bin/codex",
    "setsid": "/usr/bin/setsid",
  }.get(name))
  monkeypatch.setattr(codex_sdk_runner.os, "getpgid", lambda _pid: 4321)
  monkeypatch.setattr(codex_sdk_runner.os, "getpgrp", lambda: 9999)
  reaped = []
  monkeypatch.setattr(
    codex_sdk_runner,
    "_terminate_codex_processes",
    lambda pgid, _run_marker: reaped.append(pgid) or True,
  )

  async def scenario():
    nonlocal startup_ready, release_startup
    startup_ready = asyncio.Event()
    release_startup = asyncio.Event()
    task = asyncio.create_task(codex_sdk_runner.run_codex_sdk_turn(
      user_message="hello",
      session_id=None,
      base_env={},
      cwd="/tmp",
      chat_id=f"chat-cancel-failed-start-{cancel_count}",
      bc=_FakeBroadcast(),
      pending_questions={},
      db=None,
    ))
    await startup_ready.wait()
    # Let the concurrent PGID watcher observe the published process before the
    # fake SDK forgets it on initialization failure.
    await asyncio.sleep(0)
    for _ in range(cancel_count):
      task.cancel()
      await asyncio.sleep(0)
      assert not task.done()
    release_startup.set()
    with pytest.raises(asyncio.CancelledError):
      await task

  asyncio.run(scenario())

  assert reaped == [4321]


@pytest.mark.parametrize("cancel_count", [1, 2, 5])
def test_run_codex_sdk_turn_waits_for_sdk_exit_before_reap_and_return(
  monkeypatch, cancel_count,
):
  """Repeated cancellation cannot outrun the SDK's threaded close/wait."""
  body_ready = None
  close_started = threading.Event()
  release_close = threading.Event()
  close_finished = threading.Event()
  order = []

  class FakeAsyncCodex:
    def __init__(self, config=None):
      self.config = config
      self._client = SimpleNamespace(
        _sync=SimpleNamespace(
          _proc=SimpleNamespace(pid=4321),
          _approval_handler=None,
        ),
      )

    async def __aenter__(self):
      return self

    async def __aexit__(self, _exc_type, _exc, _tb):
      def close_worker():
        close_started.set()
        assert release_close.wait(timeout=5)
        self._client._sync._proc = None
        order.append("close")
        close_finished.set()

      # Match the pinned SDK close path. Cancelling this await must never
      # abandon either a queued or already-running direct-child wait.
      await asyncio.to_thread(close_worker)
      return None

    async def thread_start(self, *_args, **_kwargs):
      body_ready.set()
      await asyncio.Future()

  monkeypatch.setattr(
    codex_sdk_runner,
    "_sdk_imports",
    lambda: _fake_sdk(FakeAsyncCodex),
  )
  monkeypatch.setattr(codex_sdk_runner.shutil, "which", lambda name: {
    "codex": "/usr/local/bin/codex",
    "setsid": "/usr/bin/setsid",
  }.get(name))
  monkeypatch.setattr(codex_sdk_runner.os, "getpgid", lambda _pid: 4321)
  monkeypatch.setattr(codex_sdk_runner.os, "getpgrp", lambda: 9999)

  def reap(pgid, _run_marker):
    assert pgid == 4321
    assert close_finished.is_set()
    order.append("reap")
    return True

  monkeypatch.setattr(
    codex_sdk_runner,
    "_terminate_codex_processes",
    reap,
  )

  async def scenario():
    nonlocal body_ready
    body_ready = asyncio.Event()
    task = asyncio.create_task(codex_sdk_runner.run_codex_sdk_turn(
      user_message="hello",
      session_id=None,
      base_env={},
      cwd="/tmp",
      chat_id=f"chat-cancel-sdk-exit-{cancel_count}",
      bc=_FakeBroadcast(),
      pending_questions={},
      db=None,
    ))
    await body_ready.wait()
    task.cancel()
    assert await asyncio.to_thread(close_started.wait, 2)
    for _ in range(cancel_count - 1):
      task.cancel()
      await asyncio.sleep(0)
    assert not task.done()
    assert not close_finished.is_set()
    assert order == []
    release_close.set()
    with pytest.raises(asyncio.CancelledError):
      await task

  asyncio.run(scenario())

  assert close_finished.is_set()
  assert order == ["close", "reap"]


class _CancelledTurnHarness:
  """A Codex turn that blocks in its body, its teardown steps recorded."""

  def __init__(self, monkeypatch):
    self.order = []
    self.body_ready = None
    harness = self

    class FakeAsyncCodex:
      def __init__(self, config=None):
        self.config = config
        self._client = SimpleNamespace(
          _sync=SimpleNamespace(
            _proc=SimpleNamespace(pid=4321),
            _approval_handler=None,
          ),
        )

      async def __aenter__(self):
        return self

      async def __aexit__(self, _exc_type, _exc, _tb):
        return None

      async def thread_start(self, *_args, **_kwargs):
        return await harness.thread_start()

    monkeypatch.setattr(
      codex_sdk_runner, "_sdk_imports", lambda: _fake_sdk(FakeAsyncCodex),
    )
    monkeypatch.setattr(codex_sdk_runner.shutil, "which", lambda name: {
      "codex": "/usr/local/bin/codex",
      "setsid": "/usr/bin/setsid",
    }.get(name))
    monkeypatch.setattr(codex_sdk_runner.os, "getpgid", lambda _pid: 4321)
    monkeypatch.setattr(codex_sdk_runner.os, "getpgrp", lambda: 9999)
    monkeypatch.setattr(
      codex_sdk_runner, "_terminate_codex_processes",
      lambda *_args: self.order.append("reap") or True,
    )
    monkeypatch.setattr(
      codex_sdk_runner, "_install_codex_call_executor",
      lambda *_args: SimpleNamespace(close=lambda: self.order.append("executor close")),
    )

  async def thread_start(self):
    """By default the turn blocks before it has a thread."""
    self.body_ready.set()
    await asyncio.Future()

  async def start(self, chat_id):
    """Start the turn and return its task once its body is running."""
    self.body_ready = asyncio.Event()
    task = asyncio.create_task(codex_sdk_runner.run_codex_sdk_turn(
      user_message="hello",
      session_id=None,
      base_env={},
      cwd="/tmp",
      chat_id=chat_id,
      bc=_FakeBroadcast(),
      pending_questions={},
      db=None,
    ))
    await self.body_ready.wait()
    return task


@pytest.fixture
def cancelled_turn(monkeypatch):
  return _CancelledTurnHarness(monkeypatch)


def test_cancelled_turn_reap_finishes_then_closes_executor_and_cancel_wins(
  monkeypatch, caplog, cancelled_turn,
):
  """A failing reap during a cancelled turn neither skips the executor close
  nor replaces the cancellation; the cancel lands only after the reap."""
  from tests.cancel_helpers import BlockedWorker

  order = cancelled_turn.order

  def reap_fails():
    order.append("reap")
    raise RuntimeError("kill failed")

  reap = BlockedWorker(reap_fails)
  monkeypatch.setattr(codex_sdk_runner, "_terminate_codex_processes", reap)

  async def scenario():
    task = await cancelled_turn.start("chat-cancel-failed-reap")
    task.cancel("turn stopped")
    assert await asyncio.to_thread(reap.entered.wait, 5)
    task.cancel("turn stopped again")
    await asyncio.sleep(.02)
    assert not task.done() and order == []
    reap.release.set()
    with pytest.raises(asyncio.CancelledError, match="^turn stopped$"):
      await task

  asyncio.run(scenario())
  assert order == ["reap", "executor close"]
  assert "process reap failed" in caplog.text and "kill failed" in caplog.text


def test_cancel_during_generated_file_capture_still_reaps_and_closes(
  monkeypatch, cancelled_turn,
):
  """A second cancellation in the first teardown await skips nothing after it."""
  order = cancelled_turn.order
  publish_started = finish_publish = None

  async def publish(*_args, **_kwargs):
    publish_started.set()
    await finish_publish.wait()
    order.append("publish")

  monkeypatch.setattr(codex_sdk_runner.generated_files, "publish_inbox_files", publish)

  async def scenario():
    nonlocal publish_started, finish_publish
    publish_started, finish_publish = asyncio.Event(), asyncio.Event()
    task = await cancelled_turn.start("chat-cancel-during-capture")
    task.cancel("turn stopped")
    await asyncio.wait_for(publish_started.wait(), 5)
    task.cancel("turn stopped again")
    await asyncio.sleep(.02)
    assert not task.done() and order == []
    finish_publish.set()
    with pytest.raises(asyncio.CancelledError, match="^turn stopped$"):
      await task

  asyncio.run(scenario())
  assert order == ["publish", "reap", "executor close"]


def test_cancel_during_steer_settlement_still_unregisters_reaps_and_closes(
  monkeypatch, cancelled_turn,
):
  """A second cancellation in the steer settlement skips nothing after it."""
  order = cancelled_turn.order
  settle_started = finish_settle = None

  class BlockedTurn(_FakeTurnHandle):
    async def stream(self):
      cancelled_turn.body_ready.set()
      await asyncio.Future()
      yield  # pragma: no cover

  async def thread_start():
    return _FakeThread("thread-steer", BlockedTurn())

  async def finish_steer(self):
    settle_started.set()
    await finish_settle.wait()
    order.append("steer settled")

  cancelled_turn.thread_start = thread_start
  monkeypatch.setattr(
    codex_sdk_runner.ActiveCodexTurn, "finish_steer_before_turn_end", finish_steer,
  )
  monkeypatch.setattr(
    codex_sdk_runner, "_persist_session_id", lambda *_args, **_kwargs: asyncio.sleep(0),
  )

  async def scenario():
    nonlocal settle_started, finish_settle
    settle_started, finish_settle = asyncio.Event(), asyncio.Event()
    task = await cancelled_turn.start("chat-cancel-during-steer-settlement")
    task.cancel("turn stopped")
    await asyncio.wait_for(settle_started.wait(), 5)
    task.cancel("turn stopped again")
    await asyncio.sleep(.02)
    assert not task.done() and order == []
    finish_settle.set()
    with pytest.raises(asyncio.CancelledError, match="^turn stopped$"):
      await task

  asyncio.run(scenario())
  assert order == ["steer settled", "reap", "executor close"]
  assert registry.get_handle(
    "chat-cancel-during-steer-settlement", RunnerKind.CODEX_SDK,
  ) is None


def test_run_codex_sdk_turn_fallback_does_not_start_capture_poller(
  monkeypatch,
):
  completed_turn = SimpleNamespace(id="turn-1", usage=None, error=None)
  notifications = [
    SimpleNamespace(
      method="turn/completed",
      payload=_FakeTurnCompletedNotification(completed_turn),
    )
  ]
  thread = _FakeThread("thread-1", _FakeTurnHandle(notifications))

  class FakeAsyncCodex:
    def __init__(self, config=None):
      self.config = config

    async def __aenter__(self):
      return self

    async def __aexit__(self, _exc_type, _exc, _tb):
      return None

    async def thread_start(self, *_args, **_kwargs):
      return thread

  monkeypatch.setattr(
    codex_sdk_runner,
    "_sdk_imports",
    lambda: _fake_sdk(FakeAsyncCodex),
  )
  monkeypatch.setattr(codex_sdk_runner.shutil, "which", lambda name: {
    "codex": "/usr/local/bin/codex",
    "setsid": None,
  }.get(name))

  async def forbidden_poller(*_args, **_kwargs):
    raise AssertionError("fallback launch must not start PGID polling")

  monkeypatch.setattr(
    codex_sdk_runner,
    "_capture_codex_process_group_during_start",
    forbidden_poller,
  )
  monkeypatch.setattr(
    codex_sdk_runner,
    "_persist_session_id",
    lambda *_args, **_kwargs: asyncio.sleep(0),
  )

  result = asyncio.run(codex_sdk_runner.run_codex_sdk_turn(
    user_message="hello",
    session_id=None,
    base_env={},
    cwd="/tmp",
    chat_id="chat-fallback-no-poll",
    bc=_FakeBroadcast(),
    pending_questions={},
    db=None,
  ))

  assert result["error"] is None


@pytest.mark.parametrize("session_id", [None, "resumed-thread"])
def test_run_codex_sdk_turn_controls_prompt_layers(monkeypatch, session_id):
  # Fresh and resumed threads receive the same immutable constitution as their
  # base prompt, with provider-authored developer/personality layers disabled.
  # Re-supplying the snapshot on resume also keeps a compacted thread anchored
  # without trusting its original instructions to survive indefinitely.
  completed_turn = SimpleNamespace(id="turn-r", usage=None, error=None)
  notifications = [
    SimpleNamespace(
      method="turn/completed",
      payload=_FakeTurnCompletedNotification(completed_turn),
    ),
  ]
  thread = _FakeThread("resumed-thread", _FakeTurnHandle(notifications))
  captured: dict = {}
  connector_plan = connector_core.ConnectorTurnPlan(
    codex_config={
      "mcp_servers": {
        "search": {
          "url": "https://mcp.example/mcp",
          "bearer_token_env_var": "MOBIUS_CONNECTOR_3_SEARCH",
        },
      },
    },
    codex_env={"MOBIUS_CONNECTOR_3_SEARCH": "private-key"},
  )

  class FakeAsyncCodex:
    def __init__(self, config=None):
      self.config = config
      captured["process_config"] = config

    async def __aenter__(self):
      return self

    async def __aexit__(self, *_a):
      return None

    async def thread_resume(self, session_id, **kwargs):
      captured["session_id"] = session_id
      captured["thread_options"] = kwargs
      return thread

    async def thread_start(self, **kwargs):
      captured["session_id"] = None
      captured["thread_options"] = kwargs
      return thread

  monkeypatch.setattr(
    codex_sdk_runner, "_sdk_imports", lambda: _fake_sdk(FakeAsyncCodex),
  )

  result = asyncio.run(codex_sdk_runner.run_codex_sdk_turn(
    user_message="continue",
    session_id=session_id,
    base_env={},
    cwd="/tmp",
    chat_id="chat-resume",
    bc=_FakeBroadcast(),
    pending_questions={},
    db=None,
    system_prompt="FROZEN CONSTITUTION SNAPSHOT",
    connector_plan=connector_plan,
  ))

  assert captured["session_id"] == session_id
  assert captured["thread_options"]["base_instructions"].startswith(
    "FROZEN CONSTITUTION SNAPSHOT"
  )
  assert "$MOBIUS_GENERATED_DIR" in (
    captured["thread_options"]["base_instructions"]
  )
  assert "Create downloadable deliverables only when the owner explicitly requests" in (
    captured["thread_options"]["base_instructions"]
  )
  assert captured["thread_options"]["developer_instructions"] == ""
  assert captured["thread_options"]["personality"] == "none"
  thread_mcp = captured["thread_options"]["config"]["mcp_servers"]
  assert thread_mcp["search"] == (
    connector_plan.codex_config["mcp_servers"]["search"]
  )
  assert thread_mcp["mobius_control"]["args"][0].endswith(
    "/scripts/mobius_control_mcp.py"
  )
  process_env = captured["process_config"].kwargs["env"]
  assert process_env["MOBIUS_CONNECTOR_3_SEARCH"] == "private-key"
  assert "private-key" not in repr(captured["thread_options"]["config"])
  assert result["session_id"] == "resumed-thread"
  assert result["error"] is None
# --- Structured rate-limit reset extraction --------------------------------
# Mirrors the installed SDK shapes:
# - RateLimitSnapshot: openai_codex/generated/v2_all.py:6724
#   (primary/secondary: RateLimitWindow|None, rate_limit_reached_type: Enum|None)
# - RateLimitWindow: v2_all.py:2928 (resets_at: int|None, used_percent: int)
# The runner reads these off AccountRateLimitsUpdatedNotification so a Codex
# quota kill parks on the provider's real reset time instead of the 30-minute
# text-parse fallback (chat._limit_park_fields), and is detected structurally.


def _window(resets_at, used_percent):
  return SimpleNamespace(resets_at=resets_at, used_percent=used_percent)


def test_extract_rate_limit_reset_falls_back_to_fullest_when_none_exhausted():
  # No window is at cap (e.g. a credit/spend-control limit with partial usage
  # windows): fall back to the fullest window's reset as a best guess.
  snapshot = SimpleNamespace(
    primary=_window(1_800_000_000, 40),
    secondary=_window(1_800_009_999, 97),
    rate_limit_reached_type="rate_limit_reached",
  )
  reset, reached = codex_sdk_runner._extract_rate_limit_reset(snapshot)
  assert reset == 1_800_009_999
  assert reached is True


def test_extract_rate_limit_reset_waits_for_latest_exhausted_window():
  # Both windows are maxed: a short window resets sooner, the weekly window
  # resets ~5 days out. The turn stays blocked until the weekly cap resets, so
  # its (later) reset is the one to park on — not the sooner short window, even
  # though a used_percent tie would otherwise keep `primary`.
  five_days = 1_800_000_000 + 5 * 24 * 3600
  snapshot = SimpleNamespace(
    primary=_window(1_800_000_000, 100),
    secondary=_window(five_days, 100),
    rate_limit_reached_type="workspace_owner_usage_limit_reached",
  )
  reset, reached = codex_sdk_runner._extract_rate_limit_reset(snapshot)
  assert reset == five_days
  assert reached is True


def test_extract_rate_limit_reset_ignores_later_unexhausted_window():
  # Only the short window is at cap; the weekly window is partial and resets
  # later. We must resume when the exhausted window clears, not wait needlessly
  # for the unexhausted later reset.
  five_days = 1_800_000_000 + 5 * 24 * 3600
  snapshot = SimpleNamespace(
    primary=_window(1_800_000_000, 100),
    secondary=_window(five_days, 40),
    rate_limit_reached_type="rate_limit_reached",
  )
  reset, reached = codex_sdk_runner._extract_rate_limit_reset(snapshot)
  assert reset == 1_800_000_000
  assert reached is True


def test_extract_rate_limit_reset_not_reached_when_type_none():
  # rate_limit_reached_type has no "ok" member, so None reliably means the cap
  # was not hit — even while windows still report their reset schedule.
  snapshot = SimpleNamespace(
    primary=_window(1_800_000_000, 30),
    secondary=None,
    rate_limit_reached_type=None,
  )
  reset, reached = codex_sdk_runner._extract_rate_limit_reset(snapshot)
  assert reset == 1_800_000_000
  assert reached is False


def test_extract_rate_limit_reset_skips_windows_without_reset():
  # A window missing resets_at must never be chosen even if it is the fullest.
  snapshot = SimpleNamespace(
    primary=_window(None, 99),
    secondary=_window(1_800_005_000, 55),
    rate_limit_reached_type="workspace_owner_usage_limit_reached",
  )
  reset, reached = codex_sdk_runner._extract_rate_limit_reset(snapshot)
  assert reset == 1_800_005_000
  assert reached is True


def test_extract_rate_limit_reset_skips_malformed_reset():
  snapshot = SimpleNamespace(
    primary=_window("not-an-epoch", 100),
    secondary=_window(1_800_005_000, 55),
    rate_limit_reached_type="rate_limit_reached",
  )
  reset, reached = codex_sdk_runner._extract_rate_limit_reset(snapshot)
  assert reset == 1_800_005_000
  assert reached is True


def test_extract_rate_limit_reset_handles_empty_and_none():
  assert codex_sdk_runner._extract_rate_limit_reset(None) == (None, False)
  empty = SimpleNamespace(
    primary=None, secondary=None, rate_limit_reached_type=None
  )
  assert codex_sdk_runner._extract_rate_limit_reset(empty) == (None, False)


def test_explicit_data_dir_reaches_session_lock_and_runner_without_server_settings(
  monkeypatch, tmp_path,
):
  """Scheduled callers need the SDK runner without the server secret config."""
  from app import codex_session_lock, config

  class _Ownership:
    def release(self):
      return None

  captured = {}

  async def fake_acquire(data_dir):
    captured["lock_data_dir"] = data_dir
    return _Ownership()

  async def fake_inner(*args, **kwargs):
    captured["inner_data_dir"] = kwargs.get("data_dir")
    return {"session_id": None, "cost_usd": None, "error": None}

  monkeypatch.setattr(
    codex_session_lock,
    "acquire_codex_session_activity_async",
    fake_acquire,
  )
  monkeypatch.setattr(codex_sdk_runner, "_run_codex_sdk_turn", fake_inner)
  monkeypatch.setattr(
    config,
    "get_settings",
    lambda: pytest.fail("explicit data_dir must not load server settings"),
  )

  result = asyncio.run(codex_sdk_runner.run_codex_sdk_turn(
    user_message="nightly",
    session_id=None,
    base_env={},
    cwd=str(tmp_path),
    chat_id="reflection-nightly",
    bc=_FakeBroadcast(),
    pending_questions={},
    db=None,
    data_dir=str(tmp_path),
  ))

  assert result["error"] is None
  assert captured == {
    "lock_data_dir": str(tmp_path),
    "inner_data_dir": str(tmp_path),
  }


@pytest.mark.parametrize("fails", [False, True])
def test_a_finished_turn_ends_the_long_hold_on_the_usage_reading(monkeypatch, tmp_path, fails):
  from app import codex_session_lock, provider_usage

  class _Ownership:
    def release(self):
      return None

  async def fake_acquire(_data_dir):
    return _Ownership()

  async def fake_inner(*_args, **_kwargs):
    if fails:
      raise RuntimeError("turn failed")
    return {"session_id": None, "cost_usd": None, "error": None}

  probes = []

  async def fake_snapshot(_provider_id, _data_dir):
    probes.append(clock[0])
    return {"state": "ready", "windows": [{"used_percent": len(probes)}]}

  clock = [1000.0]
  monkeypatch.setattr(provider_usage.time, "monotonic", lambda: clock[0])
  monkeypatch.setattr(provider_usage, "_provider_snapshot", fake_snapshot)
  monkeypatch.setattr(codex_session_lock, "acquire_codex_session_activity_async", fake_acquire)
  monkeypatch.setattr(codex_sdk_runner, "_run_codex_sdk_turn", fake_inner)

  async def scenario():
    read = lambda: provider_usage.read_provider_usage("codex", str(tmp_path))
    await read()
    clock[0] += 60
    await read()
    assert len(probes) == 1
    with contextlib.suppress(RuntimeError):
      await codex_sdk_runner.run_codex_sdk_turn(
        user_message="hi", session_id=None, base_env={}, cwd=str(tmp_path),
        chat_id="usage", bc=_FakeBroadcast(), pending_questions={}, db=None,
        data_dir=str(tmp_path),
      )
    await read()
    assert len(probes) == 2

  asyncio.run(scenario())


def test_explicit_data_dir_configures_sdk_without_server_settings(
  monkeypatch, tmp_path,
):
  """The real runner body must resolve its provider from the explicit data_dir,
  never global server settings.

  The lock-wrapper test above stubs out `_run_codex_sdk_turn`, so it never
  reaches provider resolution. This drives the actual body: a scheduled caller
  (nightly Reflection) hands an explicit `data_dir` and runs with no live
  server config. Regression guard for #1317, which routed the config-override
  lookup through `get_provider` -> `sync_app_model_providers(get_settings()
  .data_dir)`, reintroducing a server-settings read on this path; the runner
  now threads its `data_dir` into `get_provider`.
  """
  from app import config

  completed_turn = SimpleNamespace(id="turn-1", usage=None, error=None)
  notifications = [
    SimpleNamespace(
      method="turn/completed",
      payload=_FakeTurnCompletedNotification(completed_turn),
    ),
  ]
  resumed_thread = _FakeThread("thread-1", _FakeTurnHandle(notifications))

  class FakeAsyncCodex:
    last = None

    def __init__(self, config=None):
      self.config = config
      type(self).last = self

    async def __aenter__(self):
      return self

    async def __aexit__(self, *_a):
      return None

    async def thread_resume(self, *_args, **_kwargs):
      return resumed_thread

  monkeypatch.setattr(
    codex_sdk_runner, "_sdk_imports", lambda: _fake_sdk(FakeAsyncCodex),
  )
  monkeypatch.setattr(
    config,
    "get_settings",
    lambda: pytest.fail("explicit data_dir must not load server settings"),
  )

  result = asyncio.run(codex_sdk_runner.run_codex_sdk_turn(
    user_message="nightly",
    session_id="thread-1",
    base_env={},
    cwd=str(tmp_path),
    chat_id="reflection-nightly",
    bc=_FakeBroadcast(),
    pending_questions={},
    db=None,
    system_prompt="constitution",
    data_dir=str(tmp_path),
  ))

  assert result["error"] is None
  # The inner turn actually ran (so provider/config-override resolution was
  # exercised), and its config was derived from the explicit data_dir.
  assert resumed_thread.turn_args is not None
  assert FakeAsyncCodex.last.config.kwargs["env"]["CODEX_HOME"] == str(
    tmp_path / "cli-auth" / "codex"
  )


def test_run_codex_sdk_turn_reseeds_lost_session_and_records_event(monkeypatch):
  # A lost Codex session — thread_resume returns a DIFFERENT thread id than
  # requested — must reseed like the Claude runner: no error, continue on the
  # fresh thread with the chat's prior history prepended, and record a
  # codex_session_reseed activity event so the loss is not masked (Reflection
  # reads /data/logs/activity.jsonl). A genuine resume error still raises; only
  # this "different thread returned" (lost-session) case reseeds.
  completed_turn = SimpleNamespace(id="turn-x", usage=None, error=None)
  notifications = [
    SimpleNamespace(
      method="turn/completed",
      payload=_FakeTurnCompletedNotification(completed_turn),
    ),
  ]
  fresh_thread = _FakeThread("fresh-thread-999", _FakeTurnHandle(notifications))

  class FakeAsyncCodex:
    def __init__(self, config=None):
      self.config = config

    async def __aenter__(self):
      return self

    async def __aexit__(self, *_a):
      return None

    async def thread_resume(self, session_id, **kwargs):
      return fresh_thread

    async def thread_start(self, *_a, **_k):
      raise AssertionError("reseed must ride the fresh thread, not thread_start")

  events: list = []
  monkeypatch.setattr(
    codex_sdk_runner, "_sdk_imports", lambda: _fake_sdk(FakeAsyncCodex),
  )
  from app import activity
  monkeypatch.setattr(
    activity, "log_event", lambda ev, **f: events.append((ev, f)) or True,
  )

  bc = _FakeBroadcast()
  result = asyncio.run(codex_sdk_runner.run_codex_sdk_turn(
    user_message="please continue",
    session_id="lost-thread-1",
    base_env={},
    cwd="/tmp",
    chat_id="chat-reseed",
    bc=bc,
    pending_questions={},
    db=None,
    resumed_context="<resumed_context>earlier chat</resumed_context>",
  ))

  assert result["error"] is None
  assert result["session_id"] == "fresh-thread-999"
  assert {"type": "session_init", "session_id": "fresh-thread-999"} in bc.events
  assert not any(e.get("type") == "error" for e in bc.events)
  assert "<resumed_context>earlier chat</resumed_context>" in fresh_thread.turn_args[0]
  assert any(
    ev == "codex_session_reseed"
    and f.get("chat_id") == "chat-reseed"
    and f.get("requested_session") == "lost-thread-1"
    and f.get("replacement_session") == "fresh-thread-999"
    and f.get("reseeded") is True
    for ev, f in events
  )


def _missing_rollout_codex(fresh_thread, sdk_holder, *, message):
  class FakeAsyncCodex:
    def __init__(self, config=None):
      self.config = config
      self.started = False

    async def __aenter__(self):
      return self

    async def __aexit__(self, *_a):
      return None

    async def thread_resume(self, session_id, **kwargs):
      # The shape current Codex returns when the rollout file is gone.
      raise sdk_holder["sdk"]["InvalidRequestError"](-32600, message)

    async def thread_start(self, *_a, **_k):
      return fresh_thread

  return FakeAsyncCodex


def test_run_codex_sdk_turn_reseeds_when_rollout_file_is_gone(monkeypatch):
  # Codex rejects resuming a thread whose rollout was deleted instead of
  # handing back a different thread. That is still a lost session: start a
  # fresh thread and reseed it from the chat's transcript, recording the event.
  completed_turn = SimpleNamespace(id="turn-x", usage=None, error=None)
  fresh_thread = _FakeThread("fresh-thread-123", _FakeTurnHandle([
    SimpleNamespace(
      method="turn/completed",
      payload=_FakeTurnCompletedNotification(completed_turn),
    ),
  ]))
  sdk_holder: dict = {}
  fake = _missing_rollout_codex(
    fresh_thread, sdk_holder,
    message="no rollout found for thread id lost-thread-1",
  )
  sdk_holder["sdk"] = _fake_sdk(fake)
  monkeypatch.setattr(codex_sdk_runner, "_sdk_imports", lambda: sdk_holder["sdk"])
  events: list = []
  from app import activity
  monkeypatch.setattr(
    activity, "log_event", lambda ev, **f: events.append((ev, f)) or True,
  )

  bc = _FakeBroadcast()
  result = asyncio.run(codex_sdk_runner.run_codex_sdk_turn(
    user_message="please continue",
    session_id="lost-thread-1",
    base_env={},
    cwd="/tmp",
    chat_id="chat-missing-rollout",
    bc=bc,
    pending_questions={},
    db=None,
    resumed_context="<resumed_context>earlier chat</resumed_context>",
  ))

  assert result["error"] is None
  assert result["session_id"] == "fresh-thread-123"
  assert "<resumed_context>earlier chat</resumed_context>" in fresh_thread.turn_args[0]
  assert any(
    ev == "codex_session_reseed"
    and f.get("requested_session") == "lost-thread-1"
    and f.get("replacement_session") == "fresh-thread-123"
    for ev, f in events
  )


def test_run_codex_sdk_turn_other_resume_rejection_still_fails(monkeypatch):
  # Only a missing thread reseeds; any other rejected resume is a real error.
  fresh_thread = _FakeThread("unused", _FakeTurnHandle([]))
  sdk_holder: dict = {}
  fake = _missing_rollout_codex(
    fresh_thread, sdk_holder, message="model is not supported",
  )
  sdk_holder["sdk"] = _fake_sdk(fake)
  monkeypatch.setattr(codex_sdk_runner, "_sdk_imports", lambda: sdk_holder["sdk"])

  bc = _FakeBroadcast()
  result = asyncio.run(codex_sdk_runner.run_codex_sdk_turn(
    user_message="continue",
    session_id="requested-thread",
    base_env={},
    cwd="/tmp",
    chat_id="chat-1",
    bc=bc,
    pending_questions={},
    db=None,
    resumed_context="<resumed_context>earlier chat</resumed_context>",
  ))

  assert result["error"] is not None
  assert "model is not supported" in result["error"]
  assert fresh_thread.turn_args is None
  assert not any(e.get("type") == "session_init" for e in bc.events)


def test_running_codex_helper_row_shows_what_its_child_is_doing(monkeypatch):
  """The parent stream never carries a child's tool calls; its rollout does."""
  import json as _json
  from pathlib import Path

  from app.config import get_settings

  rollout = (
    Path(get_settings().data_dir) / "cli-auth" / "codex" / "sessions"
    / "2026" / "09" / "25" / "rollout-2026-09-25T03-11-43-child-thread.jsonl"
  )
  rollout.parent.mkdir(parents=True, exist_ok=True)
  rollout.write_text("".join(_json.dumps(record) + "\n" for record in [
    {"type": "event_msg", "payload": {"type": "task_started"}},
    {"type": "response_item", "payload": {
      "type": "custom_tool_call", "call_id": "c1", "name": "exec",
      "input": 'tools.exec_command({cmd:"sleep 25"})'}},
  ]))
  monkeypatch.setattr(codex_sdk_runner, "HELPER_PROGRESS_INTERVAL_S", 0.01)

  class SubActivity:
    def __init__(self, item_id, kind):
      self.id = item_id
      self.kind = kind
      self.agent_path = "/root/slow_repo_tour"
      self.agent_thread_id = "child-thread"

  class ItemStarted:
    def __init__(self, item):
      self.item = item
      self.started_at_ms = None

  completed_turn = SimpleNamespace(id="turn-1", usage=None, error=None)

  class SlowTurn(_FakeTurnHandle):
    async def stream(self):
      yield SimpleNamespace(method="item/started", payload=ItemStarted(
        SubActivity("call-1", "started")))
      await asyncio.sleep(0.2)  # the child works while the parent waits
      yield SimpleNamespace(method="item/started", payload=ItemStarted(
        SubActivity("done-1", "completed")))
      yield SimpleNamespace(
        method="turn/completed",
        payload=_FakeTurnCompletedNotification(completed_turn),
      )

  thread = _FakeThread("root", SlowTurn())

  class FakeAsyncCodex:
    def __init__(self, config=None):
      self.config = config

    async def __aenter__(self):
      return self

    async def __aexit__(self, _exc_type, _exc, _tb):
      return None

    async def thread_start(self, *_args, **_kwargs):
      return thread

  sdk = _fake_sdk(FakeAsyncCodex)
  sdk.update({
    "ItemStartedNotification": ItemStarted,
    "SubAgentActivityThreadItem": SubActivity,
  })
  monkeypatch.setattr(codex_sdk_runner, "_sdk_imports", lambda: sdk)
  bus = _FakeBroadcast()
  result = asyncio.run(codex_sdk_runner.run_codex_sdk_turn(
    user_message="delegate", session_id=None, base_env={}, cwd="/tmp",
    chat_id="chat-progress", bc=bus, pending_questions={}, db=None,
  ))

  assert result["error"] is None
  start = next(e for e in bus.events if e.get("type") == "task_start")
  assert start["description"] == "Slow repo tour"
  progress = [e for e in bus.events if e.get("type") == "task_progress"]
  assert progress and progress[0]["last_tool_name"] == "Bash"
  assert progress[0]["task_id"] == start["task_id"]


def test_a_stop_before_the_codex_turn_starts_reports_the_prompt_unsent(
  monkeypatch,
):
  """Stop won after the thread was ready but before the turn was sent, so
  nothing the turn carried reached Codex and it must not be acknowledged."""
  thread = _FakeThread("thread-a", _FakeTurnHandle([]))

  class FakeAsyncCodex:
    def __init__(self, config=None):
      self.config = config

    async def __aenter__(self):
      return self

    async def __aexit__(self, _exc_type, _exc, _tb):
      return None

    async def thread_resume(self, *_args, **_kwargs):
      return thread

  monkeypatch.setattr(
    codex_sdk_runner, "_sdk_imports", lambda: _fake_sdk(FakeAsyncCodex),
  )
  result = asyncio.run(codex_sdk_runner.run_codex_sdk_turn(
    user_message="hello", session_id="thread-a", base_env={}, cwd="/tmp",
    chat_id="chat-stop-before-turn", bc=_FakeBroadcast(),
    pending_questions={}, db=None, should_abort=lambda: True,
  ))

  assert thread.turn_args is None
  assert result["error"] is None
  assert result["prompt_sent"] is False
  assert "provider_responded" not in result


@pytest.mark.parametrize("delivery", ["notification", "completed"])
@pytest.mark.parametrize("info, expected", [
  ("contextWindowExceeded", {"context_window_exceeded": True}),
  ({"httpConnectionFailed": {"httpStatusCode": 413}}, {"api_error_status": 413}),
  ({"responseStreamConnectionFailed": {"httpStatusCode": 413}}, {"api_error_status": 413}),
  ({"responseStreamDisconnected": {"httpStatusCode": 413}}, {"api_error_status": 413}),
  ({"responseTooManyFailedAttempts": {"httpStatusCode": 413}}, {"api_error_status": 413}),
])
def test_typed_size_failure_reaches_recovery_without_matching_error_prose(
  monkeypatch, delivery, info, expected,
):
  from app import chat
  types = pytest.importorskip("openai_codex.generated.v2_all")
  error = types.TurnError.model_validate({
    "message": "Provider refused this input.", "codexErrorInfo": info,
  })
  sdk = _fake_sdk(None)
  if delivery == "notification":
    notification = SimpleNamespace(
      method="error", payload=sdk["ErrorNotification"](
        error=error, thread_id="thread-1", turn_id="turn-1", will_retry=False,
      ),
    )
  else:
    notification = SimpleNamespace(
      method="turn/completed", payload=_FakeTurnCompletedNotification(
        SimpleNamespace(id="turn-1", status=_FakeTurnStatus.failed, error=error),
      ),
    )
  result, bc = _run_turn_whose_stream_dies(
    monkeypatch, AssertionError("must finish at the size failure"),
    notifications=[notification],
    sdk_patch={"ErrorNotification": sdk["ErrorNotification"]},
  )
  assert result["error"] == error.message
  assert {key: result[key] for key in expected} == expected
  assert not result.get("oom_killed")
  assert chat._park_exit(bc, result, result["error"]) == {
    "parked": False, "oversized": True,
  }
  if info == "contextWindowExceeded":
    assert "model's context window" in bc.events[-1]["message"]


@pytest.mark.parametrize("reached_type, credits", [
  ("workspace_owner_credits_depleted", True),
  ("workspace_member_credits_depleted", True),
  ("workspace_member_usage_limit_reached", False),
])
def test_structured_credits_depletion_reaches_park_exit_as_credits_pause(
  monkeypatch, reached_type, credits,
):
  # The structured reached type, not the error wording, decides whether a
  # reached Codex limit is a timed rate limit or a manual credits pause.
  from app import chat
  types = pytest.importorskip("openai_codex.generated.v2_all")
  sdk = _fake_sdk(None)
  limits = types.AccountRateLimitsUpdatedNotification.model_validate({
    "rateLimits": {"rateLimitReachedType": reached_type},
  })
  error = types.TurnError.model_validate({"message": "Codex usage limit reached."})
  result, bc = _run_turn_whose_stream_dies(
    monkeypatch, AssertionError("must finish at the limit error"),
    notifications=[
      SimpleNamespace(method="account/rateLimits/updated", payload=limits),
      SimpleNamespace(method="error", payload=sdk["ErrorNotification"](
        error=error, thread_id="thread-1", turn_id="turn-1", will_retry=False,
      )),
    ],
    sdk_patch={
      "AccountRateLimitsUpdatedNotification":
        types.AccountRateLimitsUpdatedNotification,
      "ErrorNotification": sdk["ErrorNotification"],
    },
  )
  assert result["api_error_status"] == 429
  assert result.get("credits_depleted", False) is credits
  kwargs = chat._park_exit(bc, result, result["error"], provider_id="codex")
  if credits:
    assert kwargs == {"parked": False}
    assert bc.events[-1]["pause"] == {"kind": "credits", "provider": "codex"}
  else:
    assert kwargs["parked"] is True


@pytest.mark.parametrize("info", [
  None, "badRequest", "sessionBudgetExceeded", "usageLimitExceeded",
  {"httpConnectionFailed": {"httpStatusCode": 400}},
  {"httpConnectionFailed": {"httpStatusCode": 429}},
  {"httpConnectionFailed": {"httpStatusCode": 500}},
])
def test_non_size_sdk_errors_do_not_gain_context_recovery(info):
  types = pytest.importorskip("openai_codex.generated.v2_all")
  error = types.TurnError.model_validate({
    "message": "Image dimensions too large", "codexErrorInfo": info,
  })
  assert codex_events._codex_size_failure(error) == {}


def test_sdk_retrying_size_notice_is_not_a_terminal_recovery(monkeypatch):
  types = pytest.importorskip("openai_codex.generated.v2_all")
  error = types.TurnError.model_validate({
    "message": "Provider refused input.", "codexErrorInfo": "contextWindowExceeded",
  })
  sdk = _fake_sdk(None)
  result, _ = _run_turn_whose_stream_dies(
    monkeypatch, AssertionError("must finish normally"),
    notifications=[
      SimpleNamespace(method="error", payload=sdk["ErrorNotification"](
        error=error, thread_id="thread-1", turn_id="turn-1", will_retry=True,
      )),
      *_goal_completion_notifications(),
    ],
    sdk_patch={"ErrorNotification": sdk["ErrorNotification"]},
  )
  assert not result.get("context_window_exceeded")
  assert result["error"] is None


def test_own_stop_does_not_turn_stale_size_details_into_recovery(monkeypatch):
  types = pytest.importorskip("openai_codex.generated.v2_all")
  error = types.TurnError.model_validate({
    "message": "Provider refused input.", "codexErrorInfo": "contextWindowExceeded",
  })
  result, _ = _run_turn_whose_stream_dies(
    monkeypatch, AssertionError("must finish at interruption"),
    on_register=_mark_interrupted,
    notifications=[SimpleNamespace(
      method="turn/completed", payload=_FakeTurnCompletedNotification(
        SimpleNamespace(id="turn-1", status=_FakeTurnStatus.interrupted, error=error),
      ),
    )],
  )
  assert result["error"] is None
  assert result["terminal_status"] == "interrupted"
  assert not result.get("context_window_exceeded")


_IMAGE_RESULT = (
  'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGP4'
  '////fwAJ+wP9KobjigAAAABJRU5ErkJggg=='
)


@pytest.mark.parametrize('result', [None, 'not-base64!', '', 'c2VjcmV0'])
def test_generated_image_rejects_invalid_bytes_without_leaving_files(tmp_path, result):
  from app import generated_files

  with pytest.raises(ValueError):
    codex_sdk_runner._stage_codex_generated_image(str(tmp_path), 'chat', result)
  assert generated_files._inbox_names(str(tmp_path), 'chat') == []


@pytest.mark.parametrize('damage', [
  'signature', 'truncated', 'checksum', 'pixels', 'zero', 'oversized', 'animated',
])
def test_generated_image_rejects_malformed_png_before_staging(tmp_path, monkeypatch, damage):
  import base64
  import io
  import struct
  import zlib
  from PIL import Image
  from app import generated_files

  monkeypatch.setattr(Image, 'MAX_IMAGE_PIXELS', None)
  content = base64.b64decode(_IMAGE_RESULT)
  if damage == 'signature':
    content = content[:8]
  elif damage == 'truncated':
    content = content[:-12]
  elif damage == 'checksum':
    content = content[:29] + b'\0\0\0\0' + content[33:]
  elif damage == 'pixels':
    # Keep chunk framing/checksums valid but make the pixel stream undecodable.
    payload = b'not a zlib stream'
    chunk = b'IDAT' + payload
    content = content[:33] + struct.pack('>I', len(payload)) + chunk + struct.pack('>I', zlib.crc32(chunk)) + content[-12:]
  elif damage == 'animated':
    # Only the first frame would be decoded, so later frames stay unproven.
    buffer = io.BytesIO()
    Image.new('RGB', (2, 2)).save(
      buffer, 'PNG', save_all=True, append_images=[Image.new('RGB', (2, 2), 'red')],
    )
    content = buffer.getvalue()
  else:
    width = 0 if damage == 'zero' else 32_000_001
    header = content[12:16] + struct.pack('>II', width, 1) + content[24:29]
    content = content[:12] + header + struct.pack('>I', zlib.crc32(header)) + content[33:]

  with pytest.raises(ValueError):
    codex_sdk_runner._stage_codex_generated_image(
      str(tmp_path), 'chat', base64.b64encode(content).decode(),
    )
  assert generated_files._inbox_names(str(tmp_path), 'chat') == []


def test_generated_image_obeys_existing_deliverable_size_limit(tmp_path, monkeypatch):
  from app import generated_files

  monkeypatch.setattr(generated_files, 'MAX_RECORDED_BYTES', 8)
  with pytest.raises(ValueError, match='size limit'):
    codex_sdk_runner._stage_codex_generated_image(str(tmp_path), 'chat', _IMAGE_RESULT)


def test_generated_image_preserves_bytes_and_uses_unique_names(tmp_path):
  import base64
  from app import generated_files

  staged = [codex_sdk_runner._stage_codex_generated_image(
    str(tmp_path), 'chat', _IMAGE_RESULT,
  ) for _ in range(2)]
  names = [name for name, _size in staged]
  # The size proven while decoding travels with the capture.
  assert staged[0][1] == staged[1][1] == {'width': 1, 'height': 1}
  inbox = generated_files.output_dir(str(tmp_path), 'chat')
  assert names[0] != names[1]
  assert all((inbox / name).read_bytes() == base64.b64decode(_IMAGE_RESULT) for name in names)
  assert sorted(path.name for path in inbox.iterdir()) == sorted(names)


class _ImagePublicationSink:
  def __init__(self):
    self.events = []

  async def generated_file_capacity(self):
    return 500

  async def publish_generated_file(self, event):
    self.events.append(event)
    return event['name']

  def generated_file_commit_unresolved(self):
    return False


def test_native_image_capture_does_not_publish_unfinished_inbox_files(tmp_path):
  from app import generated_files

  inbox = generated_files.output_dir(str(tmp_path), 'chat', create=True)
  # The agent may still be writing its own deliverable when an image completes.
  (inbox / 'report.pdf').write_bytes(b'%PDF-partial')
  sink = _ImagePublicationSink()
  staged = {}
  assert asyncio.run(codex_sdk_runner._deliver_codex_generated_image(
    sink, str(tmp_path), 'chat', _IMAGE_RESULT, tool_use_id='ig_1', staged=staged,
  )) is codex_sdk_runner.ImageDelivery.SHOWN
  assert [event['mime_type'] for event in sink.events] == ['image/png']
  # The published picture names its step and size; nothing private leaks.
  assert {key: sink.events[0][key] for key in ('source_tool_use_id', 'width', 'height')} == {
    'source_tool_use_id': 'ig_1', 'width': 1, 'height': 1,
  }
  assert list(staged.values()) == [{'source_tool_use_id': 'ig_1', 'width': 1, 'height': 1}]
  assert (inbox / 'report.pdf').read_bytes() == b'%PDF-partial'


class _UnresolvedCommitSink:
  """A sink whose only file commit timed out and may still land."""

  def __init__(self, data_dir):
    self.data_dir = data_dir
    self.unresolved = True
    self.events = []
    self.commit_lands = True

  async def generated_file_capacity(self):
    return 0  # The real sink reports no room while a commit is unresolved.

  def generated_file_commit_unresolved(self):
    return self.unresolved

  async def publish_generated_file(self, event):
    raise AssertionError('no publication is admitted behind an unresolved commit')

  async def settle_uncertain_generated_files(self):
    from app import generated_files
    if self.commit_lands:
      for name in generated_files._inbox_names(self.data_dir, 'chat'):
        generated_files.discard_inbox_file(self.data_dir, 'chat', name)  # consumed
      self.unresolved = False

  def publish(self, event):
    self.events.append(event)


@pytest.mark.parametrize('commit_lands', [True, False])
def test_image_behind_a_timed_out_commit_stays_pending_until_that_commit_settles(
  tmp_path, commit_lands,
):
  from app import generated_files

  sink = _UnresolvedCommitSink(str(tmp_path))
  sink.commit_lands = commit_lands
  staged = {}
  delivery = asyncio.run(codex_sdk_runner._deliver_codex_generated_image(
    sink, str(tmp_path), 'chat', _IMAGE_RESULT, tool_use_id='ig_1', staged=staged,
  ))
  # A "full" reading behind a timed-out commit is not final: stage and wait.
  assert delivery is codex_sdk_runner.ImageDelivery.PENDING
  assert len(generated_files._inbox_names(str(tmp_path), 'chat')) == 1

  asyncio.run(codex_sdk_runner._settle_pending_codex_images(
    sink, str(tmp_path), 'chat', staged=staged, pending_steps={'ig_1'},
  ))
  if commit_lands:
    assert sink.events == [{
      'type': 'tool_output', 'tool_use_id': 'ig_1', 'content': 'Image generated.',
      'output_complete': True, 'output_exit_code': 0,
    }]
  else:
    # The writer is still unavailable: Finalize settles it, so no rewrite yet.
    assert sink.events == []
    assert len(generated_files._inbox_names(str(tmp_path), 'chat')) == 1


def test_generated_image_cancelled_capture_never_publishes_partial_bytes(tmp_path, monkeypatch):
  import base64
  import os
  import threading
  from app import generated_files

  entered, release, finished = threading.Event(), threading.Event(), threading.Event()
  original_fdopen = os.fdopen

  class BlockedWrite:
    def __init__(self, fd, *args, **kwargs):
      self.stream = original_fdopen(fd, *args, **kwargs)

    def __enter__(self):
      return self

    def __exit__(self, *args):
      return self.stream.__exit__(*args)

    def write(self, content):
      self.stream.write(content[:8])
      self.stream.flush()
      entered.set()
      assert release.wait(5), 'capture was not released'
      self.stream.write(content[8:])

  def capture():
    try:
      return codex_sdk_runner._stage_codex_generated_image(str(tmp_path), 'chat', _IMAGE_RESULT)
    finally:
      finished.set()

  async def cancel_and_publish():
    sink = _ImagePublicationSink()
    task = asyncio.create_task(asyncio.to_thread(capture))
    try:
      assert await asyncio.to_thread(entered.wait, 5)
      task.cancel()
      with pytest.raises(asyncio.CancelledError):
        await task
      # Match the runner's final inbox publication while its worker still writes.
      assert await generated_files.publish_inbox_files(
        sink, data_dir=str(tmp_path), chat_id='chat',
      ) == set()
      assert sink.events == []
    finally:
      release.set()
      assert await asyncio.to_thread(finished.wait, 5)
    # The completed capture is recovered whole by the next publication.
    names = generated_files._inbox_names(str(tmp_path), 'chat')
    assert len(names) == 1
    assert (generated_files.output_dir(str(tmp_path), 'chat') / names[0]).read_bytes() == base64.b64decode(_IMAGE_RESULT)
    assert await generated_files.publish_inbox_files(
      sink, data_dir=str(tmp_path), chat_id='chat',
    ) == set(names)
    assert len(sink.events) == 1
    assert generated_files._inbox_names(str(tmp_path), 'chat') == []

  def blocked_fdopen(fd, *args, **kwargs):
    if not entered.is_set():
      return BlockedWrite(fd, *args, **kwargs)
    return original_fdopen(fd, *args, **kwargs)

  monkeypatch.setattr(os, 'fdopen', blocked_fdopen)
  asyncio.run(cancel_and_publish())


@pytest.mark.parametrize('status,result,expected_files,capacity,publication', [
  ('completed', _IMAGE_RESULT, 1, 500, 'accepted'),
  ('completed', 'invalid!', 0, 500, 'accepted'),
  ('completed', 'iVBORw0KGgo=', 0, 500, 'accepted'),
  ('completed', '', 0, 500, 'accepted'),
  ('failed', _IMAGE_RESULT, 0, 500, 'accepted'),
  ('completed', _IMAGE_RESULT, 0, 0, 'accepted'),
  ('completed', _IMAGE_RESULT, 0, 499, 'capacity_race'),
  ('completed', _IMAGE_RESULT, 0, 500, 'capacity_after_staging'),
  ('completed', _IMAGE_RESULT, 0, 500, 'raises'),
  ('completed', _IMAGE_RESULT, 1, 500, 'raises_once'),
  ('completed', _IMAGE_RESULT, 0, 500, 'uncertain'),
  ('completed', _IMAGE_RESULT, 1, 500, 'committed_uncertain'),
])
def test_native_generated_image_reaches_durable_chat_and_authenticated_preview(
  client, db, auth, chat, monkeypatch, tmp_path, status, result, expected_files, capacity, publication,
):
  import base64
  import json
  v = pytest.importorskip('openai_codex.generated.v2_all')
  from app import generated_files
  from app.agent_activity import EMPTY_AGENT_ACTIVITY_BINDING
  from app.broadcast import ChatBroadcast
  from app.chat_event_sink import ChatEventSink
  from app.config import get_settings

  # savedPath is intentionally outside the generator tree and contains unrelated
  # bytes: delivery must use the typed result, never open that supplied path.
  private_path = tmp_path / 'not-an-image'
  private_path.write_bytes(b'do not read this')
  started = v.ImageGenerationThreadItem(
    id='image-call', type='imageGeneration', status='in_progress', result='',
  )
  # The provider may name the revised prompt only on completion.
  completed = v.ImageGenerationThreadItem(
    id='image-call', type='imageGeneration', status=status, result=result,
    savedPath=str(private_path), transparentBackground=True,
    revisedPrompt='A red fox in snow',
  )
  notifications = [
    SimpleNamespace(method='item/started', payload=v.ItemStartedNotification(
      item=started, threadId='thread-1', turnId='turn-1', startedAtMs=1,
    )),
    SimpleNamespace(method='item/completed', payload=v.ItemCompletedNotification(
      item=completed, threadId='thread-1', turnId='turn-1', completedAtMs=2,
    )),
    *_goal_completion_notifications(),
  ]
  notifications.insert(2, notifications[1])  # Replay even without a delivery receipt.
  if capacity == 0:
    for index in range(8):
      another = v.ImageGenerationThreadItem(
        id=f'image-call-{index}', type='imageGeneration', status='completed', result=result,
      )
      event = SimpleNamespace(method='item/completed', payload=v.ItemCompletedNotification(
        item=another, threadId='thread-1', turnId='turn-1', completedAtMs=3 + index,
      ))
      notifications[3:3] = [
        SimpleNamespace(method='item/started', payload=v.ItemStartedNotification(
          item=another, threadId='thread-1', turnId='turn-1', startedAtMs=2 + index,
        )), event, event,
      ]
  thread = _FakeThread('thread-1', _FakeTurnHandle(notifications))

  class FakeAsyncCodex:
    def __init__(self, config=None):
      self.config = config

    async def __aenter__(self):
      return self

    async def __aexit__(self, *_args):
      return None

    async def thread_start(self, *_args, **_kwargs):
      return thread

  sdk = _fake_sdk(FakeAsyncCodex)
  sdk.update({
    'ImageGenerationThreadItem': v.ImageGenerationThreadItem,
    'ItemStartedNotification': v.ItemStartedNotification,
    'ItemCompletedNotification': v.ItemCompletedNotification,
  })
  monkeypatch.setattr(codex_sdk_runner, '_sdk_imports', lambda: sdk)
  sink = ChatEventSink(
    ChatBroadcast(chat.id), chat.id, run_token='rt-image',
    agent_activity_binding=EMPTY_AGENT_ACTIVITY_BINDING,
  )
  if capacity in (0, 499):
    db.add_all([models.GeneratedFile(
      chat_id=chat.id, name=f'existing-{index}.png', path=f'existing-{index}',
      size=1, mime_type='image/png',
    ) for index in range(500 if capacity == 0 else 499)])
    db.commit()
  publish_generated_file = sink.publish_generated_file
  if publication == 'capacity_after_staging':
    capacity_reads = 0

    async def capacity_lost_after_staging():
      # The pre-staging check passes; every later read finds the chat full.
      nonlocal capacity_reads
      capacity_reads += 1
      return 1 if capacity_reads == 1 else 0

    monkeypatch.setattr(sink, 'generated_file_capacity', capacity_lost_after_staging)
  if publication != 'accepted':
    publication_attempts = 0

    async def uncertain_publication(event):
      nonlocal publication_attempts
      publication_attempts += 1
      assert publication != 'capacity_after_staging', 'a full chat admits no commit'
      if publication == 'raises_once' and publication_attempts > 1:
        return await publish_generated_file(event)
      if publication in ('raises', 'raises_once'):
        raise OSError('simulated post-stage settlement failure')
      if publication == 'capacity_race':
        db.add(models.GeneratedFile(
          chat_id=chat.id, name='last-slot.png', path='last-slot',
          size=1, mime_type='image/png',
        ))
        db.commit()
        return await publish_generated_file(event)
      if publication == 'committed_uncertain':
        await publish_generated_file(event)
        # Model late commit settlement after its acknowledgement was lost.
        generated_files._settle_capture(
          get_settings().data_dir, chat.id, event, accepted=True,
        )
      return generated_files.PUBLICATION_UNCERTAIN
    monkeypatch.setattr(sink, 'publish_generated_file', uncertain_publication)
  outcome = asyncio.run(codex_sdk_runner.run_codex_sdk_turn(
    user_message='Create an image', session_id=None, base_env={}, cwd=str(tmp_path),
    chat_id=chat.id, bc=sink, pending_questions={}, db=None,
  ))
  assert outcome['error'] is None
  tools = [block for block in sink.assistant_blocks if block.get('tool') == 'ImageGen']
  assert len(tools) == (9 if capacity == 0 else 1)
  assert tools[0]['tool_use_id'] == 'image-call'
  assert tools[0]['input'] == 'A red fox in snow'
  # The step ends with the truth about its picture. A pending promise is
  # always kept: the turn-end settlement rewrites it as shown or not attached.
  if status == 'failed':
    step = ('Image generation failed.', 1)
  elif expected_files:
    step = ('Image generated.', 0)
  else:
    step = ('The image was generated, but Möbius could not attach it.', 1)
  assert all((tool['output'], tool['output_exit_code']) == step for tool in tools)
  assert private_path.read_bytes() == b'do not read this'
  rows = db.query(models.GeneratedFile).filter_by(chat_id=chat.id).all()
  assert len(rows) == expected_files + (500 if capacity in (0, 499) else 0)
  serialized = json.dumps(sink.assistant_blocks)
  assert str(private_path) not in serialized
  assert _IMAGE_RESULT not in serialized
  # Nothing is left queued that this chat could never attach.
  assert generated_files._inbox_names(get_settings().data_dir, chat.id) == []
  if expected_files:
    row = rows[0]
    res = client.get(
      f'/api/chats/{chat.id}/generated-files/{row.name}',
      headers=auth, params={'preview': True},
    )
    assert res.status_code == 200
    assert res.content == base64.b64decode(_IMAGE_RESULT)
    assert res.headers['content-type'] == 'image/png'
    # Reopening the chat must retain the attachment even with no final prose.
    reopened = client.get(f'/api/chats/{chat.id}?limit=10', headers=auth).json()
    attachment_blocks = [
      b for m in reopened['messages'] for b in m.get('blocks', [])
      if b.get('type') == 'generated_files'
    ]
    assert attachment_blocks[0]['files'][0]['name'] == row.name
    # A late-resolved commit still lands beside its step, sized up front.
    assert {key: attachment_blocks[0]['files'][0].get(key) for key in (
      'source_tool_use_id', 'width', 'height',
    )} == {'source_tool_use_id': 'image-call', 'width': 1, 'height': 1}


def test_wedged_codex_turn_is_reported_not_stopped():
  """stop(timeout) is the only drain budget; a wedged turn reports False."""
  async def _scenario() -> bool:
    active = codex_sdk_runner.ActiveCodexTurn(
      object(), _FakeTurnHandle(), chat_id="wedged-turn",
    )
    return await active.stop(timeout=0.2)

  assert asyncio.run(_scenario()) is False


def test_command_output_deltas_are_marked_as_pieces(monkeypatch):
  """Only CommandExecutionOutputDelta pieces carry output_delta, so reducers
  append them while every other tool_output keeps replacing."""
  class CommandExecutionOutputDeltaNotification:
    def __init__(self, item_id: str, delta: str):
      self.item_id = item_id
      self.delta = delta

  turn_handle = _FakeTurnHandle(
    notifications=[
      SimpleNamespace(
        method="item/commandExecution/outputDelta",
        payload=CommandExecutionOutputDeltaNotification("cmd-1", chunk),
      )
      for chunk in ("first\n", "second\n")
    ],
    stream_exc=RuntimeError("stream ended"),
  )
  thread = _FakeThread("thread-1", turn_handle)

  class FakeAsyncCodex:
    def __init__(self, config=None):
      self.config = config

    async def __aenter__(self):
      return self

    async def __aexit__(self, _exc_type, _exc, _tb):
      return None

    async def thread_start(self, *_args, **_kwargs):
      return thread

  sdk = _fake_sdk(FakeAsyncCodex)
  sdk["CommandExecutionOutputDeltaNotification"] = (
    CommandExecutionOutputDeltaNotification
  )
  monkeypatch.setattr(codex_sdk_runner, "_sdk_imports", lambda: sdk)
  bc = _FakeBroadcast()
  asyncio.run(codex_sdk_runner.run_codex_sdk_turn(
    user_message="run tests", session_id=None, base_env={}, cwd="/tmp",
    chat_id="chat-1", bc=bc, pending_questions={}, db=None,
  ))

  assert [e for e in bc.events if e.get("type") == "tool_output"] == [
    {"type": "tool_output", "content": "first\n", "tool_use_id": "cmd-1",
     "output_delta": True},
    {"type": "tool_output", "content": "second\n", "tool_use_id": "cmd-1",
     "output_delta": True},
  ]
