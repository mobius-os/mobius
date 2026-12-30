"""Tests for the Claude SDK runner's event dispatch.

These tests exercise `dispatch_sdk_message` directly with hand-built
SDK message instances so the unit doesn't spin up the Claude
subprocess or the SDK transport. The dispatch is the load-bearing
behavior we care about: every SDK message type either translates
into a Möbius event or is logged as unhandled. Unhandled events are
never broadcast.
"""

from __future__ import annotations
from app.chat_writer import create_chat

import asyncio
import dataclasses
import json
import os
import pathlib
import re
import tempfile
import time
from collections import deque
from types import SimpleNamespace
from typing import Any

import pytest

from claude_agent_sdk import ProcessError, ResultError
from claude_agent_sdk.types import (
  AssistantMessage,
  PermissionResultAllow,
  PermissionResultDeny,
  RateLimitEvent,
  RateLimitInfo,
  ResultMessage,
  ServerToolResultBlock,
  ServerToolUseBlock,
  StreamEvent,
  SystemMessage,
  TaskNotificationMessage,
  TaskProgressMessage,
  TaskStartedMessage,
  TaskUpdatedMessage,
  TextBlock,
  ThinkingBlock,
  ToolResultBlock,
  ToolUseBlock,
  UserMessage,
)

from app import claude_events, claude_sdk_runner, models
from app import connectors as connector_core
from app.claude_sdk_runner import (
  ActiveClaudeClient,
  dispatch_sdk_message,
  run_claude_sdk_turn,
  steer_into_active_turn,
)
from app.database import SessionLocal
from app.runner_registry import RunnerKind, registry
from tests.test_answer_check import (
  _ANSWER_ONLY_IN_THINKING,
  _CHECKOUT,
  _DRAFT,
  _answer_as_second_thinking_part,
  _closing_draft_in_thinking,
  _link_only_in_tool_output,
  _viewed_before_after,
)


class _Bus:
  """Minimal stand-in for ChatBroadcast used by the dispatch tests.

  Records every publish call in order so assertions can check both
  the event sequence and the event payloads.
  """

  def __init__(self) -> None:
    self.events: list[dict] = []
    self.lifecycle_events: list[dict] = []

  def publish(self, event: dict) -> None:
    self.events.append(event)

  def record_lifecycle(self, event: dict) -> None:
    self.lifecycle_events.append(event)


class _ChatBus(_Bus):
  chat_id = "chat-42"
  run_token = "run-1"


async def sent_to_claude(message):
  """What one `client.query` sent: the opening prompt's text, or its messages."""
  items = [item async for item in message]
  [first, *rest] = items
  if first["type"] == "user" and "uuid" not in first and not rest:
    # Chat text is data: Claude Code must not act on @file or /command in it.
    assert first["client_composed"] is True
    return first["message"]["content"]
  return items


class _FakeClient:
  """Stand-in for `ClaudeSDKClient` that records what the runner did to it.

  Subclasses override `receive_response` to script the SDK stream; everything
  else (connect / query / interrupt / disconnect bookkeeping) is shared.
  """

  def __init__(self, options):
    self.options = options
    self.queries: list = []
    self.interrupts = 0
    self.disconnected = False

  async def connect(self):
    return None

  async def query(self, message):
    self.queries.append(await sent_to_claude(message))

  async def interrupt(self):
    self.interrupts += 1

  async def disconnect(self):
    self.disconnected = True

  async def receive_response(self):
    yield _success_result()



def _native_inputs(client):
  return [item for query in client.queries if isinstance(query, list)
          for item in query if item.get("type") == "user"]


def _native_cancellations(client):
  return [item for query in client.queries if isinstance(query, list)
          for item in query if item.get("request") == {
            "subtype": "interrupt", "cancel_queued": True,
          }]


async def _wait_native(client, count=1):
  for _ in range(1000):
    if len(_native_inputs(client)) >= count:
      return
    await asyncio.sleep(0)
  raise AssertionError("native input was not sent")


async def _flush_native(handle):
  await asyncio.gather(*tuple(handle._send_tasks), return_exceptions=True)


def _install_fake_client(monkeypatch, client_cls=_FakeClient) -> list:
  """Patch the runner's client class; returns the list of created clients."""
  clients: list = []

  def _factory(options):
    client = client_cls(options)
    # The runner hands Claude an anonymous prompt file that closes with the
    # run, so read it while the client exists.
    client.system_prompt = pathlib.Path(options.system_prompt["path"]).read_text(encoding="utf-8")
    clients.append(client)
    return client

  monkeypatch.setattr(claude_sdk_runner, "ClaudeSDKClient", _factory)
  return clients


async def _run_turn(
  chat_id: str,
  *,
  bc=None,
  prompt: str = "hello",
  session_id: str | None = None,
  cwd: str = "/tmp",
  **kwargs,
) -> dict:
  """Run one turn, then let its process release finish (see the release tests)."""
  result = await run_claude_sdk_turn(
    user_message=prompt,
    session_id=session_id,
    base_env={},
    cwd=cwd,
    chat_id=chat_id,
    skill_text="system",
    bc=_ChatBus() if bc is None else bc,
    **kwargs,
  )
  await claude_sdk_runner.join_claude_releases(timeout=5)
  return result


@pytest.mark.asyncio
async def test_sdk_permission_callback_keeps_input_open_without_dummy_hook():
  """Exercise the pinned SDK's stream lifetime, not a mocked runner client."""
  from claude_agent_sdk._internal.query import Query

  writes = []
  written = asyncio.Event()
  closed = asyncio.Event()

  async def write(message):
    assert not closed.is_set()
    writes.append(json.loads(message))
    written.set()

  async def end_input():
    closed.set()

  async def allow(tool, input_data, context):
    assert tool == "Read"
    return PermissionResultAllow(updated_input=input_data)

  async def read_messages():
    yield {"type": "result", "subtype": "success", "is_error": False}
    await closed.wait()

  query = Query(
    transport=SimpleNamespace(
      write=write, end_input=end_input, read_messages=read_messages,
    ),
    is_streaming_mode=True, can_use_tool=allow,
  )

  async def prompt():
    yield {"type": "user", "message": {"role": "user", "content": "Read"}}

  task = asyncio.create_task(query.stream_input(prompt()))
  try:
    await asyncio.wait_for(written.wait(), timeout=1)
    assert not task.done()
    assert not closed.is_set()
    await query._handle_control_request({
      "type": "control_request", "request_id": "permission-1",
      "request": {"subtype": "can_use_tool", "tool_name": "Read",
                  "input": {"file_path": "example.txt"}},
    })
    assert writes[-1]["response"]["response"] == {
      "behavior": "allow", "updatedInput": {"file_path": "example.txt"},
    }
    assert not closed.is_set()
    await asyncio.wait_for(query._read_messages(), timeout=1)
    await asyncio.wait_for(task, timeout=1)
    assert closed.is_set()
  finally:
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    await query._message_send.aclose()
    await query._message_receive.aclose()


@pytest.mark.asyncio
async def test_claude_collects_fast_generated_file_at_turn_end(monkeypatch, tmp_path):
  """Turn-owned inbox capture does not depend on provider tool-hook timing."""
  class _GeneratedFileBus(_ChatBus):
    async def generated_file_capacity(self):
      return 1

    async def publish_generated_file(self, event):
      self.events.append(event)
      return event["name"]

  class _FastPdfClient(_FakeClient):
    async def query(self, message):
      self.queries.append(await sent_to_claude(message))
      output_dir = pathlib.Path(self.options.env["MOBIUS_GENERATED_DIR"])
      (output_dir / "fast.pdf").write_bytes(b"%PDF-1.4")

  _install_fake_client(monkeypatch, _FastPdfClient)
  bus = _GeneratedFileBus()
  await _run_turn("fast-generated-file", cwd=str(tmp_path), bc=bus)

  [event] = [
    item for item in bus.events if item.get("type") == "generated_file"
  ]
  assert event["name"] == "fast.pdf"
  assert event["previewable"] is True
  from app.config import get_settings
  stored = claude_sdk_runner.generated_files.stored_dir(
    get_settings().data_dir, "fast-generated-file",
  )
  assert (stored / event["path"]).read_bytes() == b"%PDF-1.4"


@pytest.mark.asyncio
async def test_claude_mcp_set_stays_strict_with_native_skills_and_fd_retirement(
  monkeypatch, tmp_path,
):
  project_skill = tmp_path / ".claude" / "skills" / "house-style"
  project_skill.mkdir(parents=True)
  (project_skill / "SKILL.md").write_text("---\nname: house-style\n---\n", encoding="utf-8")
  observed = {}
  from contextlib import contextmanager
  original_config_handle = connector_core.claude_mcp_config_handle

  @contextmanager
  def capture_config_handle(*args, **kwargs):
    with original_config_handle(*args, **kwargs) as handle:
      observed['handle'] = handle
      yield handle

  monkeypatch.setattr(connector_core, 'claude_mcp_config_handle', capture_config_handle)

  class _Client(_FakeClient):
    def __init__(self, options):
      super().__init__(options)
      assert options.strict_mcp_config is True
      assert options.setting_sources == ["user", "project"]
      # Only what the owner's folders carry: naming one hides bundled skills.
      assert options.skills == ["house-style"]
      assert "Skill" in options.tools
      observed["path"] = str(options.mcp_servers)
      assert observed["path"].startswith(f"/proc/{os.getpid()}/fd/")
      assert "private-key" not in observed["path"]
      with open(observed["path"], encoding="utf-8") as file:
        observed["config"] = file.read()

    async def connect(self):
      assert os.path.exists(observed["path"])

    async def query(self, _message):
      # connect() has consumed the config. Its argv-visible fd remains reserved
      # but harmless, rather than being reusable for unrelated process data.
      assert os.path.exists(observed["path"])
      with open(observed["path"], "rb") as retired_file:
        assert retired_file.read() == b""
      held_fd = int(observed["path"].rsplit("/", 1)[1])
      with tempfile.TemporaryFile() as unrelated:
        unrelated.write(b"unrelated-live-secret")
        unrelated.flush()
        assert unrelated.fileno() != held_fd
        with open(observed["path"], "rb") as retired_file:
          assert retired_file.read() == b""

  _install_fake_client(monkeypatch, _Client)
  plan = connector_core.ConnectorTurnPlan(claude_servers={
    "private": {
      "type": "http",
      "url": "https://mcp.example/mcp",
      "headers": {"Authorization": "Bearer private-key"},
    },
  })

  result = await _run_turn(
    "claude-mcp-config", connector_plan=plan, skills_enabled=True, cwd=str(tmp_path),
  )

  assert "private-key" in observed["config"]
  # Descriptor numbers may be reused after teardown; verify the owned file.
  assert observed['handle']._file.closed
  assert result["error"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
  ("connect_error", "expected_error"),
  [
    (asyncio.TimeoutError(), "connect timeout"),
    (RuntimeError("connect failed"), "connect failed"),
  ],
)
async def test_claude_connection_secret_file_closes_when_connect_fails(
  monkeypatch,
  connect_error,
  expected_error,
):
  observed = {}

  class _FailingClient:
    def __init__(self, options):
      observed["path"] = str(options.mcp_servers)
      assert os.path.exists(observed["path"])

    async def connect(self):
      raise connect_error

    async def disconnect(self):
      with open(observed["path"], "rb") as retired_file:
        assert retired_file.read() == b""
      observed["disconnected"] = True

  monkeypatch.setattr(claude_sdk_runner, "ClaudeSDKClient", _FailingClient)
  plan = connector_core.ConnectorTurnPlan(claude_servers={
    "private": {
      "type": "http",
      "url": "https://mcp.example/mcp",
      "headers": {"Authorization": "Bearer private-key"},
    },
  })

  result = await run_claude_sdk_turn(
    user_message="hello",
    session_id=None,
    base_env={},
    cwd="/tmp",
    chat_id=f"claude-mcp-{expected_error}",
    skill_text="system",
    bc=_ChatBus(),
    connector_plan=plan,
  )

  assert result["error"] == expected_error
  # The credential is destroyed before the turn returns; the process and the
  # reserved descriptor are released behind it.
  with open(observed["path"], "rb") as retired_file:
    assert retired_file.read() == b""
  await claude_sdk_runner.join_claude_releases(timeout=5)
  assert observed["disconnected"] is True
  assert not os.path.exists(observed["path"])


@pytest.mark.asyncio
async def test_claude_connection_secret_file_closes_when_connect_is_cancelled(
  monkeypatch,
):
  observed = {}
  connecting = asyncio.Event()

  class _CancelledClient:
    def __init__(self, options):
      observed["path"] = str(options.mcp_servers)

    async def connect(self):
      assert os.path.exists(observed["path"])
      connecting.set()
      await asyncio.Future()

    async def disconnect(self):
      with open(observed["path"], "rb") as retired_file:
        assert retired_file.read() == b""
      observed["disconnected"] = True

  monkeypatch.setattr(claude_sdk_runner, "ClaudeSDKClient", _CancelledClient)
  plan = connector_core.ConnectorTurnPlan(claude_servers={
    "private": {
      "type": "http",
      "url": "https://mcp.example/mcp",
      "headers": {"Authorization": "Bearer private-key"},
    },
  })
  turn = asyncio.create_task(run_claude_sdk_turn(
    user_message="hello",
    session_id=None,
    base_env={},
    cwd="/tmp",
    chat_id="claude-mcp-cancelled",
    skill_text="system",
    bc=_ChatBus(),
    connector_plan=plan,
  ))

  await connecting.wait()
  turn.cancel()
  with pytest.raises(asyncio.CancelledError):
    await turn

  assert observed["disconnected"] is True
  assert not os.path.exists(observed["path"])


def _stream_delta(delta_type: str, **fields: Any) -> StreamEvent:
  """Build a StreamEvent carrying a single content_block_delta."""
  return StreamEvent(
    uuid="evt-1",
    session_id="sess-1",
    event={
      "type": "content_block_delta",
      "delta": {"type": delta_type, **fields},
    },
  )


@pytest.mark.asyncio
async def test_native_steers_are_fifo_and_never_interrupt():
  client = _FakeClient(None)
  handle = ActiveClaudeClient(client, chat_id="claude-steer")
  registry.register(handle)
  try:
    assert await steer_into_active_turn("claude-steer", "too early") is False
    handle.mark_ready()
    assert await steer_into_active_turn("claude-steer", "use blue") is True
    assert await steer_into_active_turn("claude-steer", "and bold") is True
    await _flush_native(handle)
    inputs = _native_inputs(client)
    assert [item["priority"] for item in inputs] == ["next", "next"]
    assert "use blue" in inputs[0]["message"]["content"]
    assert "and bold" in inputs[1]["message"]["content"]
    assert inputs[0]["uuid"] != inputs[1]["uuid"]
    assert client.interrupts == 0
  finally:
    registry.unregister("claude-steer", handle.kind)



def _stream(kind, **fields):
  return StreamEvent(uuid="u", session_id="sess-1", event={"type": kind, **fields})


def _person(text):
  return text, [{"role": "user", "content": text, "cid": text}]


def _draft(name, tool_id="tu-1"):
  return _stream("content_block_start", index=1, content_block={
    "type": "tool_use", "id": tool_id, "name": name, "input": {},
  })


def _tool_call(name="Bash", tool_id="tu-1", input=None):
  return AssistantMessage(
    content=[ToolUseBlock(id=tool_id, name=name, input=input or {})], model="claude",
  )


def _tool_done(tool_id="tu-1"):
  return UserMessage(content=[ToolResultBlock(tool_use_id=tool_id, content="ok")])


def _registered(tool_id="tu-1"):
  return TaskStartedMessage(
    subtype="task_started", data={}, task_id=f"task-{tool_id}", description="d",
    uuid="u", session_id="sess-1", tool_use_id=tool_id, task_type="local_bash",
  )


@pytest.mark.asyncio
@pytest.mark.parametrize("seen, sent", [
  # Waiting for the model, thinking, or writing: nothing runs.
  ([], True),
  ([_stream("message_start"), _draft("Write")], True),
  ([_stream("message_start"), _draft("mcp__mobius_control__spawn_agent")], True),
  ([_stream("message_start"), _tool_call(), _tool_done(), _draft("Bash", "tu-2")], True),
  # Running work that moves to the background, whether or not Claude still writes.
  ([_tool_call(), _registered()], True),
  ([_stream("message_start"), _tool_call(), _registered(), _draft("Bash", "tu-2")], True),
  ([_tool_call("mcp__x__y")], True),
  # A web call is stopped; it is safe to repeat.
  ([_tool_call("WebSearch")], True),
  # Work the CLI would stop: a command it has not registered yet, a file tool,
  # one that returns at once, or a call whose result ends the turn.
  ([_tool_call()], False),
  ([_tool_call("Edit")], False),
  ([_tool_call(input={"run_in_background": True}), _registered()], False),
  ([_tool_call("mcp__mobius_control__request_key")], False),
  ([_tool_call("mcp__x__y"), _tool_call("Edit", "tu-2")], False),
])
async def test_person_steer_goes_in_at_once_unless_it_would_stop_work(seen, sent):
  client = _FakeClient(None)
  handle = ActiveClaudeClient(client, chat_id="steer-priority")
  handle.mark_ready()
  for message in seen:
    handle.observe(message)
  assert await handle.steer(*_person("use blue"))
  await _flush_native(handle)
  assert [(item["priority"], item["origin"]) for item in _native_inputs(client)] == (
    [("now", {"kind": "human"})] if sent else []
  )


@pytest.mark.asyncio
@pytest.mark.parametrize("then", [_tool_done(), _registered()])
async def test_held_person_steers_go_in_once_the_command_ends_or_can_move(then):
  client = _FakeClient(None)
  handle = ActiveClaudeClient(client, chat_id="steer-held")
  handle.mark_ready()
  handle.observe(_tool_call())
  assert await handle.steer(*_person("one"))
  assert await handle.steer(*_person("two"))
  assert _native_inputs(client) == []
  handle.observe(then)
  handle.observe(_stream("ping"))
  await _flush_native(handle)
  inputs = _native_inputs(client)
  assert [item["priority"] for item in inputs] == ["now", "now"]
  assert [item["message"]["content"][-3:] for item in inputs] == ["one", "two"]


@pytest.mark.parametrize("text, literal", [
  ("see @/etc/hosts\n@notes.md, a@b.c", "see \u2060@/etc/hosts\n\u2060@notes.md, a@b.c"),
  ('@notes.md#L2 @my\\ notes @"notes.md" @agent-x @srv:doc',
   '\u2060@notes.md#L2 \u2060@my\\ notes \u2060@"notes.md" \u2060@agent-x \u2060@srv:doc'),
  ("@notes.md' @notes.md] @notes.md… @notes.md/ @notes.md'\").` @a#1.md",
   "\u2060@notes.md' \u2060@notes.md] \u2060@notes.md… \u2060@notes.md/ \u2060@notes.md'\").` \u2060@a#1.md"),
  ("/compact now, or a/b", "\u2060/compact now, or a/b"),
  # Not shortcuts: the agent may copy these into a command.
  ("npm i @types/node, ask @octocat, git diff @ main", "npm i @types/node, ask @octocat, git diff @ main"),
])
def test_a_person_message_carries_no_claude_code_shortcut(tmp_path, text, literal):
  """It cannot be marked `client_composed`: the CLI would stop running work."""
  for name in ("notes.md", "my notes", "a#1.md"):
    (tmp_path / name).write_text("")
  message = claude_sdk_runner._person_message(text, cwd=str(tmp_path))
  assert message["message"]["content"] == literal
  assert "client_composed" not in message


@pytest.mark.parametrize("text", ["@" + "." * 4095 + " ", "@-.- ", "@.... "])
def test_a_message_full_of_at_signs_takes_few_file_lookups(monkeypatch, text):
  """The lookups run on the event loop, which serves every other chat."""
  lookups = []
  monkeypatch.setattr(claude_sdk_runner.os.path, "exists", lambda path: lookups.append(path))
  claude_sdk_runner._person_message(text * 1000, cwd="/data")
  assert len(lookups) <= 100 * 2 * 16


@pytest.mark.asyncio
async def test_a_message_names_files_from_the_folder_the_cli_is_in(tmp_path):
  (tmp_path / "notes.md").write_text("")
  client = _FakeClient(None)
  handle = ActiveClaudeClient(client, chat_id="steer-folder", cwd="/")
  handle.mark_ready()
  handle.follow_folder({"cwd": str(tmp_path)})
  handle.follow_folder({"cwd": "/", "agent_id": "native-helper"})
  assert await handle.steer(*_person("not @notes.md"))
  await _flush_native(handle)
  [sent] = _native_inputs(client)
  assert sent["message"]["content"].endswith("not \u2060@notes.md")


@pytest.mark.asyncio
async def test_moved_command_holds_the_turn_but_a_background_one_does_not():
  handle = ActiveClaudeClient(_FakeClient(None), chat_id="steer-hold")
  handle.mark_ready()
  handle.native_work = claude_events.NativeContinuationTracker()
  for tool_id in ("server", "tests"):
    handle.native_work.task_started(f"task-{tool_id}", "local_bash", tool_id)
  handle.observe(_tool_call(tool_id="tests"))
  handle.observe(_registered("tests"))
  assert await handle.steer(*_person("use blue"))
  await _flush_native(handle)
  assert handle.native_work.observe_result() is True
  handle.native_work.task_finished("task-tests")
  assert handle.native_work.observe_result() is False


@pytest.mark.asyncio
async def test_person_steer_waits_out_a_context_compaction():
  client = _FakeClient(None)
  handle = ActiveClaudeClient(client, chat_id="steer-compaction")
  handle.mark_ready()
  handle.progress.compaction_started()
  assert await handle.steer(*_person("use blue"))
  assert _native_inputs(client) == []
  handle.observe(SystemMessage(subtype="compact_boundary", data={}))
  await _flush_native(handle)
  assert [item["priority"] for item in _native_inputs(client)] == ["now"]


@pytest.mark.asyncio
async def test_agent_originated_steer_never_cuts_the_response():
  client = _FakeClient(None)
  handle = ActiveClaudeClient(client, chat_id="steer-peer")
  handle.mark_ready()
  handle.observe(_stream("message_start"))
  assert await handle.steer("helper done", [{"role": "user", "hidden": True, "cid": "h1"}])
  await _flush_native(handle)
  assert [item["priority"] for item in _native_inputs(client)] == ["next"]


@pytest.mark.asyncio
async def test_the_owners_answer_cuts_the_response_like_their_message():
  client = _FakeClient(None)
  handle = ActiveClaudeClient(client, chat_id="steer-answer")
  handle.mark_ready()
  handle.observe(_stream("message_start"))
  assert await handle.steer("The owner answered", [
    {"role": "user", "hidden": True, "cid": "a1", "owner_answers": [{"key": "publish"}]}])
  await _flush_native(handle)
  assert [item["priority"] for item in _native_inputs(client)] == ["now"]


@pytest.mark.asyncio
async def test_held_person_steer_is_rejected_when_the_turn_stops():
  client = _FakeClient(None)
  handle = ActiveClaudeClient(client, chat_id="steer-held-stop")
  handle.mark_ready()
  handle.observe(_tool_call())
  handle.observe(_stream("message_start"))
  assert await handle.steer(*_person("late"))
  handle.close_admission()
  handle.observe(_tool_done())
  await _flush_native(handle)
  assert _native_inputs(client) == []


@pytest.mark.asyncio
async def test_started_command_holds_a_person_steer_even_when_the_stream_is_read_late():
  client = _FakeClient(None)
  handle = ActiveClaudeClient(client, chat_id="steer-late-read")
  handle.mark_ready()
  assert await handle.admit_tool(ToolUseBlock("tu-1", "Bash", {})) is True
  assert await handle.steer(*_person("use blue"))
  # Buffered from before the tool started: none of it proves the tool is done.
  for message in (_stream("message_start"), _tool_call()):
    handle.observe(message)
  await _flush_native(handle)
  assert _native_inputs(client) == []
  handle.observe(_tool_done())
  await _flush_native(handle)
  assert [item["priority"] for item in _native_inputs(client)] == ["now"]


@pytest.mark.asyncio
async def test_command_does_not_start_while_a_person_steer_is_on_its_way(monkeypatch):
  monkeypatch.setattr(claude_sdk_runner, "_STEER_BEFORE_TOOL_SECONDS", 0.05)
  client = _FakeClient(None)
  handle = ActiveClaudeClient(client, chat_id="steer-before-tool")
  handle.mark_ready()
  assert await handle.steer(*_person("use blue"))
  await _flush_native(handle)
  assert await handle.admit_tool(ToolUseBlock("tu-1", "Bash", {})) is False
  # Once Claude has read the message, its next command starts normally.
  monkeypatch.setattr(claude_sdk_runner, "_STEER_BEFORE_TOOL_SECONDS", 5)
  waiting = asyncio.create_task(handle.admit_tool(ToolUseBlock("tu-2", "Bash", {})))
  await asyncio.sleep(0)
  assert not waiting.done()
  next(iter(handle._steers.values())).settled.set()
  assert await waiting is True


@pytest.mark.asyncio
async def test_person_steer_is_held_again_when_a_tool_starts_before_it_is_written():
  client = _FakeClient(None)
  handle = ActiveClaudeClient(client, chat_id="steer-recheck")
  handle.mark_ready()
  handle.observe(_stream("message_start"))
  async with handle._send_lock:
    assert await handle.steer(*_person("use blue"))
    await asyncio.sleep(0)
    assert await handle.admit_tool(ToolUseBlock("tu-1", "Bash", {})) is True
  await _flush_native(handle)
  assert _native_inputs(client) == []


@pytest.mark.asyncio
async def test_lost_command_never_strands_a_held_person_steer():
  client = _FakeClient(None)
  handle = ActiveClaudeClient(client, chat_id="steer-lost-tool")
  handle.mark_ready()
  assert await handle.admit_tool(ToolUseBlock("tu-1", "Bash", {})) is True
  assert await handle.steer(*_person("use blue"))
  handle.observe(_success_result())
  await _flush_native(handle)
  assert [item["priority"] for item in _native_inputs(client)] == ["now"]


@pytest.mark.asyncio
async def test_stop_before_a_cutting_steer_is_read_leaves_the_turn_interrupted(monkeypatch):
  class _Client(_FakeClient):
    async def receive_response(self):
      yield _stream("message_start")
      assert await steer_into_active_turn("cut-stop-chat", *_person("use blue"))
      await _wait_native(self)
      registry.bump_generation("cut-stop-chat")
      yield _aborted_result()
  _install_fake_client(monkeypatch, _Client)
  result = await _run_turn("cut-stop-chat")
  assert result["error"] is None
  assert result["terminal_status"] == "interrupted"


