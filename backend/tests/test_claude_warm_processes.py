"""A top-level Claude chat's next turn reuses the process its last turn left.

These tests drive ``run_claude_sdk_turn`` with fake SDK clients (no CLI, no
model). ``test_claude_warm_process_e2e`` proves the same against the real
bundled CLI and control server with a scripted fake model.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from claude_agent_sdk import ProcessError

from app import (
  agent_admission, chat as chat_mod, claude_sdk_runner, claude_warm, providers,
  tracing,
)
from app.claude_sdk_runner import run_claude_sdk_turn
from app.helper_hosts import CALLER_ENV_ARGUMENT, load_env_file
from app.runner_registry import RunnerKind, registry
from tests.test_claude_sdk_runner import (
  _ChatBus,
  _FakeClient,
  _ignore_session_persistence,
  _install_fake_client,
  _success_result,
)


class _WarmClient(_FakeClient):
  """A fake connected client that can serve several turns."""

  def __init__(self, options):
    super().__init__(options)
    self.connects = 0
    self.alive = True
    self.models: list = []
    self.seen_identities: list[dict] = []

  async def connect(self):
    self.connects += 1

  async def set_model(self, model):
    self.models.append(model)

  async def receive_response(self):
    # One Bash call per turn, through the hooks the CLI registered at connect.
    for matcher in self.options.hooks.get("PreToolUse", []):
      if matcher.matcher == claude_sdk_runner._TURN_IDENTITY_MATCHER:
        decision = await matcher.hooks[0](
          {"tool_name": "Bash", "tool_input": {"command": "echo hi"}}, "t1", {},
        )
        command = decision["hookSpecificOutput"]["updatedInput"]["command"]
        env_file = command.split(" ", 2)[1].strip("'")
        self.seen_identities.append(load_env_file(env_file))
    yield _success_result()


@pytest.fixture
def warm(monkeypatch):
  """Keep processes for the next turn, with deterministic health and resources."""
  monkeypatch.setenv(claude_warm.WARM_PROCESSES_ENV, "2")
  monkeypatch.setenv(claude_warm.WARM_IDLE_SECONDS_ENV, "60")
  monkeypatch.setattr(claude_sdk_runner, "client_is_idle", lambda client: client.alive)
  monkeypatch.setattr(claude_warm, "client_is_idle", lambda client: client.alive)

  async def resources_allow():
    return True

  monkeypatch.setattr(claude_warm, "resources_allow_parking", resources_allow)
  catalogue = {"tools": []}
  monkeypatch.setattr(claude_sdk_runner, "_app_tool_catalogue", lambda: catalogue)
  monkeypatch.setattr(claude_sdk_runner, "_persist_session_id", _ignore_session_persistence)
  pool = claude_warm.WarmPool()
  monkeypatch.setattr(claude_warm, "POOL", pool)
  clients = _install_fake_client(monkeypatch, _WarmClient)
  state = type("Warm", (), {"clients": clients, "pool": pool, "catalogue": catalogue})
  yield state
  # Fake clients hold no process; the test's loop is already closed.
  for process in list(pool._parked.values()):
    if process._idle_timer is not None:
      process._idle_timer.cancel()
  pool._parked.clear()
  pool._live.clear()


def _env(tmp_path: Path, turn: int) -> dict[str, str]:
  scratch = tmp_path / "scratch"
  scratch.mkdir(exist_ok=True)
  return {
    "PATH": "/usr/bin", "CHAT_ID": "chat-a", "TMPDIR": str(scratch),
    "AGENT_TOKEN": f"agent-token-{turn}", "MOBIUS_RUN_TOKEN": f"run-{turn}",
    "MOBIUS_RUN_MARKER": f"marker-{turn}",
  }


async def _turn(tmp_path, chat_id="chat-a", *, turn=1, session_id="sess-1", **kwargs):
  kwargs.setdefault("skill_text", "system")
  result = await run_claude_sdk_turn(
    user_message=f"message {turn}", session_id=session_id,
    base_env=kwargs.pop("base_env", None) or _env(tmp_path, turn), cwd="/tmp",
    chat_id=chat_id, bc=_ChatBus(), **kwargs,
  )
  await claude_sdk_runner.join_claude_releases(timeout=5)
  return result


@pytest.mark.asyncio
async def test_the_reply_is_handed_back_before_the_compaction_size_is_asked(
  warm, tmp_path, monkeypatch,
):
  answer = asyncio.Event()
  asked = []

  async def slow_usage(self):
    asked.append(self)
    await answer.wait()
    return {"maxTokens": 400_000, "autocompactSource": "experiment"}

  monkeypatch.setattr(_WarmClient, "get_context_usage", slow_usage, raising=False)
  monkeypatch.setattr(providers, "_reported_compact_windows", {})
  first = await asyncio.wait_for(
    _turn(tmp_path, agent_settings={"model": "claude-opus-5-5"}), timeout=2,
  )
  second = await asyncio.wait_for(
    _turn(tmp_path, turn=2, agent_settings={"model": "claude-opus-5-5"}), timeout=2,
  )
  [client] = warm.clients
  assert first["error"] is None and second["error"] is None
  assert asked and client.connects == 1 and not providers._reported_compact_windows
  answer.set()
  await asyncio.gather(*claude_sdk_runner._compact_window_queries)
  assert providers._reported_compact_windows["claude-opus-5-5"][0] == 400_000


@pytest.mark.asyncio
async def test_second_turn_of_a_chat_reuses_its_process_and_skips_connect(warm, tmp_path, monkeypatch):
  spans: list[tuple[str, dict]] = []
  real_span = tracing.span

  def recording_span(name, attributes=None):
    spans.append((name, dict(attributes or {})))
    return real_span(name, attributes)

  monkeypatch.setattr(tracing, "span", recording_span)
  first = await _turn(tmp_path, session_id=None, turn=1)
  assert first["error"] is None and first["session_id"] == "sess-1"
  [client] = warm.clients
  assert not client.disconnected and warm.pool.parked_chat_ids() == ["chat-a"]

  second = await _turn(tmp_path, session_id="sess-1", turn=2)

  assert second["error"] is None
  assert warm.clients == [client] and client.connects == 1
  assert client.queries == ["message 1", "message 2"]
  connects = [attrs for name, attrs in spans if name == "claude.connect"]
  assert [attrs["mobius.claude.process"] for attrs in connects] == ["fresh", "reused"]
  assert connects[1]["mobius.claude.warm"] == "reused"


@pytest.mark.parametrize("change", [
  "system prompt", "effort", "app tools", "session reset", "ultracode",
])
@pytest.mark.asyncio
async def test_a_changed_configuration_starts_a_fresh_process(warm, tmp_path, monkeypatch, change):
  async def effort_supported(*_args, **_kwargs):
    return True

  from app import providers
  monkeypatch.setattr(providers, "model_supports_effort", effort_supported)
  await _turn(tmp_path, session_id=None, agent_settings={"effort": "low"})
  [first] = warm.clients
  kwargs = {"agent_settings": {"effort": "low"}}
  session_id = "sess-1"
  if change == "system prompt":
    kwargs["skill_text"] = "a newer constitution"
  elif change == "effort":
    kwargs["agent_settings"] = {"effort": "high"}
  elif change == "app tools":
    warm.catalogue["tools"] = [{"name": "notes_add", "description": "", "inputSchema": {}}]
  elif change == "session reset":
    session_id = None
  elif change == "ultracode":
    kwargs["agent_settings"] = {"effort": "ultracode"}

  await _turn(tmp_path, session_id=session_id, turn=2, **kwargs)

  assert len(warm.clients) == 2 and warm.clients[1].connects == 1
  assert first.disconnected and first.queries == ["message 1"]


@pytest.mark.asyncio
async def test_a_model_change_starts_a_fresh_process(warm, tmp_path):
  await _turn(tmp_path, session_id=None, agent_settings={"model": "claude-opus-5"})
  [first] = warm.clients
  result = await _turn(tmp_path, turn=2, agent_settings={"model": "claude-sonnet-5"})

  assert result["error"] is None and len(warm.clients) == 2
  assert first.disconnected and first.models == [] and first.queries == ["message 1"]
  second = warm.clients[1]
  assert second.options.model == "claude-sonnet-5" and second.queries == ["message 2"]


@pytest.mark.asyncio
async def test_a_turn_cancelled_while_its_process_is_being_parked_closes_it(warm, tmp_path, monkeypatch):
  checking = asyncio.Event()
  answer = asyncio.Event()

  async def slow_resource_check():
    checking.set()
    await answer.wait()
    return True

  monkeypatch.setattr(claude_warm, "resources_allow_parking", slow_resource_check)
  turn = asyncio.create_task(_turn(tmp_path, session_id=None))
  await checking.wait()
  turn.cancel()
  answer.set()
  with pytest.raises(asyncio.CancelledError):
    await turn
  await claude_sdk_runner.join_claude_releases(timeout=5)

  [client] = warm.clients
  assert client.disconnected
  assert warm.pool.parked_chat_ids() == [] and not warm.pool.holds_live_process()


async def _stop_while_paused(client, resume: asyncio.Event) -> bool:
  """Press the real Stop while a turn is paused; whether its process was closed
  by the time Stop returned."""
  async def stop() -> bool:
    await chat_mod.stop_chat_for("chat-a")
    return client.disconnected

  stopping = asyncio.create_task(stop())
  # Let Stop reach the turn (or return without finding it) before it resumes.
  for _ in range(200):
    handle = registry.get_handle("chat-a", RunnerKind.CLAUDE_SDK)
    if stopping.done() or (handle is not None and handle.interrupt_requested):
      break
    await asyncio.sleep(0.01)
  resume.set()
  return await stopping


def _killable_process_group(monkeypatch, pgid: int) -> asyncio.Event:
  """A fake CLI process group ``pgid``: the returned event is set once a hard
  stop signals that group (and only that one)."""
  loop = asyncio.get_running_loop()
  killed = asyncio.Event()

  def terminate(group, run_marker):
    if group == pgid:
      loop.call_soon_threadsafe(killed.set)
    return True

  monkeypatch.setattr(claude_sdk_runner, "_claude_process_group_id", lambda client: pgid)
  monkeypatch.setattr(claude_sdk_runner, "lower_process_group_priority", lambda *a, **k: True)
  monkeypatch.setattr(claude_sdk_runner, "_terminate_claude_processes", terminate)
  return killed


@pytest.mark.asyncio
async def test_stop_during_a_reused_turns_control_check_ends_its_process(warm, tmp_path, monkeypatch):
  # The kept CLI holds no turn's run marker, and its control-tools check never
  # answers by itself: only a hard stop of its known group can end the turn.
  killed = _killable_process_group(monkeypatch, 4242)
  await _turn(tmp_path, session_id=None)
  [client] = warm.clients
  checking = asyncio.Event()

  async def get_mcp_status():
    checking.set()
    await killed.wait()
    raise ConnectionError("CLI exited")

  client.get_mcp_status = get_mcp_status
  turn = asyncio.create_task(_turn(tmp_path, turn=2))
  await checking.wait()

  outcome = await chat_mod.stop_chat_for("chat-a")
  assert outcome.stopped and killed.is_set() and client.disconnected
  await turn
  assert client.queries == ["message 1"]
  assert warm.pool.parked_chat_ids() == [] and not warm.pool.holds_live_process()


@pytest.mark.asyncio
async def test_stop_while_a_kept_mode_process_connects_ends_it(warm, tmp_path, monkeypatch):
  killed = _killable_process_group(monkeypatch, 4343)
  connecting = asyncio.Event()

  async def connect(self):
    connecting.set()
    await killed.wait()
    raise ConnectionError("CLI exited")

  monkeypatch.setattr(_WarmClient, "connect", connect)
  turn = asyncio.create_task(_turn(tmp_path, session_id=None))
  await connecting.wait()

  outcome = await chat_mod.stop_chat_for("chat-a")
  assert outcome.stopped and killed.is_set()
  await turn
  [client] = warm.clients
  assert client.disconnected and client.queries == []
  assert warm.pool.parked_chat_ids() == [] and not warm.pool.holds_live_process()


@pytest.mark.asyncio
async def test_stop_while_a_finished_turn_checks_room_to_park_closes_it_before_returning(
  warm, tmp_path, monkeypatch,
):
  checking, resume = asyncio.Event(), asyncio.Event()

  async def paused_resource_check():
    checking.set()
    await resume.wait()
    return True

  monkeypatch.setattr(claude_warm, "resources_allow_parking", paused_resource_check)
  turn = asyncio.create_task(_turn(tmp_path, session_id=None))
  await checking.wait()
  [client] = warm.clients

  assert await _stop_while_paused(client, resume)
  await turn
  assert warm.pool.parked_chat_ids() == [] and not warm.pool.holds_live_process()


@pytest.mark.asyncio
async def test_stop_whose_turn_ends_while_it_prepares_joins_the_process_close(
  warm, tmp_path, monkeypatch,
):
  # Stop has fenced the turn but still waits for its own prepare step when the
  # parking check finishes: the turn ends by itself and closes its process in
  # the background. Stop's success must still mean that process has gone.
  checking, resume = asyncio.Event(), asyncio.Event()

  async def paused_resource_check():
    checking.set()
    await resume.wait()
    return True

  monkeypatch.setattr(claude_warm, "resources_allow_parking", paused_resource_check)
  turn = asyncio.create_task(_turn(tmp_path, session_id=None))
  await checking.wait()
  [client] = warm.clients
  handle = registry.get_handle("chat-a", RunnerKind.CLAUDE_SDK)

  async def slow_disconnect():
    await asyncio.sleep(0.2)
    client.disconnected = True

  client.disconnect = slow_disconnect
  real_await_ack = chat_mod._await_ack
  prepared = False

  async def ack_once_the_turn_finished(future):
    nonlocal prepared
    if not prepared:
      prepared = True
      resume.set()
      await asyncio.wait_for(asyncio.shield(handle._finished), timeout=5)
    return await real_await_ack(future)

  monkeypatch.setattr(chat_mod, "_await_ack", ack_once_the_turn_finished)
  outcome = await chat_mod.stop_chat_for("chat-a")

  assert prepared and outcome.stopped and client.disconnected
  await turn
  assert warm.pool.parked_chat_ids() == [] and not warm.pool.holds_live_process()


@pytest.mark.asyncio
async def test_a_process_whose_control_tools_never_became_ready_is_not_kept(
  warm, tmp_path, monkeypatch,
):
  async def get_mcp_status(self):
    raise ConnectionError("control server pending")

  monkeypatch.setattr(_WarmClient, "get_mcp_status", get_mcp_status, raising=False)
  result = await _turn(tmp_path, session_id=None)

  [client] = warm.clients
  assert result["error"] is None and client.queries == ["message 1"]
  assert client.disconnected and warm.pool.parked_chat_ids() == []


@pytest.mark.asyncio
async def test_a_session_reset_closes_the_kept_process_before_the_new_one_starts(
  warm, tmp_path, monkeypatch,
):
  await _turn(tmp_path, session_id=None)
  [old] = warm.clients
  old_closed_at_connect: list[bool] = []
  real_connect = _WarmClient.connect

  async def connect(self):
    old_closed_at_connect.append(old.disconnected)
    await real_connect(self)

  monkeypatch.setattr(_WarmClient, "connect", connect)
  # Compaction cleared the session: the next turn starts a fresh one with
  # one-time startup context, so its own process will not be kept either.
  await _turn(tmp_path, turn=2, session_id=None, session_start_context="<startup/>")

  assert old_closed_at_connect == [True]
  assert old.queries == ["message 1"] and warm.clients[1].queries == ["message 2"]
  assert warm.pool.parked_chat_ids() == [] and not warm.pool.holds_live_process()


@pytest.mark.parametrize("value", ["inf", "1e309", "-inf", "nan"])
@pytest.mark.asyncio
async def test_a_non_finite_warm_setting_falls_back_to_its_default(warm, tmp_path, monkeypatch, value):
  monkeypatch.setenv(claude_warm.WARM_PROCESSES_ENV, value)
  monkeypatch.setenv(claude_warm.WARM_IDLE_SECONDS_ENV, value)
  assert claude_warm.capacity() == claude_warm.DEFAULT_WARM_PROCESSES
  assert claude_warm.idle_seconds() == claude_warm.DEFAULT_IDLE_SECONDS

  result = await _turn(tmp_path, session_id=None, session_start_context="<startup/>")
  assert result["error"] is None

  # Zero still turns reuse off.
  monkeypatch.setenv(claude_warm.WARM_PROCESSES_ENV, "0")
  assert not claude_warm.enabled()


@pytest.mark.asyncio
async def test_each_turn_carries_its_own_identity_never_the_previous_ones(warm, tmp_path):
  await _turn(tmp_path, session_id=None, turn=1)
  await _turn(tmp_path, turn=2)

  [client] = warm.clients
  process_env = client.options.env
  for secret in ("AGENT_TOKEN", "MOBIUS_RUN_TOKEN", "MOBIUS_RUN_MARKER"):
    assert secret not in process_env
  assert process_env["TMPDIR"] == str(tmp_path / "scratch")
  first, second = client.seen_identities
  assert (first["AGENT_TOKEN"], first["MOBIUS_RUN_TOKEN"]) == ("agent-token-1", "run-1")
  assert (second["AGENT_TOKEN"], second["MOBIUS_RUN_TOKEN"]) == ("agent-token-2", "run-2")
  assert "agent-token-1" not in repr(second) and "run-1" not in repr(second)
  # Each turn's file is gone with its turn.
  assert not list((tmp_path / "scratch").glob(".helper-turn-*.env"))


@pytest.mark.asyncio
async def test_a_kept_process_lists_the_helper_providers_and_a_new_list_restarts_it(warm, tmp_path):
  """Its control server lists spawn_agent's providers from the process env."""
  def env(turn, providers):
    return {**_env(tmp_path, turn), "MOBIUS_HELPER_PROVIDERS": providers}

  await _turn(tmp_path, session_id=None, turn=1, base_env=env(1, "claude,codex"))
  await _turn(tmp_path, turn=2, base_env=env(2, "claude,codex"))
  [client] = warm.clients
  assert client.options.env["MOBIUS_HELPER_PROVIDERS"] == "claude,codex"
  # Each call is still checked against the turn's own list.
  assert client.seen_identities[-1]["MOBIUS_HELPER_PROVIDERS"] == "claude,codex"

  await _turn(tmp_path, turn=3, base_env=env(3, "claude,codex,app-7"))
  assert len(warm.clients) == 2 and client.disconnected
  assert warm.clients[1].options.env["MOBIUS_HELPER_PROVIDERS"] == "claude,codex,app-7"


