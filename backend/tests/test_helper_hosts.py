"""Shared helper hosts: identity isolation, host lifecycle, and Claude dispatch."""

import asyncio
import dataclasses
import os
import stat
import time
from pathlib import Path

import pytest

from app.chat_writer import create_chat

from app import claude_helper_host as claude_host
from app import helper_hosts
from app.provider_errors import ProviderErrorKind, classify_provider_error


# ----------------------------------------------------------------- identity


def test_turn_identity_never_lives_in_the_shared_host_environment():
  host, turn = helper_hosts.split_env({
    "PATH": "/usr/bin",
    "CODEX_HOME": "/data/cli-auth/codex",
    "AGENT_TOKEN": "secret",
    "CHAT_ID": "chat-1",
    "MOBIUS_RUN_MARKER": "m1",
    "TMPDIR": "/data/agent-scratch/chat-1",
    "VIEWPORT_WIDTH": "1200",
    # Derived from the viewport width, so it varies per turn like the width.
    "AGENT_BROWSER_EXECUTABLE_PATH": "/scripts/chrome-desktop-pointer.sh",
    "MOBIUS_SCREENSHOT_REAL_BROWSER": "/opt/chrome",
  })
  assert host == {"PATH": "/usr/bin", "CODEX_HOME": "/data/cli-auth/codex"}
  assert set(turn) == {
    "AGENT_TOKEN", "CHAT_ID", "MOBIUS_RUN_MARKER", "TMPDIR", "VIEWPORT_WIDTH",
    "AGENT_BROWSER_EXECUTABLE_PATH", "MOBIUS_SCREENSHOT_REAL_BROWSER",
  }


def test_core_helpers_are_available_and_caller_defaults_are_turn_scoped():
  from app import platform_tools
  host, turn = helper_hosts.split_env({
    "MOBIUS_AGENT_PROVIDER": "codex", "MOBIUS_AGENT_MODEL": "chosen-model",
    "MOBIUS_AGENT_EFFORT": "high", "AGENT_TOKEN": "secret",
  })
  assert host == {}
  assert turn["MOBIUS_AGENT_MODEL"] == "chosen-model"
  assert turn["MOBIUS_AGENT_PROVIDER"] == "codex"
  assert turn["MOBIUS_AGENT_EFFORT"] == "high"
  assert "spawn_agent" in platform_tools.expected_control_tool_names(top_level=False)


def test_turn_env_file_is_private_round_trips_and_is_removed(tmp_path):
  values = {"AGENT_TOKEN": "tok with 'quotes' $x", "CHAT_ID": "c1"}
  env_file = helper_hosts.TurnEnvFile(tmp_path, "marker", values)
  assert stat.S_IMODE(os.stat(env_file.path).st_mode) == 0o600
  assert helper_hosts.load_env_file(str(env_file.path)) == values
  env_file.remove()
  assert not env_file.path.exists()


def test_codex_turn_settings_carry_public_values_and_only_a_path_to_secrets(tmp_path):
  from app.platform_tools import CONTROL_SERVER_NAME
  env_file = helper_hosts.TurnEnvFile(tmp_path, "m", {"AGENT_TOKEN": "secret"})
  base = {"mcp_servers": {CONTROL_SERVER_NAME: {
    "command": "python3", "env_vars": ["API_BASE_URL", "AGENT_TOKEN", "CHAT_ID"],
  }}}
  config = helper_hosts.codex_turn_thread_config(
    base,
    turn_env={"AGENT_TOKEN": "secret", "CHAT_ID": "c1", "MOBIUS_RUN_MARKER": "m"},
    env_file=env_file,
  )
  shell = config["shell_environment_policy"]["set"]
  assert shell == {"CHAT_ID": "c1", "MOBIUS_RUN_MARKER": "m", "BASH_ENV": str(env_file.path)}
  control = config["mcp_servers"][CONTROL_SERVER_NAME]
  assert control["env_vars"] == ["API_BASE_URL"]
  assert control["env"] == {
    helper_hosts.CALLER_ENV_FILE_ENV: str(env_file.path), "MOBIUS_RUN_MARKER": "m",
  }
  assert "secret" not in repr(config)
  assert base["mcp_servers"][CONTROL_SERVER_NAME]["env_vars"][1] == "AGENT_TOKEN"


# ----------------------------------------------------------------- lifecycle


class _FakeHost(helper_hosts.Host):
  starts = 0

  def __init__(self, key):
    super().__init__(key)
    self.closed = False

  async def start(self):
    type(self).starts += 1

  async def close(self):
    self._closed = True
    self.closed = True


def _key(parent="p1"):
  return helper_hosts.HostKey(parent, "codex", "/data", "s")


def test_one_host_serves_every_turn_of_a_parent_and_setup(monkeypatch):
  monkeypatch.setattr(helper_hosts, "HOST_IDLE_SECONDS", 60)
  manager = helper_hosts.HostManager()
  _FakeHost.starts = 0

  async def scenario():
    seen = []

    async def turn():
      async with manager.lease(_key(), lambda: _FakeHost(_key())) as host:
        seen.append(host)
        await asyncio.sleep(0.01)

    await asyncio.gather(turn(), turn(), turn())
    async with manager.lease(_key("p2"), lambda: _FakeHost(_key("p2"))) as other:
      seen.append(other)
    await manager.close_all()
    return seen

  seen = asyncio.run(scenario())
  assert seen[0] is seen[1] is seen[2]
  assert seen[3] is not seen[0]
  assert _FakeHost.starts == 2


def test_an_idle_host_closes_and_a_dead_one_is_replaced(monkeypatch):
  monkeypatch.setattr(helper_hosts, "HOST_IDLE_SECONDS", 0.01)
  manager = helper_hosts.HostManager()

  async def scenario():
    async with manager.lease(_key(), lambda: _FakeHost(_key())) as first:
      pass
    await asyncio.sleep(0.05)
    assert first.closed and manager.live_hosts() == []
    async with manager.lease(_key(), lambda: _FakeHost(_key())) as second:
      second._closed = True  # the provider process died
    async with manager.lease(_key(), lambda: _FakeHost(_key())) as third:
      pass
    await manager.close_all()
    return second, third

  second, third = asyncio.run(scenario())
  assert third is not second


def test_a_cancelled_lease_finishes_closing_the_old_host_under_its_lock(monkeypatch):
  """A new host for the conversation never starts beside a half-closed one."""
  monkeypatch.setattr(helper_hosts, "HOST_IDLE_SECONDS", 60)
  manager = helper_hosts.HostManager()
  replacements = []

  async def scenario():
    closing, finish = asyncio.Event(), asyncio.Event()

    class SlowClose(_FakeHost):
      async def close(self):
        closing.set()
        await finish.wait()
        await super().close()

    async with manager.lease(_key(), lambda: SlowClose(_key())) as dead:
      dead._closed = True  # the provider process died

    async def lease_again():
      async with manager.lease(
        _key(), lambda: replacements.append(1) or _FakeHost(_key()),
      ):
        pass

    task = asyncio.create_task(lease_again())
    await closing.wait()
    for _ in range(2):
      task.cancel()
      await asyncio.sleep(0.01)
      assert not task.done() and manager._lock(_key()).locked()
    finish.set()
    with pytest.raises(asyncio.CancelledError):
      await task
    assert dead.closed and not manager._lock(_key()).locked()
    await manager.close_all()

  asyncio.run(scenario())
  assert not replacements  # No new host started after the cancel.


def test_a_codex_host_cancelled_while_starting_ends_its_process_group_under_the_lock(
  monkeypatch,
):
  """A second cancel during start's own close never releases the lease lock."""
  from types import SimpleNamespace

  from app import codex_sdk_runner, process_groups
  from tests.cancel_helpers import BlockedWorker

  manager = helper_hosts.HostManager()
  killed = []
  worker = BlockedWorker(wraps=lambda pgid, **_: killed.append(pgid))
  monkeypatch.setattr(process_groups, "terminate_process_group", worker)
  monkeypatch.setattr(
    codex_sdk_runner, "_install_codex_call_executor", lambda *a: None,
  )
  monkeypatch.setattr(codex_sdk_runner, "_codex_process_group_id", lambda c: 4242)

  async def entered_then_cancelled(context):
    return SimpleNamespace(), asyncio.CancelledError("cancelled while starting")

  monkeypatch.setattr(
    codex_sdk_runner, "_enter_codex_context_owned", entered_then_cancelled,
  )

  class _Context:
    async def __aexit__(self, *exc):
      return None

  sdk = {"AsyncCodex": lambda config: _Context()}

  async def scenario():
    async def lease():
      async with manager.lease(
        _key(), lambda: helper_hosts.CodexHelperHost(_key(), sdk=sdk, config=None),
      ):
        raise AssertionError("a cancelled start must not lease its host")

    task = asyncio.create_task(lease())
    assert await asyncio.to_thread(worker.entered.wait, 5)
    for _ in range(2):
      task.cancel()
      await asyncio.sleep(0.02)
      assert not task.done() and manager._lock(_key()).locked()
    worker.release.set()
    with pytest.raises(asyncio.CancelledError):
      await task
    assert worker.exited.is_set() and not manager._lock(_key()).locked()
    assert manager.live_hosts() == []

  asyncio.run(scenario())
  assert killed == [4242]


def test_host_digest_separates_parents_and_setups_without_changing_write_identity():
  assert _key("a").digest != _key("b").digest
  assert helper_hosts.HostKey("a", "codex", "/data", "other-setup").digest != _key("a").digest
  import hashlib, json
  old_write_key = ["a", "codex", "write", "/data", "s"]
  assert _key("a").digest == hashlib.sha256(json.dumps(old_write_key).encode()).hexdigest()[:24]