def _aborted_result(**fields):
  return dataclasses.replace(
    _success_result(), subtype="error_during_execution", is_error=True,
    stop_reason=None, terminal_reason="aborted_streaming", **fields,
  )


@pytest.mark.asyncio
async def test_response_cut_by_a_person_steer_is_not_a_failure_and_keeps_its_usage(monkeypatch):
  class _Client(_FakeClient):
    responses = 0
    async def receive_response(self):
      self.responses += 1
      if self.responses == 1:
        yield _stream("message_start")
        assert await steer_into_active_turn("cut-chat", *_person("use blue"))
        await _wait_native(self)
        yield _aborted_result(usage={"input_tokens": 5, "output_tokens": 7})
      else:
        yield UserMessage(content="use blue", uuid=_native_inputs(self)[0]["uuid"])
        yield dataclasses.replace(
          _success_result(), usage={"input_tokens": 1, "output_tokens": 2},
        )
  cuts = []
  async def commit(chat_id, rows, cids, **_kwargs):
    cuts.append([row["cid"] for row in rows])
  monkeypatch.setattr("app.chat_event_sink.commit_steer_cut", commit)
  clients = _install_fake_client(monkeypatch, _Client)
  bus = _ChatBus()
  result = await asyncio.wait_for(_run_turn("cut-chat", bc=bus), timeout=5)
  assert result["error"] is None
  assert result.get("terminal_status") != "interrupted"
  assert cuts == [["use blue"]]
  assert result["usage"]["input_tokens"] == 6
  assert result["usage_metrics"]["output_tokens"] == 9
  assert clients[0].interrupts == 0
  assert not [event for event in bus.events if event["type"] == "error"]


@pytest.mark.asyncio
async def test_messages_sent_together_stay_one_cut_when_the_first_ends_the_phase(monkeypatch):
  cuts = []
  async def commit(chat_id, rows, cids, **_kwargs):
    cuts.append([row["cid"] for row in rows])
  monkeypatch.setattr("app.chat_event_sink.commit_steer_cut", commit)
  client = _FakeClient(None)
  handle = ActiveClaudeClient(client, chat_id="steer-group")
  handle.mark_ready()
  handle.observe(_stream("message_start"))
  assert await handle.steer(*_person("one"))
  assert await handle.steer(*_person("two"))
  await _flush_native(handle)
  first, second = [item["uuid"] for item in _native_inputs(client)]
  for message in (
    _aborted_result(),
    UserMessage(content="one", uuid=first),
    SystemMessage(subtype="init", data={}),
    _aborted_result(),
  ):
    await handle.consume_steer(message, None)
  assert cuts == []
  await handle.consume_steer(UserMessage(content="one\ntwo", uuid=second), None)
  assert cuts == [["one", "two"]]


@pytest.mark.asyncio
async def test_aborted_response_without_a_person_steer_stays_a_failure(monkeypatch):
  class _Client(_FakeClient):
    async def receive_response(self):
      yield _aborted_result()
  _install_fake_client(monkeypatch, _Client)
  assert (await _run_turn("abort-chat"))["error"] == "Execution interrupted."



@pytest.mark.asyncio
async def test_steer_before_initial_query_returns_is_not_admitted(monkeypatch):
  observations = []
  class _Client(_FakeClient):
    async def query(self, message):
      if not self.queries:
        observations.append(await steer_into_active_turn("early-chat", "too early"))
      await super().query(message)
  clients = _install_fake_client(monkeypatch, _Client)
  result = await _run_turn("early-chat")
  assert observations == [False]
  assert clients[0].queries == ["hello"]
  assert result["error"] is None



@pytest.mark.asyncio
async def test_steer_missing_finished_and_generation_changed_is_false():
  assert await steer_into_active_turn("missing-claude", "x") is False
  handle = ActiveClaudeClient(_FakeClient(None), chat_id="finished-claude")
  registry.register(handle)
  try:
    handle.mark_ready()
    registry.bump_generation("finished-claude")
    assert await steer_into_active_turn("finished-claude", "x") is False
    handle.mark_finished()
    assert await steer_into_active_turn("finished-claude", "x") is False
  finally:
    registry.unregister("finished-claude", handle.kind)



@pytest.mark.asyncio
async def test_native_steer_receipt_before_result_never_requeries(monkeypatch):
  class _Client(_FakeClient):
    async def receive_response(self):
      yield _stream_delta("text_delta", text="working")
      assert await steer_into_active_turn("loop-chat", "use blue") is True
      await _wait_native(self)
      yield UserMessage(content="use blue", uuid=_native_inputs(self)[0]["uuid"])
      yield UserMessage(content=[ToolResultBlock(tool_use_id="tool-1", content="done")])
      yield _success_result()
  clients = _install_fake_client(monkeypatch, _Client)
  result = await asyncio.wait_for(_run_turn("loop-chat", prompt="start task"), timeout=2)
  assert result["error"] is None
  assert clients[0].queries[0] == "start task"
  assert len(_native_inputs(clients[0])) == 1
  assert clients[0].interrupts == 0



_CLI_CUT_TEXT = (
  "The user doesn't want to proceed with this tool use. The tool use was "
  "rejected (eg. if it was a file edit, the new_string was NOT written to the "
  "file). STOP what you are doing and wait for the user to tell you how to "
  "proceed."
)


@pytest.mark.asyncio
async def test_native_steer_does_not_relabel_tool_refusal(monkeypatch):
  class _Client(_FakeClient):
    async def receive_response(self):
      assert await steer_into_active_turn("cut-label-chat", "helper done")
      await _wait_native(self)
      yield UserMessage(content="helper done", uuid=_native_inputs(self)[0]["uuid"])
      yield UserMessage(content=[ToolResultBlock(tool_use_id="tu-cut", content=_CLI_CUT_TEXT, is_error=True)])
      yield _success_result()
  _install_fake_client(monkeypatch, _Client)
  bus = _ChatBus()
  await _run_turn("cut-label-chat", bc=bus)
  outputs = [e for e in bus.events if e["type"] == "tool_output"]
  assert outputs[0]["content"] == _CLI_CUT_TEXT



@pytest.mark.asyncio
async def test_cut_label_names_only_stop():
  client = _FakeClient(None)
  handle = ActiveClaudeClient(client, chat_id="cut-label-steer")
  handle.mark_ready()
  assert await handle.steer("why?")
  assert handle.cut_tool_label is None
  handle.mark_finished()
  await handle.interrupt()
  assert handle.cut_tool_label == "Stopped"



def test_only_our_own_cut_relabels_the_cli_refusal():
  msg = UserMessage(content=[
    ToolResultBlock(tool_use_id="cut", content=_CLI_CUT_TEXT, is_error=True),
    ToolResultBlock(tool_use_id="real", content="real output", is_error=True),
    ToolResultBlock(tool_use_id="said", content=_CLI_CUT_TEXT, is_error=False),
  ])
  for cut_label, shown, exit_code in (
    ("Stopped", "Stopped", None), (None, _CLI_CUT_TEXT, 1),
  ):
    bus = _Bus()
    dispatch_sdk_message(msg, bus, None, cut_label=cut_label)
    assert [
      (e["content"], e.get("output_exit_code"))
      for e in bus.events if e["type"] == "tool_output"
    ] == [(shown, exit_code), ("real output", 1), (_CLI_CUT_TEXT, None)]


@pytest.mark.asyncio
async def test_result_before_native_replay_keeps_reading_without_requery(monkeypatch):
  class _Client(_FakeClient):
    def __init__(self, options):
      super().__init__(options)
      self.responses = 0
    async def receive_response(self):
      self.responses += 1
      if self.responses == 1:
        assert await steer_into_active_turn("steer-race-chat", "use blue")
        yield _success_result()
      else:
        while not _native_inputs(self):
          await asyncio.sleep(0)
        yield UserMessage(content="use blue", uuid=_native_inputs(self)[0]["uuid"])
        yield _success_result()
  clients = _install_fake_client(monkeypatch, _Client)
  result = await _run_turn("steer-race-chat", prompt="start task")
  assert result["error"] is None
  assert clients[0].responses == 2
  assert clients[0].queries[0] == "start task"
  assert len(_native_inputs(clients[0])) == 1
  assert clients[0].interrupts == 0



def _tool_boundary_interrupt_result(
  session_id: str = "sess-1", stop_reason: str | None = "tool_use",
) -> ResultMessage:
  """The terminal a soft interrupt produces when it lands WHILE a tool is the
  last action — exactly the card-commit case. `_result_error_message` maps the
  `error_during_execution` subtype to "Execution interrupted.", and the CLI
  reports stop_reason `tool_use`/null here (its own `[ede_diagnostic]`), NOT
  `interrupt` — so the defuse must key on our ownership, not stop_reason."""
  return ResultMessage(
    subtype="error_during_execution",
    duration_ms=10,
    duration_api_ms=5,
    is_error=True,
    num_turns=1,
    session_id=session_id,
    stop_reason=stop_reason,
    total_cost_usd=0.01,
    usage={"input_tokens": 1, "output_tokens": 2},
  )


# A helper's recorded question to its parent and a saved key card are the
# turn-ending results; owner-input requests never end a turn.
_OWNER_CARD_RECEIPT = {"state": "turn_end", "turn_end_id": "card-9"}
_KEY_CARD_RECEIPT = {
  "state": "waiting_for_owner", "question_id": "card-9", "next_action": "The turn is over.",
}


class _CardBus(_ChatBus):
  """A bus that owns exactly one continuation card, as the live sink does."""

  question_id = "card-9"

  def ends_turn(self, question_id: str) -> bool:
    return question_id == self.question_id


def _post_tool_use_hook(options):
  """The one PostToolUse callback the CLI calls after every tool result."""
  [matcher] = options.hooks["PostToolUse"]
  assert matcher.matcher is None
  [hook] = matcher.hooks
  return hook


async def _fire_card_end_hook(options, **overrides) -> dict:
  """Invoke the card-end hook exactly as the CLI does after a tool result."""
  hook_input = {
    "hook_event_name": "PostToolUse",
    "tool_name": "mcp__mobius_control__ask_parent",
    "tool_input": {"question": "Deploy?"},
    "tool_response": [{"type": "text", "text": json.dumps(_OWNER_CARD_RECEIPT)}],
    "tool_use_id": "toolu_1",
  }
  hook_input.update(overrides)
  return await _post_tool_use_hook(options)(hook_input, "toolu_1", {})



@pytest.mark.asyncio
@pytest.mark.parametrize("session_id", [None, "sess-1"])
# The card end lands on a TOOL boundary, so its terminal carries stop_reason
# `tool_use`/null — never `interrupt`. Include the `interrupt` value too so the
# historic steer/stop shape stays covered.
@pytest.mark.parametrize("stop_reason", ["tool_use", None, "interrupt"])
async def test_owner_card_hook_cuts_the_turn_before_the_receipt_reaches_the_model(
  monkeypatch, session_id, stop_reason,
):
  """The card-end hook refuses to continue the agent loop, cutting at the card.

  `continue_: False` stops the CLI before it makes the next model request, so
  there is no post-card generation to race and NO interrupt is issued. The
  resulting terminal (observed live: stop_reason `tool_use`, terminal_reason
  `hook_stopped`, is_error False) is classified as a CLEAN completion: no
  requery, no resumable "Paused" note, no error block. On a resume turn the
  `card` owner must NOT masquerade as the synthetic-no-op auto-requery (which
  keys on an interrupt-free clean end) and re-run the original prompt.
  """
  decisions: list[dict] = []

  class _Client(_FakeClient):
    async def receive_response(self):
      if len(self.queries) == 1:
        yield _stream_delta("text_delta", text="here are your options")
        decisions.append(await _fire_card_end_hook(self.options))
        handle = registry.get_handle("card-chat", RunnerKind.CLAUDE_SDK)
        assert handle.owner_card_end is True
        yield _tool_boundary_interrupt_result(
          session_id=session_id or "sess-1", stop_reason=stop_reason,
        )
        return
      raise AssertionError("a card end must never requery")

  clients = _install_fake_client(monkeypatch, _Client)
  bus = _CardBus()
  bus.assistant_blocks = []

  result = await _run_turn(
    "card-chat", bc=bus, prompt="ask me a question", session_id=session_id,
  )

  client = clients[0]
  assert decisions == [
    {"continue_": False, "stopReason": "Recorded question or saved card ends the turn."},
  ]
  # Generation is cut at its source, so nothing is interrupted; the original
  # prompt is the ONLY query — the card end never requeries.
  assert client.interrupts == 0
  assert client.disconnected is True
  assert client.queries == ["ask me a question"]
  # A continuation card is a clean completion, not a resumable pause: any raw
  # provider interruption error is defused (regardless of the tool-boundary
  # stop_reason) and no Resume is offered.
  assert result["error"] is None
  assert result["terminal_status"] == "completed"
  assert "resume_incomplete" not in result
  # The `stopReason` string is a CLI control value, never transcript content.
  assert [e for e in bus.events if e["type"] == "text"] == [
    {"type": "text", "content": "here are your options"},
  ]
  assert not [e for e in bus.events if e["type"] == "error"]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", [
  "mcp__mobius_control__request_key",
  "mcp__mobius_control__request_deletion_confirmation",
  "Bash",
])
async def test_a_saved_owner_card_ends_the_turn_at_its_receipt(monkeypatch, tool_name):
  """The key vault's card and the shared-project removal card are saved
  mid-turn; the receipt (from the tool or its command-line fallback) ends the
  turn like a helper's recorded question."""
  decisions: list[dict] = []
  response = json.dumps(_KEY_CARD_RECEIPT)

  class _Client(_FakeClient):
    async def receive_response(self):
      decisions.append(await _fire_card_end_hook(
        self.options, tool_name=tool_name,
        tool_response=(
          {"stdout": response, "stderr": ""} if tool_name == "Bash"
          else [{"type": "text", "text": response}]
        ),
      ))
      yield _tool_boundary_interrupt_result()

  _install_fake_client(monkeypatch, _Client)
  bus = _CardBus()
  bus.assistant_blocks = []
  result = await _run_turn("key-card-chat", bc=bus, prompt="fetch the forecast")

  assert decisions == [
    {"continue_": False, "stopReason": "Recorded question or saved card ends the turn."},
  ]
  assert result["terminal_status"] == "completed"


@pytest.mark.asyncio
@pytest.mark.parametrize(
  ("label", "overrides"),
  [
    # A tool Möbius never saves a card through — including the Task/Agent
    # result that merely quotes a child agent's receipt.
    ("non_card_tool", {"tool_name": "Agent"}),
    # A receipt-shaped string that is not THIS turn's continuation card.
    (
      "foreign_card",
      {"tool_response": [{"type": "text", "text": json.dumps(
        {**_OWNER_CARD_RECEIPT, "turn_end_id": "card-from-last-week"},
      )}]},
    ),
    # A saved card's receipt this turn's sink does not own as a key card
    # (open requests are shown only after the turn ends, never as a card).
    (
      "owner_card_receipt",
      {"tool_name": "Bash", "tool_response": {"stdout": json.dumps({
        **_KEY_CARD_RECEIPT, "question_id": "list-card-1",
      }), "stderr": ""}},
    ),
    # A child agent's own tool: cutting here would end the CHILD, not the turn.
    ("subagent_tool", {"agent_id": "agent-7", "agent_type": "general-purpose"}),
    # Ordinary output with no receipt at all.
    ("no_receipt", {"tool_response": {"stdout": "all tests passed", "stderr": ""}}),
  ],
)
async def test_owner_card_hook_leaves_the_turn_running_without_a_current_card(
  monkeypatch, label, overrides,
):
  """Only the root agent's own card, saved in THIS turn, may end the turn.

  Everything else keeps `continue_: True` so the agent loop runs on — the hook
  must never cut on receipt-shaped text alone.
  """
  decisions: list[dict] = []

  class _Client(_FakeClient):
    async def receive_response(self):
      decisions.append(await _fire_card_end_hook(self.options, **overrides))
      yield _success_result()

  clients = _install_fake_client(monkeypatch, _Client)
  bus = _CardBus()
  bus.assistant_blocks = []

  result = await _run_turn("card-chat-" + label, bc=bus, prompt="work")

  assert decisions == [{"continue_": True}]
  assert clients[0].interrupts == 0
  assert result["error"] is None
  handle_owner = registry.get_handle("card-chat-" + label, RunnerKind.CLAUDE_SDK)
  assert handle_owner is None


@pytest.mark.asyncio
async def test_owner_card_hook_defers_to_a_stop_that_already_owns_the_cut(
  monkeypatch,
):
  """Stop wins: its teardown semantics must survive a card saved in the race.

  The hook leaves the loop running so Stop's own interrupt and pause note own
  the ending, exactly as `begin_finish_after_owner_card` has always deferred.
  """
  decisions: list[dict] = []

  class _Client(_FakeClient):
    async def receive_response(self):
      handle = registry.get_handle("card-stop", RunnerKind.CLAUDE_SDK)
      handle._interrupt_owner = "stop"
      decisions.append(await _fire_card_end_hook(self.options))
      assert handle._interrupt_owner == "stop"
      assert handle.owner_card_end is False
      yield _success_result()

  _install_fake_client(monkeypatch, _Client)
  bus = _CardBus()
  bus.assistant_blocks = []

  await _run_turn("card-stop", bc=bus, prompt="work")

  assert decisions == [{"continue_": True}]


@pytest.mark.asyncio
async def test_owner_card_finish_defers_to_an_owner_that_already_interrupted():
  """A Stop or steer that already owns this turn's cut keeps its
  semantics: a later card commit must not override the owner or fire a second
  interrupt."""
  class _Client:
    def __init__(self):
      self.interrupts = 0

    async def interrupt(self):
      self.interrupts += 1

  client = _Client()
  handle = ActiveClaudeClient(client, chat_id="card-defers")
  # A Stop already owns the cut.
  handle._interrupt_owner = "stop"
  interrupt = handle.begin_finish_after_owner_card()
  if interrupt is not None:
    await interrupt
  assert client.interrupts == 0
  assert handle._interrupt_owner == "stop"
  assert handle.owner_card_end is False


@pytest.mark.asyncio
async def test_child_agent_card_receipt_still_interrupts_through_the_sink_path():
  """A native child agent's card is the one end the card-end hook cannot make.

  Refusing to continue inside a subagent's hook would end the CHILD, so that
  receipt only reaches Möbius later, echoed through its parent Task result.
  `begin_finish_after_owner_card` remains the fallback that ends such a turn.
  """
  class _Client:
    def __init__(self):
      self.interrupts = 0

    async def interrupt(self):
      self.interrupts += 1

  client = _Client()
  handle = ActiveClaudeClient(client, chat_id="child-card")
  interrupt = handle.begin_finish_after_owner_card()
  assert handle.owner_card_end is True
  assert interrupt is not None
  await interrupt
  assert client.interrupts == 1
  # The hook arriving afterwards must not fire a second cut.
  assert handle.claim_owner_card_end() is False


@pytest.mark.asyncio
async def test_owner_card_closes_native_steer_admission():
  client = _FakeClient(None)
  handle = ActiveClaudeClient(client, chat_id="steer-then-card")
  handle.mark_ready()
  assert await handle.steer("peer note")
  assert handle.claim_owner_card_end() is True
  assert handle.owner_card_end is True
  assert await handle.steer("later note") is False
  await _flush_native(handle)
  assert client.interrupts == 0



@pytest.mark.asyncio
async def test_stop_stays_sticky_after_native_steer():
  client = _FakeClient(None)
  handle = ActiveClaudeClient(client, chat_id="stop-sticky")
  handle.mark_ready()
  assert await handle.steer("note")
  handle.mark_finished()
  await handle.interrupt()
  assert handle.interrupt_requested is True
  assert handle.claim_owner_card_end() is False
  assert await handle.steer("late") is False
  assert client.interrupts == 0
  assert len(_native_cancellations(client)) == 1



def _assistant_text(text: str, session_id: str = "sess-1") -> AssistantMessage:
  """A completed assistant TEXT block — the clean boundary the runner
  cuts a buffered steer on. (TextBlock is the snapshot of streamed
  text_delta; dispatch leaves it silent, but the AssistantMessage itself
  is the boundary signal the runner watches for.)"""
  return AssistantMessage(
    content=[TextBlock(text=text)],
    model="claude-opus",
    session_id=session_id,
  )


def _success_result(
  session_id: str = "sess-1", cost: float = 0.02,
) -> ResultMessage:
  return ResultMessage(
    subtype="success",
    duration_ms=20,
    duration_api_ms=15,
    is_error=False,
    num_turns=1,
    session_id=session_id,
    stop_reason="end_turn",
    total_cost_usd=cost,
    usage={"input_tokens": 3, "output_tokens": 4},
  )


class _OneStreamClient(_FakeClient):
  """Mimic the SDK: one message stream, `receive_response` stops per result.

  `ClaudeSDKClient.receive_response` is a view over the single connection
  stream that returns after each ResultMessage; calling it again keeps reading
  where it left off. Subclasses define `_messages()`.
  """

  def __init__(self, options):
    super().__init__(options)
    self._stream = iter(self._messages())
    self.read: list[object] = []

  def _messages(self) -> list:
    return [_success_result()]

  async def receive_response(self):
    for message in self._stream:
      self.read.append(message)
      yield message
      if isinstance(message, ResultMessage):
        return

  async def receive_messages(self):
    raise AssertionError("a turn reads its whole stream through one loop")
    yield  # pragma: no cover - keep this an async generator


def _task_started(task_id: str, spawn: str, session: str):
  return TaskStartedMessage(
    subtype="task_started", data={}, task_id=task_id,
    description="inspect the implementation", uuid=f"start-{task_id}",
    session_id=session, tool_use_id=spawn, task_type="local_agent",
  )


def _task_done(task_id: str, spawn: str, session: str):
  return TaskNotificationMessage(
    subtype="task_notification", data={}, task_id=task_id,
    status="completed", output_file=f"/tmp/{task_id}",
    summary="inspection complete", uuid=f"done-{task_id}",
    session_id=session, tool_use_id=spawn,
  )


def _child_frames(spawn: str) -> list:
  # Native child-sidechain frames share the connection but do not own the root
  # chat row. Only their Task lifecycle and the parent synthesis are visible.
  return [
    StreamEvent(
      uuid="child-delta-1", session_id="child-session",
      parent_tool_use_id=spawn,
      event={
        "type": "content_block_delta", "index": 0,
        "delta": {"type": "text_delta", "text": "Child raw report."},
      },
    ),
    AssistantMessage(
      content=[TextBlock(text="Child raw report.")], model="claude-sonnet",
      parent_tool_use_id=spawn, session_id="child-session",
    ),
  ]


async def _ignore_session_persistence(*_args):
  return None


@pytest.mark.asyncio
@pytest.mark.parametrize("settles_before_result", [False, True])
async def test_native_helper_followup_is_read_through_the_same_turn_loop(
  monkeypatch, settles_before_result,
):
  """The parent's post-helper continuation stays inside the one turn loop.

  A turn whose native helper outlives the spawning result is still running:
  the same loop keeps reading until Claude's own follow-up result, in either
  task/result ordering. There is no second reader and no silence deadline.
  """
  helper = [
    *_child_frames("spawn-1"),
    _task_done("agent-1", "spawn-1", "sess-native"),
  ]

  class _Client(_OneStreamClient):
    def _messages(self):
      return [
        _task_started("agent-1", "spawn-1", "sess-native"),
        *(helper if settles_before_result else []),
        _success_result("sess-native", cost=0.01),
        *([] if settles_before_result else helper),
        AssistantMessage(
          content=[TextBlock(text="Parent synthesized the native result.")],
          model="claude-sonnet", session_id="sess-native",
        ),
        _success_result("sess-native", cost=0.03),
      ]

  clients = _install_fake_client(monkeypatch, _Client)
  monkeypatch.setattr(
    claude_sdk_runner, "_persist_session_id", _ignore_session_persistence,
  )
  bus = _Bus()

  result = await _run_turn(
    "native-followup", bc=bus, prompt="delegate this inspection", cwd="/data",
  )

  assert result["cost_usd"] == 0.03
  assert not result.get("error")
  assert len(clients[0].read) == len(clients[0]._messages())
  event_types = [event["type"] for event in bus.events]
  assert event_types.index("task_done") < event_types.index("text_final")
  text_final = next(
    event for event in bus.events if event["type"] == "text_final"
  )
  assert text_final["content"] == "Parent synthesized the native result."
  assert all(
    "Child raw report" not in str(event) for event in bus.events
  )


@pytest.mark.asyncio
async def test_native_agent_completion_already_synthesized_uses_current_result(
  monkeypatch,
):
  """A root response after task completion is already the parent follow-up."""

  class _Client(_OneStreamClient):
    def _messages(self):
      return [
        _task_started("agent-covered", "spawn-covered", "sess-covered"),
        _task_done("agent-covered", "spawn-covered", "sess-covered"),
        AssistantMessage(
          content=[TextBlock(text="Parent already synthesized the result.")],
          model="claude-sonnet", session_id="sess-covered",
        ),
        _success_result("sess-covered", cost=0.02),
        AssistantMessage(
          content=[TextBlock(text="A later turn this one must not read.")],
          model="claude-sonnet", session_id="sess-covered",
        ),
      ]

  clients = _install_fake_client(monkeypatch, _Client)
  monkeypatch.setattr(
    claude_sdk_runner, "_persist_session_id", _ignore_session_persistence,
  )
  bus = _Bus()

  result = await _run_turn(
    "native-followup-already-synthesized", bc=bus,
    prompt="inspect and report", cwd="/data",
  )

  assert result["cost_usd"] == 0.02
  assert len(clients[0].read) == 4
  assert next(
    event for event in bus.events if event["type"] == "text_final"
  )["content"] == "Parent already synthesized the result."


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["stream_ends", "stream_raises"])
async def test_helper_phase_ending_early_is_visible_and_keeps_spend(
  monkeypatch, ending,
):
  """A provider that dies mid-helper is reported, never settled as clean.

  The reply before the helper phase is already saved and paid for, so its
  cost and usage survive; only the helper's report back is lost.
  """

  class _Client(_OneStreamClient):
    def _messages(self):
      return [
        _task_started("agent-lost", "spawn-lost", "sess-lost"),
        _success_result("sess-lost", cost=0.01),
      ]

    async def receive_response(self):
      async for message in super().receive_response():
        yield message
      if ending == "stream_raises" and len(self.read) == 2:
        raise RuntimeError("CLI connection lost")

  _install_fake_client(monkeypatch, _Client)
  monkeypatch.setattr(
    claude_sdk_runner, "_persist_session_id", _ignore_session_persistence,
  )

  result = await _run_turn(
    "native-helper-stream-lost", bc=_Bus(), prompt="delegate", cwd="/data",
  )

  if ending == "stream_ends":
    assert result["error"] == claude_sdk_runner._HELPER_REPORT_LOST
  else:
    assert result["error"] == "CLI connection lost"
  assert result["cost_usd"] == 0.01
  assert result["usage"] == {"input_tokens": 3, "output_tokens": 4}