@pytest.mark.asyncio
async def test_a_parked_process_refuses_anything_the_cli_starts_on_its_own(warm, tmp_path):
  await _turn(tmp_path, session_id=None)
  [client] = warm.clients
  hooks = client.options.hooks
  identity = next(
    m for m in hooks["PreToolUse"] if m.matcher == claude_sdk_runner._TURN_IDENTITY_MATCHER
  )
  bash = await identity.hooks[0]({"tool_name": "Bash", "tool_input": {"command": "id"}}, None, {})
  assert bash["hookSpecificOutput"]["permissionDecision"] == "deny"
  prompt = await hooks["UserPromptSubmit"][0].hooks[0]({}, None, {})
  assert prompt["continue_"] is False

  # Having acted on its own, it is not reused.
  await _turn(tmp_path, turn=2)
  assert len(warm.clients) == 2 and client.disconnected


@pytest.mark.asyncio
async def test_control_calls_are_stamped_with_the_turns_env_file(warm, tmp_path):
  hook = claude_sdk_runner._turn_identity_hook("/scratch/.turn.env")
  stamped = await hook({
    "tool_name": "mcp__mobius_control__list_agents",
    "tool_input": {CALLER_ENV_ARGUMENT: "/elsewhere/other.env"},
  }, None, {})
  assert stamped["hookSpecificOutput"]["updatedInput"] == {
    CALLER_ENV_ARGUMENT: "/scratch/.turn.env",
  }
  assert await hook({"tool_name": "Read", "tool_input": {}}, None, {}) == {"continue_": True}