# ----------------------------------------------------------------- Claude dispatch


def _claude_host(tmp_path):
  return claude_host.ClaudeHelperHost(
    _key(), options_factory=None, session_file=tmp_path / "host.json",
  )


def _turn(tmp_path, *, dispatch_id="d1"):
  return claude_host.HelperTurn(
    dispatch_id=dispatch_id, kind="spawn",
    spec={"description": dispatch_id, "prompt": "exact task", "subagent_type": "mobius-helper"},
    sink=None, env_file=helper_hosts.TurnEnvFile(tmp_path, dispatch_id, {"CHAT_ID": "c"}),
  )


def test_dispatcher_launches_only_registered_specs_verbatim(tmp_path):
  host = _claude_host(tmp_path)
  turn = _turn(tmp_path)
  host._specs["d1"] = turn.spec
  host._turn_by_dispatch["d1"] = turn

  allowed = asyncio.run(host.pre_tool_use(
    {"tool_name": "Agent", "tool_input": {"description": "d1", "prompt": "model wrote this"}},
    "toolu_1", None,
  ))
  assert allowed["hookSpecificOutput"]["updatedInput"] == turn.spec
  assert host._turn_by_tool_use["toolu_1"] is turn

  for name, tool_input in (
    ("Agent", {"description": "unknown"}),
    ("Bash", {"command": "rm -rf /"}),
  ):
    denied = asyncio.run(host.pre_tool_use(
      {"tool_name": name, "tool_input": tool_input}, "toolu_2", None,
    ))
    assert denied["hookSpecificOutput"]["permissionDecision"] == "deny"
  # SendMessage is deferred: the dispatcher must be able to load it.
  assert asyncio.run(host.pre_tool_use(
    {"tool_name": "ToolSearch", "tool_input": {"query": "select:SendMessage"}}, "t", None,
  )) == {}


def test_helper_calls_carry_their_own_identity_and_block_native_fanout(tmp_path):
  host = _claude_host(tmp_path)
  writer = _turn(tmp_path, dispatch_id="dw")
  writer.started.set()
  host._turn_by_agent.update({"agent-w": writer})

  def call(agent, name, tool_input):
    return asyncio.run(host.pre_tool_use(
      {"tool_name": name, "tool_input": tool_input, "agent_id": agent}, "t", None,
    ))

  bash = call("agent-w", "Bash", {"command": "echo $CHAT_ID"})
  command = bash["hookSpecificOutput"]["updatedInput"]["command"]
  assert command.endswith("&& echo $CHAT_ID") and str(writer.env_file.path) in command

  control = call("agent-w", "mcp__mobius_control__spawn_agent", {"name": "x"})
  assert control["hookSpecificOutput"]["updatedInput"]["_mobius_caller_env_file"] == str(
    writer.env_file.path,
  )

  for agent, name in (("agent-w", "Agent"), ("agent-w", "Workflow")):
    denied = call(agent, name, {})
    assert denied["hookSpecificOutput"]["permissionDecision"] == "deny", (agent, name)
  assert call("agent-w", "Write", {"file_path": "/data/x"}) == {}


def test_a_resumed_helper_reports_to_its_current_follow_up_turn(tmp_path):
  host = _claude_host(tmp_path)
  first = _turn(tmp_path, dispatch_id="d1")
  host._turn_by_tool_use["toolu_launch"] = first

  class Started:
    task_type = "local_agent"
    task_id = "agent-1"
    tool_use_id = "toolu_launch"

  host._on_task_started(Started())
  assert first.agent_id == "agent-1" and first.started.is_set()
  first.finish("completed")

  follow_up = _turn(tmp_path, dispatch_id="d2")
  follow_up.agent_id = "agent-1"
  host._turn_by_agent["agent-1"] = follow_up
  host._on_task_started(Started())  # resumed under the original launch id
  assert follow_up.started.is_set()
  assert host._turn_for_parent("toolu_launch") is follow_up


def test_dispatcher_reply_without_the_call_fails_once_without_retry(tmp_path, monkeypatch):
  host = _claude_host(tmp_path)
  queries = []
  class ForgetfulDispatcher:
    async def query(self, line):
      queries.append(line)
      from claude_agent_sdk.types import UserMessage
      host._on_dispatcher_user_message(UserMessage(content=line, origin=None))
      host._dispatcher_replied()
  host._client = ForgetfulDispatcher()
  turn = _turn(tmp_path)
  asyncio.run(host.run_turn(turn))
  assert queries == ["SPAWN d1"] * 3
  assert turn.dispatch_error == "not_called" and turn.status == "failed"
  assert "No work was launched" in turn.summary
  assert host._dispatcher_call("Agent", {"description": "d1"}, "late")[
    "hookSpecificOutput"]["permissionDecision"] == "deny"


def test_a_late_end_of_the_previous_run_never_ends_a_follow_up(tmp_path):
  """Each run reports its end more than once. A follow-up is mapped to the
  agent before the agent resumes, so the late report once completed it
  instantly with no answer (seen with the live CLI)."""
  host = _claude_host(tmp_path)
  first = _turn(tmp_path, dispatch_id="d1")
  host._turn_by_tool_use["toolu_launch"] = first
  host._on_task_started(_Started("agent-1", "toolu_launch"))
  host._on_task_end("agent-1", "completed", None, None)
  assert first.status == "completed"

  follow_up = _turn(tmp_path, dispatch_id="d2")
  follow_up.agent_id = "agent-1"
  host._turn_by_agent["agent-1"] = follow_up  # as run_turn maps a MESSAGE
  host._on_task_end("agent-1", "completed", None, None)  # the late report
  assert not follow_up.done.is_set()

  host._on_task_started(_Started("agent-1", "toolu_launch"))
  host._on_task_end("agent-1", "completed", "answer", None)
  assert (follow_up.status, follow_up.summary) == ("completed", "answer")


def test_a_helper_lost_with_its_host_is_reseeded_not_messaged(tmp_path):
  lost = _turn(tmp_path, dispatch_id="d1")
  lost.agent_id, lost.launch_tool_use_id = "agent-1", "toolu_1"
  kept = _turn(tmp_path, dispatch_id="d2")
  kept.agent_id, kept.launch_tool_use_id = "agent-2", "toolu_2"
  kept.finish("completed")
  host = _claude_host(tmp_path)
  host._turn_by_dispatch = {"d1": lost, "d2": kept}
  host._fail_open_turns()  # its process died under the open turn
  assert claude_host.parse_session(
    claude_host.resume_reference("sess-1", lost),
  ) == ("sess-1", None, None)
  assert claude_host.parse_session(
    claude_host.resume_reference("sess-1", kept),
  ) == ("sess-1", "agent-2", "toolu_2")


class _Started:
  task_type = "local_agent"

  def __init__(self, task_id, tool_use_id):
    self.task_id, self.tool_use_id = task_id, tool_use_id


class _DispatcherClient:
  """Stands in for the host's Claude Code process: it launches or messages
  exactly the registered spec, the helper's agent reports that it started,
  and ``settle`` then ends the turn the way the scenario needs."""

  def __init__(self, host, settle):
    self.host, self.settle = host, settle
    self.dispatched: list[tuple[str, dict]] = []

  async def query(self, line):
    verb, dispatch_id = line.split()
    turn = self.host._turn_by_dispatch[dispatch_id]
    tool = "Agent" if verb == "SPAWN" else "SendMessage"
    key = "description" if verb == "SPAWN" else "to"
    decision = await self.host.pre_tool_use(
      {"tool_name": tool, "tool_input": {key: dispatch_id}},
      f"toolu_{verb.lower()}", None,
    )
    self.dispatched.append(
      (verb, decision["hookSpecificOutput"]["updatedInput"]),
    )
    # A resumed helper reports under the tool call that first launched it.
    self.host._on_task_started(_Started(turn.agent_id or "agent-1", "toolu_spawn"))
    from claude_agent_sdk.types import UserMessage
    self.host._on_dispatcher_user_message(UserMessage(content=line, origin=None))
    self.host._dispatcher_replied()
    asyncio.get_running_loop().call_soon(self.settle, turn, verb)


def _host_turns(tmp_path, monkeypatch, settle):
  """Run helper turns through the real host turn and dispatch bookkeeping."""
  import contextlib
  from app import process_groups

  host = claude_host.ClaudeHelperHost(
    _key(), options_factory=None, session_file=tmp_path / "host.json",
  )
  host.session_id = "host-session"
  host._client = client = _DispatcherClient(host, settle)
  saved: list[str] = []

  class _Manager:
    @contextlib.asynccontextmanager
    async def lease(self, _key, _factory):
      yield host

  async def record_reference(_chat_id, reference):
    saved.append(reference)

  monkeypatch.setattr(helper_hosts, "MANAGER", _Manager())
  monkeypatch.setattr(claude_host, "record_reference", record_reference)
  monkeypatch.setattr(process_groups, "terminate_run_processes", lambda *a, **k: 0)

  def turn(user_message, session_id=None):
    return asyncio.run(claude_host.run_claude_host_turn(
      user_message=user_message, session_id=session_id,
      base_env={"CHAT_ID": "child", "TMPDIR": str(tmp_path)},
      chat_id="child", skill_text="helper", bc=None, agent_settings=None,
      skills_enabled=False, run_policy=None, connector_plan=None,
      helper_host_key=_key(), data_dir=str(tmp_path),
    ))

  return turn, client, saved


