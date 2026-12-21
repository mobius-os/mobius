"""The stdio transport runs tools concurrently without sharing caller identity.

Requests run on threads of the one server process (no program per call), so
these pin what a per-request child process used to guarantee: per-caller
identity, failure containment, a response deadline, and protocol pipes no
handler output can reach.
"""

import importlib.util
import io
import json
import os
import queue
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "mobius_control_mcp.py"


def _control():
  spec = importlib.util.spec_from_file_location("control_concurrency_test", SCRIPT)
  module = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(module)
  return module


def _call(request_id, name, arguments=None):
  return {"jsonrpc": "2.0", "id": request_id, "method": "tools/call",
          "params": {"name": name, "arguments": arguments or {}}}


def _serve(control, messages):
  output = io.StringIO()
  control.serve(io.StringIO("".join(json.dumps(item) + "\n" for item in messages)), output)
  return [json.loads(line) for line in output.getvalue().splitlines()]


class _LiveSession:
  """A server fed one line at a time, as a provider's open pipe would."""

  def __init__(self, control):
    self._lines = queue.Queue()
    self._output = io.StringIO()
    self._thread = threading.Thread(target=control.serve, args=(self._input(), self._output))
    self._thread.start()

  def _input(self):
    while (line := self._lines.get()) is not None:
      yield line

  def send(self, message):
    self._lines.put(json.dumps(message) + "\n")

  def replies(self, count, timeout=3):
    deadline = time.monotonic() + timeout
    while self._output.getvalue().count("\n") < count and time.monotonic() < deadline:
      time.sleep(0.01)
    return [json.loads(line) for line in self._output.getvalue().splitlines()]

  def close(self, timeout=3):
    self._lines.put(None)
    self._thread.join(timeout)
    assert not self._thread.is_alive(), "EOF must drain and return"


@pytest.fixture
def no_child_processes(monkeypatch):
  spawned = []

  def refuse(*args, **_kwargs):
    spawned.append(args)
    raise AssertionError("a control request must not start a process")

  monkeypatch.setattr(subprocess, "Popen", refuse)
  return spawned