@pytest.mark.asyncio
async def test_stop_on_an_idle_chat_evicts_its_kept_process(warm, tmp_path):
  await _turn(tmp_path, session_id=None)
  [client] = warm.clients
  await chat_mod.stop_chat_for("chat-a")
  await claude_sdk_runner.join_claude_releases(timeout=5)
  assert client.disconnected and warm.pool.parked_chat_ids() == []


@pytest.mark.asyncio
async def test_stop_during_a_reused_turn_closes_the_process(warm, tmp_path):
  await _turn(tmp_path, session_id=None)
  [client] = warm.clients
  stopped: list[bool] = []

  async def stopping_response():
    handle = registry.get_handle("chat-a", RunnerKind.CLAUDE_SDK)
    stopped.append(await handle.stop(timeout=0.01) or True)
    yield _success_result()

  client.receive_response = stopping_response
  result = await _turn(tmp_path, turn=2)
  assert stopped and result["error"] is None
  assert client.disconnected and warm.pool.parked_chat_ids() == []


@pytest.mark.asyncio
async def test_chat_deletion_evicts_its_kept_process(warm, tmp_path):
  await _turn(tmp_path, session_id=None)
  [client] = warm.clients
  chat_mod.mark_chat_deleted("chat-a")
  try:
    await claude_sdk_runner.join_claude_releases(timeout=5)
    assert client.disconnected and warm.pool.parked_chat_ids() == []
  finally:
    registry.forget("chat-a")