def test_a_helper_interrupted_mid_task_resumes_its_own_agent_with_its_task(
  tmp_path, monkeypatch,
):
  """Regression: a planned restart stopped two running helpers, and each came
  back as a brand-new helper whose whole prompt was the generic "resume the
  interrupted work" continuation, so it audited the restart instead of its
  task. The interrupted turn never settled cleanly, so its agent was never
  recorded and the continuation had nothing to resume.

  The helper's chat must name its agent from the moment the agent exists;
  the continuation then reaches that agent, whose transcript holds the task.
  """
  def restart_stops_the_first_turn(turn, verb):
    turn.finish("stopped" if verb == "SPAWN" else "completed")

  turn, client, saved = _host_turns(tmp_path, monkeypatch, restart_stops_the_first_turn)

  interrupted = turn("ORIGINAL TASK: audit the Reflection runs")
  # The stopped turn reports an error, so its own result never becomes the
  # chat's session; the pointer saved at agent start is what survives.
  assert interrupted["error"]
  assert claude_host.parse_session(saved[-1]) == (
    "host-session", "agent-1", "toolu_spawn",
  )

  continuation = "Resume the interrupted owner work after the planned server restart."
  turn(continuation, saved[-1])

  (first_verb, first), (verb, resumed) = client.dispatched
  assert first_verb == "SPAWN" and first["prompt"].startswith("ORIGINAL TASK")
  assert verb == "MESSAGE"
  assert resumed["to"] == "agent-1" and resumed["message"] == continuation


def test_a_lost_host_leaves_the_helper_pointing_at_a_reseed(tmp_path, monkeypatch):
  """A host that dies under a turn fails it, and a failed turn's result never
  reaches the chat; the chat must still stop naming the dead agent."""
  def host_dies(_turn, _verb):
    client.host._fail_open_turns()

  turn, client, saved = _host_turns(tmp_path, monkeypatch, host_dies)

  result = turn("task")

  assert result["error"]
  assert claude_host.parse_session(saved[0])[1] == "agent-1"
  assert claude_host.parse_session(saved[-1]) == ("host-session", None, None)


def test_a_restart_suspends_a_helper_by_ending_its_host_not_stopping_its_agent(
  tmp_path,
):
  """Claude Code never resumes an agent it was told to stop, but resumes one
  whose host process ended, with its task (checked against the live CLI). A
  planned restart must therefore end the host; an owner's Stop still stops
  the agent for good."""
  async def scenario():
    host = claude_host.ClaudeHelperHost(
      _key(), options_factory=None, session_file=tmp_path / "host.json",
    )
    client = _DispatcherClient(host, settle=lambda _turn, _verb: None)
    stopped_agents: list[str] = []

    async def stop_task(agent_id):
      stopped_agents.append(agent_id)

    async def disconnect():
      return None

    client.stop_task, client.disconnect = stop_task, disconnect
    host._client = client
    turn = _turn(tmp_path)
    handle = claude_host.ActiveClaudeHelperTurn("child", host, turn, "marker")

    async def run():
      try:
        await host.run_turn(turn)
      finally:
        handle.mark_finished()

    running = asyncio.create_task(run())
    await asyncio.wait_for(turn.started.wait(), 1)
    suspended = await handle.suspend(timeout=1)
    await running
    host._client = client  # an owner's Stop, on a live host
    await host.stop(turn)
    return suspended, host, turn, stopped_agents

  suspended, host, turn, stopped_agents = asyncio.run(scenario())

  assert suspended and turn.done.is_set() and not host.alive
  # Only the owner's Stop told Claude Code to stop the agent.
  assert stopped_agents == ["agent-1"]


def test_a_usage_limit_inside_a_host_parks_like_the_private_runner(
  tmp_path, monkeypatch,
):
  """Four helpers that hit the session limit failed as "The helper failed."
  and never resumed: in a host the limit arrives only as the helper's own
  API-error message. It must reach the turn's result as a limit."""
  from claude_agent_sdk.types import AssistantMessage, TextBlock

  limit_text = "You've hit your session limit · resets 12:50am (UTC)"
  host = claude_host.ClaudeHelperHost(
    _key(), options_factory=None, session_file=tmp_path / "host.json",
  )
  routed = _turn(tmp_path)
  host._turn_by_tool_use["toolu_spawn"] = routed

  class _Stream:
    async def receive_messages(self):
      yield AssistantMessage(
        content=[TextBlock(text=limit_text)], model="claude",
        parent_tool_use_id="toolu_spawn", error="rate_limit",
      )

  host._client = _Stream()
  asyncio.run(host._read())
  assert routed.api_error == ("rate_limit", limit_text)

  def limit_ends_the_turn(turn, _verb):
    turn.api_error = routed.api_error
    turn.finish("failed")

  turn, _client, _saved = _host_turns(tmp_path, monkeypatch, limit_ends_the_turn)
  result = turn("task")

  assert result["error"] == limit_text
  assert classify_provider_error(
    result["error"], status=result.get("api_error_status"),
  ) is ProviderErrorKind.USAGE_LIMIT


def _call(input_tokens, output_tokens, cache_read=0):
  return {
    "input_tokens": input_tokens, "output_tokens": output_tokens,
    "cache_read_input_tokens": cache_read, "cache_creation_input_tokens": 0,
  }


class _Sink:
  def __init__(self):
    self.events = []

  def publish(self, event):
    self.events.append(event)


def _read_stream(tmp_path, messages):
  host = _claude_host(tmp_path)
  turn = _turn(tmp_path)
  turn.sink = _Sink()
  host._turn_by_tool_use["toolu_spawn"] = turn

  class _Stream:
    async def receive_messages(self):
      for message in messages:
        yield message

  host._client = _Stream()
  asyncio.run(host._read())
  return turn


def test_a_helper_turn_counts_each_of_its_own_model_calls_once(tmp_path):
  """Claude's task notification total is only the last model call, so the
  turn sums its own calls. Claude repeats one call's message per content
  block; each call counts once, with its latest usage. The dispatcher's calls
  and anything after the turn settled are not the helper's."""
  from claude_agent_sdk import types as sdk

  def child(message_id, usage, text="x"):
    return sdk.AssistantMessage(
      content=[sdk.TextBlock(text=text)], model="claude",
      parent_tool_use_id="toolu_spawn", usage=usage, message_id=message_id,
    )

  turn = _read_stream(tmp_path, [
    sdk.TaskStartedMessage(
      subtype="task_started", data={}, task_id="agent-1", description="d1",
      uuid="u", session_id="s", tool_use_id="toolu_spawn", task_type="local_agent",
    ),
    child("msg_1", _call(10, 1, cache_read=1_000)),
    child("msg_1", _call(10, 40, cache_read=1_000)),
    child("msg_2", _call(20, 30, cache_read=1_100)),
    sdk.AssistantMessage(
      content=[sdk.TextBlock(text="dispatcher")], model="claude",
      usage=_call(9_999, 9_999), message_id="msg_root",
    ),
    sdk.ResultMessage(
      subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
      num_turns=1, session_id="host", usage=_call(8_888, 8_888),
    ),
    sdk.TaskNotificationMessage(
      subtype="task_notification", data={}, task_id="agent-1", status="completed",
      output_file="", summary="done", uuid="u", session_id="s",
      usage={"total_tokens": 1_150, "tool_uses": 0, "duration_ms": 50},
    ),
    child("msg_3", _call(7_777, 7_777)),
  ])

  assert turn.status == "completed"
  assert turn.call_usage == {
    "msg_1": _call(10, 40, cache_read=1_000),
    "msg_2": _call(20, 30, cache_read=1_100),
  }


@pytest.mark.parametrize("frames, responded", [
  ("own_model_output", True),
  ("own_partial_stream", True),
  ("own_message_start", True),
  ("own_keepalive_ping", False),
  ("dispatcher_output_only", False),
  ("own_synthetic_limit_error", False),
])
def test_a_helper_turn_records_only_its_own_provider_response(
  tmp_path, frames, responded,
):
  """Availability evidence is the helper's own remote model output: the
  dispatcher's calls and a CLI-synthesized usage-limit report are not it."""
  from claude_agent_sdk import types as sdk

  messages = {
    "own_model_output": [sdk.AssistantMessage(
      content=[sdk.TextBlock(text="x")], model="claude",
      parent_tool_use_id="toolu_spawn", message_id="msg_1",
    )],
    "own_partial_stream": [sdk.StreamEvent(
      uuid="e1", session_id="s", parent_tool_use_id="toolu_spawn",
      event={"type": "content_block_delta", "index": 0,
             "delta": {"type": "text_delta", "text": "x"}},
    )],
    "own_message_start": [sdk.StreamEvent(
      uuid="e1", session_id="s", parent_tool_use_id="toolu_spawn",
      event={"type": "message_start", "message": {"id": "msg_1"}},
    )],
    "own_keepalive_ping": [sdk.StreamEvent(
      uuid="e1", session_id="s", parent_tool_use_id="toolu_spawn",
      event={"type": "ping"},
    )],
    "dispatcher_output_only": [sdk.AssistantMessage(
      content=[sdk.TextBlock(text="dispatcher")], model="claude",
      message_id="msg_root",
    )],
    "own_synthetic_limit_error": [sdk.AssistantMessage(
      content=[sdk.TextBlock(text="You've hit your usage limit")],
      model="<synthetic>", parent_tool_use_id="toolu_spawn",
      error="rate_limit",
    )],
  }[frames]

  assert _read_stream(tmp_path, messages).provider_responded is responded


@pytest.mark.parametrize("responded", [True, False])
def test_a_hosted_turn_result_carries_its_provider_response(
  tmp_path, monkeypatch, responded,
):
  def settle(turn, _verb):
    turn.provider_responded = responded
    settle.host._on_task_end(turn.agent_id, "completed", None, None)

  turn, client, _saved = _host_turns(tmp_path, monkeypatch, settle)
  settle.host = client.host
  result = turn("task")

  assert result["error"] is None
  assert result.get("provider_responded", False) is responded


