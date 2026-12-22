"""The one command-line fallback carries a wait's check command literally."""

import importlib.util
import io
import json
from pathlib import Path

import pytest

from app import platform_tools


def _control(monkeypatch):
  monkeypatch.setenv("MOBIUS_RUN_TOKEN", "run-1")
  path = Path(__file__).parents[1] / "scripts" / "mobius_control_mcp.py"
  spec = importlib.util.spec_from_file_location("mobius_control_cli", path)
  module = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(module)
  return module


def test_stdin_arguments_save_a_quoted_command_without_shell_nesting(monkeypatch):
  control = _control(monkeypatch)
  command = "set -o pipefail\nvalue='a \"quoted\" value'\n[[ $value == *quoted* ]]\n"
  captured = []
  monkeypatch.setattr(
    control._WAITS, "_call",
    lambda *args, **_env: captured.append(args) or {"kind": "command"},
  )
  monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({
    "description": "Ready", "command": command,
    "condition_owner": "test executor", "deadline_secs": 600,
  })))

  assert control._cli_call(["call", "declare_wait", "--args-json", "-"]) == 0
  assert captured[0][2]["command"] == command


def test_a_wait_with_both_a_command_and_a_timer_is_refused_before_any_request(
  monkeypatch, capsys,
):
  control = _control(monkeypatch)
  monkeypatch.setattr(
    control._WAITS, "_call", lambda *args, **_env: pytest.fail("must not connect"),
  )

  status = control._cli_call(["call", "declare_wait", "--args-json", json.dumps({
    "description": "Ready", "command": "true", "delay_secs": 60,
    "condition_owner": "x", "deadline_secs": 600,
  })])

  assert status == 1
  error = json.loads(capsys.readouterr().out)["error"]
  assert error["code"] == "invalid_args"
  assert "exactly one of github_checks, command or delay_secs" in error["message"]
  assert error["invalid"] == ["command cannot be combined with delay_secs",
                              "delay_secs cannot be combined with command"]


def test_an_empty_command_beside_a_timer_still_arms_the_timer(monkeypatch):
  control = _control(monkeypatch)
  captured = []
  monkeypatch.setattr(control._WAITS, "_call", lambda *args, **_env: captured.append(args) or {"kind": "timer"})

  assert control._cli_call(["call", "declare_wait", "--args-json", json.dumps({
    "description": "Later", "command": "", "delay_secs": 120,
  })]) == 0
  payload = captured[0][2]
  assert payload["kind"] == "timer"
  assert payload["command"] is None and payload["delay_secs"] == 120


def test_malformed_stdin_arguments_are_a_usage_error(monkeypatch, capsys):
  control = _control(monkeypatch)
  monkeypatch.setattr("sys.stdin", io.StringIO("{not json"))

  assert control._cli_call(["call", "declare_wait", "--args-json", "-"]) == 2
  assert "invalid --args-json" in capsys.readouterr().err


def test_standard_check_details_cross_the_tool_boundary_without_shell_scripting(monkeypatch):
  control = _control(monkeypatch)
  captured = []
  monkeypatch.setattr(control._WAITS, "_call", lambda *args, **_env: captured.append(args) or {"kind": "github_checks"})
  args = {"description": "Checks finish", "github_checks": {
    "repository": "owner/repo", "pull_request": 7, "head_sha": "a" * 40},
    "deadline_secs": 600}
  assert control._cli_call(["call", "declare_wait", "--args-json", json.dumps(args)]) == 0
  payload = captured[0][2]
  assert payload["kind"] == "github_checks"
  assert payload["github_checks"] == args["github_checks"]
  assert payload["command"] is None and payload["delay_secs"] is None