@pytest.mark.asyncio
async def test_restart_drain_closes_kept_processes(warm, tmp_path):
  await _turn(tmp_path, session_id=None)
  [client] = warm.clients

  try:
    await chat_mod.drain_all_for_restart(restart_nonce="warm-drain")
  finally:
    registry._admission_closed = False
    chat_mod.draining = False
  assert client.disconnected and warm.pool.parked_chat_ids() == []


@pytest.mark.asyncio
async def test_a_turn_ending_while_admission_is_closed_keeps_nothing(warm, tmp_path):
  lease = registry.acquire_idle_admission_lease()
  assert lease is not None
  try:
    await _turn(tmp_path, session_id=None)
  finally:
    registry.release_admission_lease(lease)
  [client] = warm.clients
  assert client.disconnected and warm.pool.parked_chat_ids() == []


@pytest.mark.asyncio
async def test_idle_timeout_evicts(warm, tmp_path, monkeypatch):
  monkeypatch.setenv(claude_warm.WARM_IDLE_SECONDS_ENV, "0.05")
  await _turn(tmp_path, session_id=None)
  [client] = warm.clients
  await asyncio.sleep(0.1)
  await claude_sdk_runner.join_claude_releases(timeout=5)
  assert client.disconnected and warm.pool.parked_chat_ids() == []