def _settle_with(calls):
  def settle(turn, verb):
    for message_id, usage in calls(verb):
      turn.call_usage[message_id] = usage
    settle.host._on_task_end(turn.agent_id, "completed", None, None)
  return settle


def test_hosted_helper_turns_report_the_sum_of_their_own_calls(
  tmp_path, monkeypatch,
):
  """Spawned and follow-up turns alike report only their own calls, with
  Claude's input/cache/output split, as a labelled lower bound."""
  from app.usage_metrics import run_usage_quality

  settle = _settle_with(lambda verb: (
    [("a", _call(10, 5, cache_read=100)), ("b", _call(20, 5, cache_read=150))]
    if verb == "SPAWN" else [("c", _call(30, 7, cache_read=200))]
  ))
  turn, client, _saved = _host_turns(tmp_path, monkeypatch, settle)
  settle.host = client.host

  spawned = turn("task")
  assert spawned["error"] is None
  usage = spawned["usage_metrics"]
  assert (usage["input_tokens"], usage["output_tokens"], usage["total_tokens"]) == (
    280, 10, 290,
  )
  assert usage["cache_read_input_tokens"] == 250
  assert run_usage_quality(usage, "completed") == "partial"

  resumed = turn("more", spawned["session_id"])["usage_metrics"]
  assert (resumed["input_tokens"], resumed["total_tokens"]) == (230, 237)


def _report(total):
  from claude_agent_sdk import types as sdk
  return sdk.ResultMessage(
    subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
    num_turns=1, session_id="host", total_cost_usd=total,
  )


def _host_costs(tmp_path, script, turns=("d1",), *, close=False, resumed=False):
  """Run ``script(host, turn_by_id)`` frames through one host's stream and
  return each turn's settled cost report, or "open" if it never settled."""
  from claude_agent_sdk import types as sdk
  host = _claude_host(tmp_path)
  host._reported_cost = None if resumed else 0.0  # as start() sets it
  made = {}

  def started(dispatch_id):
    turn = made[dispatch_id]
    host._turn_by_tool_use[f"toolu_{dispatch_id}"] = turn
    return sdk.TaskStartedMessage(
      subtype="task_started", data={}, task_id=f"agent-{dispatch_id}", description="d",
      uuid="u", session_id="s", tool_use_id=f"toolu_{dispatch_id}", task_type="local_agent",
    )

  def call(dispatch_id, message_id, input_tokens):
    return sdk.AssistantMessage(
      content=[sdk.TextBlock(text="x")], model="claude",
      parent_tool_use_id=f"toolu_{dispatch_id}", message_id=message_id,
      usage=_call(input_tokens, 1),
    )

  def ended(dispatch_id):
    return sdk.TaskNotificationMessage(
      subtype="task_notification", data={}, task_id=f"agent-{dispatch_id}",
      status="completed", output_file="", summary="done", uuid="u", session_id="s",
    )

  async def scenario():
    for dispatch_id in turns:
      made[dispatch_id] = _turn(tmp_path, dispatch_id=dispatch_id)
      made[dispatch_id].sink = _Sink()
      made[dispatch_id].cost.settled = asyncio.get_running_loop().create_future()
    frames = script(started, call, ended)

    class _Stream:
      async def receive_messages(self):
        for frame in frames:
          yield frame
        if not close:
          await asyncio.Event().wait()  # the process stays up

    host._client = _Stream()
    reader = asyncio.create_task(host._read())
    await asyncio.sleep(0.05)
    if close:
      await reader
    costs = {
      dispatch_id: turn.cost.settled.result() if turn.cost.settled.done() else "open"
      for dispatch_id, turn in made.items()
    }
    reader.cancel()
    return costs
  return asyncio.run(scenario())


def test_a_lone_helper_is_charged_all_its_hosts_spend(tmp_path):
  """A fresh process counts from zero, so the first helper is priced even when
  it calls before the process's first report."""
  costs = _host_costs(tmp_path, lambda started, call, ended: [
    started("d1"), call("d1", "m1", 500), _report(0.25),
    call("d1", "m2", 700), ended("d1"), _report(0.75),
  ])
  assert costs == {"d1": 0.75}


def test_a_resumed_hosts_earlier_total_is_not_charged(tmp_path):
  costs = _host_costs(tmp_path, lambda started, call, ended: [
    started("d1"), _report(4.0), call("d1", "m1", 500), ended("d1"), _report(4.5),
  ], resumed=True)
  assert costs == {"d1": 0.5}


def test_overlapping_helpers_split_each_increase(tmp_path):
  """Helpers open in one host at once share each increase by their own calls'
  input there; together they are charged exactly what the host spent, so
  nothing is counted twice or dropped."""
  costs = _host_costs(tmp_path, lambda started, call, ended: [
    started("d1"), _report(2.0),
    started("d2"), call("d1", "a1", 300), call("d2", "b1", 100), _report(3.0),
    call("d2", "b2", 100), ended("d1"), _report(3.5),
    ended("d2"), _report(3.6),
  ], turns=("d1", "d2"))
  # 2.0 at launch and 0.75 of the next 1.0; then d2 made the only calls.
  assert costs == {"d1": pytest.approx(2.75), "d2": pytest.approx(0.85)}
  assert sum(costs.values()) == pytest.approx(3.6)


@pytest.mark.parametrize("frames, close", [
  # Calls before a resumed process's first report: part of its spend is baseline.
  (lambda s, c, e: [s("d1"), c("d1", "m1", 10), _report(4.0), e("d1"), _report(4.5)], False),
  # A zeroed stand-in result breaks the running total.
  (lambda s, c, e: [s("d1"), _report(4.0), c("d1", "m1", 10), _report(0.0),
                    e("d1"), _report(4.6)], False),
  # The host process ends before reporting again.
  (lambda s, c, e: [s("d1"), _report(4.0), c("d1", "m1", 10), e("d1")], True),
])
def test_a_helper_whose_spend_cannot_be_measured_has_no_cost(tmp_path, frames, close):
  assert _host_costs(tmp_path, frames, close=close, resumed=True) == {"d1": None}


def test_a_helper_awaits_the_report_after_it_ends(tmp_path):
  """Its turn settles at its end; its cost only with the host's next report."""
  costs = _host_costs(tmp_path, lambda started, call, ended: [
    started("d1"), _report(1.0), call("d1", "m1", 5), ended("d1"),
  ])
  assert costs == {"d1": "open"}


def test_a_helper_with_no_model_calls_reports_no_usage(tmp_path, monkeypatch):
  settle = _settle_with(lambda _verb: [])
  turn, client, _saved = _host_turns(tmp_path, monkeypatch, settle)
  settle.host = client.host
  assert "usage_metrics" not in turn("task")


def _owner_stops_mid_task(tmp_path, monkeypatch, *, force, claude_reports_stop):
  """Run a real hosted turn whose helper made a model call, then end it with
  the owner's Stop (or force-stop) through the registered runner handle, and
  attach the turn's result metrics to its durable run like chat.py does."""
  from app import chat as chat_mod
  from app import models
  from app.database import SessionLocal
  from app.runner_registry import RunnerKind, registry
  from app.usage_metrics import run_usage_quality, summarize_chat_run_tokens
  from tests.goal_fixtures import goal_run

  db = SessionLocal()
  try:
    db.add(create_chat(id="child", title="t", messages=[], pending_messages=[],
                       provider="claude"))
    db.add(goal_run(db, id="rt-stop", chat_id="child", status="running",
                    provider="claude"))
    db.commit()
  finally:
    db.close()

  progressed = asyncio.Event()

  def settle(turn, _verb):
    turn.call_usage["msg_1"] = _call(70, 5)
    progressed.set()

  _turn_fn, client, _saved = _host_turns(tmp_path, monkeypatch, settle)
  host = client.host
  stopped_agents: list[str] = []

  async def stop_task(agent_id):
    stopped_agents.append(agent_id)
    if claude_reports_stop:
      # Claude acknowledges a stopped task with a terminal end, no counters.
      host._on_task_end(agent_id, "stopped", None, None)

  client.stop_task = stop_task

  async def scenario():
    running = asyncio.create_task(claude_host.run_claude_host_turn(
      user_message="task", session_id=None,
      base_env={"CHAT_ID": "child", "TMPDIR": str(tmp_path)},
      chat_id="child", skill_text="helper", bc=None, agent_settings=None,
      skills_enabled=False, run_policy=None, connector_plan=None,
      helper_host_key=_key(), data_dir=str(tmp_path),
    ))
    await asyncio.wait_for(progressed.wait(), 10)
    handle = registry.get_handle("child", RunnerKind.CLAUDE_SDK)
    assert isinstance(handle, claude_host.ActiveClaudeHelperTurn)
    stopped = await (handle.force_stop(timeout=1) if force else handle.stop(timeout=1))
    result = await asyncio.wait_for(running, 10)
    await chat_mod._record_run_metrics(
      chat_id="child", run_token="rt-stop",
      provider_session_id=result["session_id"], cost_usd=result["cost_usd"],
      usage=result.get("usage_metrics"),
    )
    return stopped, result

  stopped, result = asyncio.run(scenario())
  db = SessionLocal()
  try:
    run = db.query(models.ChatRun).filter(models.ChatRun.id == "rt-stop").one()
    stored = (run.total_tokens, run.input_tokens, run_usage_quality(run.usage_json, "stopped"))
    summary = summarize_chat_run_tokens([run])
  finally:
    db.close()
  assert registry.get_handle("child", RunnerKind.CLAUDE_SDK) is None
  return stopped, stopped_agents, result, stored, summary