@pytest.mark.asyncio
async def test_stop_during_helper_phase_ends_the_turn_without_the_followup(
  monkeypatch,
):
  """Stop while a helper runs ends the turn at Claude's interrupt result."""
  stops: list[asyncio.Task] = []

  class _Client(_OneStreamClient):
    def _messages(self):
      return [
        _task_started("agent-stop", "spawn-stop", "sess-stop"),
        _success_result("sess-stop", cost=0.01),
        _interrupt_result(),
        AssistantMessage(
          content=[TextBlock(text="A follow-up Stop must not wait for.")],
          model="claude-sonnet", session_id="sess-stop",
        ),
      ]

    async def receive_response(self):
      if self.read:
        handle = registry.get_handle("helper-stop", RunnerKind.CLAUDE_SDK)
        stops.append(asyncio.create_task(handle.interrupt()))
        while not self.interrupts:
          await asyncio.sleep(0)
      async for message in super().receive_response():
        yield message

  clients = _install_fake_client(monkeypatch, _Client)
  monkeypatch.setattr(
    claude_sdk_runner, "_persist_session_id", _ignore_session_persistence,
  )

  result = await _run_turn(
    "helper-stop", bc=_Bus(), prompt="delegate", cwd="/data",
  )
  for stop in stops:
    await stop

  assert result["terminal_status"] == "interrupted"
  assert not result.get("error")
  assert clients[0].interrupts == 1
  assert len(clients[0].read) == 3


@pytest.mark.asyncio
async def test_resumed_turn_reads_past_the_inherited_task_notification_result(
  monkeypatch,
):
  """A task left running by the previous CLI process does not end this turn.

  On resume Claude reports that task as stopped and closes its own model-less
  turn for it before reading the new query (observed with Claude Code 2.1).
  Taking that empty result as the answer drops the resumed turn with no reply.
  """

  inherited = TaskNotificationMessage(
    subtype="task_notification", data={}, task_id="old-shell",
    status="stopped", output_file="/tmp/old-shell",
    summary="Background shell command didn't finish",
    uuid="done-old-shell", session_id="sess-resumed", tool_use_id="old-bash",
  )
  empty = ResultMessage(
    subtype="success", duration_ms=1, duration_api_ms=0, is_error=False,
    num_turns=0, session_id="sess-resumed", stop_reason=None,
    total_cost_usd=0.0, usage={"input_tokens": 0, "output_tokens": 0},
    result="",
  )

  class _Client(_OneStreamClient):
    def _messages(self):
      return [
        inherited,
        empty,
        AssistantMessage(
          content=[TextBlock(text="Resumed the owner's work.")],
          model="claude-sonnet", session_id="sess-resumed",
        ),
        _success_result("sess-resumed", cost=0.05),
      ]

  clients = _install_fake_client(monkeypatch, _Client)
  monkeypatch.setattr(
    claude_sdk_runner, "_persist_session_id", _ignore_session_persistence,
  )
  bus = _Bus()

  result = await _run_turn(
    "inherited-notification", bc=bus, prompt="resume", cwd="/data",
  )

  assert result["cost_usd"] == 0.05
  assert not result.get("error")
  assert len(clients[0].read) == 4
  assert next(
    event for event in bus.events if event["type"] == "text_final"
  )["content"] == "Resumed the owner's work."


@pytest.mark.asyncio
async def test_a_stop_during_the_inherited_notification_ends_the_resumed_turn(
  monkeypatch,
):
  """Stop between the inherited notification and its empty result wins.

  The CLI drops an interrupt sent before the query is generating, so that
  empty result arrives clean. It must end the stopped turn instead of being
  skipped, or the runner reads on into the resumed query's model work.
  """
  inherited = TaskNotificationMessage(
    subtype="task_notification", data={}, task_id="old-shell",
    status="stopped", output_file="/tmp/old-shell",
    summary="Background shell command didn't finish",
    uuid="done-old-shell", session_id="sess-resumed", tool_use_id="old-bash",
  )
  empty = ResultMessage(
    subtype="success", duration_ms=1, duration_api_ms=0, is_error=False,
    num_turns=0, session_id="sess-resumed", stop_reason=None,
    total_cost_usd=0.0, usage={"input_tokens": 0, "output_tokens": 0},
    result="",
  )
  stops: list[asyncio.Task] = []

  class _Client(_OneStreamClient):
    def _messages(self):
      return [
        inherited,
        empty,
        AssistantMessage(
          content=[TextBlock(text="Work the owner already stopped.")],
          model="claude-sonnet", session_id="sess-resumed",
        ),
        _success_result("sess-resumed", cost=0.05),
      ]

    async def receive_response(self):
      for message in self._stream:
        self.read.append(message)
        yield message
        if message is inherited:
          handle = registry.get_handle(
            "inherited-stop", RunnerKind.CLAUDE_SDK,
          )
          stops.append(asyncio.create_task(handle.interrupt()))
          while not self.interrupts:
            await asyncio.sleep(0)
        if isinstance(message, ResultMessage):
          return

  clients = _install_fake_client(monkeypatch, _Client)
  monkeypatch.setattr(
    claude_sdk_runner, "_persist_session_id", _ignore_session_persistence,
  )

  await _run_turn("inherited-stop", bc=_Bus(), prompt="resume", cwd="/data")
  for stop in stops:
    await stop

  assert len(clients[0].read) == 2


def test_inherited_notification_marks_only_its_own_model_less_result():
  tracker = claude_events.NativeContinuationTracker()
  tracker.task_started("own-shell", "local_bash", "spawn-own")
  tracker.task_finished("own-shell")
  assert tracker.is_inherited_notification_result(0, False) is False

  tracker.task_finished("old-shell")
  # An error or a result with model turns still belongs to the query.
  assert tracker.is_inherited_notification_result(0, True) is False
  tracker.task_finished("old-shell")
  assert tracker.is_inherited_notification_result(2, False) is False
  tracker.task_finished("old-shell")
  assert tracker.is_inherited_notification_result(0, False) is True
  assert tracker.is_inherited_notification_result(0, False) is False


def test_native_continuation_defers_only_a_result_not_seen_while_active():
  fast = claude_events.NativeContinuationTracker()
  fast.task_started("fast", "local_agent", "spawn-fast")
  fast.task_finished("fast")
  assert fast.observe_result() is True
  assert fast.observe_result() is False

  covered = claude_events.NativeContinuationTracker()
  covered.task_started("covered", "local_agent", "spawn-covered")
  covered.task_finished("covered")
  covered.root_continuation_observed()
  assert covered.observe_result() is False

  slow = claude_events.NativeContinuationTracker()
  slow.task_started("slow", "local_agent", "spawn-slow")
  assert slow.observe_result() is True
  slow.task_finished("slow")
  assert slow.observe_result() is False

  # Settled while Claude awaited or wrote a reply: that request knows nothing
  # of it, so its message proves nothing and Claude still answers after it.
  unread = claude_events.NativeContinuationTracker()
  unread.task_started("moved", "local_bash", "run")
  unread.keep_moved_work(["run"])
  unread.request_started()
  unread.task_finished("moved")
  unread.root_continuation_observed()
  assert unread.observe_result() is True

  # The same when an earlier result had already seen it running.
  seen = claude_events.NativeContinuationTracker()
  seen.task_started("moved", "local_bash", "run")
  seen.keep_moved_work(["run"])
  assert seen.observe_result() is True
  seen.request_started()
  seen.task_finished("moved")
  assert seen.observe_result() is True

  # The next request read about it.
  read = claude_events.NativeContinuationTracker()
  read.keep_moved_work(["run"])
  read.task_started("moved", "mcp_task", "run")
  read.request_started()
  read.task_finished("moved")
  read.request_started()
  read.root_continuation_observed()
  assert read.observe_result() is False


def _interrupt_result(
  session_id: str = "sess-1", *,
  stop_reason: str | None = "interrupt",
  terminal_reason: str | None = None,
) -> ResultMessage:
  """The terminal an SDK interrupt produces — error_during_execution."""
  return ResultMessage(
    subtype="error_during_execution",
    duration_ms=10,
    duration_api_ms=5,
    is_error=True,
    num_turns=1,
    session_id=session_id,
    stop_reason=stop_reason,
    terminal_reason=terminal_reason,
    total_cost_usd=0.01,
    usage={"input_tokens": 1, "output_tokens": 2},
  )


async def _run_claude_stop_outcome(
  monkeypatch, mode: str, *, owned: bool,
  stop_reason: str | None = "interrupt",
  terminal_reason: str | None = None,
  exit_code: int | None = None,
  frames: tuple = (),
):
  """Run one fake response stream, with an owner Stop in flight when `owned`.

  `frames` stream before the Stop lands, as output already under way would.

  The Stop goes through the public `interrupt()`: it records ownership before
  its first await, signals the client, then waits for the runner to finish —
  so the stream resumes once the client has seen the interrupt and the Stop
  task is collected after the turn resolves `_finished`.
  """
  process_exit_code = exit_code if exit_code is not None else (
    1 if mode == "process_failure" else -15
  )
  process_error = ProcessError(
    f"Command failed with exit code {process_exit_code}",
    exit_code=process_exit_code,
    stderr="Check stderr output for details",
  )
  stops: list[asyncio.Task] = []

  class _Client(_FakeClient):
    def __init__(self, options):
      super().__init__(options)
      self._transport = type("Transport", (), {"_process": None})()

    async def receive_response(self):
      for frame in frames:
        yield frame
      if owned:
        handle = registry.get_handle("claude-stop-shape", RunnerKind.CLAUDE_SDK)
        assert handle is not None
        stops.append(asyncio.create_task(handle.interrupt()))
        while not self.interrupts:
          await asyncio.sleep(0)
      if mode == "terminal":
        yield _interrupt_result(
          stop_reason=stop_reason, terminal_reason=terminal_reason,
        )
        return
      if mode == "resultless":
        return
      if mode in ("process_error", "process_failure"):
        raise process_error
      if mode == "other_error":
        raise ValueError("unexpected notification payload")
      raise AssertionError(mode)

  _install_fake_client(monkeypatch, _Client)
  result = await _run_turn("claude-stop-shape")
  for stop in stops:
    await stop
  return result


def _stream_event(event, parent_tool_use_id=None):
  return StreamEvent(
    uuid="stream-1", session_id="sess-1", event=event,
    parent_tool_use_id=parent_tool_use_id,
  )


def _text_stream_event(parent_tool_use_id=None):
  return _stream_event(
    {"type": "content_block_delta", "index": 0,
     "delta": {"type": "text_delta", "text": "Looking"}},
    parent_tool_use_id,
  )


_MESSAGE_START = {"type": "message_start", "message": {
  "id": "msg_1", "type": "message", "role": "assistant", "content": [],
  "model": "claude-opus-4-8",
}}


@pytest.mark.parametrize("event, responded", [
  (_MESSAGE_START, True),
  ({"type": "content_block_start", "index": 0,
    "content_block": {"type": "text", "text": ""}}, True),
  ({"type": "content_block_delta", "index": 0,
    "delta": {"type": "text_delta", "text": "Looking"}}, True),
  ({"type": "message_delta", "delta": {"stop_reason": "end_turn"}}, True),
  ({"type": "message_stop"}, True),
  ({"type": "ping"}, False),
  ({"type": "error", "error": {"type": "overloaded_error"}}, False),
  ({"type": "future_unknown_event"}, False),
  ({}, False),
])
def test_only_known_response_stream_events_prove_a_provider_response(
  event, responded,
):
  """Keepalives, error frames and event types added later are tolerated on
  the stream but never count as the model's response."""
  assert claude_events.is_provider_response(_stream_event(event)) is responded


def _owner_card_tool_call():
  return AssistantMessage(
    content=[ToolUseBlock(
      id="toolu-card", name="mcp__mobius_control__request_key",
      input={"key": "weather", "reason": "Fetch the forecast."},
    )],
    model="claude-opus-4-8", session_id="sess-1", message_id="msg-card",
  )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["terminal", "resultless", "process_error"])
@pytest.mark.parametrize("evidence", [
  "message_start", "text_delta", "owner_card_tool_call", "native_child_delta",
])
async def test_claude_stop_after_model_output_reports_a_provider_response(
  monkeypatch, mode, evidence,
):
  """Partial model output proves availability even though Stop cut it short."""
  frame = {
    "message_start": lambda: _stream_event(_MESSAGE_START),
    "text_delta": _text_stream_event,
    "owner_card_tool_call": _owner_card_tool_call,
    "native_child_delta": lambda: _text_stream_event("toolu-agent"),
  }[evidence]()
  result = await _run_claude_stop_outcome(
    monkeypatch, mode, owned=True, frames=(frame,),
  )

  assert result["error"] is None
  assert result["terminal_status"] == "interrupted"
  assert result["provider_responded"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["terminal", "resultless", "process_error"])
@pytest.mark.parametrize("local_frames", [
  "none", "synthetic_limit_error", "synthetic_no_response", "replayed_input",
  "system_frame", "keepalive_ping", "unknown_stream_frame",
])
async def test_claude_stop_before_model_output_reports_no_provider_response(
  monkeypatch, mode, local_frames,
):
  """Only remote model output counts: a CLI-fabricated assistant message (the
  usage-limit report included), replayed input, system frames and the
  ResultMessage aggregate never prove that an older quota limit is stale."""
  frames = {
    "none": (),
    "synthetic_limit_error": (AssistantMessage(
      content=[TextBlock(text="You've hit your usage limit")],
      model="<synthetic>", error="rate_limit", session_id="sess-1",
    ),),
    "synthetic_no_response": (AssistantMessage(
      content=[TextBlock(text="No response requested.")],
      model="<synthetic>", session_id="sess-1",
    ),),
    "replayed_input": (UserMessage(content="Any news?", uuid="replayed-1"),),
    "system_frame": (SystemMessage(subtype="init", data={"session_id": "sess-1"}),),
    "keepalive_ping": (_stream_event({"type": "ping"}),),
    "unknown_stream_frame": (_stream_event({"type": "future_unknown_event"}),),
  }[local_frames]
  result = await _run_claude_stop_outcome(
    monkeypatch, mode, owned=True, frames=frames,
  )

  assert result["error"] is None
  assert result["terminal_status"] == "interrupted"
  assert "provider_responded" not in result


@pytest.mark.asyncio
async def test_claude_completed_turn_with_model_output_reports_a_provider_response(
  monkeypatch,
):
  class _Client(_FakeClient):
    async def receive_response(self):
      yield AssistantMessage(
        content=[TextBlock(text="Done.")], model="claude-opus-4-8",
        session_id="sess-1", message_id="msg-1",
      )
      yield _success_result()

  _install_fake_client(monkeypatch, _Client)
  result = await _run_turn("claude-response-complete")

  assert result["error"] is None
  assert result["provider_responded"] is True


@pytest.mark.asyncio
async def test_claude_interrupt_marks_owner_request_before_sdk_await():
  observed = []

  class _Client:
    async def interrupt(self):
      observed.append(handle.interrupt_requested)

  handle = ActiveClaudeClient(_Client(), chat_id="claude-owned-stop")
  handle.mark_connected()
  task = asyncio.create_task(handle.interrupt())
  while not observed:
    await asyncio.sleep(0)
  handle.mark_finished()
  await task

  assert observed == [True]


def test_claude_force_stop_check_uses_public_process_exit_codes():
  assert claude_sdk_runner._claude_process_was_force_stopped(
    ProcessError("CLI terminated", exit_code=-15)
  ) is True
  assert claude_sdk_runner._claude_process_was_force_stopped(
    ProcessError("CLI killed", exit_code=-9)
  ) is True
  assert claude_sdk_runner._claude_process_was_force_stopped(
    ProcessError("CLI failed", exit_code=1)
  ) is False


def test_structured_result_error_is_not_rewritten_with_stderr_tail():
  error = ResultError(
    "Claude returned a structured API failure",
    data={"result": "API Error: overloaded"},
    exit_code=1,
  )
  assert claude_sdk_runner._process_error_with_stderr_tail(
    error,
    deque(["unrelated local stderr"]),
  ) == str(error)


def test_unstructured_process_error_gets_only_the_bounded_stderr_tail():
  error = ProcessError(
    "Command failed with exit code 1",
    exit_code=1,
    stderr="Check stderr output for details",
  )
  assert claude_sdk_runner._process_error_with_stderr_tail(
    error,
    deque(["first", "last"], maxlen=2),
  ).endswith("stderr (tail):\nfirst\nlast")


@pytest.mark.asyncio
async def test_owner_stop_turns_claude_interrupt_result_into_clean_terminal(
  monkeypatch,
):
  result = await _run_claude_stop_outcome(monkeypatch, "terminal", owned=True)

  assert result["error"] is None
  assert result["terminal_status"] == "interrupted"
  assert result["cost_usd"] == 0.01
  assert result["usage"] == {"input_tokens": 1, "output_tokens": 2}


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal_reason", ["aborted_streaming", "aborted_tools"])
async def test_owner_stop_uses_structured_claude_terminal_reason(
  monkeypatch, terminal_reason,
):
  result = await _run_claude_stop_outcome(
    monkeypatch, "terminal", owned=True,
    stop_reason="tool_use", terminal_reason=terminal_reason,
  )

  assert result["error"] is None
  assert result["terminal_status"] == "interrupted"


@pytest.mark.asyncio
async def test_unowned_claude_abort_stays_an_error_with_structured_reason(
  monkeypatch,
):
  result = await _run_claude_stop_outcome(
    monkeypatch, "terminal", owned=False,
    stop_reason="tool_use", terminal_reason="aborted_tools",
  )

  assert result["error"] == "Execution interrupted."
  assert result.get("terminal_status") is None


@pytest.mark.asyncio
async def test_interrupt_result_we_never_issued_stays_an_error(monkeypatch):
  # No steer or Stop of ours issued an interrupt, so a `stop_reason ==
  # "interrupt"` terminal (a CLI/provider-side abort mapped to the same
  # envelope) must stay a visible error, never a calm resumable "Paused" note.
  result = await _run_claude_stop_outcome(monkeypatch, "terminal", owned=False)

  assert result["error"] == "Execution interrupted."
  assert result.get("terminal_status") is None
  assert result.get("resume_incomplete") is None


@pytest.mark.asyncio
async def test_owner_stop_accepts_resultless_claude_stream_as_interrupted(
  monkeypatch,
):
  result = await _run_claude_stop_outcome(
    monkeypatch, "resultless", owned=True,
  )

  assert result["error"] is None
  assert result["terminal_status"] == "interrupted"


@pytest.mark.asyncio
async def test_unrequested_resultless_claude_stream_stays_an_error(monkeypatch):
  result = await _run_claude_stop_outcome(
    monkeypatch, "resultless", owned=False,
  )

  assert "ended unexpectedly" in result["error"]
  assert result.get("terminal_status") is None


@pytest.mark.asyncio
async def test_owner_stop_reclassifies_typed_claude_process_exit(
  monkeypatch, caplog,
):
  result = await _run_claude_stop_outcome(
    monkeypatch, "process_error", owned=True,
  )

  assert result["error"] is None
  assert result["terminal_status"] == "interrupted"
  assert any(
    record.levelname == "WARNING"
    and "Claude process exited during our own stop" in record.message
    for record in caplog.records
  )


@pytest.mark.asyncio
async def test_unrequested_claude_process_exit_stays_an_error(monkeypatch):
  result = await _run_claude_stop_outcome(
    monkeypatch, "process_error", owned=False,
  )

  assert "Command failed with exit code -15" in result["error"]
  assert result.get("terminal_status") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("exit_code, before, after, owned, expected", [
  (-9, 3, 4, False, True),
  (-9, 4, 4, False, False),
  (-15, 3, 4, False, False),
  (1, 3, 4, False, False),
  (-9, None, 4, False, False),
  (-9, 3, 4, True, False),
])
async def test_claude_oom_requires_unrequested_process_kill_in_this_attempt(
  monkeypatch, exit_code, before, after, owned, expected,
):
  monkeypatch.setattr(claude_sdk_runner, "cgroup_oom_kill_count", lambda: before)
  monkeypatch.setattr("app.memory_observability.cgroup_oom_kill_count", lambda: after)
  result = await _run_claude_stop_outcome(
    monkeypatch, "process_error", owned=owned, exit_code=exit_code,
  )
  assert bool(result.get("oom_killed")) is expected
  if not owned:
    assert f"exit code {exit_code}" in result["error"]


@pytest.mark.asyncio
async def test_owner_stop_does_not_hide_unrelated_claude_failure(monkeypatch):
  result = await _run_claude_stop_outcome(
    monkeypatch, "other_error", owned=True,
  )

  assert result["error"] == "unexpected notification payload"
  assert result.get("terminal_status") is None


@pytest.mark.asyncio
async def test_owner_stop_does_not_hide_other_claude_process_failure(monkeypatch):
  result = await _run_claude_stop_outcome(
    monkeypatch, "process_failure", owned=True,
  )

  assert "exit code 1" in result["error"]
  assert result.get("terminal_status") is None


@pytest.mark.asyncio
async def test_native_steer_after_delta_has_no_interrupt_or_requery(monkeypatch):
  class _Client(_FakeClient):
    async def receive_response(self):
      yield _stream_delta("text_delta", text="thinking ")
      assert await steer_into_active_turn("boundary-chat", "use blue")
      yield _stream_delta("text_delta", text="about it")
      await _wait_native(self)
      yield UserMessage(content="use blue", uuid=_native_inputs(self)[0]["uuid"])
      yield _success_result()
  clients = _install_fake_client(monkeypatch, _Client)
  result = await _run_turn("boundary-chat")
  assert result["error"] is None
  assert clients[0].interrupts == 0
  assert len(clients[0].queries) == 2



@pytest.mark.asyncio
async def test_two_native_steers_fifo_distinct_uuids(monkeypatch):
  class _Client(_FakeClient):
    async def receive_response(self):
      assert await steer_into_active_turn("multi-chat", "use blue")
      assert await steer_into_active_turn("multi-chat", "and bold")
      await _wait_native(self, 2)
      for item in _native_inputs(self):
        yield UserMessage(content=item["message"]["content"], uuid=item["uuid"])
      yield _success_result()
  clients = _install_fake_client(monkeypatch, _Client)
  result = await _run_turn("multi-chat")
  assert result["error"] is None
  assert len(_native_inputs(clients[0])) == 2
  assert clients[0].interrupts == 0



@pytest.mark.asyncio
async def test_native_steer_after_content_already_streamed(monkeypatch):
  class _Client(_FakeClient):
    async def receive_response(self):
      yield _assistant_text("first block")
      assert await steer_into_active_turn("late-chat", "pivot")
      await _wait_native(self)
      yield UserMessage(content="pivot", uuid=_native_inputs(self)[0]["uuid"])
      yield _success_result()
  clients = _install_fake_client(monkeypatch, _Client)
  result = await _run_turn("late-chat")
  assert result["error"] is None
  assert clients[0].interrupts == 0
  assert len(clients[0].queries) == 2



@pytest.mark.asyncio
async def test_stop_rejects_unconsumed_native_steer_without_second_interrupt():
  client = _FakeClient(None)
  handle = ActiveClaudeClient(client, chat_id="stop-chat")
  handle.mark_ready()
  registry.register(handle)
  try:
    assert await steer_into_active_turn("stop-chat", "use blue")
    handle.mark_finished()
    await handle.interrupt()
    assert handle._steers == {}
    assert await steer_into_active_turn("stop-chat", "late") is False
    assert client.interrupts == 0
    assert len(_native_cancellations(client)) == 1
  finally:
    registry.unregister("stop-chat", handle.kind)



@pytest.mark.asyncio
async def test_stop_timeout_preserves_runner_completion_future():
  class _Client:
    async def interrupt(self):
      return None

  handle = ActiveClaudeClient(_Client(), chat_id="timeout-identity")

  assert await handle.stop(timeout=0.01) is False
  assert handle._finished.done() is False
  handle.mark_finished()
  assert handle._finished.done() is True


@pytest.mark.asyncio
async def test_force_stop_signals_claude_group_only_once(monkeypatch):
  calls: list[tuple[int, str]] = []
  monkeypatch.setattr(
    claude_sdk_runner,
    "_terminate_claude_processes",
    lambda pgid, run_marker: calls.append((pgid, run_marker)) or True,
  )

  class _Client:
    async def interrupt(self):
      return None

  handle = ActiveClaudeClient(_Client(), chat_id="hard-stop", run_marker="run-1")
  handle.set_process_group_id(4321)
  first = asyncio.create_task(handle.force_stop(timeout=1))
  while not calls:
    await asyncio.sleep(0)
  handle.mark_finished()

  assert await first is True
  assert await handle.force_stop(timeout=1) is True
  assert calls == [(4321, "run-1")]


def test_run_claude_sdk_turn_persists_session_id_before_terminal_result(
  monkeypatch,
):
  """Claude session ids are durable as soon as the stream reveals them."""
  class _Client(_FakeClient):
    async def receive_response(self):
      yield StreamEvent(
        uuid="evt-session",
        session_id="sess-early",
        event={
          "type": "content_block_delta",
          "delta": {"type": "text_delta", "text": "still running"},
        },
      )
      yield _success_result("sess-early")

  _install_fake_client(monkeypatch, _Client)

  db = SessionLocal()
  try:
    db.add(create_chat(
      id="claude-early",
      title="t",
      messages=[],
      pending_messages=[],
      provider="claude",
      session_id=None,
    ))
    db.commit()

    result = asyncio.run(_run_turn("claude-early"))

    assert result["session_id"] == "sess-early"
    db.expire_all()
    chat = db.query(models.Chat).filter(
      models.Chat.id == "claude-early"
    ).first()
    assert chat.session_id == "sess-early"
    # The same sighting also records the append-only session->chat link, so the
    # id resolves back to this chat even after a later switch NULLs
    # Chat.session_id.
    link = db.get(models.ChatSessionLink, ("claude", "sess-early"))
    assert link is not None
    assert link.chat_id == "claude-early"
    assert link.first_seen_at == link.last_seen_at
  finally:
    db.close()


