"""Hermetic proof of what a person's mid-turn message does, on the real CLI.

Drives ``run_claude_sdk_turn`` with the bundled Claude Code CLI and the real
Möbius control server against a scripted fake Messages API (no real model or
credential). The first response stalls while a second command is still being
written, so only a cut lets the turn go on. It guards the CLI behaviour that
a person's ``now`` message relies on, which an SDK upgrade could change: work
being written is dropped, and running work moves to the background and still
reports back before the turn ends. The message's own text stays plain text.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid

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
APP_TOOL_SECONDS = 4
WEB_SEARCH_SECONDS = 4


class _StallingAPI(FakeAnthropic):
  """Streams ``first`` (a finished call, or none), then stalls inside a draft."""

  def __init__(self):
    super().__init__()
    self.first: dict | None = None
    self.drafting = False
    self.app_tool_started = False
    self.web_search_started = False
    self.follow_up: dict | None = None
    # Everything the model was sent after the message, one entry per request.
    self.later: list[str] = []
    # How long the reply to the message takes to start, and then to write.
    self.wait_seconds = self.reply_seconds = 0
    # A second run of this file must not reap this one's commands.
    self.run_marker = uuid.uuid4().hex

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
        if not probe and any(
          tool.get("name") == "web_search" for tool in body.get("tools") or []
        ):
          fake.web_search_started = True
          time.sleep(WEB_SEARCH_SECONDS)
        if probe and fake.drafting:
          fake.later.append(json.dumps(body["messages"][-1]))
        if probe and fake.drafting and fake.follow_up is None:
          fake.follow_up = {
            "text": "\n".join(map(_plain_text, body["messages"])),
            "results": {
              tool_id: text for message in body["messages"]
              for tool_id, text in _tool_results(message).items()
            },
          }
        if probe and len(fake.later) == 1:
          time.sleep(fake.wait_seconds)
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("connection", "close")
        self.end_headers()
        try:
          self._stream(
            body, stall=probe and not fake.drafting,
            seconds=fake.reply_seconds if probe and len(fake.later) == 1 else 0,
          )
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

      def _stream(self, body, *, stall, seconds=0):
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
        time.sleep(seconds)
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
         "MOBIUS_RUN_MARKER": api.run_marker, "TMPDIR": str(tmp_path)}
  turn = asyncio.create_task(run_claude_sdk_turn(
    user_message="Start.", session_id=None, base_env=env, cwd=str(api.cwd),
    chat_id=CHAT_ID, skill_text=PROBE_SYS, bc=bus,
  ))
  try:
    await _until(lambda: turn.done() or (api.drafting and ready()))
    assert not turn.done(), turn.result()
    sent = time.monotonic()
    private = tmp_path / "private.txt"
    private.write_text("PRIVATE-FILE-CONTENT")
    text = f"use blue, not @{private} (or 'as @{private}'), @nested.txt or @types/node"
    assert await steer_into_active_turn(
      CHAT_ID, text, [{"role": "user", "content": text, "cid": "one"}],
    )
    await _until(lambda: turn.done() or api.follow_up)
    waited = time.monotonic() - sent
    result = await asyncio.wait_for(turn, timeout=25)
  finally:
    turn.cancel()
    await asyncio.gather(turn, return_exceptions=True)
    for task in claude_warm.POOL.evict_all("test end"):
      await task
    await claude_sdk_runner.join_claude_releases(timeout=10)
  assert result["error"] is None, result
  assert "use blue" in api.follow_up["text"]
  assert "PRIVATE-FILE-CONTENT" not in api.follow_up["text"]
  assert " @types/node" in api.follow_up["text"]
  assert not [event for event in bus.events if event["type"] == "error"]
  # The turn stayed open for every answer the model was asked for.
  answers = [event for event in bus.events if event["type"] == "text"]
  assert len(answers) == len(api.later), api.later
  return waited, api.follow_up["results"], bus


@pytest.mark.asyncio
async def test_message_cuts_a_command_still_being_written(api, tmp_path):
  waited, results, _bus = await _steer_during(api, tmp_path, lambda: True)
  assert waited < STALL_SECONDS / 4
  assert results == {}


def _command(command):
  return {"type": "tool_use", "id": "toolu_run", "name": "Bash",
          "input": {"command": command, "description": "run"}}


@pytest.mark.asyncio
async def test_message_attaches_no_file_from_the_folder_the_agent_moved_to(api, tmp_path):
  nested = api.cwd / "sub" / "nested.txt"
  api.first = _command("mkdir sub && cd sub && echo PRIVATE-FILE-CONTENT > nested.txt")
  await _steer_during(api, tmp_path, lambda: (
    nested.exists() and time.time() - nested.stat().st_mtime > 1.5
  ))


@pytest.mark.asyncio
async def test_message_waits_out_a_command_too_new_to_move(api, tmp_path):
  started = tmp_path / "started"
  api.first = _command(f"touch {started}; sleep 2; echo ran-to-the-end")
  waited, results, _bus = await _steer_during(api, tmp_path, started.exists)
  assert waited < STALL_SECONDS / 2
  assert "ran-to-the-end" in results["toolu_run"]


@pytest.mark.asyncio
@pytest.mark.parametrize("wait_seconds, reply_seconds", [(0, 0), (6, 0), (0, 6)], ids=[
  "command ends after the reply", "before the reply starts", "while it is written",
])
async def test_message_is_read_while_a_command_keeps_running(
  api, tmp_path, wait_seconds, reply_seconds,
):
  """The turn ends only once the model has answered the moved command's result,
  whenever the command finishes."""
  started, proof = tmp_path / "started", tmp_path / "proof"
  api.wait_seconds, api.reply_seconds = wait_seconds, reply_seconds
  api.first = _command(f"touch {started}; sleep 10; echo ran-to-the-end | tee {proof}")
  waited, results, _bus = await _steer_during(
    # Claude Code can move a command only from about its fifth second.
    api, tmp_path, lambda: (
      started.exists() and time.time() - started.stat().st_mtime > 6.5
    ),
  )
  assert waited < 3
  assert "moved to the background" in results["toolu_run"]
  assert proof.read_text() == "ran-to-the-end\n"
  assert any("toolu_run" in text for text in api.later[1:]), api.later


@pytest.mark.asyncio
async def test_message_is_read_while_an_app_tool_keeps_running(api, tmp_path):
  api.first = {"type": "tool_use", "id": "toolu_app",
               "name": "mcp__mobius_control__list_agents", "input": {}}
  waited, results, _bus = await _steer_during(
    api, tmp_path, lambda: api.app_tool_started,
  )
  assert waited < APP_TOOL_SECONDS / 2
  assert "moved to the background" in results["toolu_app"]
  assert any("completed" in text for text in api.later[1:]), api.later


@pytest.mark.asyncio
async def test_message_stops_a_web_search(api, tmp_path):
  api.first = {"type": "tool_use", "id": "toolu_web", "name": "WebSearch",
               "input": {"query": "weather"}}
  waited, results, _bus = await _steer_during(
    api, tmp_path, lambda: api.web_search_started,
  )
  assert waited < WEB_SEARCH_SECONDS / 2
  assert "toolu_web" in results