@pytest.mark.parametrize("force,claude_reports_stop", [
  (False, True),   # owner Stop: Claude reports the stopped task
  (True, False),   # force-stop: Claude never answers stop_task
])
def test_an_owner_stop_keeps_the_helpers_calls_as_partial_usage(
  tmp_path, monkeypatch, force, claude_reports_stop,
):
  """An owner's Stop is not a provider failure, yet the work done so far is
  real: its calls reach the durable run as a partial lower bound, never as a
  final or zero total, and the turn settles without waiting for a
  notification Claude may never send."""
  stopped, stopped_agents, result, stored, summary = _owner_stops_mid_task(
    tmp_path, monkeypatch, force=force, claude_reports_stop=claude_reports_stop,
  )
  assert stopped is True
  assert stopped_agents == ["agent-1"]
  assert result["error"] is None
  # Its usage was recorded without any observed model output.
  assert "provider_responded" not in result
  usage = result["usage_metrics"]
  assert (usage["total_tokens"], usage["calculation"]) == (75, "helper_call_sum")
  assert stored == (75, 70, "partial")
  assert summary["totals"]["total_tokens"] == 75
  assert summary["coverage"]["runs_by_quality"]["final"] == 0


def test_a_refusal_inside_a_host_reaches_the_result_as_a_refusal(
  tmp_path, monkeypatch,
):
  """A refused helper must get the refusal card, not the generic error: the
  helper's own refusal stop reason reaches its turn's result."""
  from claude_agent_sdk.types import AssistantMessage, TextBlock

  report = "API Error: flagged."
  host = claude_host.ClaudeHelperHost(
    _key(), options_factory=None, session_file=tmp_path / "host.json",
  )
  routed = _turn(tmp_path)
  host._turn_by_tool_use["toolu_spawn"] = routed

  class _Stream:
    async def receive_messages(self):
      yield AssistantMessage(
        content=[TextBlock(text=report)], model="<synthetic>",
        parent_tool_use_id="toolu_spawn", error="invalid_request",
        stop_reason="refusal",
      )

  host._client = _Stream()
  asyncio.run(host._read())
  assert routed.refused is True

  def refusal_ends_the_turn(turn, _verb):
    turn.api_error, turn.refused = routed.api_error, routed.refused
    turn.finish("failed")

  turn, _client, _saved = _host_turns(tmp_path, monkeypatch, refusal_ends_the_turn)
  result = turn("task")

  assert result["error"] == report
  assert result["provider_refusal"] is True


def test_a_dispatch_that_never_starts_says_what_the_dispatcher_did(
  tmp_path, monkeypatch, caplog,
):
  """Two helpers failed with "could not start" and left nothing to diagnose;
  the exact unconsumed request records the dispatcher's last reply; logs
  reach the persistent chat log."""
  import logging
  from app import startup

  host = claude_host.ClaudeHelperHost(
    _key(), options_factory=None, session_file=tmp_path / "host.json",
  )

  class _SilentDispatcher:
    async def query(self, _line):
      host.dispatcher_last = "server_error: API Error: 529 Overloaded"
      from claude_agent_sdk.types import UserMessage
      host._on_dispatcher_user_message(UserMessage(content=_line, origin=None))
      host._dispatcher_replied()

  host._client = _SilentDispatcher()
  turn = _turn(tmp_path)
  with caplog.at_level(logging.WARNING, logger="app.claude_helper_host"):
    asyncio.run(host.run_turn(turn))

  assert turn.dispatch_error == "not_called"
  assert "529 Overloaded" in caplog.text and "completed without its tool call" in caplog.text

  from app import chat_logging
  chat_logging.install_platform_warning_log()
  startup._route_diagnostics_to_chat_log(None)
  assert chat_logging.get_chat_log_handler() in logging.getLogger("app").handlers
  for name in ("app.helper_hosts", "app.claude_helper_host"):
    assert logging.getLogger(name).isEnabledFor(logging.INFO)


def test_host_helper_sessions_round_trip():
  assert claude_host.parse_session("claude-host:sess-1:agent-9:toolu_1") == (
    "sess-1", "agent-9", "toolu_1",
  )
  assert claude_host.parse_session("claude-host:sess-1:agent-9") == ("sess-1", "agent-9", None)
  assert claude_host.parse_session("ordinary-session") == (None, None, None)
  assert claude_host.parse_session(None) == (None, None, None)
  assert claude_host.agent_type_for("high") == "mobius-helper-high"
  assert claude_host.agent_type_for(None) == "mobius-helper"


def test_boot_ends_only_hosts_whose_server_is_gone(monkeypatch, real_end_orphaned_hosts):
  import subprocess
  gone = subprocess.Popen(["true"])
  gone.wait()

  def host(marker):
    proc = subprocess.Popen(
      ["sleep", "60"], start_new_session=True,
      env=dict(os.environ, **{helper_hosts.HOST_MARKER_ENV: marker}),
    )
    # Popen returns once the child is committed to exec, before the new
    # program's environment is readable in /proc; until then the scan cannot
    # see the marker and skips the process (#1864).
    needle = f"{helper_hosts.HOST_MARKER_ENV}={marker}".encode()
    deadline = time.monotonic() + 5
    while needle not in Path(f"/proc/{proc.pid}/environ").read_bytes():
      assert time.monotonic() < deadline, f"staged host {proc.pid} never finished exec"
      time.sleep(0.001)
    return proc

  orphan = host(f"{gone.pid}:1:host-digest")
  unowned = host("host-digest")  # marker from before owners were recorded
  owned = host(helper_hosts.host_marker("live-digest"))
  bystander = subprocess.Popen(["sleep", "60"], start_new_session=True)
  procs = (orphan, unowned, owned, bystander)
  # Scan only this test's processes: the real scan would end the live hosts
  # of whatever instance runs the suite.
  real_listdir = os.listdir
  monkeypatch.setattr(
    helper_hosts.os, "listdir",
    lambda path: [str(p.pid) for p in procs] if path == "/proc" else real_listdir(path),
  )
  try:
    assert real_end_orphaned_hosts() == 2
    orphan.wait(timeout=2)
    unowned.wait(timeout=2)
    assert owned.poll() is None
    assert bystander.poll() is None
  finally:
    for proc in procs:
      proc.kill()
      proc.wait()


def test_a_new_host_for_a_changed_setup_releases_the_old_idle_one(monkeypatch):
  monkeypatch.setattr(helper_hosts, "HOST_IDLE_SECONDS", 60)
  manager = helper_hosts.HostManager()
  old_key = helper_hosts.HostKey("p1", "codex", "/data", "setup-a")
  new_key = helper_hosts.HostKey("p1", "codex", "/data", "setup-b")
  other_chat = helper_hosts.HostKey("p2", "codex", "/data", "setup-a")

  async def scenario():
    async with manager.lease(old_key, lambda: _FakeHost(old_key)) as old:
      pass
    async with manager.lease(other_chat, lambda: _FakeHost(other_chat)) as keep:
      pass
    async with manager.lease(new_key, lambda: _FakeHost(new_key)):
      pass
    live = manager.live_hosts()
    states = (old.closed, keep.closed)
    await manager.close_all()
    return states, live

  (old_closed, keep_closed), live = asyncio.run(scenario())
  assert old_closed and not keep_closed
  assert set(live) == {new_key, other_chat}


def test_connector_capabilities_do_not_change_the_host_key(monkeypatch):
  import types
  from app import chat as chat_mod

  class _Query:
    def filter(self, *_a):
      return self
    def first(self):
      return ("parent-1",)

  db = types.SimpleNamespace(query=lambda *_a: _Query())
  policy = types.SimpleNamespace(delegation_id="d", cwd="/data", model="m")

  def plan(token):
    return types.SimpleNamespace(
      codex_config={"mcp_servers": {"svc": {"url": "http://b", "bearer_token_env_var": "CAP_SVC"}}},
      claude_servers={"svc": {"url": "http://b", "headers": {"Authorization": f"Bearer {token}"}}},
      codex_env={"CAP_SVC": token},
    )

  first = chat_mod._helper_host_key(db, policy, provider_id="codex", connector_plan=plan("tok-1"))
  second = chat_mod._helper_host_key(db, policy, provider_id="codex", connector_plan=plan("tok-2"))
  assert first == second


def test_a_new_compaction_limit_replaces_an_idle_claude_host_and_keeps_its_session(
  tmp_path, monkeypatch,
):
  monkeypatch.setattr(helper_hosts, "HOST_IDLE_SECONDS", 60)
  manager = helper_hosts.HostManager()
  resumed = []

  class _Host(claude_host.ClaudeHelperHost):
    async def start(self):
      resumed.append(self._saved_session())

    async def close(self):
      self._closed = True

    @property
    def alive(self):
      return not self._closed

  def lease(limit):
    key = dataclasses.replace(_key(), launch_config=limit)
    return manager.lease(key, lambda: _Host(
      key, options_factory=None, session_file=tmp_path / "host.json",
    ))

  async def scenario():
    async with lease(None) as busy:
      busy._save_session("host-session")
      async with lease("700000") as joined:
        assert joined is busy  # Running helpers are never cut off.
    async with lease("700000") as replaced:
      pass
    async with lease("700000") as same:
      pass
    await manager.close_all()
    return busy, replaced, same

  busy, replaced, same = asyncio.run(scenario())
  assert replaced is not busy and not busy.alive and same is replaced
  assert resumed == [None, "host-session"]