def test_dispatch_text_delta_emits_text():
  bus = _Bus()
  msg = _stream_delta("text_delta", text="hello")
  new_sid, terminal = dispatch_sdk_message(msg, bus, None)
  assert terminal is None
  assert new_sid == "sess-1"
  assert bus.events == [{"type": "text", "content": "hello"}]


def test_dispatch_thinking_delta_emits_thinking(monkeypatch):
  monkeypatch.setattr(claude_events.time, "time", lambda: 1.234)
  bus = _Bus()
  msg = _stream_delta("thinking_delta", thinking="planning...")
  msg.event["index"] = 2
  dispatch_sdk_message(msg, bus, None)
  assert bus.events == [{
    "type": "thinking",
    "content": "planning...",
    "ts": 1234,
    "segment_id": "claude:content:2",
  }]


def test_control_mcp_readiness_waits_for_every_platform_tool():
  from app import claude_sdk_runner
  from app.platform_tools import CONTROL_TOOL_NAMES

  class _Client:
    def __init__(self):
      self.calls = 0

    async def get_mcp_status(self):
      self.calls += 1
      if self.calls == 1:
        return {"mcpServers": [{
          "name": "mobius_control",
          "status": "pending",
        }]}
      if self.calls == 2:
        return {"mcpServers": [{
          "name": "mobius_control",
          "status": "connected",
          "tools": [{"name": "promote_goal"}],
        }]}
      from app.platform_tools import CONTROL_TOOL_NAMES
      return {"mcpServers": [{
        "name": "mobius_control",
        "status": "connected",
        "tools": [{"name": name} for name in CONTROL_TOOL_NAMES],
      }]}

  client = _Client()
  assert asyncio.run(
    claude_sdk_runner._await_control_mcp_ready(client, enabled=True)
  ) is None
  assert client.calls == 3


def test_control_mcp_readiness_accepts_delegated_coordination_subset():
  from app import claude_sdk_runner
  from app.platform_tools import DELEGATED_CONTROL_TOOL_NAMES

  class _Client:
    async def get_mcp_status(self):
      return {"mcpServers": [{
        "name": "mobius_control",
        "status": "connected",
        "tools": [{"name": name} for name in DELEGATED_CONTROL_TOOL_NAMES],
      }]}

  assert asyncio.run(claude_sdk_runner._await_control_mcp_ready(
    _Client(), enabled=True, expected_tool_names=DELEGATED_CONTROL_TOOL_NAMES,
  )) is None


def test_control_mcp_readiness_reports_terminal_failure_without_retrying():
  from app import claude_sdk_runner

  class _Client:
    async def get_mcp_status(self):
      return {"mcpServers": [{
        "name": "mobius_control",
        "status": "failed",
        "error": "stdio child exited",
      }]}

  assert asyncio.run(
    claude_sdk_runner._await_control_mcp_ready(_Client(), enabled=True)
  ) == "failed: stdio child exited"


def test_control_mcp_readiness_is_absent_for_restricted_turns():
  from app import claude_sdk_runner

  class _Client:
    async def get_mcp_status(self):
      raise AssertionError("restricted turns must not inspect owner controls")

  assert asyncio.run(
    claude_sdk_runner._await_control_mcp_ready(_Client(), enabled=False)
  ) is None


def test_claude_thinking_config_requests_summarized_adaptive_thinking():
  assert claude_sdk_runner._claude_thinking_config("claude-opus-4-8") == {
    "type": "adaptive",
    "display": "summarized",
  }
  assert claude_sdk_runner._claude_thinking_config(
    "claude-sonnet-4-6"
  ) == {
    "type": "adaptive",
    "display": "summarized",
  }
  assert claude_sdk_runner._claude_thinking_config(None) == {
    "type": "adaptive",
    "display": "summarized",
  }
  assert (
    claude_sdk_runner._claude_thinking_config("claude-opus-4-5-20251101")
    is None
  )


@pytest.mark.asyncio
@pytest.mark.parametrize("session_id", [None, "sess-1"])
async def test_claude_new_and_resumed_turns_exclude_native_owner_questions(
  monkeypatch, session_id,
):
  clients = _install_fake_client(monkeypatch)
  bus = _Bus()
  await _run_turn(
    "chat-owner-question", bc=bus, cwd="/data", session_id=session_id,
  )
  assert {"AskUserQuestion", "request_user_input"} <= set(
    clients[0].options.disallowed_tools
  )
  for name in ("AskUserQuestion", "request_user_input"):
    denied = await clients[0].options.can_use_tool(name, {}, None)
    assert isinstance(denied, PermissionResultDeny)
    # The refusal names the tool that does ask the owner.
    assert denied.message == "Use the Möbius owner_input tool instead."
  assert not any(event.get("type") == "question" for event in bus.events)


@pytest.mark.asyncio
@pytest.mark.parametrize("effort", ["high", "ultracode"])
async def test_saved_effort_never_reaches_a_model_that_rejects_it(
  monkeypatch, effort,
):
  # A global or saved effort still rides along after the owner picks a model
  # without an effort setting; the API rejects the parameter on such a model.
  # The runner reads Claude's capability without discovering other providers,
  # so a live-only effortless model is covered even on the first turn after boot.
  from app import providers

  monkeypatch.setitem(providers._model_registry_cache, "claude", (time.monotonic(), [
      {"id": "claude-live-no-effort", "effort_levels": []},
      {"id": "claude-live-default"},
  ]))
  monkeypatch.setattr(providers, "list_models", lambda *_a, **_kw: pytest.fail(
    "a Claude turn must not fetch provider catalogs"
  ))
  clients = _install_fake_client(monkeypatch)

  for model in ("claude-live-no-effort", "claude-haiku-4-5-20251001"):
    await _run_turn(
      f"chat-no-effort-{model}", bc=_Bus(), cwd="/data",
      agent_settings={"model": model, "effort": effort},
    )
  await _run_turn(
    "chat-default-effort", bc=_Bus(), cwd="/data",
    agent_settings={"model": "claude-live-default", "effort": "high"},
  )

  assert [client.options.effort for client in clients] == [None, None, "high"]


@pytest.mark.asyncio
@pytest.mark.parametrize("session_id", [None, "sess-1"])
@pytest.mark.parametrize("prompt", ["Review this text: @private-file", "/compact"])
async def test_claude_chat_prompts_are_literal_on_new_and_resumed_turns(
  monkeypatch, session_id, prompt,
):
  """Quoted paths and slash text must not invoke Claude Code shortcuts."""
  clients = _install_fake_client(monkeypatch)

  await _run_turn("literal-chat", prompt=prompt, session_id=session_id)

  assert clients[0].queries == [prompt]


@pytest.mark.asyncio
async def test_a_long_system_prompt_reaches_claude_whole_without_a_long_argument(
  monkeypatch,
):
  """Linux refuses any single argv string of 128 KiB or more, so the prompt
  must travel by file, whatever its size."""
  from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

  commands: list[list[str]] = []

  def _factory(options):
    client = _FakeClient(options)
    client.system_prompt = pathlib.Path(options.system_prompt["path"]).read_text(encoding="utf-8")
    transport = SubprocessCLITransport(prompt="hello", options=options)
    transport._cli_path = "claude"
    commands.append(transport._build_command())
    clients.append(client)
    return client

  clients: list = []
  monkeypatch.setattr(claude_sdk_runner, "ClaudeSDKClient", _factory)
  long_prompt = "Möbius constitution line.\n" * 8_000

  await run_claude_sdk_turn(
    user_message="hello", session_id=None, base_env={}, cwd="/tmp",
    chat_id="long-prompt", skill_text=long_prompt, bc=_ChatBus(),
  )

  assert len(long_prompt.encode()) > 128 * 1024
  assert clients[0].system_prompt.startswith(long_prompt)
  prompt_path = clients[0].options.system_prompt["path"]
  assert f"--system-prompt-file={prompt_path}" in commands[0]
  assert not any(
    arg.split("=", 1)[0] == "--system-prompt" for arg in commands[0]
  )
  assert max(len(arg.encode()) for arg in commands[0]) < 128 * 1024


@pytest.mark.asyncio
@pytest.mark.parametrize("session_id,fork_from,start", [
  (None, None, {"kind": "fresh"}),
  ("sess-1", None, {"kind": "resumed", "session_id": "sess-1"}),
  (None, {"session_id": "source", "at": "turn-7"},
   {"kind": "forked", "session_id": "source"}),
])
async def test_claude_cost_reports_the_session_it_restored(
  monkeypatch, session_id, fork_from, start,
):
  # Claude's cost is a session total that includes whatever a resume or fork
  # restored; accounting needs to know which session that was.
  _install_fake_client(monkeypatch)

  result = await _run_turn(
    "chat-cost-start", bc=_Bus(), session_id=session_id, fork_from=fork_from,
  )

  assert result["cost_scope"] == "session"
  assert result["session_start"] == start


def _cli_cache_blocks(prompt: str) -> list[str]:
  """Split a system prompt the way Claude Code 2.1.352 was observed to.

  The first line that is only the marker after JavaScript's trim() ends the
  first cached block and is dropped; later marker lines stay in the text.
  """
  lines = prompt.split("\n")
  for index, line in enumerate(lines):
    if line.strip(" \t\r\ufeff\u00a0") == claude_sdk_runner._DYNAMIC_BOUNDARY:
      return ["\n".join(lines[:index]), "\n".join(lines[index + 1:])]
  return [prompt]


@pytest.mark.asyncio
async def test_new_chats_share_the_cached_prompt_block_before_their_own_context(
  monkeypatch,
):
  # Claude caches a system block only whole: one chat-specific byte before the
  # boundary would make every new chat write the constitution to cache again.
  clients = _install_fake_client(monkeypatch)

  await _run_turn("chat-cache-a", session_start_context="<agent_experience>A</agent_experience>")
  await _run_turn("chat-cache-b", session_start_context="<agent_experience>B</agent_experience>")

  (fixed_a, session_a), (fixed_b, session_b) = (
    _cli_cache_blocks(client.system_prompt) for client in clients
  )
  assert fixed_a == fixed_b
  assert fixed_a.startswith("system") and "# Concise register" in fixed_a
  assert "chat-cache" not in fixed_a and "agent_experience" not in fixed_a
  assert session_a.strip().startswith("<agent_experience>A</agent_experience>")
  assert "chat-cache-a" in session_a and "$MOBIUS_GENERATED_DIR" in session_a
  assert "chat-cache-b" in session_b


@pytest.mark.asyncio
@pytest.mark.parametrize("planted", [
  "__SYSTEM_PROMPT_DYNAMIC_BOUNDARY__",
  "  __SYSTEM_PROMPT_DYNAMIC_BOUNDARY__\t",
  "\ufeff__SYSTEM_PROMPT_DYNAMIC_BOUNDARY__\r",
])
async def test_a_marker_line_in_prompt_text_cannot_move_the_cache_boundary(
  monkeypatch, planted,
):
  # App fragments, custom prompts and recent-chat summaries are text Möbius
  # does not author; a marker line in them would split the prompt early and
  # leave the real boundary behind as literal text.
  clients = _install_fake_client(monkeypatch)

  await run_claude_sdk_turn(
    user_message="hello", session_id=None, base_env={}, cwd="/tmp",
    chat_id="chat-planted-marker", bc=_ChatBus(),
    skill_text=f"constitution\n{planted}\napp fragment",
    session_start_context=f"recent-chat-one\n{planted}\nrecent-chat-two",
  )
  await claude_sdk_runner.join_claude_releases(timeout=5)

  fixed, session = _cli_cache_blocks(clients[0].system_prompt)
  assert "constitution" in fixed and "app fragment" in fixed
  assert "recent-chat" not in fixed
  assert "recent-chat-one" in session and "recent-chat-two" in session
  assert claude_sdk_runner._DYNAMIC_BOUNDARY not in fixed + session


def test_the_bundled_claude_cli_understands_the_cache_boundary_line():
  # An older CLI would send the marker line to Claude as prompt text and cache
  # the prompt as one block again; every Möbius path runs the SDK's bundled CLI.
  from claude_agent_sdk._cli_version import __cli_version__

  assert tuple(int(part) for part in __cli_version__.split(".")[:3]) >= (2, 1, 334)


@pytest.mark.asyncio
async def test_run_claude_sdk_turn_requests_summarized_thinking(monkeypatch):
  clients = _install_fake_client(monkeypatch)

  await _run_turn(
    "chat-thinking", bc=_Bus(), cwd="/data",
    agent_settings={"model": "claude-opus-4-8", "effort": "high"},
  )

  options = clients[0].options
  assert options.model == "claude-opus-4-8"
  assert options.effort == "high"
  # The Claude runner appends its provider-authored concise register on top of
  # the shared base (documented amendment to system_prompts.py's contract): the
  # shared base is preserved verbatim, with the register appended after it.
  assert clients[0].system_prompt.startswith(
    claude_sdk_runner._system_prompt_with_register("system")
  )
  assert "$MOBIUS_GENERATED_DIR" in clients[0].system_prompt
  assert "Create downloadable deliverables only when the owner explicitly requests" in clients[0].system_prompt
  assert clients[0].system_prompt.startswith("system")
  assert "# Concise register" in clients[0].system_prompt
  assert "# Execution lifetimes in Möbius" in clients[0].system_prompt
  assert "TaskOutput" not in clients[0].system_prompt
  assert 'until [ -e "$TMPDIR/job.exit" ]' in clients[0].system_prompt
  assert "confirm its saved receipt" in clients[0].system_prompt
  # Normal steering is no longer falsely described as an interruption.
  assert "moves to the background\nand keeps running" in clients[0].system_prompt
  assert "rather than inferring that" in clients[0].system_prompt
  assert options.max_buffer_size == 10 * 1024 * 1024
  assert set(claude_sdk_runner._CLAUDE_NATIVE_SCHEDULING_TOOLS) <= set(
    options.disallowed_tools
  )
  assert set(claude_sdk_runner._CLAUDE_NATIVE_OWNER_INPUT_TOOLS) <= set(
    options.disallowed_tools
  )
  assert options.tools == list(claude_sdk_runner.CLAUDE_BUILTIN_TOOLS)
  assert options.skills is None
  assert options.thinking == {
    "type": "adaptive",
    "display": "summarized",
  }


@pytest.mark.asyncio
async def test_precompact_hook_publishes_that_compacting_started(monkeypatch):
  clients = _install_fake_client(monkeypatch)
  bus = _Bus()
  await _run_turn("chat-compaction", bc=bus, cwd="/data")

  matcher = clients[0].options.hooks["PreCompact"][0]
  result = await matcher.hooks[0]({"trigger": "manual"}, None, {})

  assert result == {"continue_": True}
  assert {
    "type": "context_compacting",
    "provider": "claude",
    "trigger": "manual",
  } in bus.events


@pytest.mark.asyncio
async def test_a_compaction_while_a_helper_runs_opens_no_marker(monkeypatch):
  """The hook does not name whose compaction it is, and a helper's end may
  never reach this stream, so an open marker could stay on for its whole run."""
  bus = _Bus()
  opened = []

  class _Client(_OneStreamClient):
    def _messages(self):
      return [
        _task_started("agent-1", "spawn-1", "sess-helper"),
        _task_done("agent-1", "spawn-1", "sess-helper"),
        AssistantMessage(
          content=[TextBlock(text="Done.")],
          model="claude-sonnet", session_id="sess-helper",
        ),
        _success_result("sess-helper", cost=0.02),
      ]

    async def receive_response(self):
      hook = self.options.hooks["PreCompact"][0].hooks[0]
      async for message in super().receive_response():
        yield message
        # The runner has handled `message` once it asks for the next one.
        before = len(bus.events)
        await hook({"trigger": "auto"}, None, {})
        opened.append(any(
          event["type"] == "context_compacting" for event in bus.events[before:]
        ))

  _install_fake_client(monkeypatch, _Client)
  monkeypatch.setattr(
    claude_sdk_runner, "_persist_session_id", _ignore_session_persistence,
  )
  await _run_turn("chat-helper-compaction", bc=bus, cwd="/data")
  assert opened[:2] == [False, True]


def test_compact_boundary_publishes_that_compacting_finished():
  bus = _Bus()
  dispatch_sdk_message(
    SystemMessage(subtype="compact_boundary", data={}), bus, None,
  )
  # A helper's own compaction is not this chat's.
  dispatch_sdk_message(
    SystemMessage(subtype="compact_boundary", data={"parent_tool_use_id": "tu_1"}),
    bus, None,
  )
  assert bus.events == [{"type": "context_compacted", "provider": "claude"}]


def test_unhandled_sdk_events_are_logged_not_broadcast(caplog):
  """No client renders unhandled provider events. Broadcasting them made the
  per-token progress events (thinking-token counters, tool-input fragments)
  most of a busy chat's stream and of every reconnect replay."""

  class FreshSdkMessage:  # Stand-in for a hypothetical future SDK type.
    pass

  bus = _Bus()
  with caplog.at_level("DEBUG", logger="app.claude_events"):
    for message in (
      _stream_delta("input_json_delta", partial_json="{\"a\":"),
      SystemMessage(subtype="thinking_tokens", data={"estimated_tokens": 1}),
      FreshSdkMessage(),
    ):
      dispatch_sdk_message(message, bus, None)

  assert bus.events == []
  logged = caplog.text
  assert "stream:content_block_delta:input_json_delta" in logged
  assert "system:thinking_tokens" in logged
  assert "sdk_message:FreshSdkMessage" in logged


def test_dispatch_never_streamed_thinking_block_materialises():
  """A completed ThinkingBlock with no streamed preview is new content: it is
  emitted once as thinking (a streamed one becomes thinking_final instead)."""
  bus = _Bus()
  msg = AssistantMessage(
    content=[ThinkingBlock(thinking="reflecting", signature="sig")],
    model="claude-opus",
  )
  dispatch_sdk_message(msg, bus, None)
  assert [(e["type"], e["content"]) for e in bus.events] == [
    ("thinking", "reflecting"),
  ]


def test_dispatch_assistant_tool_use_emits_tool_start():
  bus = _Bus()
  msg = AssistantMessage(
    content=[ToolUseBlock(id="t1", name="Bash", input={"command": "ls"})],
    model="claude-opus",
  )
  dispatch_sdk_message(msg, bus, None)
  types = [e["type"] for e in bus.events]
  assert "tool_start" in types


def test_child_sidechain_messages_never_enter_the_owner_assistant_row():
  """parent_tool_use_id is Claude's root-vs-child ownership boundary.

  Child deltas, completed messages, tools, and tool results share the SDK
  connection but must not emit root events, replace the root message identity,
  or advance its resumable session.
  """
  bus = _Bus()
  bus.current_message_id = "root-message"
  current_session_id = "root-session"
  child_messages = [
    StreamEvent(
      uuid="child-start",
      session_id="child-session",
      parent_tool_use_id="spawn-1",
      event={"type": "message_start", "message": {"id": "child-message"}},
    ),
    StreamEvent(
      uuid="child-delta",
      session_id="child-session",
      parent_tool_use_id="spawn-1",
      event={
        "type": "content_block_delta",
        "index": 0,
        "delta": {"type": "text_delta", "text": "child prose"},
      },
    ),
    AssistantMessage(
      content=[
        TextBlock(text="child prose"),
        ToolUseBlock(id="child-bash", name="Bash", input={"command": "pwd"}),
      ],
      model="claude-sonnet",
      parent_tool_use_id="spawn-1",
      message_id="child-message",
      session_id="child-session",
      usage={"input_tokens": 10, "output_tokens": 5},
      stop_reason="tool_use",
    ),
    UserMessage(
      content=[ToolResultBlock(tool_use_id="child-bash", content="/tmp")],
      parent_tool_use_id="spawn-1",
    ),
  ]

  for message in child_messages:
    current_session_id, terminal = dispatch_sdk_message(
      message, bus, current_session_id,
    )
    assert terminal is None

  assert current_session_id == "root-session"
  assert bus.current_message_id == "root-message"
  assert bus.events == []


def test_dispatch_claude_edit_carries_shared_diff_preview(tmp_path):
  path = tmp_path / "app.py"
  bus = _Bus()
  msg = AssistantMessage(
    content=[ToolUseBlock(id="edit-1", name="Edit", input={
      "file_path": str(path),
      "old_string": "before",
      "new_string": "after",
    })],
    model="claude-opus",
  )

  dispatch_sdk_message(msg, bus, None)

  assert [event["type"] for event in bus.events] == ["tool_start", "tool_input"]
  assert bus.events[1]["input"] == str(path)
  assert "-before\n+after" in bus.events[1]["edit_preview"]["diff"]


def test_failed_claude_edit_result_carries_explicit_failure_status():
  bus = _Bus()
  msg = UserMessage(content=[ToolResultBlock(
    tool_use_id="edit-1",
    content="old_string was not found",
    is_error=True,
  )])

  dispatch_sdk_message(msg, bus, None)

  assert bus.events[0] == {
    "type": "tool_output",
    "content": "old_string was not found",
    "tool_use_id": "edit-1",
    "output_complete": True,
    "output_exit_code": 1,
  }
  assert bus.events[1] == {"type": "tool_end", "tool_use_id": "edit-1"}


def test_dispatch_skill_tool_emits_skill_loaded_and_logs(monkeypatch):
  """A Skill tool_use emits a skill_loaded event AFTER its tool_start
  and appends one skill_loaded record to the activity log."""
  from app import activity

  logged: list[tuple] = []
  monkeypatch.setattr(
    activity, "log_skill_load",
    lambda chat_id, skill, ts=None: logged.append((chat_id, skill)),
  )

  class _ChatBus(_Bus):
    chat_id = "chat-42"

  bus = _ChatBus()
  msg = AssistantMessage(
    content=[ToolUseBlock(id="s1", name="Skill", input={"skill": "humanizer"})],
    model="claude-opus",
  )
  dispatch_sdk_message(msg, bus, None)
  types = [e["type"] for e in bus.events]
  # tool_start fires first, then the targeted skill-loaded receipt.
  assert types == ["tool_start", "tool_input", "skill_loaded"]
  loaded = [e for e in bus.events if e["type"] == "skill_loaded"]
  assert loaded == [{
    "type": "skill_loaded", "skill": "humanizer", "tool_use_id": "s1",
  }]
  assert logged == [("chat-42", "humanizer")]


def test_dispatch_skill_tool_without_name_does_not_emit(monkeypatch):
  """A Skill tool_use with no resolvable name emits no receipt or log."""
  from app import activity

  logged: list[tuple] = []
  monkeypatch.setattr(
    activity, "log_skill_load",
    lambda chat_id, skill, ts=None: logged.append((chat_id, skill)),
  )
  bus = _Bus()
  msg = AssistantMessage(
    content=[ToolUseBlock(id="s2", name="Skill", input={})],
    model="claude-opus",
  )
  dispatch_sdk_message(msg, bus, None)
  assert [e["type"] for e in bus.events if e["type"] == "skill_loaded"] == []
  assert logged == []


def test_dispatch_non_skill_tool_emits_no_skill_loaded(monkeypatch):
  """A non-Skill tool never produces a skill_loaded event."""
  from app import activity

  monkeypatch.setattr(
    activity, "log_skill_load",
    lambda *a, **k: (_ for _ in ()).throw(AssertionError("should not log")),
  )
  bus = _Bus()
  msg = AssistantMessage(
    content=[ToolUseBlock(id="t1", name="Bash", input={"command": "ls"})],
    model="claude-opus",
  )
  dispatch_sdk_message(msg, bus, None)
  assert [e for e in bus.events if e["type"] == "skill_loaded"] == []


def test_dispatch_assistant_text_block_emits_text_final():
  """TextBlock is the AUTHORITATIVE full text of the just-completed item; it is
  emitted as a replace-semantics `text_final` (NOT a plain `text`, which the
  reducer would concatenate and double the content). events.py overwrites the
  streamed block with it, repairing any dropped delta."""
  bus = _Bus()
  msg = AssistantMessage(
    content=[TextBlock(text="hello")],
    model="claude-opus",
  )
  dispatch_sdk_message(msg, bus, None)
  assert bus.events == [{"type": "text_final", "content": "hello"}]


def test_dispatch_assistant_empty_text_block_is_silent():
  """An empty TextBlock emits nothing — no point publishing a no-op replace."""
  bus = _Bus()
  msg = AssistantMessage(
    content=[TextBlock(text="")],
    model="claude-opus",
  )
  dispatch_sdk_message(msg, bus, None)
  assert bus.events == []


def test_failed_api_attempts_surface_as_one_error_not_prose():
  """The CLI reports each failed API attempt (here a safety refusal it retried
  once) as a synthetic assistant message carrying `error`, then ends the turn
  with an error result holding the same report. Only the result may surface:
  the attempts are not model prose, so the chat shows one error block."""
  def refusal(request_id: str) -> AssistantMessage:
    return AssistantMessage(
      content=[TextBlock(text=f"API Error: flagged.\n\nRequest ID: {request_id}")],
      model="<synthetic>",
      error="invalid_request",
      stop_reason="refusal",
    )

  bus = _Bus()
  session_id = None
  for message in (refusal("req_1"), refusal("req_2")):
    session_id, terminal = dispatch_sdk_message(message, bus, session_id)
    assert terminal is None
  _, terminal = dispatch_sdk_message(ResultMessage(
    subtype="success",
    duration_ms=20,
    duration_api_ms=15,
    is_error=True,
    num_turns=1,
    session_id="sess-1",
    stop_reason="refusal",
    total_cost_usd=0.0,
    result="API Error: flagged.\n\nRequest ID: req_2",
  ), bus, session_id)

  assert [e for e in bus.events if e["type"] in ("text", "text_final")] == []
  assert terminal["error"] == "API Error: flagged.\n\nRequest ID: req_2"


def _refusal_attempt(request_id: str) -> AssistantMessage:
  return AssistantMessage(
    content=[TextBlock(text=f"API Error: flagged.\n\nRequest ID: {request_id}")],
    model="<synthetic>",
    error="invalid_request",
    stop_reason="refusal",
  )