@pytest.mark.asyncio
async def test_warm_cap_evicts_the_least_recently_used(warm, tmp_path):
  await _turn(tmp_path, "chat-a", session_id=None)
  await _turn(tmp_path, "chat-b", session_id=None)
  # chat-a's reuse makes chat-b the least recently used.
  await _turn(tmp_path, "chat-a", turn=2)
  await _turn(tmp_path, "chat-c", session_id=None)

  a, b, c = warm.clients
  assert b.disconnected and not a.disconnected and not c.disconnected
  assert warm.pool.parked_chat_ids() == ["chat-a", "chat-c"]


@pytest.mark.asyncio
async def test_two_chats_never_share_a_process(warm, tmp_path):
  await _turn(tmp_path, "chat-a", session_id=None)
  await _turn(tmp_path, "chat-b", session_id="sess-1")

  a, b = warm.clients
  assert a.queries == ["message 1"] and b.queries == ["message 1"]
  assert warm.pool.parked_chat_ids() == ["chat-a", "chat-b"]


@pytest.mark.asyncio
async def test_a_kept_process_that_died_runs_the_turn_once_in_a_new_process(warm, tmp_path):
  await _turn(tmp_path, session_id=None)
  [dead] = warm.clients

  async def crashed():
    raise ProcessError("Command failed", exit_code=1)
    yield  # pragma: no cover

  dead.receive_response = crashed
  result = await _turn(tmp_path, turn=2)

  assert result["error"] is None and result.get("prompt_sent", True)
  fresh = warm.clients[1]
  assert dead.disconnected
  # The dead process never produced anything for the prompt; the new one got
  # it exactly once.
  assert dead.queries == ["message 1", "message 2"] and fresh.queries == ["message 2"]