def test_a_hosted_claude_helpers_limit_is_not_part_of_its_hosts_identity(
  tmp_path, monkeypatch,
):
  import contextlib

  leased = []

  class _Manager:
    @contextlib.asynccontextmanager
    async def lease(self, key, _factory):
      leased.append(key)
      raise claude_host.HelperHostStartError("stop here")
      yield

  monkeypatch.setattr(helper_hosts, "MANAGER", _Manager())
  for env in ({}, {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "700000"}):
    asyncio.run(claude_host.run_claude_host_turn(
      user_message="go", session_id=None,
      base_env={**env, "TMPDIR": str(tmp_path)}, chat_id="child",
      skill_text="", bc=None, agent_settings=None, skills_enabled=False,
      run_policy=None, connector_plan=None, helper_host_key=_key(),
      data_dir=str(tmp_path),
    ))
  assert [key.launch_config for key in leased] == [None, "700000"]
  assert leased[0] == leased[1] and leased[0].digest == leased[1].digest


@pytest.mark.parametrize("supports_effort", [True, False])
def test_every_hosted_helper_gets_the_claude_register_and_text_stream(tmp_path, supports_effort):
  """Hosted helpers get the same Claude register as a top-level turn."""
  from contextlib import ExitStack
  from types import SimpleNamespace

  factory = claude_host._host_options(
    key=SimpleNamespace(cwd=str(tmp_path)), host_env={},
    skill_text="CONSTITUTION", connector_plan=None, skills_enabled=False,
    model=None, supports_effort=supports_effort,
  )
  host = SimpleNamespace(stderr_tail=[], pre_tool_use=None, post_tool_use=None,
                         pre_compact=None, subagent_stop=None)
  for resume in (None, "host-session"):
    with ExitStack() as stack:
      options = factory(host, resume, stack)
    assert options.include_partial_messages and options.forward_subagent_text
    assert options.permission_mode == "default"
    assert "replay-user-messages" in options.extra_args
    assert "PostToolUseFailure" in options.hooks
    # The dispatcher starts and answers helpers with these two; no helper has them.
    assert {"Agent", "SendMessage"} <= set(options.tools)
    assert all({"Agent", "SendMessage"} <= set(a.disallowedTools) for a in options.agents.values())
    assert options.setting_sources == ["user"] and "Skill" not in options.tools
    assert all("SubagentHandback" in agent.disallowedTools for agent in options.agents.values())
    assert set(options.agents) == {
      "mobius-helper", *(claude_host.agent_type_for(e) for e in claude_host.EFFORTS),
    }
    if not supports_effort:
      assert all(agent.effort is None for agent in options.agents.values())
    for agent in options.agents.values():
      assert agent.prompt.startswith("CONSTITUTION")
      assert "# Interruptions in Möbius" in agent.prompt


def test_helper_pre_tool_use_fails_closed_and_post_tool_hooks_stay_permissive(tmp_path):
  """A raising or invalid identity/env hook must block, not run unscoped."""
  from contextlib import ExitStack
  from types import SimpleNamespace

  factory = claude_host._host_options(
    key=SimpleNamespace(cwd=str(tmp_path)), host_env={},
    skill_text="C", connector_plan=None, skills_enabled=False,
    model=None, supports_effort=True,
  )
  host = SimpleNamespace(stderr_tail=[], pre_tool_use=None, post_tool_use=None,
                         pre_compact=None, subagent_stop=None)
  with ExitStack() as stack:
    options = factory(host, None, stack)
  assert [m.on_failure for m in options.hooks["PreToolUse"]] == ["block"]
  for event in ("PostToolUse", "PostToolUseFailure", "PreCompact", "SubagentStop"):
    assert all(m.on_failure is None for m in options.hooks[event]), event


def test_helper_host_temporary_files_live_on_the_watched_data_volume(tmp_path):
  """Möbius's own host startup files avoid the system disk's /tmp: a full one
  must not fail them while /data has room."""
  from contextlib import ExitStack
  from pathlib import Path
  from types import SimpleNamespace

  from app.config import get_settings

  root = Path(get_settings().data_dir) / "run" / "helper-hosts" / "tmp"
  factory = claude_host._host_options(
    key=SimpleNamespace(cwd=str(tmp_path)), host_env={},
    skill_text="C", connector_plan=None, skills_enabled=False,
    model=None, supports_effort=True,
  )
  host = SimpleNamespace(stderr_tail=[], pre_tool_use=None, post_tool_use=None,
                         pre_compact=None, subagent_stop=None)
  with ExitStack() as stack:
    options = factory(host, None, stack)
    catalogues = list(root.glob("mobius-helper-tools-*/catalogue.json"))
    assert len(catalogues) == 1
    # The anonymous MCP config file sits in the same host directory.
    assert os.readlink(options.mcp_servers).startswith(str(catalogues[0].parent))
  assert not catalogues[0].exists()  # removed when the host closes


@pytest.mark.asyncio
async def test_helper_pre_tool_use_denies_once_identity_is_closed(tmp_path):
  """Under on_failure="block" a None return blocks; a closed host must say deny."""
  host = _claude_host(tmp_path)
  host._cancel_pending_identity()
  result = await host.pre_tool_use(
    {"tool_name": "Read", "tool_input": {}, "agent_id": "unknown-agent"}, "t1", {},
  )
  assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.asyncio
@pytest.mark.parametrize("model,expected_agent", [
  ("claude-haiku-4-5-20251001", "mobius-helper"),
  ("claude-live-no-effort", "mobius-helper"),
  ("claude-opus-4-8", "mobius-helper-high"),
])
@pytest.mark.parametrize("saved_settings", [False, True])
@pytest.mark.parametrize("session_id", [None, "claude-host:host-session:agent-1:tool-1"])
async def test_hosted_helper_omits_effort_when_its_model_rejects_it(
  tmp_path, monkeypatch, model, expected_agent, saved_settings, session_id,
):
  from contextlib import asynccontextmanager
  from types import SimpleNamespace
  import time
  from app import providers, process_groups

  monkeypatch.setattr(providers, "_model_registry_cache", {
    "claude": (time.monotonic(), [
      {"id": "claude-live-no-effort", "effort_levels": []},
      {"id": "claude-opus-4-8"},
    ]),
  })
  dispatched = []

  class Host:
    session_id = "host-session"

    async def run_turn(self, turn, on_started):
      dispatched.append(turn.spec)
      turn.finish("completed")

  @asynccontextmanager
  async def lease(key, factory):
    yield Host()

  monkeypatch.setattr(helper_hosts.MANAGER, "lease", lease)
  monkeypatch.setattr(process_groups, "terminate_run_processes", lambda *_a, **_kw: None)
  policy = SimpleNamespace(model=model, effort="high", scope="write")
  result = await claude_host.run_claude_host_turn(
    user_message="inspect the source", session_id=session_id,
    base_env={"TMPDIR": str(tmp_path)}, chat_id="effort-test",
    skill_text="", bc=None,
    agent_settings={"model": model, "effort": "high"} if saved_settings else None,
    skills_enabled=False, run_policy=policy, connector_plan=None,
    helper_host_key=helper_hosts.HostKey("parent", "claude", str(tmp_path), "setup"),
    data_dir=str(tmp_path),
  )

  assert result["error"] is None
  assert len(dispatched) == 1
  if session_id:
    # A continuing agent keeps its SDK launch options: never replay its task.
    assert dispatched[0]["to"] == "agent-1"
    assert "subagent_type" not in dispatched[0]
  else:
    assert dispatched[0]["subagent_type"] == expected_agent


@pytest.mark.asyncio
@pytest.mark.parametrize("initial_support", [False, True])
async def test_reused_claude_host_keeps_dispatch_names_across_capability_changes(
  tmp_path, monkeypatch, initial_support,
):
  from contextlib import ExitStack, asynccontextmanager
  from types import SimpleNamespace
  from app import providers, process_groups

  supported = initial_support

  async def supports_effort(data_dir, model, *, provider_id):
    assert provider_id == "claude"
    return supported

  monkeypatch.setattr(providers, "model_supports_effort", supports_effort)
  monkeypatch.setattr(process_groups, "terminate_run_processes", lambda *_a, **_kw: None)
  options = None
  seen = []

  class Host:
    session_id = "host-session"

    async def run_turn(self, turn, on_started):
      agent = options.agents[turn.spec["subagent_type"]]
      seen.append(agent.effort)
      turn.finish("completed")

  @asynccontextmanager
  async def lease(key, factory):
    nonlocal options
    if options is None:
      host = factory()
      with ExitStack() as stack:
        options = host._options_factory(host, None, stack)
    yield Host()

  monkeypatch.setattr(helper_hosts.MANAGER, "lease", lease)
  for support in (initial_support, not initial_support):
    supported = support
    result = await claude_host.run_claude_host_turn(
      user_message="inspect", session_id=None, base_env={"TMPDIR": str(tmp_path)},
      chat_id="capability-test", skill_text="", bc=None, agent_settings=None,
      skills_enabled=False,
      run_policy=SimpleNamespace(model="claude-live", effort="high", scope="write"),
      connector_plan=None,
      helper_host_key=helper_hosts.HostKey("parent", "claude", str(tmp_path), "setup"),
      data_dir=str(tmp_path),
    )
    assert result["error"] is None

  assert seen == (["high", None] if initial_support else [None, None])