def _error_result(*, is_error: bool = True, stop_reason=None) -> ResultMessage:
  return ResultMessage(
    subtype="success",
    duration_ms=20,
    duration_api_ms=15,
    is_error=is_error,
    num_turns=1,
    session_id="sess-1",
    stop_reason=stop_reason,
    total_cost_usd=0.0,
    result="API Error: flagged." if is_error else "done",
  )


def test_refused_turn_is_marked_from_the_provider_signal_not_its_wording():
  """The CLI's result may omit the stop reason; the root attempt's own
  `refusal` stop reason still identifies the turn as a provider refusal."""
  bus = _Bus()
  state: dict = {}
  session_id, _ = dispatch_sdk_message(
    _refusal_attempt("req_1"), bus, None, usage_state=state,
  )
  _, terminal = dispatch_sdk_message(
    _error_result(stop_reason=None), bus, session_id, usage_state=state,
  )
  assert terminal["provider_refusal"] is True


def test_refusal_cleared_by_a_later_successful_root_call():
  bus = _Bus()
  state: dict = {}
  dispatch_sdk_message(_refusal_attempt("req_1"), bus, None, usage_state=state)
  dispatch_sdk_message(AssistantMessage(
    content=[TextBlock(text="Recovered answer.")],
    model="claude-opus-5-5",
    stop_reason="end_turn",
  ), bus, None, usage_state=state)
  _, terminal = dispatch_sdk_message(
    _error_result(stop_reason=None), bus, None, usage_state=state,
  )
  assert terminal["provider_refusal"] is False


def test_a_sub_agent_refusal_does_not_mark_the_root_turn():
  bus = _Bus()
  state: dict = {}
  sub_agent = _refusal_attempt("req_1")
  sub_agent.parent_tool_use_id = "toolu_task"
  dispatch_sdk_message(sub_agent, bus, None, usage_state=state)
  _, terminal = dispatch_sdk_message(
    _error_result(stop_reason=None), bus, None, usage_state=state,
  )
  assert terminal["provider_refusal"] is False


def test_other_failures_and_clean_turns_are_not_refusals():
  bus = _Bus()
  _, failed = dispatch_sdk_message(
    _error_result(stop_reason="end_turn"), bus, None, usage_state={},
  )
  _, clean = dispatch_sdk_message(
    _error_result(is_error=False, stop_reason="refusal"), bus, None,
    usage_state={"refused": True},
  )
  assert failed["provider_refusal"] is False
  assert clean["provider_refusal"] is False


def test_failed_api_call_keeps_the_last_real_context_size():
  """The CLI's synthetic error message carries zeroed usage. It is not a
  model call, so neither the live meter nor the saved context size may
  drop to 0 after it: both keep the last real call's occupancy."""
  bus = _Bus()
  usage_state: dict = {}
  real_call = AssistantMessage(
    content=[TextBlock(text="Working on it.")],
    model="claude-opus",
    usage={
      "input_tokens": 10,
      "cache_creation_input_tokens": 200,
      "cache_read_input_tokens": 3_000,
      "output_tokens": 5,
    },
  )
  failed_call = AssistantMessage(
    content=[TextBlock(text="API Error: overloaded")],
    model="<synthetic>",
    error="server_error",
    usage={
      "input_tokens": 0,
      "cache_creation_input_tokens": 0,
      "cache_read_input_tokens": 0,
      "output_tokens": 0,
    },
  )
  for message in (real_call, failed_call):
    dispatch_sdk_message(message, bus, None, usage_state=usage_state)
  _, terminal = dispatch_sdk_message(ResultMessage(
    subtype="success",
    duration_ms=20,
    duration_api_ms=15,
    is_error=True,
    num_turns=1,
    session_id="sess-1",
    total_cost_usd=0.0,
    usage={"input_tokens": 3_210, "output_tokens": 5},
    result="API Error: overloaded",
  ), bus, None, usage_state=usage_state)

  context = [e["input_tokens"] for e in bus.events if e["type"] == "context_usage"]
  assert context == [3_210]
  assert terminal["usage_metrics"]["latest_model_input_tokens"] == 3_210
  assert terminal["error"] == "API Error: overloaded"


def test_each_root_model_call_publishes_its_live_context_occupancy():
  bus = _Bus()
  msg = AssistantMessage(
    content=[],
    model="claude-opus",
    usage={
      "input_tokens": 10,
      "cache_creation_input_tokens": 200,
      "cache_read_input_tokens": 3_000,
      "output_tokens": 5,
    },
  )
  dispatch_sdk_message(msg, bus, None)
  context = [e for e in bus.events if e["type"] == "context_usage"]
  # Uncached + cache-write + cache-read: the same figure the settled run
  # records as latest_model_input_tokens.
  assert context == [{
    "type": "context_usage",
    "provider": "claude",
    "input_tokens": 3_210,
    "context_window": None,
  }]


def test_dispatch_assistant_stop_reason():
  bus = _Bus()
  msg = AssistantMessage(
    content=[], model="claude-opus", stop_reason="end_turn",
  )
  dispatch_sdk_message(msg, bus, None)
  stops = [e for e in bus.events if e["type"] == "stop_reason"]
  assert stops == [{"type": "stop_reason", "reason": "end_turn"}]


def test_dispatch_user_tool_result():
  bus = _Bus()
  msg = UserMessage(
    content=[ToolResultBlock(tool_use_id="t1", content="output text")],
  )
  dispatch_sdk_message(msg, bus, None)
  types = [e["type"] for e in bus.events]
  assert "tool_output" in types
  assert "tool_end" in types


def test_dispatch_user_tool_result_threads_tool_use_id():
  # The ToolResultBlock's tool_use_id (contract rule 6) rides both the
  # tool_output and tool_end events so the sink can key a stash of a large
  # output and the block can fetch it by id.
  bus = _Bus()
  dispatch_sdk_message(
    UserMessage(
      content=[ToolResultBlock(tool_use_id="tu_abc", content="output text")],
    ),
    bus,
    None,
  )
  by_type = {e["type"]: e for e in bus.events}
  assert by_type["tool_output"]["tool_use_id"] == "tu_abc"
  assert by_type["tool_end"]["tool_use_id"] == "tu_abc"


def test_dispatch_server_web_search_result_emits_sources():
  bus = _Bus()
  msg = AssistantMessage(
    content=[
      ServerToolUseBlock(
        id="srv-1",
        name="web_search",
        input={"query": "mobius docs"},
      ),
      ServerToolResultBlock(
        tool_use_id="srv-1",
        content={
          "type": "web_search_tool_result",
          "content": [{
            "title": "Mobius",
            "url": "https://example.com/mobius",
            "snippet": "Project page",
          }],
        },
      ),
    ],
    model="claude-opus",
  )

  dispatch_sdk_message(msg, bus, None)

  assert bus.events == [
    {
      "type": "tool_start", "tool": "WebSearch", "input": "mobius docs",
      "tool_use_id": "srv-1",
    },
    {"type": "tool_sources", "sources": [{
      "title": "Mobius",
      "url": "https://example.com/mobius",
      "snippet": "Project page",
    }], "tool_use_id": "srv-1"},
    {"type": "tool_end", "tool_use_id": "srv-1"},
  ]


def test_dispatch_batched_server_web_search_results_keep_their_ids():
  bus = _Bus()
  msg = AssistantMessage(
    content=[
      ServerToolUseBlock(
        id="srv-a", name="web_search", input={"query": "query A"},
      ),
      ServerToolUseBlock(
        id="srv-b", name="web_search", input={"query": "query B"},
      ),
      ServerToolResultBlock(
        tool_use_id="srv-a",
        content={"type": "web_search_tool_result", "content": [{
          "title": "A", "url": "https://a.example/result",
        }]},
      ),
      ServerToolResultBlock(
        tool_use_id="srv-b",
        content={"type": "web_search_tool_result", "content": [{
          "title": "B", "url": "https://b.example/result",
        }]},
      ),
    ],
    model="claude-opus",
  )

  dispatch_sdk_message(msg, bus, None)

  source_events = [event for event in bus.events
                   if event["type"] == "tool_sources"]
  assert [(event["tool_use_id"], event["sources"][0]["title"])
          for event in source_events] == [("srv-a", "A"), ("srv-b", "B")]
  end_events = [event for event in bus.events if event["type"] == "tool_end"]
  assert [event["tool_use_id"] for event in end_events] == ["srv-a", "srv-b"]


def test_dispatch_client_web_search_tool_result_emits_sources():
  bus = _Bus()
  result_text = (
    "Web search results for query: \"mobius docs\"\n\n"
    "Links: [{\"title\":\"Mobius\",\"url\":\"https://example.com/mobius\","
    "\"snippet\":\"Project page\"},{\"title\":\"Docs\","
    "\"url\":\"https://example.com/docs\"}]\n\n"
    "Summary text continues after the links."
  )

  dispatch_sdk_message(
    AssistantMessage(
      content=[ToolUseBlock(id="t1", name="WebSearch", input={
        "query": "mobius docs",
      })],
      model="claude-opus",
    ),
    bus,
    None,
  )
  dispatch_sdk_message(
    UserMessage(
      content=[ToolResultBlock(tool_use_id="t1", content=result_text)],
    ),
    bus,
    None,
  )

  assert bus.events == [
    {"type": "tool_start", "tool": "WebSearch", "input": "", "tool_use_id": "t1"},
    {"type": "tool_input", "tool": "WebSearch", "input": "mobius docs",
     "tool_use_id": "t1"},
    {
      "type": "tool_output", "content": result_text, "tool_use_id": "t1",
      "output_complete": True,
    },
    # tool_use_id binds these sources to the search that produced them, so a
    # batch of parallel WebSearch calls does not collapse onto one block.
    {"type": "tool_sources", "tool_use_id": "t1", "sources": [
      {
        "title": "Mobius",
        "url": "https://example.com/mobius",
        "snippet": "Project page",
      },
      {"title": "Docs", "url": "https://example.com/docs"},
    ]},
    {"type": "tool_end", "tool_use_id": "t1"},
  ]


def test_dispatch_rate_limit_event():
  bus = _Bus()
  info = RateLimitInfo(status="allowed_warning", resets_at=12345)
  msg = RateLimitEvent(
    rate_limit_info=info, uuid="rl-1", session_id="sess-1",
  )
  dispatch_sdk_message(msg, bus, None)
  assert len(bus.events) == 1
  assert bus.events[0]["type"] == "rate_limit"
  assert bus.events[0]["status"] == "allowed_warning"
  assert bus.events[0]["resets_at"] == 12345


def test_dispatch_task_started():
  bus = _Bus()
  msg = TaskStartedMessage(
    subtype="task_started",
    data={},
    task_id="t-1",
    description="build app",
    uuid="u-1",
    session_id="sess-1",
    tool_use_id="tu_spawn",
    task_type="build",
  )
  dispatch_sdk_message(msg, bus, None)
  # tool_use_id rides task_start so a consumer can nest the sub-task under the
  # parent turn's tool call.
  assert bus.events == [{
    "type": "task_start",
    "task_id": "t-1",
    "description": "build app",
    "task_type": "build",
    "tool_use_id": "tu_spawn",
  }]
  assert bus.lifecycle_events[0]["provider_session_id"] == "sess-1"
  assert bus.lifecycle_events[0]["source_event_id"] == "u-1"


def test_dispatch_task_started_accepts_sdk_shape_without_identity_attrs(
  monkeypatch,
):
  class MinimalTaskStarted:
    subtype = "task_started"
    task_id = "t-minimal"
    description = "inspect"
    task_type = "explore"
    tool_use_id = None

  monkeypatch.setattr(claude_events, "SystemMessage", MinimalTaskStarted)
  monkeypatch.setattr(
    claude_events, "TaskStartedMessage", MinimalTaskStarted,
  )
  bus = _Bus()
  dispatch_sdk_message(MinimalTaskStarted(), bus, "known-session")
  assert "provider_session_id" not in bus.events[0]
  assert bus.lifecycle_events[0]["provider_session_id"] == "known-session"
  assert bus.lifecycle_events[0]["source_event_id"] is None


def test_dispatch_task_progress():
  bus = _Bus()
  msg = TaskProgressMessage(
    subtype="task_progress",
    data={},
    task_id="t-1",
    description="building",
    usage={"total_tokens": 500, "tool_uses": 2, "duration_ms": 1000},
    uuid="u-1",
    session_id="sess-1",
    tool_use_id="tu_spawn",
    last_tool_name="Bash",
  )
  dispatch_sdk_message(msg, bus, None)
  assert bus.events[0]["type"] == "task_progress"
  assert bus.events[0]["last_tool_name"] == "Bash"
  assert bus.events[0]["tool_use_id"] == "tu_spawn"


def test_dispatch_task_notification_done():
  bus = _Bus()
  msg = TaskNotificationMessage(
    subtype="task_notification",
    data={},
    task_id="t-1",
    status="completed",
    output_file="/tmp/out",
    summary="all good",
    uuid="u-1",
    session_id="sess-1",
    tool_use_id="tu_spawn",
  )
  dispatch_sdk_message(msg, bus, None)
  assert bus.events == [{
    "type": "task_done",
    "task_id": "t-1",
    "status": "completed",
    "summary": "all good",
    "tool_use_id": "tu_spawn",
  }]
  assert bus.lifecycle_events[0]["provider_session_id"] == "sess-1"
  assert bus.lifecycle_events[0]["source_event_id"] == "u-1"


def test_dispatch_task_updated_terminal_emits_task_done():
  """A background task's terminal state can arrive ONLY as a task_updated
  patch (no task_notification) — e.g. a TaskStop reporting status "killed".
  It must surface as the same task_done shape so a consumer clears the task."""
  bus = _Bus()
  msg = TaskUpdatedMessage(
    subtype="task_updated",
    data={},
    task_id="t-1",
    patch={"status": "killed", "end_time": 123},
    status="killed",
    session_id="sess-1",
    uuid="u-1",
  )
  dispatch_sdk_message(msg, bus, None)
  # summary + tool_use_id are absent on this SDK class, so the uniform
  # task_done shape carries them as None.
  assert bus.events == [{
    "type": "task_done",
    "task_id": "t-1",
    "status": "killed",
    "summary": None,
    "tool_use_id": None,
  }]
  assert bus.lifecycle_events[0]["provider_session_id"] == "sess-1"
  assert bus.lifecycle_events[0]["source_event_id"] == "u-1"
  assert bus.lifecycle_events[0]["occurred_at"] == 123


def test_dispatch_task_updated_nonterminal_is_silent():
  """Non-terminal task_updated patches (pending/running/paused, or a patch
  carrying only end_time/result with no status) close nothing — they publish
  no event rather than surfacing as noise or an unknown fallthrough."""
  bus = _Bus()
  for status in ("running", "paused", None):
    msg = TaskUpdatedMessage(
      subtype="task_updated",
      data={},
      task_id="t-1",
      patch={"status": status} if status else {"end_time": 9},
      status=status,
      session_id="sess-1",
      uuid="u-1",
    )
    dispatch_sdk_message(msg, bus, None)
  assert bus.events == []


def test_dispatch_result_message_returns_terminal():
  bus = _Bus()
  usage_state = {}
  dispatch_sdk_message(
    AssistantMessage(
      content=[],
      model="claude-sonnet",
      usage={
        "input_tokens": 50,
        "cache_creation_input_tokens": 10,
        "cache_read_input_tokens": 40,
      },
    ),
    bus,
    None,
    usage_state=usage_state,
  )
  msg = ResultMessage(
    subtype="success",
    duration_ms=1000,
    duration_api_ms=900,
    is_error=False,
    num_turns=1,
    session_id="sess-1",
    stop_reason="end_turn",
    total_cost_usd=0.05,
    usage={"input_tokens": 100, "output_tokens": 200},
  )
  before_result = len(bus.events)
  new_sid, terminal = dispatch_sdk_message(
    msg, bus, None, usage_state=usage_state,
  )
  assert new_sid == "sess-1"
  assert terminal is not None
  assert terminal["cost_usd"] == 0.05
  assert terminal["session_id"] == "sess-1"
  assert terminal["usage"] == {"input_tokens": 100, "output_tokens": 200}
  assert terminal["usage_metrics"] == {
    "provider": "claude",
    "scope": "turn",
    "calculation": "result_aggregate",
    "input_tokens": 100,
    "uncached_input_tokens": 100,
    "output_tokens": 200,
    "cache_read_input_tokens": 0,
    "cache_creation_input_tokens": 0,
    "reasoning_output_tokens": 0,
    "total_tokens": 300,
    "model_context_window": None,
    "latest_model_input_tokens": 100,
    "provider_usage": {"input_tokens": 100, "output_tokens": 200},
    "provider_model_usage": None,
  }
  # The turn aggregate is not context occupancy, so the result publishes no
  # live context reading; stop_reason still fires.
  types = [e["type"] for e in bus.events[before_result:]]
  assert "context_usage" not in types
  assert "stop_reason" in types


def test_dispatch_init_system_message_is_silent():
  bus = _Bus()
  msg = SystemMessage(subtype="init", data={"hello": "world"})
  dispatch_sdk_message(msg, bus, None)
  assert bus.events == []


# ---------------------------------------------------------------------------
# Read-based skill_loaded observability. The in-product agent loads
# skills by Reading /data/shared/skills/<name>.md (the Skill tool is
# never offered on the default skills-disabled posture), so the
# can_use_tool callback is where skill loads actually become visible.
# ---------------------------------------------------------------------------

def _skills_dir() -> str:
  from app.config import get_settings
  return os.path.join(get_settings().data_dir, "shared", "skills")


def test_skill_file_read_name_matches_absolute_skill_path():
  from app.claude_sdk_runner import _skill_file_read_name

  path = os.path.join(_skills_dir(), "memory.md")
  assert _skill_file_read_name("Read", {"file_path": path}, "/data") == "memory"


def test_skill_file_read_name_resolves_relative_against_cwd():
  from app.claude_sdk_runner import _skill_file_read_name
  from app.config import get_settings

  rel = os.path.join("shared", "skills", "building-apps.md")
  name = _skill_file_read_name(
    "Read", {"file_path": rel}, get_settings().data_dir,
  )
  assert name == "building-apps"


def test_skill_file_read_name_normalizes_dot_segments():
  from app.claude_sdk_runner import _skill_file_read_name

  path = os.path.join(_skills_dir(), "..", "skills", "reflection.md")
  assert (
    _skill_file_read_name("Read", {"file_path": path}, "/data")
    == "reflection"
  )


def test_skill_file_read_name_rejects_non_matches():
  from app.claude_sdk_runner import _skill_file_read_name

  skills = _skills_dir()
  cases = [
    # A non-Read tool never matches, even on a skill path.
    ("Bash", {"file_path": os.path.join(skills, "memory.md")}),
    # Only .md files in the skills dir are skills.
    ("Read", {"file_path": os.path.join(skills, "notes.txt")}),
    # Same-suffix path under a DIFFERENT root is not a skill load.
    ("Read", {"file_path": "/somewhere/else/shared/skills/memory.md"}),
    # Nested subdirectories are not skill files.
    ("Read", {"file_path": os.path.join(skills, "deeper", "memory.md")}),
    ("Read", {}),
    ("Read", {"file_path": "   "}),
    ("Read", "not a dict"),
  ]
  for tool, input_data in cases:
    assert _skill_file_read_name(tool, input_data, "/data") == ""


def test_skill_file_read_name_matches_dir_shaped_skill():
  """`<skills>/<name>/SKILL.md` (the installed-skill convention) is a load."""
  from app.claude_sdk_runner import _skill_file_read_name

  path = os.path.join(_skills_dir(), "pdf-tools", "SKILL.md")
  assert _skill_file_read_name("Read", {"file_path": path}, "/data") == "pdf-tools"
  # A resource file inside the skill dir is NOT a load — only the entry doc.
  res = os.path.join(_skills_dir(), "pdf-tools", "reference.md")
  assert _skill_file_read_name("Read", {"file_path": res}, "/data") == ""


def test_skill_file_read_name_ignores_generated_index():
  """Reading skills-index.md is browsing the index, not loading a skill."""
  from app.claude_sdk_runner import _skill_file_read_name

  path = os.path.join(_skills_dir(), "skills-index.md")
  assert _skill_file_read_name("Read", {"file_path": path}, "/data") == ""


def test_observe_skill_file_read_publishes_receipt_and_activity(monkeypatch):
  from app import activity
  from app.claude_sdk_runner import observe_skill_file_read

  logged: list[tuple] = []
  monkeypatch.setattr(
    activity, "log_skill_load",
    lambda chat_id, skill, ts=None: logged.append((chat_id, skill)),
  )
  bus = _Bus()
  path = os.path.join(_skills_dir(), "memory.md")
  observe_skill_file_read(
    "Read", {"file_path": path}, bc=bus, chat_id="chat-7", cwd="/data",
  )
  assert bus.events == [{"type": "skill_loaded", "skill": "memory"}]
  assert logged == [("chat-7", "memory")]


def test_observe_skill_file_read_never_raises(monkeypatch):
  """Fire-and-forget: a broken broadcast must not fail the tool call."""
  from app.claude_sdk_runner import observe_skill_file_read

  class _ExplodingBus:
    def publish(self, event):
      raise RuntimeError("wire down")

  path = os.path.join(_skills_dir(), "memory.md")
  observe_skill_file_read(
    "Read", {"file_path": path}, bc=_ExplodingBus(), chat_id="c",
    cwd="/data",
  )


@pytest.mark.asyncio
async def test_read_of_skill_file_emits_skill_loaded_after_the_tool(
  monkeypatch,
):
  """The canonical interception point: the runner's after-tool hook
  observes skill-file Reads (targeted receipt + activity record) without
  changing the tool's result. Reads are auto-allowed, so they no longer
  pass through can_use_tool, which must not report them a second time."""
  from app import activity, claude_sdk_runner
  from claude_agent_sdk.types import PermissionResultAllow

  logged: list[tuple] = []
  monkeypatch.setattr(
    activity, "log_skill_load",
    lambda chat_id, skill, ts=None: logged.append((chat_id, skill)),
  )

  clients = _install_fake_client(monkeypatch)
  bus = _ChatBus()
  await _run_turn("chat-42", bc=bus, cwd="/data")

  options = clients[0].options
  assert "Read" in options.allowed_tools
  after_tool = _post_tool_use_hook(options)
  path = os.path.join(_skills_dir(), "notifications.md")
  hook_input = {
    "hook_event_name": "PostToolUse", "tool_name": "Read",
    "tool_input": {"file_path": path}, "tool_response": "contents",
    "tool_use_id": "read-skill-1",
  }
  assert await after_tool(hook_input, "read-skill-1", {}) == {"continue_": True}
  assert {
    "type": "skill_loaded", "skill": "notifications",
    "tool_use_id": "read-skill-1",
  } in bus.events
  assert logged == [("chat-42", "notifications")]

  # A Read outside the skills dir passes through silently, and a Read that
  # still reaches can_use_tool (a CLI safety prompt) is allowed unreported.
  before = list(bus.events)
  await after_tool(
    {**hook_input, "tool_input": {"file_path": "/data/notes/today.md"}},
    "read-2", {},
  )
  result = await options.can_use_tool(
    "Read", {"file_path": path}, SimpleNamespace(tool_use_id="read-3"),
  )
  assert isinstance(result, PermissionResultAllow)
  assert result.updated_input == {"file_path": path}
  assert bus.events == before
  assert logged == [("chat-42", "notifications")]


@pytest.mark.asyncio
async def test_delegated_turn_does_not_report_skill_reads(monkeypatch):
  """As before, a delegated child's Reads are not owner skill loads."""
  from app import activity

  logged: list[tuple] = []
  monkeypatch.setattr(
    activity, "log_skill_load",
    lambda chat_id, skill, ts=None: logged.append((chat_id, skill)),
  )
  clients = _install_fake_client(monkeypatch)
  bus = _ChatBus()
  await _run_turn("delegated-skill", bc=bus, cwd="/data", run_policy=SimpleNamespace())
  await _post_tool_use_hook(clients[0].options)({
    "hook_event_name": "PostToolUse", "tool_name": "Read",
    "tool_input": {"file_path": os.path.join(_skills_dir(), "notifications.md")},
    "tool_response": "contents", "tool_use_id": "read-1",
  }, "read-1", {})
  assert not [e for e in bus.events if e.get("type") == "skill_loaded"]
  assert logged == []


@pytest.mark.asyncio
async def test_owner_turn_pins_default_permission_mode(monkeypatch):
  # Newer bundled CLIs start in auto mode when no mode is given; its
  # classifier would judge tool calls before Möbius's can_use_tool.
  captured: dict = {}
  real_options = claude_sdk_runner.ClaudeAgentOptions

  def capture_options(**kwargs):
    captured["kwargs"] = dict(kwargs)
    return real_options(**kwargs)

  monkeypatch.setattr(claude_sdk_runner, "ClaudeAgentOptions", capture_options)
  _install_fake_client(monkeypatch)

  await _run_turn("owner-permission-mode", bc=_Bus(), prompt="hi", cwd="/data")

  assert captured["kwargs"]["permission_mode"] == "default"
  assert captured["kwargs"]["can_use_tool"] is not None


@pytest.mark.asyncio
async def test_delegated_claude_keeps_parent_tools_without_hidden_budget(
  monkeypatch,
):
  from claude_agent_sdk.types import PermissionResultAllow, PermissionResultDeny

  captured: dict = {}
  real_options = claude_sdk_runner.ClaudeAgentOptions

  def capture_options(**kwargs):
    captured["kwargs"] = dict(kwargs)
    options = real_options(**kwargs)
    captured["options"] = options
    return options

  monkeypatch.setattr(claude_sdk_runner, "ClaudeAgentOptions", capture_options)
  _install_fake_client(monkeypatch)

  policy = SimpleNamespace()
  await _run_turn(
    "delegated-tools", bc=_Bus(), prompt="review", cwd="/data",
    run_policy=policy,
  )

  kwargs = captured["kwargs"]
  assert kwargs["permission_mode"] == "acceptEdits"
  assert "max_budget_usd" not in kwargs
  assert "agents" not in kwargs
  disallowed = set(kwargs["disallowed_tools"])
  assert "AskUserQuestion" in disallowed
  assert "create_goal" in disallowed
  assert set(claude_sdk_runner._CLAUDE_NATIVE_SCHEDULING_TOOLS) <= disallowed
  finite_tools = {
    "Bash", "TaskStop", "Workflow", "Workflows",
  }
  assert not disallowed.intersection(finite_tools)
  # Like its parent, a helper delegates with Möbius spawn_agent; Claude's own
  # helper tool is off for every agent, so the child still inherits exactly
  # the parent's tools.
  assert set(claude_sdk_runner._CLAUDE_BUILTIN_HELPER_TOOLS) <= disallowed

  can_use_tool = captured["options"].can_use_tool
  for tool_name in finite_tools:
    result = await can_use_tool(tool_name, {}, None)
    assert isinstance(result, PermissionResultAllow)
  assert isinstance(
    await can_use_tool("AskUserQuestion", {"questions": []}, None),
    PermissionResultDeny,
  )
  for tool_name in claude_sdk_runner._CLAUDE_NATIVE_SCHEDULING_TOOLS:
    assert isinstance(
      await can_use_tool(tool_name, {}, None), PermissionResultDeny,
    )