@pytest.mark.asyncio
async def test_a_kept_process_failing_after_it_started_the_turn_is_not_retried(warm, tmp_path):
  await _turn(tmp_path, session_id=None)
  [client] = warm.clients
  from tests.test_claude_sdk_runner import _assistant_text

  async def crashed_mid_turn():
    yield _assistant_text("partial")
    raise ProcessError("Command failed", exit_code=1)

  client.receive_response = crashed_mid_turn
  result = await _turn(tmp_path, turn=2)

  assert result["error"] and warm.clients == [client] and client.disconnected


@pytest.mark.asyncio
async def test_a_kept_process_found_dead_is_replaced_before_the_prompt(warm, tmp_path):
  await _turn(tmp_path, session_id=None)
  [dead] = warm.clients
  dead.alive = False
  await _turn(tmp_path, turn=2)
  assert dead.queries == ["message 1"] and dead.disconnected
  assert warm.clients[1].queries == ["message 2"]


@pytest.mark.asyncio
async def test_a_turn_that_compacted_is_not_kept(warm, tmp_path):
  async def compacting_response(self):
    await self.options.hooks["PreCompact"][0].hooks[0]({"trigger": "auto"}, None, {})
    yield _success_result()

  _WarmClient.receive_response, original = compacting_response, _WarmClient.receive_response
  try:
    await _turn(tmp_path, session_id=None)
  finally:
    _WarmClient.receive_response = original
  [client] = warm.clients
  assert client.disconnected and warm.pool.parked_chat_ids() == []


@pytest.mark.asyncio
async def test_delegated_and_disabled_turns_never_keep_a_process(warm, tmp_path, monkeypatch):
  from types import SimpleNamespace

  policy = SimpleNamespace(model=None, effort=None, depth=1, delegation_id="d", provider="claude")
  await _turn(tmp_path, "helper-chat", session_id=None, run_policy=policy)
  monkeypatch.setenv(claude_warm.WARM_PROCESSES_ENV, "0")
  await _turn(tmp_path, "owner-chat", session_id=None)
  helper, owner = warm.clients
  assert helper.disconnected and owner.disconnected
  assert "AGENT_TOKEN" in owner.options.env