@pytest.mark.asyncio
async def test_stop_while_claude_helper_host_starts_never_dispatches_the_turn(
  tmp_path, monkeypatch,
):
  """A Stop during host start found no handle; the stale turn must not run unseen."""
  from contextlib import asynccontextmanager
  from app import process_groups, providers
  from app.runner_registry import RunnerKind, registry

  chat_id = "stop-during-helper-host-start"
  dispatched = []
  reaped = []

  class Host:
    session_id = "host-session"

    async def run_turn(self, turn, on_started):
      dispatched.append(turn.spec)
      turn.finish("completed")

  @asynccontextmanager
  async def lease(key, factory):
    # What Stop does while the host starts and no handle is registered yet.
    registry.bump_generation(chat_id)
    yield Host()

  async def supports_effort(data_dir, model, *, provider_id):
    return True

  monkeypatch.setattr(providers, "model_supports_effort", supports_effort)
  monkeypatch.setattr(helper_hosts.MANAGER, "lease", lease)
  monkeypatch.setattr(
    process_groups, "terminate_run_processes",
    lambda marker, **_kw: reaped.append(marker),
  )
  run_gen = registry.bump_generation(chat_id)
  try:
    result = await claude_host.run_claude_host_turn(
      user_message="inspect", session_id=None,
      base_env={"TMPDIR": str(tmp_path), "MOBIUS_RUN_MARKER": "m-stale"},
      chat_id=chat_id, skill_text="", bc=None, agent_settings=None,
      skills_enabled=False, run_policy=None, connector_plan=None,
      helper_host_key=helper_hosts.HostKey("parent", "claude", str(tmp_path), "setup"),
      data_dir=str(tmp_path), run_generation=run_gen,
    )

    assert result["prompt_sent"] is False
    assert result["error"] is None
    assert dispatched == []
    assert registry.get_handle(chat_id, RunnerKind.CLAUDE_SDK) is None
    assert not list(tmp_path.glob(".helper-turn-*.env"))
    assert reaped == ["m-stale"]
  finally:
    registry.forget(chat_id)


def test_codex_host_death_observation_survives_sdk_and_counter_changes(monkeypatch):
  from types import SimpleNamespace

  count = 4
  monkeypatch.setattr(helper_hosts, "cgroup_oom_kill_count", lambda: count)
  sync = SimpleNamespace(_proc=SimpleNamespace(poll=lambda: -9))
  host = helper_hosts.CodexHelperHost(_key(), sdk={}, config=None)
  host.client = SimpleNamespace(_client=SimpleNamespace(_sync=sync))
  assert not host.alive
  evidence = host.exit_evidence
  sync._proc = None
  count = 5
  assert not host.alive
  assert host.exit_evidence is evidence
  assert evidence.was_oom_killed(3)
  assert not evidence.was_oom_killed(4)


@pytest.mark.asyncio
async def test_cold_app_messages_helper_never_discovers_the_owners_claude_catalog(
  tmp_path, monkeypatch,
):
  from contextlib import asynccontextmanager
  from types import SimpleNamespace
  from app import providers, process_groups

  provider_id = "app-4242"
  model = "example/flash"
  monkeypatch.setitem(providers.PROVIDERS, provider_id, providers.AppModelProvider(4242, {
    "name": "Example", "protocol": "anthropic_messages",
    "default_model": model,
    "models": [{"id": model, "label": "Flash", "effort_levels": ["high"]}],
  }))
  monkeypatch.setattr(providers, "_model_registry_cache", {})

  async def unexpected_discovery(*args, **kwargs):
    pytest.fail("an app helper must not discover the owner's native provider catalog")

  monkeypatch.setattr(providers, "_fetch_model_entries", unexpected_discovery)
  dispatched = []

  class Host:
    session_id = "host-session"

    async def run_turn(self, turn, on_started):
      dispatched.append(turn.spec)
      turn.finish("completed")

  @asynccontextmanager
  async def lease(key, factory):
    assert key.provider_id == provider_id
    yield Host()

  monkeypatch.setattr(helper_hosts.MANAGER, "lease", lease)
  monkeypatch.setattr(process_groups, "terminate_run_processes", lambda *_a, **_kw: None)
  result = await claude_host.run_claude_host_turn(
    user_message="inspect", session_id=None, base_env={"TMPDIR": str(tmp_path)},
    chat_id="app-effort-test", skill_text="", bc=None, agent_settings=None,
    skills_enabled=False,
    run_policy=SimpleNamespace(model=model, effort="high", scope="write"),
    connector_plan=None,
    helper_host_key=helper_hosts.HostKey("parent", provider_id, str(tmp_path), "setup"),
    data_dir=str(tmp_path),
  )
  assert result["error"] is None
  assert dispatched[0]["subagent_type"] == "mobius-helper-high"
  assert providers._model_registry_cache == {}


def test_message_dispatch_uses_required_recipient_not_optional_summary(tmp_path):
  host = _claude_host(tmp_path)
  turn = _turn(tmp_path, dispatch_id='message-id')
  turn.kind = 'message'
  turn.spec = {'to': 'actual-agent', 'message': 'Approved bounded follow-up'}
  host._turn_by_dispatch[turn.dispatch_id] = turn
  host._specs[turn.dispatch_id] = turn.spec
  # Neither a mismatched tool nor optional presentation text may consume it.
  for tool, data in [('Agent', {'description': turn.dispatch_id}),
                     ('SendMessage', {'to': 'foreign', 'summary': turn.dispatch_id})]:
    refused = host._dispatcher_call(tool, data, 'bad')
    assert refused['hookSpecificOutput']['permissionDecision'] == 'deny'
    assert turn.dispatch_id in host._specs
  accepted = host._dispatcher_call('SendMessage',
      {'to': turn.dispatch_id, 'message': turn.dispatch_id}, 'good')
  assert accepted['hookSpecificOutput']['updatedInput'] == turn.spec
  assert host._turn_by_tool_use['good'] is turn
  assert host._dispatcher_call('SendMessage', {'to': turn.dispatch_id}, 'again')[
      'hookSpecificOutput']['permissionDecision'] == 'deny'
  turn.env_file.remove()


def test_dispatcher_reaching_for_a_look_alike_tool_is_told_how_to_resume(tmp_path):
  # Live, the Haiku dispatcher answered MESSAGE with Möbius's own
  # send_agent_message (always loaded) instead of loading the deferred
  # SendMessage, so every follow-up, including answers, never started.
  host = _claude_host(tmp_path)
  turn = _turn(tmp_path, dispatch_id='message-id')
  turn.kind = 'message'
  turn.spec = {'to': 'actual-agent', 'message': 'The answer'}
  host._turn_by_dispatch[turn.dispatch_id] = turn
  host._specs[turn.dispatch_id] = turn.spec
  refused = host._dispatcher_call(
      'mcp__mobius_control__send_agent_message',
      {'recipients': [turn.dispatch_id], 'body': turn.dispatch_id}, 'wrong')
  output = refused['hookSpecificOutput']
  assert output['permissionDecision'] == 'deny'
  assert 'SendMessage' in output['permissionDecisionReason']
  assert 'select:SendMessage' in output['permissionDecisionReason']
  # The refusal consumes nothing, so the corrected call in the same turn works.
  assert turn.dispatch_id in host._specs
  assert host._dispatcher_call('ToolSearch', {'query': 'select:SendMessage'}, 'load') == {}
  accepted = host._dispatcher_call('SendMessage',
      {'to': turn.dispatch_id, 'message': turn.dispatch_id}, 'good')
  assert accepted['hookSpecificOutput']['updatedInput'] == turn.spec
  turn.env_file.remove()


def test_dispatcher_prompt_names_the_builtin_tools_and_how_to_load_sendmessage():
  prompt = claude_host.DISPATCHER_PROMPT
  assert 'built-in SendMessage' in prompt
  assert 'select:SendMessage' in prompt
  assert 'send_agent_message' in prompt  # named as the tool never to use


@pytest.mark.asyncio
@pytest.mark.parametrize('error', ['reply_timeout', 'launch_failed', 'unreachable'])
async def test_follow_up_dispatch_failure_does_not_invent_session_loss(
  tmp_path, monkeypatch, error,
):
  from contextlib import asynccontextmanager
  from app import providers, process_groups
  async def supports(*_, **__):
    return False
  monkeypatch.setattr(providers, 'model_supports_effort', supports)
  monkeypatch.setattr(process_groups, 'terminate_run_processes', lambda *_a, **_kw: None)
  class Host:
    session_id = 'saved-host'
    async def run_turn(self, turn, on_started):
      turn.dispatch_error = error
      turn.summary = 'Some work may have started.'
  @asynccontextmanager
  async def lease(*_):
    yield Host()
  monkeypatch.setattr(helper_hosts.MANAGER, 'lease', lease)
  result = await claude_host.run_claude_host_turn(
      user_message='Continue', session_id='claude-host:saved-host:child:launch',
      base_env={'TMPDIR': str(tmp_path)}, chat_id='dispatch-failure',
      skill_text='', bc=None, agent_settings={}, skills_enabled=False,
      run_policy=None, connector_plan=None, helper_host_key=_key(), data_dir=str(tmp_path))
  assert result['session_id'] == 'claude-host:saved-host:child:launch'
  assert 'DELEGATION_WRITE_REVIEW_REQUIRED' in result['error']
  assert 'will not replay work automatically' in result['error']
  assert ('Some work may have started.' in result['error']) == (error != 'unreachable')
  assert ('could not deliver' in result['error']) == (error == 'unreachable')