def test_slow_tool_does_not_block_ping_and_caller_env_isolated(
  tmp_path, monkeypatch, no_child_processes,
):
  slow_started = threading.Event()
  fast_finished = threading.Event()

  class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
      pass

    def do_GET(self):
      assert self.path == "/api/agent/app-tools/"
      self._reply({"tools": [{"name": "test_echo", "description": "test",
                              "inputSchema": {"type": "object"}}]})

    def do_POST(self):
      assert self.path == "/api/agent/app-tools/call"
      payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
      if payload["arguments"].get("slow"):
        slow_started.set()
        assert fast_finished.wait(5), "short request was blocked behind slow request"
        # Keep the long reply behind the short one without relying on thread
        # start order or a slow CI machine meeting a tiny timing threshold.
        time.sleep(0.05)
      else:
        assert slow_started.wait(5)
      self._reply({"result": self.headers["Authorization"], "is_error": False})
      if not payload["arguments"].get("slow"):
        fast_finished.set()

    def _reply(self, payload):
      data = json.dumps(payload).encode()
      self.send_response(200)
      self.send_header("Content-Type", "application/json")
      self.send_header("Content-Length", str(len(data)))
      self.end_headers()
      self.wfile.write(data)

  server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
  thread = threading.Thread(target=server.serve_forever, daemon=True)
  thread.start()
  try:
    monkeypatch.setenv("API_BASE_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("AGENT_TOKEN", "parent")
    monkeypatch.setenv("MOBIUS_HELPER_HOST", "1")
    monkeypatch.delenv("MOBIUS_CALLER_ENV_FILE", raising=False)
    slow_env = tmp_path / "slow.env"
    fast_env = tmp_path / "fast.env"
    slow_env.write_text("export AGENT_TOKEN=slow-caller\n")
    fast_env.write_text("export AGENT_TOKEN=fast-caller\n")
    control = _control()
    responses = _serve(control, [
      _call(1, "test_echo", {"slow": True, "_mobius_caller_env_file": str(slow_env)}),
      _call(2, "test_echo", {"_mobius_caller_env_file": str(fast_env)}),
      {"jsonrpc": "2.0", "id": 3, "method": "ping"},
    ])
    assert responses[0]["id"] in (2, 3)
    assert responses[-1]["id"] == 1
    by_id = {item["id"]: item for item in responses}
    assert by_id[1]["result"]["content"][0]["text"] == "Bearer slow-caller"
    assert by_id[2]["result"]["content"][0]["text"] == "Bearer fast-caller"
    assert by_id[3]["result"] == {}
    assert os.environ["AGENT_TOKEN"] == "parent"
  finally:
    server.shutdown()
    server.server_close()
    thread.join()
  assert no_child_processes == []


def test_concurrent_callers_never_see_each_others_identity(tmp_path, monkeypatch):
  """A request bound first still reads its own identity after another binds."""
  monkeypatch.setenv("MOBIUS_HELPER_HOST", "1")
  monkeypatch.setenv("CHAT_ID", "host-chat")
  monkeypatch.delenv("MOBIUS_CALLER_ENV_FILE", raising=False)
  control = _control()
  first_bound = threading.Event()
  second_done = threading.Event()
  seen = {}

  def handler(arguments):
    label = arguments["helper"]
    before = control._run_environ().get("CHAT_ID")
    if label == "first":
      first_bound.set()
      assert second_done.wait(5)
    elif label == "second":
      assert first_bound.wait(5)
    seen[label] = (before, control._run_environ().get("CHAT_ID"), os.environ["CHAT_ID"])
    if label == "second":
      second_done.set()
    return {}

  monkeypatch.setitem(control._TOOL_HANDLERS, control.LIST_AGENTS_TOOL, handler)
  files = {}
  for label in ("first", "second"):
    files[label] = tmp_path / f"{label}.env"
    files[label].write_text(f"export CHAT_ID={label}-chat\n")
  replies = _serve(control, [
    _call(1, control.LIST_AGENTS_TOOL, {
      "helper": "first", control.CALLER_ENV_ARGUMENT: str(files["first"])}),
    _call(2, control.LIST_AGENTS_TOOL, {
      "helper": "second", control.CALLER_ENV_ARGUMENT: str(files["second"])}),
    # The host's own dispatcher calls carry no caller file.
    _call(3, control.LIST_AGENTS_TOOL, {"helper": "host"}),
  ])

  assert all(reply["result"]["isError"] is False for reply in replies)
  assert seen["first"] == ("first-chat", "first-chat", "host-chat")
  assert seen["second"] == ("second-chat", "second-chat", "host-chat")
  assert seen["host"] == ("host-chat", "host-chat", "host-chat")
  assert os.environ["CHAT_ID"] == "host-chat"


def test_helper_libraries_receive_the_callers_identity_explicitly(tmp_path, monkeypatch):
  """Card and wait libraries read the bound caller, not the host process."""
  monkeypatch.setenv("MOBIUS_HELPER_HOST", "1")
  monkeypatch.setenv("API_BASE_URL", "http://127.0.0.1:9")
  monkeypatch.delenv("AGENT_TOKEN", raising=False)
  monkeypatch.delenv("CHAT_ID", raising=False)
  monkeypatch.delenv("MOBIUS_RUN_TOKEN", raising=False)
  monkeypatch.delenv("MOBIUS_CALLER_ENV_FILE", raising=False)
  control = _control()
  env_file = tmp_path / "turn.env"
  env_file.write_text(
    "export AGENT_TOKEN=turn-token\nexport CHAT_ID=turn-chat\nexport MOBIUS_RUN_TOKEN=turn-run\n"
  )
  captured = []
  monkeypatch.setattr(control._WAITS, "urlopen", lambda request, timeout: captured.append(
    (request.full_url, request.headers["Authorization"])) or io.BytesIO(b'{"id":"w"}'))

  result = control._call_tool({"name": control.CANCEL_WAIT_TOOL, "arguments": {
    "wait_id": "wait-1", control.CALLER_ENV_ARGUMENT: str(env_file)}})

  assert result["isError"] is False, result
  assert captured == [("http://127.0.0.1:9/api/chat-waits/wait-1/cancel", "Bearer turn-token")]
  assert "AGENT_TOKEN" not in os.environ


def test_failing_tools_return_errors_and_the_server_keeps_serving(monkeypatch):
  control = _control()

  def raises(_arguments):
    raise RuntimeError("tool refused")

  def exits(_arguments):
    raise SystemExit("helper library exited")

  monkeypatch.setitem(control._TOOL_HANDLERS, control.LIST_AGENTS_TOOL, raises)
  monkeypatch.setitem(control._TOOL_HANDLERS, control.MESSAGE_AGENT_TOOL, exits)
  replies = {reply["id"]: reply for reply in _serve(control, [
    _call("raises", control.LIST_AGENTS_TOOL),
    _call("exits", control.MESSAGE_AGENT_TOOL, {"helper": "review", "message": "go"}),
    {"jsonrpc": "2.0", "id": "after", "method": "ping"},
  ])}

  assert replies["raises"]["result"] == {
    "content": [{"type": "text", "text": '{"error":{"code":"failed","message":"tool refused"}}'}],
    "isError": True,
  }
  assert replies["exits"]["error"]["code"] == -32603
  assert "outcome is unknown" in replies["exits"]["error"]["message"]
  assert replies["after"]["result"] == {}


def test_a_request_past_its_deadline_is_answered_once_and_keeps_its_slot(monkeypatch):
  control = _control()
  monkeypatch.setattr(control, "REQUEST_TIMEOUT_SECONDS", 0.2)
  monkeypatch.setattr(control, "MAX_IN_FLIGHT_REQUESTS", 1)
  release = threading.Event()
  original = control._dispatch_message

  def stuck(message):
    if message.get("method") == "tools/call":
      assert release.wait(5)
    return original(message)

  monkeypatch.setattr(control, "_dispatch_message", stuck)
  session = _LiveSession(control)
  try:
    session.send(_call("stuck", control.LIST_AGENTS_TOOL))
    [timed_out] = session.replies(1)
    assert timed_out["id"] == "stuck"
    assert timed_out["error"]["message"] == control.REQUEST_TIMED_OUT_MESSAGE
    # The handler is still running, so it still holds the only slot.
    session.send({"jsonrpc": "2.0", "id": "next", "method": "tools/list"})
    busy = session.replies(2)[1]
    assert busy["id"] == "next"
    assert busy["error"]["message"] == "Server busy; request was not executed."
  finally:
    release.set()
  # Once the handler returns, its slot serves new work again.
  count = 2
  for _ in range(60):
    session.send({"jsonrpc": "2.0", "id": "freed", "method": "tools/list"})
    count += 1
    if "result" in session.replies(count)[-1]:
      break
    time.sleep(0.05)
  session.close()
  replies = session.replies(0)
  assert [reply["id"] for reply in replies].count("stuck") == 1, "late response must be dropped"
  assert replies[-1]["id"] == "freed" and "tools" in replies[-1]["result"]


def test_tools_list_is_answered_without_starting_a_process(monkeypatch, no_child_processes):
  monkeypatch.setenv("API_BASE_URL", "http://127.0.0.1:9")
  monkeypatch.setenv("AGENT_TOKEN", "test-bearer")
  control = _control()
  monkeypatch.setattr(control, "_app_tool_listings", lambda: [])
  [reply] = _serve(control, [{"jsonrpc": "2.0", "id": "list", "method": "tools/list"}])
  names = {tool["name"] for tool in reply["result"]["tools"]}
  assert set(control._available_tool_names()) == names
  assert no_child_processes == []


def test_parse_errors_keep_the_server_answering():
  control = _control()
  output = io.StringIO()
  control.serve(io.StringIO('{bad\n{"jsonrpc":"2.0","id":"ok","method":"ping"}\n'), output)
  responses = [json.loads(line) for line in output.getvalue().splitlines()]
  assert any(item["error"]["code"] == -32700 for item in responses if "error" in item)
  assert next(item for item in responses if item["id"] == "ok")["result"] == {}


def test_notifications_emit_no_line_and_eof_drains_accepted_requests():
  control = _control()
  responses = _serve(control, [
    {"jsonrpc": "2.0", "method": "notifications/initialized"},
    {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 99}},
    {"jsonrpc": "2.0", "id": "last", "method": "ping"},
  ])
  assert responses == [{"jsonrpc": "2.0", "id": "last", "result": {}}]