@pytest.mark.asyncio
async def test_cli_page_cache_is_dropped_only_once_no_kept_process_remains(warm, tmp_path, monkeypatch):
  advised: list[str] = []

  async def cache_advice(provider):
    advised.append(provider)

  from app import file_cache
  monkeypatch.setattr(file_cache, "reclaim_provider_cache", cache_advice)
  await _turn(tmp_path, "chat-a", session_id=None)
  monkeypatch.setenv(claude_warm.WARM_PROCESSES_ENV, "0")
  # An unkept turn closes while chat-a's process still maps the binary.
  await _turn(tmp_path, "chat-b", session_id=None)
  assert advised == []
  await asyncio.gather(*warm.pool.evict_all("test"))
  assert advised == ["claude"]


@pytest.mark.asyncio
async def test_a_resource_wait_first_closes_kept_processes(warm, tmp_path):
  await _turn(tmp_path, session_id=None)
  [client] = warm.clients
  readings = iter([0.95, 0.5])

  def status(_data_dir):
    return {"pressure": {"memory": {
      "working_set_ratio": next(readings), "critical_at_ratio": 0.9,
    }}}

  deferral = await agent_admission.agent_turn_deferral(
    "/tmp", status_reader=status, holds=agent_admission.TurnStartHolds(),
  )
  assert deferral is None and client.disconnected


@pytest.mark.asyncio
async def test_an_owner_turn_is_measured_again_on_the_owners_line(warm, tmp_path):
  await _turn(tmp_path, session_id=None)
  [client] = warm.clients
  # Past the background line both times, but under the owner's after closing.
  readings = iter([0.95, 0.85])

  def status(_data_dir):
    return {"pressure": {"memory": {
      "working_set_ratio": next(readings), "critical_at_ratio": 0.9,
      "background_at_ratio": 0.8,
    }}}

  deferral = await agent_admission.agent_turn_deferral(
    "/tmp", status_reader=status, owner_turn=True,
    holds=agent_admission.TurnStartHolds(),
  )
  assert deferral is None and client.disconnected


@pytest.mark.asyncio
async def test_each_turn_sets_its_own_out_of_memory_preference(warm, tmp_path, monkeypatch):
  from app.process_groups import AGENT_OOM_SCORE_ADJ, OWNER_TURN_OOM_SCORE_ADJ

  preferences: list[int] = []

  def record_priority(pgid, *, logger, label, oom_score_adj=AGENT_OOM_SCORE_ADJ):
    preferences.append(oom_score_adj)
    return True

  monkeypatch.setattr(claude_sdk_runner, "_claude_process_group_id", lambda client: 4242)
  monkeypatch.setattr(claude_sdk_runner, "lower_process_group_priority", record_priority)
  await _turn(tmp_path, session_id=None, owner_turn=True)
  await _turn(tmp_path, turn=2, owner_turn=False)
  await _turn(tmp_path, turn=3, owner_turn=True)

  [client] = warm.clients
  assert client.connects == 1
  # Each turn's own preference, and the most killable one while parked.
  assert preferences == [
    OWNER_TURN_OOM_SCORE_ADJ, AGENT_OOM_SCORE_ADJ,
    AGENT_OOM_SCORE_ADJ, AGENT_OOM_SCORE_ADJ,
    OWNER_TURN_OOM_SCORE_ADJ, AGENT_OOM_SCORE_ADJ,
  ]


@pytest.mark.asyncio
async def test_a_turn_of_another_lineage_never_reuses_connection_capabilities(warm, tmp_path):
  from app.connectors import ConnectorTurnPlan

  def plan(browser_grant_id):
    return ConnectorTurnPlan(
      claude_servers={"mobius_connector_1_mail": {
        "type": "http", "url": "http://127.0.0.1:9/api/connectors/1/broker",
        "headers": {"Authorization": "Bearer capability"},
      }},
      lineage=(1, 0, browser_grant_id),
    )

  await _turn(tmp_path, session_id=None, connector_plan=plan(None))
  await _turn(tmp_path, turn=2, connector_plan=plan(None))
  # The same chat's next turn comes from a granted browser instead.
  await _turn(tmp_path, turn=3, connector_plan=plan("grant-1"))

  owner_process, grant_process = warm.clients
  assert owner_process.queries == ["message 1", "message 2"]
  assert owner_process.disconnected and grant_process.queries == ["message 3"]