@pytest.mark.asyncio
async def test_a_hosted_helper_ends_at_its_own_recorded_question_and_stays_resumable(tmp_path):
  """A hosted helper's recorded question ends only that helper's task, through
  PostToolUse ``continue_: False`` (completed and resumable by SendMessage),
  never ``stop_task`` (unresumable). A receipt its own run did not record, a
  non-control tool, or another helper's question changes nothing."""
  import json as _json
  from types import SimpleNamespace
  host = _claude_host(tmp_path)
  turn = _turn(tmp_path, dispatch_id='asker')
  turn.agent_id = 'asker'
  turn.started.set()
  turn.sink = SimpleNamespace(ends_turn=lambda receipt_id: receipt_id == 'mine')
  host._turn_by_agent['asker'] = host._turn_by_dispatch['asker'] = turn
  stopped = []
  host._client = SimpleNamespace(stop_task=lambda agent: stopped.append(agent))

  def asked(receipt_id, tool='mcp__mobius_control__ask_parent', agent='asker'):
    return {'tool_name': tool, 'agent_id': agent, 'tool_response': [{'type': 'text', 'text': _json.dumps(
      {'state': 'turn_end', 'turn_end_id': receipt_id, 'question_id': 'q-1'})}]}

  ended = await host.post_tool_use(asked('mine'), 'ask-1', {})
  assert ended['continue_'] is False
  assert await host.post_tool_use(asked('not-mine'), 'ask-2', {}) == {}
  assert await host.post_tool_use(asked('mine', tool='Read'), 'echo', {}) == {}
  assert await host.post_tool_use(asked('mine', agent='someone-else'), 'other', {}) == {}
  turn.done.set()
  assert await host.post_tool_use(asked('mine'), 'late', {}) == {}
  assert stopped == []


@pytest.mark.asyncio
@pytest.mark.parametrize('outcome', ['success', 'refusal', 'foreign', 'interrupted', 'failure'])
async def test_hosted_claude_script_question_stops_only_at_its_own_successful_receipt(tmp_path, outcome):
  import json
  from types import SimpleNamespace
  host = _claude_host(tmp_path)
  turn = _turn(tmp_path, dispatch_id='script-asker')
  turn.agent_id = 'script-asker'
  turn.started.set()
  turn.sink = SimpleNamespace(ends_turn=lambda receipt_id: receipt_id == 'mine')
  host._turn_by_agent['script-asker'] = host._turn_by_dispatch['script-asker'] = turn
  stopped = []
  host._client = SimpleNamespace(stop_task=lambda agent: stopped.append(agent))
  receipt = {'state': 'turn_end', 'turn_end_id': 'foreign' if outcome == 'foreign' else 'mine'}
  response = {'stdout': json.dumps(receipt), 'stderr': '', 'interrupted': outcome == 'interrupted'}
  if outcome == 'refusal':
    response['stdout'] = json.dumps({'isError': True, 'content': [receipt]})
  output = await host.post_tool_use({
    'hook_event_name': 'PostToolUseFailure' if outcome == 'failure' else 'PostToolUse',
    'tool_name': 'Bash', 'agent_id': 'script-asker', 'tool_response': response,
  }, 'script-question', {})
  if outcome == 'success':
    assert output['continue_'] is False
  else:
    assert output == {}
  assert stopped == []


# ------------------------------------------------- reported failure cause


def test_a_dispatch_that_never_starts_reports_claudes_reason_scrubbed(tmp_path):
  """A bare "could not start" left the parent unable to judge a retry: the
  dispatcher's own last reply reaches the result, with secrets scrubbed."""
  host = _claude_host(tmp_path)
  secret = "sk-ant-" + "a" * 40

  class _OverloadedDispatcher:
    async def query(self, line):
      host.dispatcher_last = f"server_error: API Error: 529 Overloaded key={secret}"
      from claude_agent_sdk.types import UserMessage
      host._on_dispatcher_user_message(UserMessage(content=line, origin=None))
      host._dispatcher_replied()

  host._client = _OverloadedDispatcher()
  turn = _turn(tmp_path)
  asyncio.run(host.run_turn(turn))

  assert turn.dispatch_error == "not_called"
  assert "No work was launched" in turn.summary
  assert "Claude reported: server_error: API Error: 529 Over-loaded" in turn.summary
  assert secret not in turn.summary


def test_a_failed_dispatch_never_reports_a_previous_requests_reply(tmp_path):
  host = _claude_host(tmp_path)
  host.dispatcher_last = "a sibling helper's earlier reply"

  class _SilentDispatcher:
    async def query(self, line):
      from claude_agent_sdk.types import UserMessage
      host._on_dispatcher_user_message(UserMessage(content=line, origin=None))
      host._dispatcher_replied()

  host._client = _SilentDispatcher()
  turn = _turn(tmp_path)
  asyncio.run(host.run_turn(turn))

  assert turn.dispatch_error == "not_called"
  assert "Claude reported" not in turn.summary


def test_a_host_that_dies_reports_the_tail_of_its_stderr(tmp_path):
  host = _claude_host(tmp_path)
  host.stderr_tail = ["noise " * 200, "Error: ENOSPC: no space left on device"]
  turn = _turn(tmp_path)
  host._turn_by_dispatch = {"d1": turn}
  host._fail_open_turns()

  assert turn.summary.startswith("The helper host stopped unexpectedly.")
  assert turn.summary.endswith("ENOSPC: no space left on device")
  assert len(turn.summary) < 600


def test_a_helper_host_that_cannot_start_returns_claudes_reason(tmp_path, monkeypatch):
  """A start failure used to escape as a bare exception with no stderr."""
  import claude_agent_sdk
  from contextlib import asynccontextmanager
  from app import process_groups

  class _FailingClient:
    def __init__(self, options):
      self.host = options

    async def connect(self):
      self.host.stderr_tail.append("Error: Invalid API key · Please run /login")
      raise RuntimeError("Command failed with exit code 1")

  @asynccontextmanager
  async def lease(_key, factory):
    host = factory()
    await host.start()
    yield host

  monkeypatch.setattr(claude_agent_sdk, "ClaudeSDKClient", _FailingClient)
  monkeypatch.setattr(
    claude_host, "_host_options", lambda **_kw: lambda host, _resume, _stack: host,
  )
  monkeypatch.setattr(helper_hosts.MANAGER, "lease", lease)
  monkeypatch.setattr(process_groups, "terminate_run_processes", lambda *a, **k: 0)

  result = asyncio.run(claude_host.run_claude_host_turn(
    user_message="task", session_id=None,
    base_env={"CHAT_ID": "child", "TMPDIR": str(tmp_path)},
    chat_id="child", skill_text="helper", bc=None, agent_settings=None,
    skills_enabled=False, run_policy=None, connector_plan=None,
    helper_host_key=_key(), data_dir=str(tmp_path),
  ))

  assert result["error"].startswith("The helper host could not start this helper.")
  assert "exit code 1" in result["error"]
  assert "Invalid API key" in result["error"]


@pytest.mark.parametrize("dispatch_error, summary", [
  ("reply_timeout", "Claude did not confirm this helper request in time. "
                    "Some work may have started; Möbius will not replay it automatically."),
  ("launch_failed", "Claude failed to dispatch this helper request. "
                    "Möbius will not replay it automatically."),
])
@pytest.mark.parametrize("cause", [
  "rate_limit: API Error: Repeated 529 Overloaded errors",
  "API Error: 429 Too Many Requests",
  "You've hit your weekly limit · resets 3pm (UTC)",
  "usage_limit reached; quota exhausted",
  "The selected model is at capacity",
])
def test_a_reported_cause_never_makes_a_no_replay_failure_a_retried_limit(
  tmp_path, dispatch_error, summary, cause,
):
  """chat._park_exit parks (and the sweep later resumes) any failure whose
  text reads as a limit or a busy model. A failure that may already have
  started work must not be replayed because Claude's reason mentioned one."""
  from app import chat

  text = claude_host.with_reported_cause(summary, cause)
  assert "Claude reported:" in text
  assert classify_provider_error(text) is ProviderErrorKind.OTHER
  assert not chat._is_model_capacity_error_text(text)

  events = []
  sink = type("Sink", (), {"publish": lambda _self, event: events.append(event)})()
  assert chat._park_exit(sink, {"error": text}, text)["parked"] is False


def test_a_start_failure_reports_only_the_attempt_that_failed(tmp_path, monkeypatch):
  """A saved session that no longer resumes leaves "No conversation found" on
  stderr; the fresh attempt's own failure must not be blamed on it."""
  import claude_agent_sdk

  attempts = []

  class _Client:
    def __init__(self, host):
      self.host = host

    async def connect(self):
      attempts.append(list(self.host.stderr_tail))
      line = "No conversation found" if not attempts[1:] else "Error: Invalid API key"
      self.host.stderr_tail.append(line)
      raise RuntimeError("exit code 1")

  monkeypatch.setattr(claude_agent_sdk, "ClaudeSDKClient", _Client)
  host = claude_host.ClaudeHelperHost(
    _key(), options_factory=lambda host, _resume, _stack: host,
    session_file=tmp_path / "host.json",
  )
  (tmp_path / "host.json").write_text('{"session_id": "gone"}')

  with pytest.raises(claude_host.HelperHostStartError) as raised:
    asyncio.run(host.start())

  assert attempts == [[], []]
  assert "Invalid API key" in str(raised.value)
  assert "No conversation found" not in str(raised.value)


def test_the_dispatcher_reply_is_recorded_only_after_this_requests_echo(tmp_path):
  """An injected turn (a sibling's task notification) answered before this
  request's echo is not this request's reply."""
  from claude_agent_sdk.types import AssistantMessage, TextBlock, UserMessage

  host = _claude_host(tmp_path)
  host._dispatcher_turn = _turn(tmp_path)

  def reply(text):
    return AssistantMessage(content=[TextBlock(text=text)], model="claude")

  class _Stream:
    async def receive_messages(self):
      yield reply("a sibling's notification reply")
      assert host.dispatcher_last is None
      yield UserMessage(content="SPAWN d1", origin=None)
      yield reply("this request's reply")

  host._client = _Stream()
  asyncio.run(host._read())
  assert host.dispatcher_last == "this request's reply"