def test_saturation_refuses_unstarted_work_but_ping_still_responds(monkeypatch):
  control = _control()
  release = threading.Event()
  started = []
  original = control._dispatch_message

  def blocked(message):
    if message["method"] == "ping":
      return original(message)
    started.append(message["id"])
    assert release.wait(3)
    return control._response(message["id"], {})

  monkeypatch.setattr(control, "_dispatch_message", blocked)
  requests = [
    {"jsonrpc": "2.0", "id": n, "method": "tools/list"}
    for n in range(control.MAX_IN_FLIGHT_REQUESTS + 1)
  ] + [{"jsonrpc": "2.0", "id": "ping", "method": "ping"}]
  output = io.StringIO()
  thread = threading.Thread(target=control.serve, args=(
    io.StringIO("".join(json.dumps(item) + "\n" for item in requests)), output,
  ))
  thread.start()
  try:
    deadline = time.monotonic() + 2
    while output.getvalue().count("\n") < 2 and time.monotonic() < deadline:
      time.sleep(0.01)
    early = [json.loads(line) for line in output.getvalue().splitlines()]
    assert {item["id"] for item in early} == {control.MAX_IN_FLIGHT_REQUESTS, "ping"}
    assert early[0]["error"]["message"] == "Server busy; request was not executed."
  finally:
    release.set()
    thread.join(timeout=4)
  assert not thread.is_alive()
  assert sorted(started) == list(range(control.MAX_IN_FLIGHT_REQUESTS))