def test_following_a_decision_is_an_exact_top_level_wait_form_not_an_external_poll(monkeypatch):
  control = _control(monkeypatch)
  monkeypatch.setenv("CHAT_ID", "chat")
  captured = []
  monkeypatch.setattr(control._WAITS, "_call", lambda *args, **_env: captured.append(args) or {"status": "waiting"})
  assert control.DECLARE_WAIT_TOOL in platform_tools.OWNER_CONTROL_TOOL_NAMES
  assert control.DECLARE_WAIT_TOOL not in platform_tools.DELEGATED_CONTROL_TOOL_NAMES

  def call(arguments):
    result = control._call_tool({"name": "declare_wait", "arguments": arguments})
    return result["isError"], json.loads(result["content"][0]["text"])

  assert call({"decision": {"chat_id": "source", "question_id": "card"}}) == (False, {"status": "waiting"})
  assert captured == [("POST", "/api/chat-waits/decision", {"chat_id": "source", "question_id": "card"})]
  decision = control._TOOL_DEFINITIONS[control.DECLARE_WAIT_TOOL]["inputSchema"]["properties"]["decision"]
  assert decision["required"] == ["chat_id", "question_id"]
  assert "decision alone" in control._TOOL_DEFINITIONS[control.DECLARE_WAIT_TOOL]["description"]
  # A decision is followed alone, whole and exact; nothing else is sent.
  for bad, fact in (
    ({"decision": {"chat_id": "source", "question_id": "card"}, "deadline_secs": 1},
     ("invalid", ["deadline_secs is not accepted with decision"])),
    ({"decision": {"chat_id": "source", "question_id": "card"}, "description": "x"},
     ("invalid", ["description is not accepted with decision"])),
    ({"decision": {"chat_id": "source"}}, ("invalid", ["decision.question_id is missing"])),
    ({"decision": {"chat_id": "source", "question_id": "card"}, "delay_secs": 60},
     ("invalid", ["delay_secs cannot be combined with decision", "decision cannot be combined with delay_secs"])),
  ):
    failed, payload = call(bad)
    assert failed and payload["error"]["code"] == "invalid_args", bad
    assert payload["error"][fact[0]] == fact[1], payload
  failed, payload = call({"decision": {"chat_id": "source", "question_id": " "}})
  assert failed and payload["error"]["code"] == "invalid_args"
  assert len(captured) == 1


def test_cancel_is_one_exact_wait_id_passed_alone(monkeypatch):
  control = _control(monkeypatch)
  monkeypatch.setenv("CHAT_ID", "chat")
  captured = []
  monkeypatch.setattr(control._WAITS, "_call", lambda *args, **_env: captured.append(args)
                      or {"disposition": "withdrawn"})

  def call(arguments):
    result = control._call_tool({"name": "declare_wait", "arguments": arguments})
    return result["isError"], json.loads(result["content"][0]["text"])

  assert call({"cancel": " wait-1 "}) == (False, {"disposition": "withdrawn"})
  assert captured == [("POST", "/api/chat-waits/wait-1/cancel")]
  for bad in ({"cancel": "wait-1", "description": "Ready"}, {"cancel": "x" * 65}, {"cancel": "  "}):
    failed, payload = call(bad)
    assert failed and payload["error"]["code"] == "invalid_args", bad
  # No form at all names every form it could have been.
  failed, payload = call({})
  assert payload["error"]["missing"] == ["github_checks", "command", "delay_secs", "decision", "cancel"]
  failed, payload = call({"delay_secs": 60})
  assert payload["error"]["missing"] == ["description"]
  assert len(captured) == 1


def test_a_lost_reply_is_reported_as_possibly_applied_not_as_a_failure(monkeypatch):
  path = Path(__file__).parents[1] / "scripts" / "chat_wait.py"
  spec = importlib.util.spec_from_file_location("chat_wait_timeout", path)
  waits = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(waits)
  monkeypatch.setenv("API_BASE_URL", "http://local.test")
  monkeypatch.setenv("AGENT_TOKEN", "token")
  monkeypatch.setenv("CHAT_ID", "chat")

  def slow(*args, **kwargs):
    raise TimeoutError("timed out")

  monkeypatch.setattr(waits, "urlopen", slow)
  with pytest.raises(SystemExit) as lost:
    waits.declare_wait("Ready", delay_secs=60)
  assert "may already have taken effect" in str(lost.value)
  assert "identical declare_wait in the same turn returns the wait it already declared" in str(lost.value)
  with pytest.raises(SystemExit) as lost_cancel:
    waits.cancel_wait("wait-1")
  assert "may already have taken effect" in str(lost_cancel.value)
  assert "declare_wait" not in str(lost_cancel.value)
