"""Hermetic proof of what a person's mid-turn message cuts, on the real CLI.

Drives ``run_claude_sdk_turn`` with the bundled Claude Code CLI and the real
Möbius control server against a scripted fake Messages API (no real model or
credential). The first response stalls while a second command is still being
written, so only a cut lets the turn go on. It guards the CLI behaviour that
priority ``now`` relies on, which an SDK upgrade could change.
"""

from __future__ import annotations

import asyncio
import json
import os
import time

import pytest

from app import claude_sdk_runner, claude_warm
from app.claude_sdk_runner import run_claude_sdk_turn, steer_into_active_turn
from tests.test_claude_subagent_hook_stop_e2e import (
  CLI,
  FakeAnthropic,
  _plain_text,
  _system_text,
  _tool_results,
  scrub_env,
)

PROBE_SYS = "PROBE-STEER-CUT"
CHAT_ID = "steer-cut-e2e"
STALL_SECONDS = 20
APP_TOOL_SECONDS = 2


class _StallingAPI(FakeAnthropic):
  """Streams ``first`` (a finished call, or none), then stalls inside a draft."""

  def __init__(self):
    super().__init__()
    self.first: dict | None = None
    self.drafting = False
    self.app_tool_started = False
    self.follow_up: dict | None = None

  def _handler(self):
    base = super()._handler()
    fake = self

    class Handler(base):
      def do_GET(self):
        if self.path.startswith("/api/"):
          fake.app_tool_started = True
          time.sleep(APP_TOOL_SECONDS)
          return self._json({"delegations": []})
        super().do_GET()

      def do_POST(self):
        length = int(self.headers.get("content-length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        if not self.path.split("?")[0].endswith("/v1/messages"):
          return self._json({"input_tokens": 10})
        probe = PROBE_SYS in _system_text(body)
        if probe and fake.drafting:
          fake.follow_up = {
            "text": "\n".join(map(_plain_text, body["messages"])),
            "results": {
              tool_id: text for message in body["messages"]
              for tool_id, text in _tool_results(message).items()
            },
          }
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("connection", "close")
        self.end_headers()
        try:
          self._stream(body, stall=probe and not fake.drafting)
        except OSError:
          pass  # the CLI cut this response

      def _event(self, kind, **fields):
        data = json.dumps({"type": kind, **fields})
        self.wfile.write(f"event: {kind}\ndata: {data}\n\n".encode())
        self.wfile.flush()

      def _call(self, index, call):
        self._event("content_block_start", index=index, content_block={
          **call, "input": {},
        })
        self._event("content_block_delta", index=index, delta={
          "type": "input_json_delta", "partial_json": json.dumps(call["input"]),
        })

      def _stream(self, body, *, stall):
        self._event("message_start", message={
          "id": fake._next_id("msg"), "type": "message", "role": "assistant",
          "content": [], "model": body.get("model"), "stop_reason": None,
          "stop_sequence": None, "usage": {"input_tokens": 10, "output_tokens": 1},
        })
        if stall:
          if fake.first:
            self._call(0, fake.first)
            self._event("content_block_stop", index=0)
          self._event("content_block_start", index=1, content_block={
            "type": "tool_use", "id": "toolu_draft", "name": "Bash", "input": {},
          })
          self._event("content_block_delta", index=1, delta={
            "type": "input_json_delta", "partial_json": '{"command": "touch dra',
          })
          fake.drafting = True
          for _ in range(STALL_SECONDS * 5):
            time.sleep(0.2)
            self._event("ping")
          return
        self._event("content_block_start", index=0, content_block={
          "type": "text", "text": "",
        })
        self._event("content_block_delta", index=0, delta={
          "type": "text_delta", "text": "DONE",
        })
        self._event("content_block_stop", index=0)
        self._event(
          "message_delta", delta={"stop_reason": "end_turn", "stop_sequence": None},
          usage={"output_tokens": 5},
        )
        self._event("message_stop")

    return Handler


class _Bus:
  def __init__(self):
    self.events: list[dict] = []

  def publish(self, event):
    self.events.append(event)

  def record_lifecycle(self, event):
    pass


@pytest.fixture
def api(tmp_path, monkeypatch):
  fake = _StallingAPI().start()
  cwd = scrub_env(monkeypatch, tmp_path, fake.url)
  monkeypatch.setattr(claude_sdk_runner, "_claude_cli_path", lambda: str(CLI))
  monkeypatch.setattr(claude_warm, "POOL", claude_warm.WarmPool())
  monkeypatch.setattr(claude_sdk_runner, "_app_tool_catalogue", lambda: {"tools": []})

  async def no_session_persistence(*_args):
    return None

  async def commit(*_args, **_kwargs):
    return {}

  monkeypatch.setattr(claude_sdk_runner, "_persist_session_id", no_session_persistence)
  monkeypatch.setattr("app.chat_event_sink.commit_steer_cut", commit)
  fake.cwd = cwd
  yield fake
  fake.stop()


async def _until(ready, seconds=15):
  deadline = time.monotonic() + seconds
  while not ready():
    assert time.monotonic() < deadline, "the probe never got there"
    await asyncio.sleep(0.02)


async def _steer_during(api, tmp_path, ready) -> tuple[float, dict, _Bus]:
  """Send a message once ``ready``; return how long Claude took to read it."""
  bus = _Bus()
  env = {**os.environ, "API_BASE_URL": api.url, "CHAT_ID": CHAT_ID,
         "AGENT_TOKEN": "token", "MOBIUS_RUN_TOKEN": "run",
         "MOBIUS_RUN_MARKER": "steer-cut-e2e", "TMPDIR": str(tmp_path)}
  turn = asyncio.create_task(run_claude_sdk_turn(
    user_message="Start.", session_id=None, base_env=env, cwd=str(api.cwd),
    chat_id=CHAT_ID, skill_text=PROBE_SYS, bc=bus,
  ))
  try:
    await _until(lambda: turn.done() or (api.drafting and ready()))
    sent = time.monotonic()
    assert await steer_into_active_turn(
      CHAT_ID, "use blue", [{"role": "user", "content": "use blue", "cid": "one"}],
    )
    await _until(lambda: turn.done() or api.follow_up)
    waited = time.monotonic() - sent
    result = await asyncio.wait_for(turn, timeout=15)
  finally:
    turn.cancel()
    await asyncio.gather(turn, return_exceptions=True)
    for task in claude_warm.POOL.evict_all("test end"):
      await task
    await claude_sdk_runner.join_claude_releases(timeout=10)
  assert result["error"] is None, result
  assert "use blue" in api.follow_up["text"]
  assert not [event for event in bus.events if event["type"] == "error"]
  return waited, api.follow_up["results"], bus


@pytest.mark.asyncio
async def test_message_cuts_a_command_still_being_written(api, tmp_path):
  waited, results, _bus = await _steer_during(api, tmp_path, lambda: True)
  assert waited < STALL_SECONDS / 4
  assert results == {}


@pytest.mark.asyncio
async def test_message_lets_a_running_command_finish(api, tmp_path):
  started = tmp_path / "started"
  api.first = {"type": "tool_use", "id": "toolu_run", "name": "Bash", "input": {
    "command": f"touch {started}; sleep 2; echo ran-to-the-end", "description": "run",
  }}
  waited, results, _bus = await _steer_during(api, tmp_path, started.exists)
  assert waited < STALL_SECONDS / 2
  assert "ran-to-the-end" in results["toolu_run"]


@pytest.mark.asyncio
async def test_message_lets_a_running_app_tool_finish(api, tmp_path):
  api.first = {"type": "tool_use", "id": "toolu_app",
               "name": "mcp__mobius_control__list_agents", "input": {}}
  waited, results, _bus = await _steer_during(
    api, tmp_path, lambda: api.app_tool_started,
  )
  assert waited < STALL_SECONDS / 2
  assert "interrupted" not in results["toolu_app"]