@pytest.mark.asyncio
async def test_rate_limit_resets_at_rides_the_terminal_result(monkeypatch):
  """A RateLimitEvent's structured resets_at lands on the terminal dict so
  the limit park (design §2.4) can use the exact reset time; a turn with NO
  rate-limit event carries no such key and completes cleanly — the
  regression here was an unbound attempt-scope local that error'd every
  ordinary turn."""
  epoch = 1783813200  # any fixed unix-seconds reset time

  class _Client(_FakeClient):
    async def receive_response(self):
      yield _stream_delta("text_delta", text="working")
      yield RateLimitEvent(
        rate_limit_info=RateLimitInfo(
          status="rejected", resets_at=epoch, rate_limit_type="five_hour",
        ),
        uuid="rl-1",
        session_id="sess-1",
      )
      yield _success_result()

  _install_fake_client(monkeypatch, _Client)
  result = await _run_turn("chat-42")

  assert result["error"] is None
  assert result["rate_limit_resets_at"] == epoch


@pytest.mark.asyncio
async def test_turn_without_rate_limit_event_has_no_resets_key(monkeypatch):
  _install_fake_client(monkeypatch)
  result = await _run_turn("chat-42")

  assert result["error"] is None
  assert "rate_limit_resets_at" not in result


def test_clip_task_text_bounds_and_coerces():
  """task_* text is clipped at emission: None stays None, an oversized string is
  truncated, and a non-string (SDK shape drift) is coerced so it can't crash a
  downstream render."""
  from app.claude_sdk_runner import _clip_task_text
  assert _clip_task_text(None, 100) is None
  assert _clip_task_text("ok", 100) == "ok"
  big = "x" * 5000
  out = _clip_task_text(big, 2000)
  assert len(out) == 2000 and out.endswith("…")
  assert _clip_task_text({"a": 1}, 100) == "{'a': 1}"


def test_precompact_log_trigger_extracts_and_is_defensive():
  # The PreCompact observability hook must never raise into the SDK's own
  # compaction path, so the trigger extractor coerces anything unexpected to
  # None and only returns a real string trigger.
  from app.claude_sdk_runner import _precompact_log_trigger

  assert _precompact_log_trigger({"trigger": "auto"}) == "auto"
  assert _precompact_log_trigger({"trigger": "manual"}) == "manual"
  assert _precompact_log_trigger({}) is None
  assert _precompact_log_trigger({"trigger": 123}) is None
  assert _precompact_log_trigger(None) is None
  assert _precompact_log_trigger("not-a-dict") is None


def _stream_message_start(message_id: str) -> StreamEvent:
  return StreamEvent(
    uuid="evt-ms", session_id="sess-1",
    event={"type": "message_start", "message": {"id": message_id}},
  )


def _stream_text_delta_at(index: int, text: str) -> StreamEvent:
  return StreamEvent(
    uuid="evt-td", session_id="sess-1",
    event={
      "type": "content_block_delta", "index": index,
      "delta": {"type": "text_delta", "text": text},
    },
  )


def _stream_text_block_start(index: int) -> StreamEvent:
  return StreamEvent(
    uuid="evt-cbs", session_id="sess-1",
    event={
      "type": "content_block_start", "index": index,
      "content_block": {"type": "text"},
    },
  )


def _stream_block_start(index: int, block_type: str, **fields) -> StreamEvent:
  return StreamEvent(
    uuid="evt-cbs", session_id="sess-1",
    event={
      "type": "content_block_start", "index": index,
      "content_block": {"type": block_type, **fields},
    },
  )


def _stream_thinking_delta_at(index: int, thinking: str) -> StreamEvent:
  return StreamEvent(
    uuid="evt-thd", session_id="sess-1",
    event={
      "type": "content_block_delta", "index": index,
      "delta": {"type": "thinking_delta", "thinking": thinking},
    },
  )


def _final(message_id: str, block) -> AssistantMessage:
  """Claude Code's real shape: ONE completed block per AssistantMessage."""
  return AssistantMessage(
    content=[block], model="claude-opus", message_id=message_id,
  )


def _reduce(events: list[dict]) -> list[dict]:
  from app.events import process_event

  blocks: list[dict] = []
  for event in events:
    process_event(dict(event), blocks)
  return blocks


def test_claude_text_final_repairs_earlier_block_by_id():
  """A dropped leading delta on the FIRST of two text blocks in one message is
  repaired by its completed block, matched by (message id + streamed index).

  Claude Code sends each completed block as its own single-block message, so
  the identity must come from the stream's block index, not the block's
  position in that message (always 0).
  """
  bus = _ChatBus()
  dispatch_sdk_message(_stream_message_start("msg_abc"), bus, None)
  dispatch_sdk_message(_stream_text_block_start(0), bus, None)
  dispatch_sdk_message(_stream_text_delta_at(0, "pha text here"), bus, None)
  dispatch_sdk_message(_stream_text_block_start(1), bus, None)
  dispatch_sdk_message(_stream_text_delta_at(1, "Beta text"), bus, None)
  dispatch_sdk_message(_final("msg_abc", TextBlock(text="Alpha text here")), bus, None)
  dispatch_sdk_message(_final("msg_abc", TextBlock(text="Beta text")), bus, None)

  text_events = [e for e in bus.events if e["type"] == "text"]
  final_events = [e for e in bus.events if e["type"] == "text_final"]
  assert text_events[0]["text_item_id"] == "msg_abc:0"
  assert [e["text_item_id"] for e in final_events] == ["msg_abc:0", "msg_abc:1"]

  texts = [b["content"] for b in _reduce(bus.events) if b.get("type") == "text"]
  assert texts == ["Alpha text here", "Beta text"]


def test_claude_text_after_thinking_final_matches_streamed_index():
  """The common shape [thinking, text]: the text's completed copy arrives as
  a single-block message but must still name stream index 1, not 0."""
  bus = _ChatBus()
  dispatch_sdk_message(_stream_message_start("m1"), bus, None)
  dispatch_sdk_message(_stream_block_start(0, "thinking", thinking=""), bus, None)
  dispatch_sdk_message(_stream_thinking_delta_at(0, "Plan.\n"), bus, None)
  dispatch_sdk_message(_final("m1", ThinkingBlock(thinking="Plan.\n", signature="s")), bus, None)
  dispatch_sdk_message(_stream_text_block_start(1), bus, None)
  dispatch_sdk_message(_stream_text_delta_at(1, "ing the fix now."), bus, None)
  dispatch_sdk_message(_final("m1", TextBlock(text="Applying the fix now.")), bus, None)

  final = [e for e in bus.events if e["type"] == "text_final"]
  assert final[0]["text_item_id"] == "m1:1"
  blocks = _reduce(bus.events)
  assert [b["type"] for b in blocks] == ["thinking", "text"]
  assert blocks[1]["content"] == "Applying the fix now."


def test_completed_thinking_block_restores_a_segment_missing_its_start():
  """A thought persisted with a paragraph starting mid-sentence is repaired:
  the completed ThinkingBlock replaces exactly the segment it finishes."""
  bus = _ChatBus()
  dispatch_sdk_message(_stream_message_start("m1"), bus, None)
  dispatch_sdk_message(_stream_block_start(0, "thinking", thinking=""), bus, None)
  dispatch_sdk_message(_stream_thinking_delta_at(0, "First idea."), bus, None)
  dispatch_sdk_message(_stream_block_start(1, "thinking", thinking=""), bus, None)
  # The leading chunk "The host is " never arrived.
  dispatch_sdk_message(_stream_thinking_delta_at(1, "running old code."), bus, None)
  dispatch_sdk_message(_final("m1", ThinkingBlock(thinking="First idea.", signature="s")), bus, None)
  dispatch_sdk_message(
    _final("m1", ThinkingBlock(thinking="The host is running old code.", signature="s")),
    bus, None,
  )

  finals = [e for e in bus.events if e["type"] == "thinking_final"]
  assert [e["segment_id"] for e in finals] == ["claude:m1:0", "claude:m1:1"]
  blocks = _reduce(bus.events)
  assert len(blocks) == 1
  assert blocks[0]["content"] == "First idea.\n\nThe host is running old code."


def test_completed_thinking_block_is_a_no_op_when_the_stream_was_whole():
  from app.events import process_event

  bus = _ChatBus()
  dispatch_sdk_message(_stream_message_start("m1"), bus, None)
  dispatch_sdk_message(_stream_block_start(0, "thinking", thinking=""), bus, None)
  dispatch_sdk_message(_stream_thinking_delta_at(0, "Whole thought."), bus, None)
  dispatch_sdk_message(_final("m1", ThinkingBlock(thinking="Whole thought.", signature="s")), bus, None)
  blocks: list[dict] = []
  results = [process_event(dict(e), blocks) for e in bus.events]
  assert results[-1] is False  # the final changed nothing
  assert [b["content"] for b in blocks] == ["Whole thought."]


def test_thinking_from_separate_model_calls_stays_separate_paragraphs():
  """Block indices reset per model call; identity includes the message id so
  two calls' thinking no longer glue into one run-on paragraph."""
  bus = _ChatBus()
  for mid, text in (("m1", "Call one."), ("m2", "Call two.")):
    dispatch_sdk_message(_stream_message_start(mid), bus, None)
    dispatch_sdk_message(_stream_block_start(0, "thinking", thinking=""), bus, None)
    dispatch_sdk_message(_stream_thinking_delta_at(0, text), bus, None)
  blocks = _reduce(bus.events)
  assert blocks[0]["content"] == "Call one.\n\nCall two."


def test_thinking_block_start_payload_is_not_dropped():
  bus = _ChatBus()
  dispatch_sdk_message(_stream_message_start("m1"), bus, None)
  dispatch_sdk_message(
    _stream_block_start(0, "thinking", thinking="The host is "), bus, None,
  )
  dispatch_sdk_message(_stream_thinking_delta_at(0, "running old code."), bus, None)
  assert _reduce(bus.events)[0]["content"] == "The host is running old code."


def test_text_block_start_payload_is_not_dropped():
  bus = _ChatBus()
  dispatch_sdk_message(_stream_message_start("m1"), bus, None)
  dispatch_sdk_message(_stream_block_start(0, "text", text="Found "), bus, None)
  dispatch_sdk_message(_stream_text_delta_at(0, "it."), bus, None)
  texts = [b["content"] for b in _reduce(bus.events) if b.get("type") == "text"]
  assert texts == ["Found it."]


def test_claude_text_events_have_no_id_without_message_id():
  """No message id (no message_start, or a message_id-less AssistantMessage)
  means no text_item_id — the reducer keeps its positional fallback, so nothing
  regresses for paths that do not supply the id."""
  bus = _ChatBus()
  dispatch_sdk_message(_stream_text_delta_at(0, "hello"), bus, None)
  dispatch_sdk_message(
    AssistantMessage(content=[TextBlock(text="hello")], model="claude-opus"),
    bus, None,
  )
  emitted = [e for e in bus.events if e["type"] in ("text", "text_final")]
  assert emitted and all("text_item_id" not in e for e in emitted)


@pytest.mark.asyncio
async def test_native_person_and_hidden_context_framing():
  client = _FakeClient(None)
  handle = ActiveClaudeClient(client, chat_id="claude-steer-framing")
  handle.mark_ready()
  await handle.steer("helper finished", [{"role": "user", "cid": "c1", "hidden": True}], ["c1"])
  await handle.steer("why not X?", [{"role": "user", "cid": "c2"}], ["c2"])
  await _flush_native(handle)
  first, second = _native_inputs(client)
  assert first["message"]["content"].startswith("New context arrived")
  assert second["message"]["content"].startswith("The partner sent")
  assert "visible response" in second["message"]["content"]



@pytest.mark.asyncio
async def test_stop_rejects_later_person_steer():
  client = _FakeClient(None)
  handle = ActiveClaudeClient(client, chat_id="claude-steer-stop")
  handle.mark_ready()
  await handle.steer("stop that", [{"role": "user", "cid": "c3"}], ["c3"])
  handle.mark_finished()
  await handle.interrupt()
  assert handle._steers == {}
  assert await handle.steer("later", [{"role": "user", "cid": "c4"}]) is False



def _clean_zero_block_result(session_id: str = "sess-1"):
  """A clean, zero-block resume terminal — the synthetic-no-op shape."""
  return ResultMessage(
    subtype="success",
    duration_ms=20,
    duration_api_ms=15,
    is_error=False,
    num_turns=1,
    session_id=session_id,
    stop_reason="end_turn",
    total_cost_usd=0.01,
    usage={"input_tokens": 1, "output_tokens": 0},
  )


@pytest.mark.asyncio
async def test_zero_block_resume_never_replays_the_original_prompt(monkeypatch):
  """A clean empty result does not prove that the original request had no
  side effects. The chat finalizer, not this runner, owns the resumable marker."""
  class _Client(_FakeClient):
    async def receive_response(self):
      yield _clean_zero_block_result(session_id="sess-1")

  clients = _install_fake_client(monkeypatch, _Client)
  bus = _ChatBus()
  bus.assistant_blocks = []

  result = await _run_turn("noop-chat", bc=bus, prompt="do it", session_id="sess-1")
  assert clients[0].queries == ["do it"]
  assert result["error"] is None


@pytest.mark.asyncio
async def test_rejected_selected_model_does_not_fall_back_silently(monkeypatch):
  class _Client(_FakeClient):
    async def receive_response(self):
      yield ResultMessage(
        subtype="error_during_execution",
        duration_ms=20,
        duration_api_ms=15,
        is_error=True,
        num_turns=0,
        session_id="sess-1",
        total_cost_usd=0.0,
        result="Selected model may not exist or you may not have access",
      )

  clients = _install_fake_client(monkeypatch, _Client)
  result = await _run_turn(
    "rejected-model", agent_settings={"model": "claude-opus-4-8"},
  )

  assert len(clients) == 1
  assert clients[0].queries == ["hello"]
  assert clients[0].options.model == "claude-opus-4-8"
  assert result["error"] == "Selected model may not exist or you may not have access"


@pytest.mark.asyncio
async def test_native_receipt_requires_matching_root_uuid_and_commits_once(monkeypatch):
  from app import chat_event_sink
  committed = []
  async def commit(chat_id, rows, cids, sink):
    committed.append((chat_id, rows, cids, sink))
  monkeypatch.setattr(chat_event_sink, "commit_steer_cut", commit)
  client = _FakeClient(None)
  handle = ActiveClaudeClient(client, chat_id="receipt-root")
  handle.mark_ready()
  row = {"role": "user", "cid": "c1", "content": "same"}
  sink = object()
  assert await handle.steer("same", [row], ["c1"])
  await _flush_native(handle)
  [native] = _native_inputs(client)
  await handle.consume_steer(UserMessage(content="same", uuid="unknown"), sink)
  await handle.consume_steer(UserMessage(content="same", uuid=native["uuid"], parent_tool_use_id="child"), sink)
  assert committed == []
  await handle.consume_steer(UserMessage(content="same", uuid=native["uuid"]), sink)
  await handle.consume_steer(UserMessage(content="same", uuid=native["uuid"]), sink)
  assert committed == [("receipt-root", [row], ["c1"], sink)]
  assert await handle.settle_response() is False
  assert handle._steers == {}


async def _replayed_steers(monkeypatch, chat_id, rows):
  """A handle with one admitted steer per row, its replays, and seen cuts."""
  from app import chat_event_sink
  cuts = []
  async def commit(_chat, cut_rows, cids, sink):
    cuts.append(([row["cid"] for row in cut_rows], cids))
  monkeypatch.setattr(chat_event_sink, "commit_steer_cut", commit)
  client = _FakeClient(None)
  handle = ActiveClaudeClient(client, chat_id=chat_id)
  handle.mark_ready()
  for row in rows:
    assert await handle.steer(row["content"], [row], [row["cid"]])
  await _flush_native(handle)
  replays = [
    UserMessage(content=native["message"]["content"], uuid=native["uuid"])
    for native in _native_inputs(client)
  ]
  return handle, replays, cuts


@pytest.mark.asyncio
async def test_inputs_replayed_together_commit_as_one_cut(monkeypatch):
  rows = [{"role": "user", "cid": cid, "content": cid} for cid in ("a", "b")]
  handle, replays, cuts = await _replayed_steers(monkeypatch, "one-cut", rows)
  await handle.consume_steer(replays[0], object())
  assert cuts == []
  await handle.consume_steer(replays[1], object())
  assert cuts == [(["a", "b"], ["a", "b"])]
  assert await handle.settle_response() is False


@pytest.mark.asyncio
async def test_input_still_queued_does_not_hold_a_replayed_one(monkeypatch):
  """The next root frame ends the group before its content is dispatched."""
  rows = [{"role": "user", "cid": cid, "content": cid} for cid in ("a", "b")]
  handle, replays, cuts = await _replayed_steers(monkeypatch, "two-cuts", rows)
  await handle.consume_steer(replays[0], object())
  await handle.consume_steer(_assistant_text("Answering a"), object())
  assert cuts == [(["a"], ["a"])]
  await handle.consume_steer(replays[1], object())
  assert cuts == [(["a"], ["a"]), (["b"], ["b"])]


@pytest.mark.asyncio
async def test_stop_rejects_a_held_replay(monkeypatch):
  rows = [{"role": "user", "cid": cid, "content": cid} for cid in ("a", "b")]
  handle, replays, cuts = await _replayed_steers(monkeypatch, "held-stop", rows)
  await handle.consume_steer(replays[0], object())
  registry.bump_generation("held-stop")
  await handle.consume_steer(_success_result(), object())
  assert cuts == []
  assert [a.user_msgs[0]["cid"] for a in handle._steers.values()] == ["b"]


@pytest.mark.asyncio
async def test_guest_and_owner_inputs_replayed_together_stay_apart(monkeypatch):
  rows = [
    {"role": "user", "cid": "a", "content": "a"},
    {"role": "user", "cid": "g", "content": "g", "_browser_grant_id": "guest"},
  ]
  handle, replays, cuts = await _replayed_steers(monkeypatch, "guest-cut", rows)
  for replay in replays:
    await handle.consume_steer(replay, object())
  assert cuts == [(["a"], ["a"]), (["g"], ["g"])]


@pytest.mark.asyncio
async def test_native_dedup_by_cid_not_text():
  client = _FakeClient(None)
  handle = ActiveClaudeClient(client, chat_id="dedup-native")
  handle.mark_ready()
  row = {"role": "user", "cid": "one", "content": "same"}
  assert await handle.steer("same", [row], ["one"])
  assert await handle.steer("same", [row], ["one"])
  assert await handle.steer("same", [{**row, "cid": "two"}], ["two"])
  await _flush_native(handle)
  assert len(_native_inputs(client)) == 2
  assert [x["priority"] for x in _native_inputs(client)] == ["now", "now"]


@pytest.mark.asyncio
async def test_native_query_failure_rejects_without_receipt():
  class _FailClient(_FakeClient):
    async def query(self, message):
      raise RuntimeError("stdin failed")
  handle = ActiveClaudeClient(_FailClient(None), chat_id="failed-native")
  handle.mark_ready()
  assert await handle.steer("note", [{"role": "user", "cid": "failed"}], ["failed"])
  await _flush_native(handle)
  assert len(handle._steers) == 1  # A late replay may still prove consumption.
  assert await handle.settle_response() is False
  assert handle._steers == {}


@pytest.mark.asyncio
async def test_stop_does_not_wait_for_hanging_native_send():
  sending = asyncio.Event()
  class _HangClient(_FakeClient):
    async def query(self, message):
      items = [item async for item in message]
      if items[0]["type"] == "control_request":
        self.queries.append(items)
        return
      sending.set()
      await asyncio.Event().wait()
  client = _HangClient(None)
  handle = ActiveClaudeClient(client, chat_id="hang-native")
  handle.mark_ready()
  assert await handle.steer("note", [{"role": "user", "cid": "hang"}], ["hang"])
  await sending.wait()
  handle.mark_finished()
  assert await asyncio.wait_for(handle.stop(), timeout=1) is True
  await _flush_native(handle)
  assert handle._steers == {}
  assert client.interrupts == 0
  assert len(_native_cancellations(client)) == 1


@pytest.mark.asyncio
async def test_generation_bump_fences_receipt_before_stop_handle(monkeypatch):
  from app import chat_event_sink
  committed = []
  async def commit(*args, **kwargs):
    committed.append((args, kwargs))
  monkeypatch.setattr(chat_event_sink, "commit_steer_cut", commit)
  client = _FakeClient(None)
  handle = ActiveClaudeClient(client, chat_id="generation-receipt")
  handle.mark_ready()
  assert await handle.steer("note", [{"role": "user", "cid": "g1"}], ["g1"])
  await _flush_native(handle)
  [native] = _native_inputs(client)
  registry.bump_generation("generation-receipt")
  await handle.consume_steer(UserMessage(content="note", uuid=native["uuid"]), object())
  assert committed == []
  assert handle._steers == {}
  handle.mark_finished()
  assert await handle.stop() is True


@pytest.mark.asyncio
async def test_native_missing_receipt_at_eof_never_claims_delivery(monkeypatch):
  from app import chat_event_sink
  commits = []
  async def commit(*args, **kwargs):
    commits.append((args, kwargs))
  monkeypatch.setattr(chat_event_sink, "commit_steer_cut", commit)
  class _Client(_FakeClient):
    def __init__(self, options):
      super().__init__(options)
      self.responses = 0
    async def receive_response(self):
      self.responses += 1
      if self.responses == 1:
        assert await steer_into_active_turn("missing-native-receipt", "note",
          [{"role": "user", "cid": "missing"}], ["missing"])
        yield _success_result()
      # The native queue never replays the UUID, then closes.
  clients = _install_fake_client(monkeypatch, _Client)
  result = await asyncio.wait_for(_run_turn("missing-native-receipt"), timeout=2)
  assert result["error"] is not None
  assert commits == []
  assert clients[0].queries[0] == "hello"
  assert len(_native_inputs(clients[0])) == 1
  assert clients[0].interrupts == 0


@pytest.mark.asyncio
async def test_failed_receipt_seal_preserves_consumption_before_final_output(monkeypatch):
  """A failed run can recover its consumed row, not pretend its answer succeeded."""
  from app import chat_event_sink
  trace = []
  attempts = 0

  async def commit(_chat, rows, cids, **kwargs):
    nonlocal attempts
    attempts += 1
    trace.append("seal" if attempts == 1 else "recovered-consumption")
    assert cids == ["receipt-failure"]
    if attempts == 1:
      raise RuntimeError("receipt persistence failed")
    return {"stored_messages": rows}

  async def final_files(*args, **kwargs):
    trace.append("final-file-output")

  monkeypatch.setattr(chat_event_sink, "commit_steer_cut", commit)
  monkeypatch.setattr(claude_sdk_runner.generated_files, "publish_inbox_files", final_files)

  class _Client(_FakeClient):
    async def receive_response(self):
      yield _assistant_text("Before the steer")
      assert await steer_into_active_turn("receipt-failure-chat", "note",
        [{"role": "user", "cid": "receipt-failure", "content": "note"}],
        ["receipt-failure"])
      await _wait_native(self)
      yield UserMessage(content="note", uuid=_native_inputs(self)[0]["uuid"])
      trace.append("post-receipt-frame-read")
      yield _assistant_text("Must not be reported as a completed answer")
      yield _success_result()

  clients = _install_fake_client(monkeypatch, _Client)
  result = await _run_turn("receipt-failure-chat")
  assert result["error"] == "receipt persistence failed"
  assert trace == ["seal", "recovered-consumption", "final-file-output"]
  assert len(_native_inputs(clients[0])) == 1
  assert clients[0].disconnected


@pytest.mark.asyncio
async def test_native_prompt_hook_refuses_work_after_card_or_stop(monkeypatch):
  clients = _install_fake_client(monkeypatch)
  await _run_turn("native-prompt-lifetime")
  hook = clients[0].options.hooks["UserPromptSubmit"][0].hooks[0]
  # The closed adapter cannot be revived by a queued CLI input.
  result = await hook({}, None, {})
  assert result["continue_"] is False


@pytest.mark.asyncio
async def test_queued_prompt_gate_fails_closed_and_tool_result_hooks_stay_permissive(monkeypatch):
  """A failing Stop/card gate refuses the prompt; a failing card-end hook must
  not turn the saved card's completed tool call into an error result."""
  clients = _install_fake_client(monkeypatch)
  await _run_turn("prompt-gate-fail-closed")
  hooks = clients[0].options.hooks
  assert [m.on_failure for m in hooks["UserPromptSubmit"]] == ["block"]
  for event in ("PostToolUse", "PreCompact", "Stop"):
    assert all(m.on_failure is None for m in hooks[event]), event


@pytest.mark.asyncio
@pytest.mark.parametrize("replayed", [False, True])
async def test_ambiguous_native_write_retains_uuid_until_receipt_or_terminal(monkeypatch, replayed):
  from app import chat_event_sink
  commits = []

  async def commit(_chat, rows, cids, **kwargs):
    commits.extend(cids)
    return {"stored_messages": rows}

  monkeypatch.setattr(chat_event_sink, "commit_steer_cut", commit)

  class _Client(_FakeClient):
    async def query(self, message):
      await super().query(message)
      if self.queries[-1][0]["type"] == "user":
        raise OSError("write failed after complete line reached CLI")

  client = _Client(None)
  handle = ActiveClaudeClient(client, chat_id="ambiguous-native-write")
  handle.mark_ready()
  assert await handle.steer("note", [{"role": "user", "cid": "ambiguous"}], ["ambiguous"])
  await _flush_native(handle)
  [native] = _native_inputs(client)
  if replayed:
    await handle.consume_steer(UserMessage(content="note", uuid=native["uuid"]), object())
  assert await handle.settle_response() is False
  assert commits == (["ambiguous"] if replayed else [])
  handle.close_admission()
  assert await handle.cancel_native_queue() is True
  assert len(_native_cancellations(client)) == 1
  assert await handle.cancel_native_queue() is False