def test_unexpected_dispatch_exception_becomes_correlated_internal_error(monkeypatch):
  control = _control()

  def broken(_message):
    raise RuntimeError("private details must not escape")

  monkeypatch.setattr(control, "_dispatch_message", broken)
  response = _serve(control, [{"jsonrpc": "2.0", "id": "x", "method": "tools/list"}])
  assert response == [control._error("x", -32603, "Internal error")]


def test_stray_output_and_child_processes_cannot_reach_the_protocol_pipes():
  probe = (
    "import importlib.util, os, subprocess, sys\n"
    f"spec = importlib.util.spec_from_file_location('probe', {str(SCRIPT)!r})\n"
    "control = importlib.util.module_from_spec(spec); spec.loader.exec_module(control)\n"
    "protocol_in, protocol_out = control._claim_protocol_streams()\n"
    "print('stray print'); sys.stdout.flush()\n"
    "child = subprocess.run(['sh', '-c', 'echo child-out; cat'], check=True)\n"
    "protocol_out.write(protocol_in.readline()); protocol_out.flush()\n"
  )
  done = subprocess.run(
    [sys.executable, "-c", probe], input='{"jsonrpc":"2.0"}\n',
    capture_output=True, text=True, timeout=30, check=False,
  )
  assert done.returncode == 0, done.stderr
  # The child's `cat` read /dev/null, not the protocol line.
  assert done.stdout == '{"jsonrpc":"2.0"}\n'
