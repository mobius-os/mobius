"""Hermetic proof that a message does not wait for a command on real Codex.

Drives ``run_codex_sdk_turn`` with the installed Codex CLI against a scripted
fake Responses API (no real model or credential). Models that call
``exec_command`` directly hold their step until it returns, so only a handover
lets the message through. It guards the Codex behaviour the handover relies
on, which an upgrade could change: an interrupted turn leaves its commands
running and readable from the next turn, and drops the message it had not read.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app import codex_sdk_runner
from app.runner_registry import RunnerKind, registry
from tests.test_mobius_codex_e2e import _response, _sse

CHAT_ID = "codex-handover-e2e"
COMMAND_SECONDS = 8

pytestmark = pytest.mark.skipif(
  shutil.which("codex") is None, reason="installed Codex CLI is required",
)


def _call(name, call_id, arguments):
  return {"id": f"fc_{call_id}", "type": "function_call", "status": "completed",
          "call_id": call_id, "name": name, "arguments": json.dumps(arguments)}


def _say(text):
  return {"id": f"msg_{time.time_ns()}", "type": "message", "role": "assistant",
          "status": "completed", "content": [{
            "type": "output_text", "text": text, "annotations": [], "logprobs": [],
          }]}


class _Model:
  """Runs one command, answers the message, and collects the command when told
  to: with the message, or only once it is told its reply would end it."""

  def __init__(self, command, *, collects_when=r"Your command still runs, as session (\d+)"):
    self.command, self.collects_when = command, collects_when
    self.inputs: list[str] = []
    model = self

    class Handler(BaseHTTPRequestHandler):
      protocol_version = "HTTP/1.1"

      def log_message(self, *_args):
        pass

      def do_GET(self):  # noqa: N802
        self.send_response(404)
        self.send_header("content-length", "0")
        self.end_headers()

      def do_POST(self):  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        model.inputs.append(json.dumps(body["input"]))
        reply = _sse(_response(f"resp_{len(model.inputs)}", [model.answer()]))
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("content-length", str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)

    self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=self._server.serve_forever, daemon=True).start()
    self.url = f"http://127.0.0.1:{self._server.server_address[1]}/v1"

  def answer(self):
    if len(self.inputs) == 1:
      return _call("exec_command", "run", {"cmd": self.command, "yield_time_ms": 30000})
    session = re.search(self.collects_when, self.inputs[-1])
    if session and '"collect"' not in self.inputs[-1]:
      return _call("write_stdin", "collect", {
        "session_id": int(session[1]), "chars": "", "yield_time_ms": 20000,
      })
    return _say("DONE")

  def close(self):
    self._server.shutdown()
    self._server.server_close()


class _Bus:
  def __init__(self):
    self.events: list[dict] = []
    self.cuts: list[list[str]] = []

  def publish(self, event):
    self.events.append(event)

  def record_lifecycle(self, event):
    pass

  async def commit_steer_cut(self, user_msgs, consume_pending_cids):
    self.cuts.append(list(consume_pending_cids))
    return {}


async def _until(ready, seconds=15):
  deadline = time.monotonic() + seconds
  while not ready():
    assert time.monotonic() < deadline, "the probe never got there"
    await asyncio.sleep(0.02)


@pytest.fixture
def start(tmp_path, monkeypatch):
  models = []

  def begin(model, bus):
    models.append(model)
    home = tmp_path / "codex-home"
    home.mkdir()
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "CODEX_HOME": str(home),
           "PROBE_KEY": "probe", "MOBIUS_RUN_MARKER": uuid.uuid4().hex}
    return asyncio.create_task(codex_sdk_runner.run_codex_sdk_turn(
      user_message="Start.", session_id=None, base_env=env, cwd=str(tmp_path),
      chat_id=CHAT_ID, bc=bus, pending_questions={}, db=None,
      system_prompt="PROBE", data_dir=str(tmp_path), coordination_enabled=False,
      provider_config_overrides=[
        'model_provider="probe"',
        f'model_providers.probe={{name="probe",base_url="{model.url}",'
        'env_key="PROBE_KEY",wire_api="responses",supports_websockets=false}',
      ],
    ))

  yield begin
  for model in models:
    model.close()


async def _send(text):
  handle = registry.get_handle(CHAT_ID, RunnerKind.CODEX_SDK)
  assert await handle.steer(text, [{"role": "user", "content": text, "cid": text}], [text])
  return handle


@pytest.mark.asyncio
@pytest.mark.parametrize("collects_when", [
  r"Your command still runs, as session (\d+)", r"your command still runs, as session (\d+)",
], ids=["collected at once", "collected when reminded"])
async def test_message_is_read_while_a_command_keeps_running(tmp_path, start, collects_when):
  started, proof = tmp_path / "started", tmp_path / "proof"
  model, bus = _Model(
    f"touch {started}; sleep {COMMAND_SECONDS}; echo ran-to-the-end | tee {proof}",
    collects_when=collects_when,
  ), _Bus()
  turn = start(model, bus)
  await _until(lambda: turn.done() or started.exists())
  assert not turn.done(), turn.result()
  sent = time.monotonic()
  await _send("use blue")
  await _until(lambda: turn.done() or len(model.inputs) > 1)
  waited = time.monotonic() - sent
  result = await asyncio.wait_for(turn, timeout=30)

  assert waited < COMMAND_SECONDS / 2
  assert result["error"] is None and result.get("terminal_status") != "interrupted"
  # Read once, with the command still running and later collected.
  assert model.inputs[-1].count("use blue") == 1
  assert proof.read_text() == "ran-to-the-end\n"
  assert "ran-to-the-end" in model.inputs[-1]
  assert bus.cuts == [["use blue"]]
  texts = [e["content"] for e in bus.events if e["type"] == "text"]
  assert not [e for e in bus.events if e["type"] == "error"], texts
  assert {"type": "tool_end", "tool_use_id": "run"} in bus.events


@pytest.mark.asyncio
async def test_second_message_is_read_while_the_moved_command_is_collected(tmp_path, start):
  started = tmp_path / "started"
  model, bus = _Model(f"touch {started}; sleep {COMMAND_SECONDS}; echo ran"), _Bus()
  turn = start(model, bus)
  await _until(lambda: turn.done() or started.exists())
  await _send("use blue")
  await _until(lambda: turn.done() or len(model.inputs) > 1)
  await asyncio.sleep(0.5)
  sent = time.monotonic()
  await _send("and bold")
  await _until(lambda: turn.done() or "and bold" in model.inputs[-1])
  assert time.monotonic() - sent < COMMAND_SECONDS / 2
  result = await asyncio.wait_for(turn, timeout=30)
  assert result["error"] is None
  assert model.inputs[-1].count("use blue") == model.inputs[-1].count("and bold") == 1


@pytest.mark.asyncio
async def test_stop_during_a_handover_ends_the_turn(tmp_path, start):
  started = tmp_path / "started"
  model, bus = _Model(f"touch {started}; sleep 60"), _Bus()
  turn = start(model, bus)
  await _until(lambda: turn.done() or started.exists())
  handle = await _send("use blue")
  await _until(lambda: turn.done() or handle._handover is not None)
  assert await handle.stop(timeout=10)
  result = await asyncio.wait_for(turn, timeout=10)
  assert result["error"] is None
  assert result["terminal_status"] == "interrupted"