@pytest.mark.asyncio
async def test_owner_card_cancels_unconsumed_native_queue_before_disconnect(monkeypatch):
  class _Client(_FakeClient):
    async def receive_response(self):
      handle = registry.get_handle("card-native-queue", RunnerKind.CLAUDE_SDK)
      assert await handle.steer("unconsumed", [{"role": "user", "cid": "card-queued"}], ["card-queued"])
      await _wait_native(self)
      assert handle.claim_owner_card_end()
      yield _success_result()

    async def disconnect(self):
      # The real SDK retires hooks and grace-drains stdin here. The CLI queue
      # must already have been cancelled, not merely forgotten by Möbius.
      assert len(_native_cancellations(self)) == 1
      await super().disconnect()

  clients = _install_fake_client(monkeypatch, _Client)
  result = await _run_turn("card-native-queue")
  assert result["error"] is None
  assert clients[0].disconnected
  assert clients[0].interrupts == 0  # one combined native cancel, no extra cut


@pytest.mark.asyncio
@pytest.mark.parametrize("withdrawal_fails", [False, True])
async def test_failed_native_withdrawal_reaps_before_sdk_eof_only_on_failure(monkeypatch, withdrawal_fails):
  trace = []
  monkeypatch.setattr(claude_sdk_runner, "_terminate_claude_processes",
    lambda pgid, marker: trace.append("reap") or True)

  class _Client(_FakeClient):
    async def query(self, message):
      await super().query(message)
      if _native_cancellations(self):
        trace.append("withdraw")
        if withdrawal_fails:
          raise OSError("transport cannot withdraw queued input")

    async def receive_response(self):
      handle = registry.get_handle("withdrawal-failure", RunnerKind.CLAUDE_SDK)
      handle.set_process_group_id(4321)
      assert await handle.steer("note", [{"role": "user", "cid": "unconsumed"}])
      await _wait_native(self)
      assert handle.claim_owner_card_end()
      yield _success_result()

    async def disconnect(self):
      trace.append("disconnect")
      await super().disconnect()

  clients = _install_fake_client(monkeypatch, _Client)
  await _run_turn("withdrawal-failure")
  assert clients[0].disconnected
  assert trace == (["withdraw", "reap", "disconnect"] if withdrawal_fails
                   else ["withdraw", "disconnect", "reap"])


def test_forwarded_claude_finals_use_sdk_envelope_identity_without_stream_indices():
  """Real hosted shape: each completed block has a UUID, but no stream start."""
  bus = _ChatBus()
  first = AssistantMessage(content=[TextBlock(text="First.")], model="synthetic",
    message_id="same-api-message", uuid="envelope-one")
  second = AssistantMessage(content=[TextBlock(text="Second.")], model="synthetic",
    message_id="same-api-message", uuid="envelope-two")
  for message in (first, second, first):
    dispatch_sdk_message(message, bus, None)
  finals = [e for e in bus.events if e["type"] == "text_final"]
  assert finals[0]["text_item_id"] == finals[2]["text_item_id"]
  assert finals[0]["text_item_id"] != finals[1]["text_item_id"]
  assert [b["content"] for b in _reduce(bus.events) if b["type"] == "text"] == ["First.", "Second."]


def test_replayed_envelope_does_not_consume_the_next_streamed_block_identity():
  bus = _ChatBus()
  dispatch_sdk_message(_stream_message_start("msg"), bus, None)
  for index in (0, 1):
    dispatch_sdk_message(_stream_text_block_start(index), bus, None)
  first = AssistantMessage(content=[TextBlock(text="First.")], model="synthetic",
    message_id="msg", uuid="envelope-one")
  second = AssistantMessage(content=[TextBlock(text="Second.")], model="synthetic",
    message_id="msg", uuid="envelope-two")
  for message in (first, first, second):
    dispatch_sdk_message(message, bus, None)
  assert [e["text_item_id"] for e in bus.events if e["type"] == "text_final"] == ["msg:0", "msg:0", "msg:1"]


def test_forwarded_multi_block_envelope_does_not_alias_its_text_blocks():
  bus = _ChatBus()
  message = AssistantMessage(content=[TextBlock(text="First."), TextBlock(text="Second.")],
    model="synthetic", message_id="msg", uuid="envelope")
  dispatch_sdk_message(message, bus, None)
  finals = [e for e in bus.events if e["type"] == "text_final"]
  assert finals[0]["text_item_id"] != finals[1]["text_item_id"]


def test_sdk_envelope_id_alone_never_manufactures_missing_message_authority():
  bus = _ChatBus()
  dispatch_sdk_message(AssistantMessage(content=[TextBlock(text="Text.")],
    model="synthetic", uuid="envelope"), bus, None)
  assert all("text_item_id" not in e for e in bus.events if e["type"] == "text_final")


def test_claude_final_identity_cache_is_bounded_without_remembering_payloads():
  bus = _ChatBus()
  for n in range(1030):
    dispatch_sdk_message(AssistantMessage(content=[TextBlock(text="not retained in identity cache")],
      model="synthetic", message_id="msg", uuid=f"envelope-{n}"), bus, None)
  assert len(bus._claude_final_text_items) == 1024
  assert "not retained" not in str(bus._claude_final_text_items)


@pytest.mark.asyncio
async def test_cancel_during_turn_teardown_still_disconnects_and_unregisters(monkeypatch):
  """Cancellations landing in a teardown await skip none of the steps after it."""
  from app.runner_registry import RunnerKind, registry as runners

  capture_started, finish_capture = asyncio.Event(), asyncio.Event()

  async def final_files(*args, **kwargs):
    capture_started.set()
    await finish_capture.wait()

  monkeypatch.setattr(claude_sdk_runner.generated_files, "publish_inbox_files", final_files)

  class _Client(_FakeClient):
    async def receive_response(self):
      yield _success_result()

  clients = _install_fake_client(monkeypatch, _Client)
  task = asyncio.create_task(_run_turn("teardown-cancel-chat"))
  await asyncio.wait_for(capture_started.wait(), timeout=2)
  task.cancel("stop one")
  await asyncio.sleep(0)
  task.cancel("stop two")
  await asyncio.sleep(0)
  assert not task.done() and not clients[0].disconnected
  finish_capture.set()
  with pytest.raises(asyncio.CancelledError, match="^stop one$"):
    await asyncio.wait_for(task, timeout=2)
  assert clients[0].disconnected
  assert runners.get_handle("teardown-cancel-chat", RunnerKind.CLAUDE_SDK) is None



async def _fire_stop_hook(options, **overrides) -> dict:
  hook_input = {"hook_event_name": "Stop", "stop_hook_active": False}
  hook_input.update(overrides)
  return await options.hooks["Stop"][0].hooks[0](hook_input, None, {})


@pytest.mark.asyncio
async def test_answer_check_returns_the_turn_once_when_the_answer_is_hidden(monkeypatch):
  decisions: list[dict] = []
  bus = _ChatBus()
  bus.assistant_blocks = list(_ANSWER_ONLY_IN_THINKING)

  class _Client(_FakeClient):
    async def receive_response(self):
      decisions.append(await _fire_stop_hook(self.options))
      # The agent's continuation ends with long reasoning and nothing more to
      # say, as the reminder allows: that Stop, and any later one, passes.
      bus.assistant_blocks.append({
        "type": "thinking", "content": "The reply already covers it. " * 40,
      })
      decisions.append(await _fire_stop_hook(self.options, stop_hook_active=True))
      decisions.append(await _fire_stop_hook(self.options))
      yield _success_result()

  _install_fake_client(monkeypatch, _Client)
  result = await _run_turn("answer-check-chat", bc=bus)

  assert result["error"] is None
  assert decisions[0]["decision"] == "block"
  assert decisions[0]["reason"].startswith("Möbius end-of-turn check.")
  assert "brief explanation of the conclusion" in decisions[0]["reason"]
  assert decisions[1:] == [{"continue_": True}, {"continue_": True}]


@pytest.mark.asyncio
async def test_answer_check_at_the_end_catches_an_answer_swallowed_again_after_its_reminder(monkeypatch):
  from app.answer_check import MAX_REMINDERS

  decisions: list[dict] = []
  bus = _ChatBus()
  bus.assistant_blocks = list(_ANSWER_ONLY_IN_THINKING)

  class _Client(_FakeClient):
    async def receive_response(self):
      decisions.append(await _fire_stop_hook(self.options))
      # Each continuation does more work and again writes its answer only as
      # thinking; the CLI marks those Stops as continuing from this hook.
      for _ in range(MAX_REMINDERS):
        bus.assistant_blocks.append({"type": "tool", "tool": "Bash", "status": "done"})
        bus.assistant_blocks.append(_answer_as_second_thinking_part(
          f"Step {len(bus.assistant_blocks)}: the preview build memory limit is "
          "still too low, so the deploy cannot be retried yet.",
        ))
        decisions.append(await _fire_stop_hook(self.options, stop_hook_active=True))
      yield _success_result()

  _install_fake_client(monkeypatch, _Client)
  result = await _run_turn("answer-check-stop-rearm-chat", bc=bus)

  assert result["error"] is None
  # Each new swallowed answer is caught until the per-turn cap ends the turn.
  assert [d.get("decision") for d in decisions] == [
    *["block"] * MAX_REMINDERS, None,
  ]
  assert decisions[-1] == {"continue_": True}
  assert all("preview build memory limit" not in d.get("reason", "") for d in decisions)


@pytest.mark.asyncio
async def test_answer_check_never_reopens_a_turn_a_saved_card_ended(monkeypatch):
  decisions: list[dict] = []
  bus = _CardBus()
  bus.assistant_blocks = list(_ANSWER_ONLY_IN_THINKING)

  class _Client(_FakeClient):
    async def receive_response(self):
      await _fire_card_end_hook(self.options)
      decisions.append(await _fire_stop_hook(self.options))
      yield _tool_boundary_interrupt_result()

  _install_fake_client(monkeypatch, _Client)
  await _run_turn("answer-check-card-chat", bc=bus)

  assert decisions == [{"continue_": True}]


async def _fire_pre_card_hook(options, **overrides) -> dict:
  hook_input = {
    "hook_event_name": "PreToolUse",
    # request_key is the one owner card still saved mid-turn; owner_input
    # requests are shown at the turn's natural end, behind the Stop check.
    "tool_name": "mcp__mobius_control__request_key",
    "tool_input": {
      "key": "openweather",
      "reason": "Weather.",
      "message": "The new layout is in place; pick a direction below.",
    },
    "tool_use_id": "toolu_q",
  }
  hook_input.update(overrides)
  return await options.hooks["PreToolUse"][0].hooks[0](hook_input, "toolu_q", {})


@pytest.mark.asyncio
async def test_answer_check_declines_one_key_card_save_when_an_image_is_unshown(monkeypatch):
  chat_id = "answer-check-before-card-chat"
  decisions: list[dict] = []
  bus = _ChatBus()
  bus.assistant_blocks = _viewed_before_after(chat_id)
  card = {}

  class _Client(_FakeClient):
    async def receive_response(self):
      # A delegated child's card passes untouched.
      decisions.append(await _fire_pre_card_hook(self.options, agent_id="child-1", **card))
      decisions.append(await _fire_pre_card_hook(self.options, **card))
      # The agent's repaired card (an unchanged one when it judges the image
      # was only its own check), and the turn's end, are not stopped again.
      decisions.append(await _fire_pre_card_hook(self.options))
      decisions.append(await _fire_stop_hook(self.options))
      yield _success_result()

  _install_fake_client(monkeypatch, _Client)
  result = await _run_turn(chat_id, bc=bus)

  assert result["error"] is None
  assert decisions[0] == {"continue_": True}
  denied = decisions[1]["hookSpecificOutput"]
  assert denied["hookEventName"] == "PreToolUse"
  assert denied["permissionDecision"] == "deny"
  reason = denied["permissionDecisionReason"]
  assert "before-after.png" in reason
  assert "This card has no message" not in reason
  assert decisions[2:] == [{"continue_": True}, {"continue_": True}]


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["image", "link"])
async def test_owner_input_open_requests_leave_unshown_content_for_stop(monkeypatch, missing):
  """owner_input never saves a mid-turn card; Stop checks the final reply."""
  chat_id = "answer-check-owner-input-unshown-chat"
  bus = _ChatBus()
  bus.assistant_blocks = (
    _viewed_before_after(chat_id) if missing == "image"
    else _link_only_in_tool_output("Pay on the test checkout page linked above.")
  )
  decisions = []

  class _Client(_FakeClient):
    async def receive_response(self):
      pre_card = self.options.hooks["PreToolUse"][0]
      assert "mcp__mobius_control__owner_input" not in pre_card.matcher.split("|")
      decisions.append(await _fire_stop_hook(self.options))
      yield _success_result()

  _install_fake_client(monkeypatch, _Client)
  await _run_turn(chat_id, bc=bus)
  assert decisions[0]["decision"] == "block"
  assert ("before-after.png" if missing == "image" else "link") in decisions[0]["reason"]


@pytest.mark.asyncio
async def test_answer_check_before_a_key_request_is_registered_only_for_its_tool(monkeypatch):
  clients = _install_fake_client(monkeypatch)
  await _run_turn("answer-check-matcher-chat", bc=_ChatBus())

  matcher, platform_write, movable = clients[0].options.hooks["PreToolUse"]
  assert [hook.__name__ for hook in matcher.hooks] == ["visible_answer_before_card_hook"]
  # The CLI reads a matcher of only letters, digits, `_` and `|` as a list of
  # exact tool names, so no other tool call pays this check's round trip
  # (proved against the bundled CLI in test_claude_subagent_hook_stop_e2e).
  # Commands and app tools pay one small one, so a message never stops them.
  assert movable.matcher == "^(Bash|mcp__.+)$"
  assert [hook.__name__ for hook in movable.hooks] == ["message_before_tool_hook"]
  assert re.fullmatch(r"[a-zA-Z0-9_|]+", matcher.matcher)
  assert set(matcher.matcher.split("|")) == {
    "mcp__mobius_control__request_key",
    "mcp__mobius_control__request_deletion_confirmation",
  }
  # The other one is the edit-mode guard, for the file tools that write a
  # path (test_platform_edit_mode).
  assert [hook.__name__ for hook in platform_write.hooks] == ["before_platform_write"]
  assert re.fullmatch(r"[a-zA-Z0-9_|]+", platform_write.matcher)
  assert set(platform_write.matcher.split("|")) == {"Write", "Edit", "MultiEdit", "NotebookEdit"}


async def _call_key_request(options, **tool_input) -> dict:
  """A `request_key` call through the PreToolUse hooks the CLI would run.

  The CLI runs a hook only when its matcher lists the tool by exact name.
  """
  tool_name = "mcp__mobius_control__request_key"
  hook_input = {
    "hook_event_name": "PreToolUse", "tool_name": tool_name,
    "tool_input": {"key": "weather", "reason": "Fetch the forecast.", **tool_input},
    "tool_use_id": "toolu_k",
  }
  for matcher in options.hooks["PreToolUse"]:
    if tool_name in matcher.matcher.split("|"):
      for hook in matcher.hooks:
        output = await hook(hook_input, "toolu_k", {})
        if "hookSpecificOutput" in output:
          return output
  return {"continue_": True}


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["image", "link"])
async def test_a_key_request_is_held_while_its_reply_points_to_something_unshown(monkeypatch, missing):
  chat_id = "answer-check-key-card-chat"
  decisions: list[dict] = []
  bus = _ChatBus()
  if missing == "image":
    bus.assistant_blocks = _viewed_before_after(chat_id)
    shown = f"![Before and after](/api/chats/{chat_id}/media/before-after.png)"
  else:
    bus.assistant_blocks = _link_only_in_tool_output("Pay on the page linked above.")
    shown = f"[Open checkout]({_CHECKOUT})"

  class _Client(_FakeClient):
    async def receive_response(self):
      decisions.append(await _call_key_request(self.options))
      # The agent shows it in visible text and asks again unchanged.
      bus.assistant_blocks.append({"type": "text", "content": shown})
      decisions.append(await _call_key_request(self.options))
      yield _success_result()

  _install_fake_client(monkeypatch, _Client)
  await _run_turn(chat_id, bc=bus)
  output = decisions[0]["hookSpecificOutput"]
  assert output["permissionDecision"] == "deny"
  reason = output["permissionDecisionReason"]
  assert ("before-after.png" if missing == "image" else "link but shows none") in reason
  # No message is asked for: a key request that answers at once drops it, so
  # the repair goes into visible text, which the owner sees either way.
  assert "This card has no message" not in reason
  assert "card's message" not in reason
  # It may never save a card, so it is told about the request, not a card.
  assert "The card was NOT saved" not in reason
  assert "The request was NOT made" in reason
  assert "make the same key request again with the same arguments" in reason
  assert decisions[1] == {"continue_": True}


async def _key_request_returns(options, response: dict) -> None:
  """The PostToolUse hooks the CLI runs when a `request_key` call returns."""
  tool_name = "mcp__mobius_control__request_key"
  hook_input = {
    "hook_event_name": "PostToolUse", "tool_name": tool_name,
    "tool_input": {"key": "weather", "reason": "Fetch the forecast."},
    "tool_response": [{"type": "text", "text": json.dumps(response)}],
    "tool_use_id": "toolu_k",
  }
  for matcher in options.hooks["PostToolUse"]:
    if matcher.matcher is None or tool_name in matcher.matcher.split("|"):
      for hook in matcher.hooks:
        await hook(hook_input, "toolu_k", {})


@pytest.mark.asyncio
async def test_a_held_key_request_answered_at_once_leaves_the_end_of_turn_check_its_image(monkeypatch):
  # Held for an unshown image, the key request is made again unchanged and
  # answers at once without a card, so the turn goes on. The hold must not
  # count as having reviewed that image: the turn still ends without showing
  # it, and the end-of-turn check says so, as it would with no key request.
  chat_id = "answer-check-key-answered-at-once-chat"
  decisions: list[dict] = []
  bus = _ChatBus()
  bus.assistant_blocks = _viewed_before_after(chat_id)

  class _Client(_FakeClient):
    async def receive_response(self):
      decisions.append(await _call_key_request(self.options))
      decisions.append(await _call_key_request(self.options))
      await _key_request_returns(self.options, {
        "state": "answered_without_card", "answer": "granted",
      })
      bus.assistant_blocks.append({"type": "text", "content": "Here is the before and after."})
      decisions.append(await _fire_stop_hook(
        self.options, last_assistant_message="Here is the before and after.",
      ))
      yield _success_result()

  _install_fake_client(monkeypatch, _Client)
  await _run_turn(chat_id, bc=bus)
  assert decisions[0]["hookSpecificOutput"]["permissionDecision"] == "deny"
  assert decisions[1] == {"continue_": True}
  assert decisions[2]["decision"] == "block"
  assert "before-after.png" in decisions[2]["reason"]


_REMOVAL_TOOL = "mcp__mobius_control__request_deletion_confirmation"


@pytest.mark.asyncio
async def test_a_removal_card_is_held_until_the_reply_says_what_its_reasoning_drafted(monkeypatch):
  # Saving the removal card ends the turn and the card carries no message, so
  # the end-of-turn rules run before it: a closing answer left in thinking is
  # pointed out, and the card goes through once the reply says it.
  decisions: list[dict] = []
  bus = _ChatBus()
  bus.assistant_blocks = _closing_draft_in_thinking()

  class _Client(_FakeClient):
    async def receive_response(self):
      decisions.append(await _fire_pre_card_hook(self.options, tool_name=_REMOVAL_TOOL, tool_input={}))
      bus.assistant_blocks.append({"type": "text", "content": _DRAFT})
      decisions.append(await _fire_pre_card_hook(self.options, tool_name=_REMOVAL_TOOL, tool_input={}))
      yield _success_result()

  _install_fake_client(monkeypatch, _Client)
  await _run_turn("answer-check-removal-card-chat", bc=bus)
  output = decisions[0]["hookSpecificOutput"]
  assert output["permissionDecision"] == "deny"
  reason = output["permissionDecisionReason"]
  assert reason.startswith("Möbius check before your removal card is saved. The card was NOT saved.")
  assert "visible reply may not yet answer" in reason
  assert "call request_deletion_confirmation again" in reason
  assert decisions[1] == {"continue_": True}


@pytest.mark.asyncio
async def test_a_refused_removal_card_leaves_the_end_of_turn_check_its_image(monkeypatch):
  # Held for an unshown image, the removal card is asked again unchanged and
  # refused (nothing waits for the owner's OK), so the turn goes on. The hold
  # must not count as having reviewed that image. The CLI reports the refusal
  # (an MCP error result) only through PostToolUseFailure, as the bundled-CLI
  # probe in test_claude_subagent_hook_stop_e2e shows.
  chat_id = "answer-check-removal-refused-chat"
  decisions: list[dict] = []
  bus = _ChatBus()
  bus.assistant_blocks = _viewed_before_after(chat_id)
  refusal = {
    "hook_event_name": "PostToolUseFailure", "tool_name": _REMOVAL_TOOL, "tool_input": {},
    "error": "No removals are waiting for the owner's OK.", "tool_use_id": "toolu_r",
  }

  class _Client(_FakeClient):
    async def receive_response(self):
      decisions.append(await _fire_pre_card_hook(self.options, tool_name=_REMOVAL_TOOL, tool_input={}))
      decisions.append(await _fire_pre_card_hook(self.options, tool_name=_REMOVAL_TOOL, tool_input={}))
      (failure,) = self.options.hooks["PostToolUseFailure"]
      assert set(failure.matcher.split("|")) == {
        "mcp__mobius_control__request_key", _REMOVAL_TOOL,
      }
      for hook in failure.hooks:
        assert await hook(refusal, "toolu_r", {}) == {"continue_": True}
      bus.assistant_blocks.append({"type": "text", "content": "Here is the before and after."})
      decisions.append(await _fire_stop_hook(
        self.options, last_assistant_message="Here is the before and after.",
      ))
      yield _success_result()

  _install_fake_client(monkeypatch, _Client)
  await _run_turn(chat_id, bc=bus)
  assert decisions[0]["hookSpecificOutput"]["permissionDecision"] == "deny"
  assert decisions[1] == {"continue_": True}
  assert decisions[2]["decision"] == "block"
  assert "before-after.png" in decisions[2]["reason"]


@pytest.mark.asyncio
@pytest.mark.parametrize("message", ["missing", None, "", "   "])
async def test_a_key_request_without_a_message_goes_through_when_nothing_is_unshown(monkeypatch, message):
  # A key the agent may already use answers at once with no card, and the
  # turn continues; nothing here may hold that call for a closing message.
  chat_id = "answer-check-key-no-message-chat"
  decisions: list[dict] = []
  bus = _ChatBus()
  bus.assistant_blocks = [
    {"type": "thinking", "content": "The forecast needs the weather key. " * 30},
    {"type": "text", "content": "Checking the forecast."},
  ]
  tool_input = {} if message == "missing" else {"message": message}

  class _Client(_FakeClient):
    async def receive_response(self):
      decisions.append(await _call_key_request(self.options, **tool_input))
      yield _success_result()

  _install_fake_client(monkeypatch, _Client)
  await _run_turn(chat_id, bc=bus)
  assert decisions == [{"continue_": True}]


@pytest.mark.asyncio
async def test_answer_check_lets_a_card_through_when_the_reply_is_complete(monkeypatch):
  decisions: list[dict] = []
  bus = _ChatBus()
  bus.assistant_blocks = [
    {"type": "thinking", "content": "Two options to offer."},
    {"type": "text", "content": "Two ways to go; pick one below."},
  ]

  class _Client(_FakeClient):
    async def receive_response(self):
      decisions.append(await _fire_pre_card_hook(self.options))
      yield _success_result()

  _install_fake_client(monkeypatch, _Client)
  await _run_turn("answer-check-card-ok-chat", bc=bus)

  assert decisions == [{"continue_": True}]


@pytest.mark.asyncio
@pytest.mark.parametrize("blocks,message", [
  (_closing_draft_in_thinking(), _DRAFT),
  (_ANSWER_ONLY_IN_THINKING, "The deploy failed because the build ran out of memory. " * 10),
], ids=["closing-draft", "long-reasoning"])
async def test_a_key_request_with_a_message_passes_whatever_the_reasoning(monkeypatch, blocks, message):
  decisions: list[dict] = []
  bus = _ChatBus()
  bus.assistant_blocks = list(blocks)

  class _Client(_FakeClient):
    async def receive_response(self):
      decisions.append(await _fire_pre_card_hook(
        self.options, tool_name="mcp__mobius_control__request_key",
        tool_input={"message": message},
      ))
      # Merely considering a card must not publish its text or alter the stream.
      assert bus.assistant_blocks == blocks
      yield _success_result()

  _install_fake_client(monkeypatch, _Client)
  await _run_turn("answer-check-card-message-chat", bc=bus)
  assert decisions == [{"continue_": True}]


@pytest.mark.asyncio
async def test_owner_input_without_a_visible_reply_is_caught_at_stop(monkeypatch):
  """Owner-input cards publish at natural turn end, behind the Stop check."""
  decisions = []
  bus = _ChatBus()
  bus.assistant_blocks = _closing_draft_in_thinking()

  class _Client(_FakeClient):
    async def receive_response(self):
      decisions.append(await _fire_stop_hook(self.options))
      yield _success_result()

  _install_fake_client(monkeypatch, _Client)
  await _run_turn("answer-check-owner-input-stop-chat", bc=bus)
  assert decisions[0]["decision"] == "block"
  assert "visible reply" in decisions[0]["reason"]


@pytest.mark.asyncio
async def test_an_unsaved_card_message_does_not_count_as_a_delivered_reply(monkeypatch):
  decisions: list[dict] = []
  bus = _ChatBus()
  bus.assistant_blocks = _closing_draft_in_thinking()

  class _Client(_FakeClient):
    async def receive_response(self):
      decisions.append(await _fire_pre_card_hook(self.options, tool_input={"message": _DRAFT}))
      # The card could fail its own validation. Its proposed text must not
      # suppress the end-of-turn check if it was never actually published.
      decisions.append(await _fire_stop_hook(self.options))
      yield _success_result()

  _install_fake_client(monkeypatch, _Client)
  await _run_turn("answer-check-unsaved-card-message-chat", bc=bus)
  assert decisions[0] == {"continue_": True}
  assert decisions[1]["decision"] == "block"