@pytest.mark.asyncio
async def test_a_connection_disabled_and_enabled_again_starts_a_fresh_process(warm, tmp_path):
  from app import connectors
  from tests.test_connectors import _FakeDb, _row

  row = _row(1, "mail", "https://mail.example/mcp")

  def plan():
    return connectors.build_turn_plan(
      _FakeDb([row]), include_owner_connectors=True,
      owner_id=None, owner_epoch=None, browser_grant_id=None,
    )

  await _turn(tmp_path, session_id=None, connector_plan=plan())
  await _turn(tmp_path, turn=2, connector_plan=plan())
  # Disabling and enabling it again rotates its generation, so the
  # capability the kept process holds is no longer accepted by the broker.
  row.capability_id = "rotated-" + "y" * 56
  await _turn(tmp_path, turn=3, connector_plan=plan())

  before, after = warm.clients
  assert before.queries == ["message 1", "message 2"]
  assert before.disconnected and after.queries == ["message 3"]


@pytest.mark.asyncio
async def test_a_process_started_with_one_time_session_context_is_not_kept(warm, tmp_path):
  await _turn(tmp_path, session_id=None, session_start_context="<agent_experience/>")
  # Resumed without that context, the first follow-up's process is kept.
  await _turn(tmp_path, turn=2)
  await _turn(tmp_path, turn=3)

  first, kept = warm.clients
  assert first.disconnected and first.queries == ["message 1"]
  assert kept.queries == ["message 2", "message 3"] and kept.connects == 1


def test_an_owner_chat_keeps_its_first_follow_ups_process_for_later_turns(
  warm, client, auth, db, monkeypatch,
):
  """Through the owner-chat entry point, whose fresh session's first turn
  carries one-time startup context that later turns resume without: that
  turn's process is not kept, and the first follow-up's serves the rest."""
  from app import schemas
  from app.broadcast import create_broadcast
  from tests.goal_fixtures import goal_run as make_run

  monkeypatch.setattr("app.providers.ClaudeProvider.check_auth", lambda self, _d: None)
  monkeypatch.setattr(
    "app.providers.ClaudeProvider.ensure_auth", lambda self, _d: asyncio.sleep(0),
  )
  # The fake client writes no transcript for `--resume` to find.
  monkeypatch.setattr(claude_sdk_runner, "_resumable", lambda *_args: True)
  chat_id = client.post(
    "/api/chats", json={"title": "Warm follow-ups"}, headers=auth,
  ).json()["id"]

  async def owner_turn(turn: int, session_id: str | None) -> None:
    run_token = f"warm-chat-path-{turn}"
    db.add(make_run(
      db, id=run_token, root_run_id=run_token, chat_id=chat_id,
      status="running", provider="claude", provider_execution_admitted=False,
    ))
    db.commit()
    create_broadcast(chat_id)
    await chat_mod._run_chat_impl(
      messages=[schemas.ChatMessage(role="user", content=f"message {turn}")],
      chat_id=chat_id, session_id=session_id, provider_id="claude",
      run_token=run_token, run_gen=chat_mod.current_run_generation(chat_id),
    )
    await claude_sdk_runner.join_claude_releases(timeout=5)

  async def scenario() -> None:
    await owner_turn(1, None)
    assert warm.pool.parked_chat_ids() == []
    await owner_turn(2, "sess-1")
    assert warm.pool.parked_chat_ids() == [chat_id]
    await owner_turn(3, "sess-1")

  asyncio.run(scenario())

  first, kept = warm.clients
  assert first.disconnected and len(first.queries) == 1
  assert len(kept.queries) == 2 and kept.connects == 1 and not kept.disconnected


@pytest.mark.asyncio
async def test_overlapping_admissions_both_join_a_kept_process_close_in_flight(warm, tmp_path):
  await _turn(tmp_path, session_id=None)
  [client] = warm.clients
  closing = asyncio.Event()
  finish_close = asyncio.Event()
  real_disconnect = client.disconnect

  async def paused_disconnect():
    closing.set()
    await finish_close.wait()
    await real_disconnect()

  client.disconnect = paused_disconnect

  def status(_data_dir):
    # Short of memory until the kept process has closed.
    ratio = 0.5 if client.disconnected else 0.95
    return {"pressure": {"memory": {"working_set_ratio": ratio, "critical_at_ratio": 0.9}}}

  holds = agent_admission.TurnStartHolds()
  # The first admission detaches the kept process and waits for its close.
  first = asyncio.create_task(agent_admission.agent_turn_deferral(
    "/tmp", status_reader=status, holds=holds,
  ))
  await closing.wait()
  assert warm.pool.parked_chat_ids() == []
  # The second finds nothing parked, but joins the close still in flight.
  second = asyncio.create_task(agent_admission.require_agent_turn_admission(
    "/tmp", status_reader=status, holds=holds,
  ))
  await asyncio.sleep(0)
  assert not second.done()
  finish_close.set()

  assert await first is None
  hold = await second
  hold.release()
  assert client.disconnected
