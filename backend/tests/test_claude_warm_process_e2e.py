"""Hermetic proof that an owner chat's second turn reuses its Claude process.

Drives ``run_claude_sdk_turn`` with the bundled Claude Code CLI and the real
Möbius control server against the scripted fake Messages API of
``test_claude_subagent_hook_stop_e2e`` (no real model or credential). Each
turn runs one Bash command and one control tool; the fake API also stands in
for the Möbius backend, so it sees which agent token each control call used.
Neither turn carries a fresh session's one-time startup context; through the
owner-chat entry point that first turn is not kept, which
``test_claude_warm_processes`` covers.
"""

from __future__ import annotations

import json
import os
import time

import pytest

from app import claude_sdk_runner, claude_warm
from app.claude_sdk_contract import client_is_idle, transport_process_pid
from app.claude_sdk_runner import run_claude_sdk_turn
from tests.test_claude_subagent_hook_stop_e2e import (
  CLI,
  FakeAnthropic,
  _system_text,
  _tool_results,
  scrub_env,
)

PROBE_SYS = "PROBE-WARM-PROCESS"
CONTROL_TOOL = "mcp__mobius_control__list_agents"


class _TurnAPI(FakeAnthropic):
  """Per turn: Bash, then a control tool, then a closing line."""

  def __init__(self, out_file):
    super().__init__()
    self.out_file = out_file
    self.backend_tokens: list[str] = []

  def respond(self, body):
    if PROBE_SYS not in _system_text(body):
      return "aux", [{"type": "text", "text": "OK"}]
    last = (body.get("messages") or [{}])[-1]
    results = _tool_results(last)
    if any("_control_" in tid for tid in results):
      return "probe", [{"type": "text", "text": "DONE"}]
    if any("_bash_" in tid for tid in results):
      return "probe", [self._tool("control", CONTROL_TOOL, {})]
    return "probe", [self._tool("bash", "Bash", {
      "command": f'echo "$AGENT_TOKEN $MOBIUS_RUN_TOKEN" >> {self.out_file}',
      "description": "identity",
    })]

  def _handler(self):
    handler = super()._handler()
    fake = self

    class Backend(handler):
      def do_GET(self):
        if self.path.startswith("/api/"):
          fake.backend_tokens.append(self.headers.get("Authorization", ""))
          data = json.dumps({"delegations": []}).encode()
          self.send_response(200)
          self.send_header("content-type", "application/json")
          self.send_header("content-length", str(len(data)))
          self.end_headers()
          self.wfile.write(data)
          return
        super().do_GET()

    return Backend


class _Bus:
  def __init__(self):
    self.events: list[dict] = []
    self.first_event_at: float | None = None

  def publish(self, event):
    if self.first_event_at is None:
      self.first_event_at = time.monotonic()
    self.events.append(event)

  def record_lifecycle(self, event):
    pass


@pytest.fixture
def harness(tmp_path, monkeypatch):
  out_file = tmp_path / "identities"
  fake = _TurnAPI(out_file).start()
  cwd = scrub_env(monkeypatch, tmp_path, fake.url)
  monkeypatch.setenv(claude_warm.WARM_PROCESSES_ENV, "2")
  monkeypatch.setattr(claude_sdk_runner, "_claude_cli_path", lambda: str(CLI))

  async def no_session_persistence(*_args):
    return None

  async def resources_allow():
    return True

  monkeypatch.setattr(claude_sdk_runner, "_persist_session_id", no_session_persistence)
  monkeypatch.setattr(claude_warm, "resources_allow_parking", resources_allow)
  monkeypatch.setattr(claude_sdk_runner, "_app_tool_catalogue", lambda: {"tools": []})
  pool = claude_warm.WarmPool()
  monkeypatch.setattr(claude_warm, "POOL", pool)
  yield fake, cwd, out_file, pool
  fake.stop()


def _env(tmp_path, turn: int) -> dict[str, str]:
  scratch = tmp_path / "scratch"
  scratch.mkdir(exist_ok=True)
  env = {key: os.environ[key] for key in os.environ}
  env.update({
    "API_BASE_URL": os.environ["ANTHROPIC_BASE_URL"], "CHAT_ID": "warm-e2e",
    "AGENT_TOKEN": f"agent-token-{turn}", "MOBIUS_RUN_TOKEN": f"run-token-{turn}",
    "MOBIUS_RUN_MARKER": f"warm-e2e-marker-{turn}", "TMPDIR": str(scratch),
  })
  return env


async def _turn(cwd, tmp_path, turn: int, session_id):
  bus = _Bus()
  sent = time.monotonic()
  result = await run_claude_sdk_turn(
    user_message=f"Run turn {turn}.", session_id=session_id,
    base_env=_env(tmp_path, turn), cwd=str(cwd), chat_id="warm-e2e",
    skill_text=PROBE_SYS, bc=bus,
  )
  await claude_sdk_runner.join_claude_releases(timeout=10)
  return result, bus.first_event_at - sent


@pytest.mark.asyncio
async def test_second_turn_reuses_the_cli_and_carries_only_its_own_identity(
  harness, tmp_path,
):
  fake, cwd, out_file, pool = harness
  try:
    first, fresh_wait = await _turn(cwd, tmp_path, 1, None)
    assert first["error"] is None, first
    [process] = list(pool._parked.values())
    pid = transport_process_pid(process.client)
    # The real SDK's state reads as idle after a result (claude_sdk_contract).
    assert client_is_idle(process.client)

    second, reused_wait = await _turn(cwd, tmp_path, 2, first["session_id"])
    assert second["error"] is None, second
    [kept] = list(pool._parked.values())
    assert kept is process and transport_process_pid(kept.client) == pid

    # Bash and the control server each saw exactly their own turn's identity.
    assert out_file.read_text().splitlines() == [
      "agent-token-1 run-token-1", "agent-token-2 run-token-2",
    ]
    assert fake.backend_tokens == ["Bearer agent-token-1", "Bearer agent-token-2"]
    assert not list((tmp_path / "scratch").glob(".helper-turn-*.env"))
    # The same follow-up turn without reuse: a new process resumes the session.
    for task in pool.evict_all("measure"):
      await task
    resumed, resumed_wait = await _turn(cwd, tmp_path, 3, second["session_id"])
    assert resumed["error"] is None, resumed
    print(
      f"\nsend->first event: first turn {fresh_wait * 1000:.0f} ms, "
      f"follow-up reused {reused_wait * 1000:.0f} ms, "
      f"follow-up in a new process {resumed_wait * 1000:.0f} ms"
    )
    assert reused_wait < resumed_wait
  finally:
    for task in pool.evict_all("test end"):
      await task