@pytest.mark.asyncio
async def test_owner_input_secret_card_keeps_stop_reply_text_guidance(monkeypatch):
  # A sealed owner_input entry is published at natural turn end, not by a
  # request_secret tool; its unshown image is checked at Stop.
  chat_id = "answer-check-secret-card-chat"
  decisions = []
  bus = _ChatBus()
  bus.assistant_blocks = _viewed_before_after(chat_id)

  class _Client(_FakeClient):
    async def receive_response(self):
      decisions.append(await _fire_stop_hook(self.options))
      yield _success_result()

  _install_fake_client(monkeypatch, _Client)
  await _run_turn(chat_id, bc=bus)
  assert decisions[0]["decision"] == "block"
  assert "before-after.png" in decisions[0]["reason"]
  assert "card's message" not in decisions[0]["reason"]


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["image", "link"])
@pytest.mark.parametrize("included", [False, True])
async def test_key_request_message_participates_in_image_and_link_checks(monkeypatch, missing, included):
  chat_id = "answer-check-card-media-chat"
  decisions: list[dict] = []
  bus = _ChatBus()
  if missing == "image":
    bus.assistant_blocks = _viewed_before_after(chat_id)
    reference = f"![Before and after](/api/chats/{chat_id}/media/before-after.png)"
  else:
    bus.assistant_blocks = _link_only_in_tool_output("Here is the link below:")
    reference = f"[Open checkout]({_CHECKOUT})"
  message = "Here is the result." + ("\n" + reference if included else "")

  class _Client(_FakeClient):
    async def receive_response(self):
      decisions.append(await _fire_pre_card_hook(self.options, tool_input={"message": message}))
      yield _success_result()

  _install_fake_client(monkeypatch, _Client)
  await _run_turn(chat_id, bc=bus)
  if included:
    assert decisions == [{"continue_": True}]
  else:
    output = decisions[0]["hookSpecificOutput"]
    assert output["permissionDecision"] == "deny"
    assert ("before-after.png" if missing == "image" else "link but shows none") in output["permissionDecisionReason"]
    assert "visible reply" in output["permissionDecisionReason"]
    assert "same key request again" in output["permissionDecisionReason"]


@pytest.mark.asyncio
async def test_answer_check_catches_a_new_unshown_image_after_its_reminder(monkeypatch):
  from app.answer_check import MAX_REMINDERS

  chat_id = "answer-check-rearm-chat"
  decisions: list[dict] = []
  bus = _ChatBus()
  bus.assistant_blocks = _viewed_before_after(chat_id)

  def view_another() -> None:
    bus.assistant_blocks.append({
      "type": "tool", "tool": "mcp__mobius_control__screenshot", "status": "done",
      "saved_image": f"shot-{len(bus.assistant_blocks)}.png",
    })

  class _Client(_FakeClient):
    async def receive_response(self):
      decisions.append(await _fire_pre_card_hook(self.options))
      # An unchanged retry is the agent judging its reply complete: it passes.
      decisions.append(await _fire_pre_card_hook(self.options))
      for _ in range(MAX_REMINDERS):
        view_another()
        decisions.append(await _fire_pre_card_hook(self.options))
      yield _success_result()

  _install_fake_client(monkeypatch, _Client)
  result = await _run_turn(chat_id, bc=bus)

  assert result["error"] is None
  denied = ["hookSpecificOutput" in d for d in decisions]
  # First miss caught, unchanged retry passes, each later new image caught
  # until the per-turn cap, after which the card goes through.
  assert denied == [
    True, False, *[True] * (MAX_REMINDERS - 1), False,
  ]


@pytest.mark.asyncio
async def test_answer_check_accepts_an_unchanged_card_after_a_long_thought(monkeypatch):
  # The image reminder allows "leave it out": a verification screenshot, the
  # card declined for it, the agent reasons at length that the picture was
  # only its own check and retries the same call. That retry is its decision.
  chat_id = "answer-check-leave-it-out-chat"
  decisions: list[dict] = []
  bus = _ChatBus()
  bus.assistant_blocks = [
    {"type": "text", "content": "Checking the layout once more."},
    {"type": "tool", "tool": "mcp__mobius_control__screenshot",
     "status": "done", "saved_image": "check-1.png"},
  ]

  class _Client(_FakeClient):
    async def receive_response(self):
      decisions.append(await _fire_pre_card_hook(self.options))
      bus.assistant_blocks.append({
        "type": "thinking",
        "content": "The screenshot was only my own verification that the layout "
        "renders; the owner does not need it, and the card's message already "
        "says what changed and what they decide. " * 2,
      })
      decisions.append(await _fire_pre_card_hook(self.options))
      yield _success_result()

  _install_fake_client(monkeypatch, _Client)
  await _run_turn(chat_id, bc=bus)
  assert "check-1.png" in decisions[0]["hookSpecificOutput"]["permissionDecisionReason"]
  assert decisions[1] == {"continue_": True}


async def _fire_after_step_hook(options, **overrides) -> dict:
  hook_input = {"hook_event_name": "PostToolUse", "tool_name": "Bash",
                "tool_input": {}, "tool_response": "ok", "tool_use_id": "toolu_b"}
  hook_input.update(overrides)
  hook = _post_tool_use_hook(options)
  return await hook(hook_input, "toolu_b", {})


def _second_thinking_part_before_a_step() -> list[dict]:
  return [
    {"type": "text", "content": "Checking the preview build."},
    _answer_as_second_thinking_part(),
    {"type": "tool", "tool": "Bash", "status": "done"},
  ]


@pytest.mark.asyncio
async def test_answer_check_after_a_step_notes_once_without_blocking_the_step(monkeypatch):
  decisions: list[dict] = []
  bus = _ChatBus()
  bus.assistant_blocks = _second_thinking_part_before_a_step()
  after_step = _fire_after_step_hook

  class _Client(_FakeClient):
    async def receive_response(self):
      # A delegated child's step and a card tool are not this check's to note.
      decisions.append(await after_step(self.options, agent_id="child-1"))
      decisions.append(await after_step(
        self.options, tool_name="mcp__mobius_control__request_key",
      ))
      decisions.append(await after_step(self.options))
      # The next step with nothing new since is not noted again.
      decisions.append(await after_step(self.options))
      yield _success_result()

  _install_fake_client(monkeypatch, _Client)
  result = await _run_turn("answer-check-after-step-chat", bc=bus)

  assert result["error"] is None
  assert decisions[:2] == [{"continue_": True}, {"continue_": True}]
  noted = decisions[2]
  assert noted["continue_"] is True
  assert noted["hookSpecificOutput"]["hookEventName"] == "PostToolUse"
  assert noted["hookSpecificOutput"]["additionalContext"].startswith("Möbius check after this step.")
  assert "permissionDecision" not in noted["hookSpecificOutput"]
  assert decisions[3] == {"continue_": True}


@pytest.mark.asyncio
@pytest.mark.parametrize("first", ["after_step", "end_of_turn"])
async def test_answer_check_points_out_one_swallowed_draft_once(monkeypatch, first):
  # The after-step note and the end-of-turn check share what they already
  # spoke about, so a draft the agent chose to leave unsaid is not raised twice.
  decisions: list[dict] = []
  bus = _ChatBus()
  bus.assistant_blocks = _second_thinking_part_before_a_step()

  class _Client(_FakeClient):
    async def receive_response(self):
      if first == "after_step":
        decisions.append(await _fire_after_step_hook(self.options))
        decisions.append(await _fire_stop_hook(self.options))
      else:
        decisions.append(await _fire_stop_hook(self.options))
        bus.assistant_blocks.append({"type": "tool", "tool": "Bash", "status": "done"})
        decisions.append(await _fire_after_step_hook(self.options))
      yield _success_result()

  _install_fake_client(monkeypatch, _Client)
  result = await _run_turn("answer-check-one-draft-once-chat", bc=bus)

  assert result["error"] is None
  spoke = decisions[0].get("decision") == "block" or "hookSpecificOutput" in decisions[0]
  assert spoke
  assert decisions[1] == {"continue_": True}


@pytest.mark.asyncio
async def test_stop_while_claude_turn_prepares_never_sends_the_prompt(monkeypatch):
  """Stop before registration found no handle; the stale turn must not run unseen."""
  from app import providers

  gate = asyncio.Event()
  entered = asyncio.Event()

  async def slow_effort_lookup(_data_dir, _model, *, provider_id):
    entered.set()
    await gate.wait()
    return True

  monkeypatch.setattr(providers, "model_supports_effort", slow_effort_lookup)
  clients = _install_fake_client(monkeypatch)
  chat_id = "stop-during-claude-startup"
  run_gen = registry.bump_generation(chat_id)
  registry.mark_starting(chat_id)
  try:
    task = asyncio.create_task(claude_sdk_runner.run_claude_sdk_turn(
      user_message="hello", session_id=None, base_env={}, cwd="/tmp",
      chat_id=chat_id, skill_text="system", bc=_ChatBus(),
      agent_settings={"model": "claude-opus-4-8"}, run_generation=run_gen,
    ))
    await entered.wait()
    # What Stop does to the runner registry while no handle is registered yet:
    # supersede the run's generation and find nothing to interrupt.
    assert registry.get_handles(chat_id) == []
    registry.bump_generation(chat_id)
    gate.set()
    result = await task

    assert result["prompt_sent"] is False
    assert "provider_responded" not in result
    assert registry.get_handle(chat_id, RunnerKind.CLAUDE_SDK) is None
    assert all(not client.queries for client in clients)
  finally:
    registry.discard_starting(chat_id)
    registry.forget(chat_id)


@pytest.mark.asyncio
async def test_stop_while_claude_connects_ends_the_turn_before_its_prompt(monkeypatch):
  connecting = asyncio.Event()
  release = asyncio.Event()

  class _SlowConnect(_FakeClient):
    async def connect(self):
      connecting.set()
      await release.wait()

  clients = _install_fake_client(monkeypatch, _SlowConnect)
  chat_id = "stop-during-claude-connect"
  run_gen = registry.bump_generation(chat_id)
  try:
    task = asyncio.create_task(claude_sdk_runner.run_claude_sdk_turn(
      user_message="hello", session_id=None, base_env={}, cwd="/tmp",
      chat_id=chat_id, skill_text="system", bc=_ChatBus(), run_generation=run_gen,
    ))
    await connecting.wait()
    assert registry.get_handle(chat_id, RunnerKind.CLAUDE_SDK) is not None
    registry.bump_generation(chat_id)
    release.set()
    result = await task

    assert result["prompt_sent"] is False
    assert "provider_responded" not in result
    assert clients[0].queries == []
    assert clients[0].disconnected is True
    assert registry.get_handle(chat_id, RunnerKind.CLAUDE_SDK) is None
  finally:
    registry.forget(chat_id)


@pytest.mark.asyncio
async def test_stop_that_finds_the_handle_while_connecting_ends_the_turn_cleanly(monkeypatch):
  """Stop reaching the handle mid-connect must not need the hard-kill path."""
  connecting = asyncio.Event()
  release = asyncio.Event()

  class _SdkLikeConnect(_FakeClient):
    connected = False

    async def connect(self):
      connecting.set()
      await release.wait()
      self.connected = True

    async def interrupt(self):
      if not self.connected:
        # What the real SDK raises before connect() returns.
        raise RuntimeError("Not connected. Call connect() first.")
      await super().interrupt()

  clients = _install_fake_client(monkeypatch, _SdkLikeConnect)
  chat_id = "stop-handle-during-claude-connect"
  run_gen = registry.bump_generation(chat_id)
  try:
    task = asyncio.create_task(claude_sdk_runner.run_claude_sdk_turn(
      user_message="hello", session_id=None, base_env={}, cwd="/tmp",
      chat_id=chat_id, skill_text="system", bc=_ChatBus(), run_generation=run_gen,
    ))
    await connecting.wait()
    handle = registry.get_handle(chat_id, RunnerKind.CLAUDE_SDK)
    registry.bump_generation(chat_id)
    stop = asyncio.create_task(handle.stop())
    await asyncio.sleep(0)
    release.set()

    assert await stop is True
    result = await task
    assert result["prompt_sent"] is False
    assert "provider_responded" not in result
    assert clients[0].queries == []
    assert clients[0].disconnected is True
  finally:
    registry.forget(chat_id)


def test_registry_refuses_a_runner_whose_run_was_superseded():
  class _Handle:
    chat_id = "superseded-registration"
    kind = RunnerKind.CLAUDE_SDK

  run_gen = registry.bump_generation(_Handle.chat_id)
  try:
    registry.bump_generation(_Handle.chat_id)
    assert registry.register(_Handle(), run_generation=run_gen) is False
    assert registry.get_handle(_Handle.chat_id, RunnerKind.CLAUDE_SDK) is None
    assert registry.register(_Handle(), run_generation=run_gen + 1) is True
  finally:
    registry.unregister(_Handle.chat_id, RunnerKind.CLAUDE_SDK)
    registry.forget(_Handle.chat_id)


@pytest.mark.asyncio
async def test_wedged_claude_turn_is_reported_not_stopped():
  """stop(timeout) is the only drain budget; a wedged turn reports False."""
  handle = claude_sdk_runner.ActiveClaudeClient(_FakeClient(None), chat_id="wedged-turn")
  assert await handle.stop(timeout=0.2) is False


# ---------------------------------------------------------------------------
# Releasing a finished turn's process. The reply is complete at Claude's
# result, so the turn returns (and chat.py saves it and publishes `done`)
# while the CLI exits; only readers of that session transcript wait for it.
# ---------------------------------------------------------------------------

class _SlowExitClient(_FakeClient):
  """A CLI whose exit (session flush, SDK wait) takes until `exit_now`."""

  exit_now: asyncio.Event
  order: list

  async def disconnect(self):
    await self.exit_now.wait()
    self.order.append("process exited")
    self.disconnected = True


def _install_slow_exit(monkeypatch, order: list) -> tuple[list, asyncio.Event]:
  exit_now = asyncio.Event()
  client_cls = type("_Client", (_SlowExitClient,), {"exit_now": exit_now, "order": order})
  return _install_fake_client(monkeypatch, client_cls), exit_now


@pytest.mark.asyncio
async def test_finished_turn_returns_before_its_process_exits(monkeypatch):
  order: list[str] = []
  clients, exit_now = _install_slow_exit(monkeypatch, order)
  cleanup: list[str] = []

  async def cache_advice(provider):
    cleanup.append(provider)

  from app import file_cache
  monkeypatch.setattr(file_cache, "reclaim_provider_cache", cache_advice)
  result = await asyncio.wait_for(run_claude_sdk_turn(
    user_message="hello", session_id=None, base_env={}, cwd="/tmp",
    chat_id="slow-exit-chat", skill_text="system", bc=_ChatBus(),
  ), timeout=2)
  order.append("turn returned")

  assert result["error"] is None and result["session_id"] == "sess-1"
  assert not clients[0].disconnected and cleanup == []
  # Stop and steering no longer reach the finished turn.
  assert registry.get_handle("slow-exit-chat", RunnerKind.CLAUDE_SDK) is None

  same_chat = asyncio.create_task(
    claude_sdk_runner.await_claude_release(chat_id="slow-exit-chat"),
  )
  # Another chat's turn never waits for this process.
  await asyncio.wait_for(claude_sdk_runner.await_claude_release(
    chat_id="another-chat", session_ids=("another-session",),
  ), timeout=1)
  # A branch reading this session from a worker thread waits like the chat.
  assert not await asyncio.to_thread(
    claude_sdk_runner.wait_for_session_release_blocking, "sess-1", 0.01,
  )
  await asyncio.sleep(0)
  assert not same_chat.done()

  exit_now.set()
  await asyncio.wait_for(same_chat, timeout=2)
  assert order == ["turn returned", "process exited"]
  assert clients[0].disconnected and cleanup == ["claude"]
  assert await asyncio.to_thread(
    claude_sdk_runner.wait_for_session_release_blocking, "sess-1", 1,
  )


@pytest.mark.asyncio
async def test_stopped_turn_still_returns_only_after_its_process_exits(monkeypatch):
  """Stop waits for the process to be gone, so its release stays in the turn."""
  order: list[str] = []
  exit_now = asyncio.Event()
  stops: list[asyncio.Task] = []

  class _Client(_SlowExitClient):
    async def receive_response(self):
      handle = registry.get_handle("stopped-slow-exit", RunnerKind.CLAUDE_SDK)
      stops.append(asyncio.create_task(handle.interrupt()))
      while not self.interrupts:
        await asyncio.sleep(0)
      yield _interrupt_result()

  _Client.exit_now, _Client.order = exit_now, order
  clients = _install_fake_client(monkeypatch, _Client)
  turn = asyncio.create_task(run_claude_sdk_turn(
    user_message="hello", session_id=None, base_env={}, cwd="/tmp",
    chat_id="stopped-slow-exit", skill_text="system", bc=_ChatBus(),
  ))
  while not stops:
    await asyncio.sleep(0)
  for _ in range(20):
    await asyncio.sleep(0)
  assert not turn.done() and not stops[0].done()
  exit_now.set()
  result = await asyncio.wait_for(turn, timeout=2)
  await asyncio.wait_for(stops[0], timeout=2)

  assert result["terminal_status"] == "interrupted"
  assert order == ["process exited"]
  assert clients[0].disconnected
  assert not claude_sdk_runner._matching_releases("stopped-slow-exit", ())


@pytest.mark.asyncio
async def test_cancelled_turn_releases_its_process_before_unwinding(monkeypatch):
  order: list[str] = []
  exit_now = asyncio.Event()
  streaming = asyncio.Event()

  class _Client(_SlowExitClient):
    async def receive_response(self):
      streaming.set()
      await asyncio.Event().wait()
      yield _success_result()

  _Client.exit_now, _Client.order = exit_now, order
  clients = _install_fake_client(monkeypatch, _Client)
  task = asyncio.create_task(run_claude_sdk_turn(
    user_message="hello", session_id=None, base_env={}, cwd="/tmp",
    chat_id="cancelled-slow-exit", skill_text="system", bc=_ChatBus(),
  ))
  await streaming.wait()
  task.cancel()
  await asyncio.sleep(0)
  assert not task.done()
  exit_now.set()
  with pytest.raises(asyncio.CancelledError):
    await task
  assert clients[0].disconnected
  assert not claude_sdk_runner._matching_releases("cancelled-slow-exit", ())


def test_merged_after_tool_output_keeps_every_steps_decision():
  merge = claude_sdk_runner._merge_post_tool_use_outputs
  context = lambda text: {"continue_": True, "hookSpecificOutput": {
    "hookEventName": "PostToolUse", "additionalContext": text,
  }}
  stop = {"continue_": False, "stopReason": "Saved owner card ends the turn."}
  assert merge([{"continue_": True}] * 4) == {"continue_": True}
  assert merge([{"continue_": True}, stop, {"continue_": True}]) == stop
  assert merge([{"continue_": True}, context("brief")]) == context("brief")
  assert merge([context("brief"), {"continue_": True}, context("changed")]) == (
    context("brief\n\nchanged")
  )
  replaced = {"continue_": True, "hookSpecificOutput": {
    "hookEventName": "PostToolUse", "updatedToolOutput": "results",
  }}
  assert merge([replaced, context("note"), stop]) == {
    "continue_": False, "stopReason": "Saved owner card ends the turn.",
    "hookSpecificOutput": {
      "hookEventName": "PostToolUse", "updatedToolOutput": "results",
      "additionalContext": "note",
    },
  }


@pytest.mark.asyncio
async def test_one_after_tool_callback_runs_every_step_in_order(monkeypatch):
  """Each tool result crosses into Python once, and every step still runs."""
  bus = _CardBus()
  bus.assistant_blocks = []
  clients = _install_fake_client(monkeypatch)
  await _run_turn("one-after-tool-callback", bc=bus)
  options = clients[0].options
  assert [m.matcher for m in options.hooks["PostToolUse"]] == [None]
  after_tool = _post_tool_use_hook(options)

  web = {
    "hook_event_name": "PostToolUse", "tool_name": "WebSearch",
    "tool_input": {"query": "q"}, "tool_use_id": "toolu_w",
    "tool_response": "Web search results\nLinks: []\n\nREMINDER: You MUST include the sources above.",
  }
  stripped = await after_tool(web, "toolu_w", {})
  assert stripped["hookSpecificOutput"]["updatedToolOutput"] == "Web search results\nLinks: []"
  # The sources reminder is the WebSearch step's alone.
  bash = {**web, "tool_name": "Bash", "tool_input": {"command": "echo"}}
  assert await after_tool(bash, "toolu_b", {}) == {"continue_": True}


@pytest.mark.parametrize("tool_name", [
  *claude_sdk_runner.CLAUDE_BUILTIN_TOOLS, "mcp__mobius_control__checkpoint_chat",
])
@pytest.mark.parametrize("delegated", [False, True])
@pytest.mark.asyncio
async def test_auto_allowed_tools_are_exactly_those_the_callback_allows_unchanged(
  monkeypatch, tool_name, delegated,
):
  """An allow rule only skips a callback that would have said the same."""
  clients = _install_fake_client(monkeypatch)
  await _run_turn(
    f"auto-allow-{delegated}", bc=_Bus(),
    **({"run_policy": SimpleNamespace()} if delegated else {}),
  )
  options = clients[0].options
  rule = tool_name if not tool_name.startswith("mcp__") else "mcp__mobius_control"
  assert rule in options.allowed_tools
  assert rule not in options.disallowed_tools
  given = {"command": "true", "file_path": "/tmp/x"}
  decision = await options.can_use_tool(tool_name, given, None)
  assert isinstance(decision, PermissionResultAllow)
  assert decision.updated_input == given


@pytest.mark.parametrize("skills_enabled", [False, True])
@pytest.mark.parametrize("delegated", [False, True])
@pytest.mark.asyncio
async def test_a_turn_offers_exactly_the_chosen_builtin_tools(
  monkeypatch, tmp_path, delegated, skills_enabled,
):
  """A CLI update cannot hand an agent a tool, or a skill, nobody chose."""
  clients = _install_fake_client(monkeypatch)
  await _run_turn(
    f"builtin-tools-{delegated}-{skills_enabled}", bc=_Bus(), cwd=str(tmp_path),
    skills_enabled=skills_enabled,
    **({"run_policy": SimpleNamespace()} if delegated else {}),
  )
  options = clients[0].options
  assert options.tools == [
    "Bash", "Edit", "NotebookEdit", "Read", "TaskStop", "ToolSearch",
    "WebFetch", "WebSearch", "Write",
  ]
  assert options.skills is None
  assert options.setting_sources == (["user", "project"] if skills_enabled else ["user"])


def test_native_skills_are_those_the_session_folder_and_claude_folder_carry(tmp_path):
  for folder in (tmp_path / "work" / ".claude" / "skills" / "deploy",
                 tmp_path / "claude" / "skills" / "tone"):
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text("x", encoding="utf-8")
  (tmp_path / "claude" / "skills" / "not-a-skill").mkdir()
  # The SDK refuses the whole session over a name it cannot quote.
  for odd in ("foo (1)", "a,b", " padded"):
    (tmp_path / "claude" / "skills" / odd).mkdir()
    (tmp_path / "claude" / "skills" / odd / "SKILL.md").write_text("x", encoding="utf-8")

  env = {"CLAUDE_CONFIG_DIR": str(tmp_path / "claude")}
  options = claude_sdk_runner.native_skill_options
  assert options(str(tmp_path / "work"), env) == {"skills": ["deploy", "tone"]}
  home = {"HOME": str(tmp_path / "home")}
  assert options(str(tmp_path / "work"), home) == {"skills": ["deploy"]}
  assert options(str(tmp_path / "elsewhere"), home) == {}
  (tmp_path / "claude").rename(tmp_path / "home-claude")
  (tmp_path / "home").mkdir()
  (tmp_path / "home-claude").rename(tmp_path / "home" / ".claude")
  assert options(str(tmp_path / "elsewhere"), home) == {"skills": ["tone"]}


@pytest.mark.asyncio
async def test_denied_tools_are_never_auto_allowed(monkeypatch):
  clients = _install_fake_client(monkeypatch)
  await _run_turn("auto-allow-denied", bc=_Bus(), run_policy=SimpleNamespace())
  options = clients[0].options
  for tool_name in (
    *claude_sdk_runner._CLAUDE_NATIVE_SCHEDULING_TOOLS,
    *claude_sdk_runner._CLAUDE_NATIVE_OWNER_INPUT_TOOLS,
    "create_goal", "update_goal", "get_goal",
  ):
    assert tool_name not in options.allowed_tools
    assert isinstance(
      await options.can_use_tool(tool_name, {}, None), PermissionResultDeny,
    )
  # Owner MCP connections keep the callback.
  assert not [rule for rule in options.allowed_tools
              if rule.startswith("mcp__") and rule != "mcp__mobius_control"]


@pytest.mark.asyncio
@pytest.mark.parametrize("env, reused, source, learned", [
  ({}, False, "experiment", {"claude-x": 400_000}),
  # A new process reports the full window until the remote value arrives.
  ({}, False, "model-default", {}),
  ({}, True, "model-default", {"claude-x": 400_000}),
  # The owner's own limit says nothing about the default.
  ({"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "700000"}, True, "env", {}),
])
async def test_claudes_default_compaction_size_is_learned_once_settled(
  monkeypatch, env, reused, source, learned,
):
  from app import providers

  class _Client:
    async def get_context_usage(self):
      return {"maxTokens": 400_000, "autocompactSource": source}

  monkeypatch.setattr(providers, "_reported_compact_windows", {})
  for client in (_Client(), object()):  # The second cannot answer: no change.
    await claude_sdk_runner._learn_default_compact_window(
      client, "claude-x", env, reused=reused,
    )
  sizes = {model: size for model, (size, _at) in providers._reported_compact_windows.items()}
  assert sizes == learned


@pytest.mark.asyncio
async def test_a_recently_learned_compaction_size_is_not_asked_for_again(monkeypatch):
  from app import providers

  asked = []

  class _Client:
    async def get_context_usage(self):
      asked.append(1)
      return {"maxTokens": 400_000, "autocompactSource": "experiment"}

  async def learn():
    await claude_sdk_runner._learn_default_compact_window(
      _Client(), "claude-x", {}, reused=True,
    )

  monkeypatch.setattr(providers, "_reported_compact_windows", {})
  await learn()
  await learn()
  assert len(asked) == 1
  monkeypatch.setattr(providers, "_COMPACT_WINDOW_RECHECK_SECONDS", 0)
  await learn()
  assert len(asked) == 2
