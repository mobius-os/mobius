"""The agent tool contract is one reviewed, versioned source of truth.

Models learn tool names and shapes, so an unreviewed change to a definition, or to which roles are
offered a tool, must fail here until it carries a new revision.
"""

import importlib.util
import json
from pathlib import Path

from app import platform_tools, tool_contract

BACKEND = Path(__file__).resolve().parents[1]


def _script(name: str):
  spec = importlib.util.spec_from_file_location(f"test_{name}", BACKEND / "scripts" / f"{name}.py")
  module = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(module)
  return module


def test_checked_in_snapshot_matches_the_rendered_contract():
  render = _script("render_tool_contract")
  assert render.SNAPSHOT_PATH.read_text(encoding="utf-8") == render.render_snapshot(), (
    "Refresh it with: python3 backend/scripts/render_tool_contract.py --write"
  )


def test_a_contract_change_needs_a_new_revision_with_its_digest():
  render = _script("render_tool_contract")
  assert tool_contract.CONTRACT_REVISION == max(tool_contract.REVISION_DIGESTS)
  assert render.contract_digest(render.render_contract()) == (
    tool_contract.REVISION_DIGESTS[tool_contract.CONTRACT_REVISION]
  ), "Bump CONTRACT_REVISION, append its digest and add a TOOL_CONTRACT.md changelog entry"


def test_control_server_lists_exactly_the_contract_definitions():
  control = _script("mobius_control_mcp")
  assert json.dumps(control._TOOL_DEFINITIONS) == json.dumps(tool_contract.TOOL_DEFINITIONS)
  for name, definition in tool_contract.TOOL_DEFINITIONS.items():
    assert definition["name"] == name


def test_every_role_is_offered_only_defined_tools():
  for flags in ({"top_level": True}, {"top_level": True, "coordination_enabled": False},
                {"top_level": False}):
    offered = platform_tools.expected_control_tool_names(**flags)
    assert set(offered) <= set(tool_contract.TOOL_DEFINITIONS)


def test_retired_tool_names_are_never_offered_and_point_at_live_replacements():
  for name, retired in tool_contract.RETIRED_TOOLS.items():
    assert name not in tool_contract.TOOL_DEFINITIONS
    assert retired["replaced_by"] is None or retired["replaced_by"] in tool_contract.TOOL_DEFINITIONS


def test_rules_only_a_tool_description_states_stay_in_it():
  """core.md leaves these to the description, so no other text says them."""
  for name, rule in {
    "request_key": "ends this turn",
    "request_deletion_confirmation": "ends the turn",
    "screenshot": "embed line into your reply before describing",
    "send_agent_message": "logs by absolute path",
    "finish_agent_work": "finished_claims completes",
  }.items():
    assert rule in tool_contract.TOOL_DEFINITIONS[name]["description"], name


# --- The error contract: every failure is {"error": {"code", "message", ...}} ---

def _error(result):
  assert result["isError"] is True
  return json.loads(result["content"][0]["text"])["error"]


def _owner_control(monkeypatch):
  monkeypatch.setenv("CHAT_ID", "chat-1")
  monkeypatch.setenv("MOBIUS_RUN_TOKEN", "run-1")
  return _script("mobius_control_mcp")


def test_a_misnamed_argument_is_named_with_its_likely_intent_before_anything_runs(monkeypatch):
  control = _owner_control(monkeypatch)
  ran = []
  monkeypatch.setitem(control._TOOL_HANDLERS, "message_agent", lambda arguments: ran.append(arguments))
  error = _error(control._call_tool({"name": "message_agent",
                                     "arguments": {"helper": "review", "mesage": "hi"}}))
  assert error["code"] == "invalid_args"
  assert error["unknown"] == ["mesage"] and error["missing"] == ["message"]
  assert error["did_you_mean"] == {"mesage": "message"}
  assert error["expected"] == list(tool_contract.TOOL_DEFINITIONS["message_agent"]["inputSchema"]["properties"])
  assert ran == []


def test_a_tool_outside_the_role_differs_from_an_unknown_or_retired_name(monkeypatch):
  control = _owner_control(monkeypatch)
  # No installed app offers these names either.
  monkeypatch.setattr(control, "_agent_api_call", lambda *_args, **_kwargs: {"tools": []})
  monkeypatch.delenv("MOBIUS_RUN_TOKEN")  # a helper: owner_input is not offered
  assert _error(control._call_tool({"name": "owner_input", "arguments": {"op": "list"}}))["code"] == (
    "not_available_in_role")
  # A retired name is recorded as contract data, but a call is just unavailable.
  assert _error(control._call_tool({"name": "request_question", "arguments": {}}))["code"] == "unknown_tool"
  assert _error(control._call_tool({"name": "no_such_tool", "arguments": {}}))["code"] == "unknown_tool"


def test_a_backend_refusal_keeps_its_typed_code_or_is_classified_by_status(monkeypatch):
  import io
  import urllib.error

  control = _owner_control(monkeypatch)
  monkeypatch.setenv("API_BASE_URL", "http://backend.test")
  monkeypatch.setenv("AGENT_TOKEN", "t")
  bodies = iter([
    (409, {"detail": "Already claimed."}),
    (409, {"detail": {"code": "quote_changed", "message": "The quote changed."}}),
    (503, {"detail": "Down."}),
  ])

  def refuse(request, timeout=None):
    status, body = next(bodies)
    raise urllib.error.HTTPError(request.full_url, status, "x", {}, io.BytesIO(json.dumps(body).encode()))

  monkeypatch.setattr(control, "urlopen", refuse)
  call = {"name": "claim_agent_work", "arguments": {"work_key": "pr:1", "summary": "Merge it"}}
  assert _error(control._call_tool(call)) == {"code": "conflict", "message": "Already claimed.", "status": 409}
  assert _error(control._call_tool(call))["code"] == "quote_changed"
  assert _error(control._call_tool(call))["code"] == "upstream_error"


def test_a_helper_library_refusal_keeps_its_http_status(monkeypatch):
  import io
  import urllib.error

  control = _owner_control(monkeypatch)

  def promote(*_args, **_kwargs):
    try:
      raise urllib.error.HTTPError("http://x", 409, "x", {}, io.BytesIO(b""))
    except urllib.error.HTTPError as exc:
      raise SystemExit("goal promotion failed (409): This chat already has unfinished Goal work.") from exc

  monkeypatch.setattr(control._GOALS, "promote_goal", promote)
  error = _error(control._call_tool({"name": "promote_goal", "arguments": {"objective": "Ship"}}))
  assert (error["code"], error["status"]) == ("conflict", 409)
  assert "unfinished Goal work" in error["message"]


def test_read_more_refuses_a_cursor_it_did_not_issue(monkeypatch):
  control = _owner_control(monkeypatch)
  for cursor in ("not-base64!", "e30", "eyJ0b29sIjoib3duZXJfaW5wdXQiLCJhcmdzIjp7fSwib2Zmc2V0IjowfQ"):
    assert _error(control._call_tool({"name": "read_more", "arguments": {"cursor": cursor}}))["code"] == (
      "invalid_cursor")


def test_every_revision_has_a_changelog_row():
  changelog = (BACKEND.parent / "TOOL_CONTRACT.md").read_text(encoding="utf-8")
  for revision in tool_contract.REVISION_DIGESTS:
    assert f"\n| {revision} | " in changelog


def test_read_more_takes_only_the_exact_cursor_shape_it_issues(monkeypatch):
  import base64

  control = _owner_control(monkeypatch)
  monkeypatch.setattr(control, "_agent_api_call", lambda *_args, **_kwargs: {"role": "coordinator"})

  def cursor(state):
    return base64.urlsafe_b64encode(json.dumps(state).encode()).decode().rstrip("=")

  forged = [
    {"tool": "read_goal", "args": {}, "offset": 1},  # a paged read without its version
    {"tool": "read_goal", "args": {"version": "abcdefabcdef"}, "offset": 1, "version": "abcdefabcdef"},
    {"tool": [], "args": {}, "offset": 1},
    {"tool": "read_goal", "args": {}, "offset": 0, "version": "abcdefabcdef"},
    {"tool": "read_goal", "args": {}, "offset": 1, "version": "not-a-version"},
    {"tool": "read_goal", "args": {}, "offset": 1, "version": "abcdefabcdef", "extra": 1},
    {"tool": "read_agent_message", "args": {"message_id": "n", "offset": 9}, "offset": 1},
  ]
  for state in forged:
    result = control._call_tool({"name": "read_more", "arguments": {"cursor": cursor(state)}})
    assert _error(result)["code"] == "invalid_cursor", state


def test_typed_refusal_facts_stay_data_but_never_replace_the_envelope(monkeypatch):
  import io
  import urllib.error

  control = _owner_control(monkeypatch)
  monkeypatch.setenv("API_BASE_URL", "http://backend.test")
  monkeypatch.setenv("AGENT_TOKEN", "t")
  body = {"detail": {"code": "progress_incomplete", "message": "a cannot complete at 1/3 progress",
                     "task_id": "a", "current": 1, "total": 3, "status": "spoofed"}}

  def refuse(request, timeout=None):
    raise urllib.error.HTTPError(request.full_url, 422, "x", {}, io.BytesIO(json.dumps(body).encode()))

  monkeypatch.setattr(control, "urlopen", refuse)
  error = _error(control._call_tool({"name": "claim_agent_work",
                                     "arguments": {"work_key": "pr:1", "summary": "Merge it"}}))
  assert error == {"code": "progress_incomplete", "message": "a cannot complete at 1/3 progress",
                   "status": 422, "task_id": "a", "current": 1, "total": 3}


def test_a_helper_library_refusal_keeps_the_backends_typed_code(monkeypatch):
  import io
  import urllib.error

  control = _owner_control(monkeypatch)
  raw = json.dumps({"detail": {"code": "goal_exists", "message": "Resume it.", "goal_id": "g1"}})

  def promote(*_args, **_kwargs):
    try:
      raise urllib.error.HTTPError("http://x", 409, "x", {}, io.BytesIO(b""))
    except urllib.error.HTTPError as exc:
      failure = SystemExit("goal promotion failed (409): ...")
      failure.http_status, failure.http_body = 409, raw
      raise failure from exc

  monkeypatch.setattr(control._GOALS, "promote_goal", promote)
  error = _error(control._call_tool({"name": "promote_goal", "arguments": {"objective": "Ship"}}))
  assert error == {"code": "goal_exists", "message": "Resume it.", "status": 409, "goal_id": "g1"}


def test_a_platform_refusal_of_an_app_tool_call_uses_the_error_shape(monkeypatch):
  control = _owner_control(monkeypatch)
  monkeypatch.setattr(control, "_agent_api_call", lambda *_args, **_kwargs: (_ for _ in ()).throw(
    control.ToolRefusal("conflict", "App is updating.", status=409)))
  assert _error(control._call_app_tool("gmail_read", {}, None)) == {
    "code": "conflict", "message": "App is updating.", "status": 409}


def test_wrong_type_arguments_never_reach_the_tool(monkeypatch):
  control = _owner_control(monkeypatch)
  ran = []
  for name in ("list_apps", "update_goal", "owner_input"):
    monkeypatch.setitem(control._TOOL_HANDLERS, name, lambda arguments: ran.append(arguments) or {})
  refused = {
    ("list_apps", "id must be integer, not string"): {"id": "7"},
    ("list_apps", "with_source_dir must be boolean, not string"): {"with_source_dir": "false"},
    ("update_goal", 'tasks[0].status must be one of "pending"'): {
      "tasks": [{"id": "a", "status": "done"}]},
    ("update_goal", "tasks[0].progress.total is missing"): {
      "tasks": [{"id": "a", "progress": {"current": 1}}]},
    ("update_goal", "tasks[0].owner is not accepted"): {"tasks": [{"id": "a", "owner": "me"}]},
    ("owner_input", "op must be one of"): {"op": "ask"},
  }
  for (name, problem), arguments in refused.items():
    error = _error(control._call_tool({"name": name, "arguments": arguments}))
    assert error["code"] == "invalid_args", arguments
    assert any(found.startswith(problem) for found in error["invalid"]), error
  assert ran == []
  # A matching value, an int for a string-or-integer union, and null for an
  # optional argument (which the tools read as absent) all reach the tool.
  for name, arguments in (("list_apps", {"id": 7, "with_source_dir": False}),
                          ("list_apps", {"slug": None}),
                          ("update_goal", {"tasks": [{"id": "a", "progress": {"current": 1, "total": 2}}]})):
    assert control._call_tool({"name": name, "arguments": arguments})["isError"] is False
  assert len(ran) == 3


def test_an_integer_is_judged_by_value_as_json_schema_does(monkeypatch):
  control = _owner_control(monkeypatch)
  monkeypatch.setattr(control, "_agent_api_json", lambda *_args, **_kwargs: [
    {"id": 3, "name": "Notes", "slug": "notes"}, {"id": 7, "name": "Tasks", "slug": "tasks"}])
  listed = [control._call_tool({"name": "list_apps", "arguments": {"id": value}})
            for value in (7, 7.0)]
  assert listed[0] == listed[1] and listed[0]["isError"] is False
  assert json.loads(listed[0]["content"][0]["text"]) == [{"id": 7, "name": "Tasks", "slug": "tasks"}]

  # Nested integers reach the tool as the Python int it reads them as.
  ran = []
  monkeypatch.setitem(control._TOOL_HANDLERS, "update_goal", lambda arguments: ran.append(arguments) or {})
  progress = {"current": 1.0, "total": 2}
  assert control._call_tool({"name": "update_goal", "arguments": {
    "tasks": [{"id": "a", "progress": progress}]}})["isError"] is False
  assert ran[0]["tasks"][0]["progress"] == {"current": 1, "total": 2}
  assert type(ran[0]["tasks"][0]["progress"]["current"]) is int

  # A boolean or a fractional number is still not an integer.
  for value, kind in ((True, "boolean"), (7.5, "number")):
    error = _error(control._call_tool({"name": "list_apps", "arguments": {"id": value}}))
    assert error["invalid"] == [f"id must be integer, not {kind}"]
  error = _error(control._call_tool({"name": "update_goal", "arguments": {
    "tasks": [{"id": "a", "progress": {"current": 0.5, "total": 2}}]}}))
  assert error["invalid"] == ["tasks[0].progress.current must be integer, not number"]
  assert len(ran) == 1


class _Reply:
  def __init__(self, body: bytes):
    self.body = body

  def __enter__(self):
    return self

  def __exit__(self, *_exc):
    return False

  def read(self, *_args):
    return self.body


def test_an_unreadable_reply_to_a_write_is_outcome_unknown_not_invalid_args(monkeypatch):
  control = _owner_control(monkeypatch)
  monkeypatch.setenv("API_BASE_URL", "http://backend.test")
  monkeypatch.setenv("AGENT_TOKEN", "t")
  cut_short = lambda *_args, **_kwargs: _Reply(b'{"id": "wait-1", "status": ')
  # The backend answered, so the write may have run: never "nothing ran".
  monkeypatch.setattr(control._WAITS, "urlopen", cut_short)
  error = _error(control._call_tool({"name": "declare_wait",
                                     "arguments": {"description": "Ready", "delay_secs": 60}}))
  assert error["code"] == "outcome_unknown"
  assert "identical declare_wait in the same turn returns the wait" in error["message"]
  monkeypatch.setattr(control, "urlopen", cut_short)
  error = _error(control._call_tool({"name": "send_agent_message", "arguments": {
    "recipients": ["peer"], "body": "Hi", "send_id": "s1"}}))
  assert error["code"] == "outcome_unknown" and "send_id=s1" in error["message"]
  monkeypatch.setattr(control, "urlopen", lambda *_args, **_kwargs: _Reply(b"[]"))
  error = _error(control._call_tool({"name": "claim_agent_work",
                                     "arguments": {"work_key": "pr:1", "summary": "Merge it"}}))
  assert error["code"] == "outcome_unknown"


def test_a_lost_goal_promotion_reply_is_outcome_unknown(monkeypatch):
  control = _owner_control(monkeypatch)
  monkeypatch.setenv("API_BASE_URL", "http://backend.test")
  monkeypatch.setenv("AGENT_TOKEN", "t")

  class SlowReply(_Reply):
    def read(self, *_args):
      raise TimeoutError("timed out")

  for reply in (SlowReply(b""), _Reply(b"{not json")):
    monkeypatch.setattr(control._GOALS, "urlopen", lambda *_args, reply=reply, **_kwargs: reply)
    error = _error(control._call_tool({"name": "promote_goal", "arguments": {"objective": "Ship"}}))
    assert error["code"] == "outcome_unknown", error
    assert "returns the Goal it promoted" in error["message"]


def test_only_a_tools_own_value_rejection_reads_as_invalid_args(monkeypatch):
  control = _owner_control(monkeypatch)

  def decode_fails(_arguments):
    raise json.JSONDecodeError("Expecting value", "", 0)

  monkeypatch.setitem(control._TOOL_HANDLERS, "list_agents", decode_fails)
  assert _error(control._call_tool({"name": "list_agents", "arguments": {}}))["code"] == "failed"


# --- Revision 6: merged tools keep every ability, and retired names say where it went ---

def test_a_retired_name_answers_with_its_replacement_in_the_exact_new_shape(monkeypatch):
  control = _owner_control(monkeypatch)
  monkeypatch.setattr(control, "_agent_api_call", lambda *_args, **_kwargs: {"tools": []})
  claim = {"work_key": "pr:1", "field": "outcome", "digest": "abc123def456"}
  examples = {
    "list_agent_peers": ({}, {"name": "list_agents", "arguments": {"peers": True}}),
    "update_goal_tasks": ({"tasks": [{"id": "a"}]}, {"name": "update_goal", "arguments": {"tasks": [{"id": "a"}]}}),
    "wait_for_decision": ({"chat_id": "c", "question_id": "q"},
                          {"name": "declare_wait", "arguments": {"decision": {"chat_id": "c", "question_id": "q"}}}),
    "cancel_wait": ({"wait_id": "w"}, {"name": "declare_wait", "arguments": {"cancel": "w"}}),
    "read_agent_message": ({"message_id": "n"}, {"name": "read_more", "arguments": {"message_id": "n"}}),
    "read_work_claim": (claim, {"name": "read_more", "arguments": claim}),
  }
  assert set(examples) <= set(tool_contract.RETIRED_TOOLS)
  for name, (old, new) in examples.items():
    error = _error(control._call_tool({"name": name, "arguments": old}))
    assert error["code"] == "unknown_tool", name
    assert (error["retired"], error["replaced_by"], error["call"]) == (name, new["name"], new)
    assert f"call {tool_contract.RETIRED_TOOLS[name]['shape']} instead" in error["message"]
    assert tool_contract.replacement_call(name, old) == new
    # The rewritten call is one the live tool accepts.
    control._check_arguments(new["name"], new["arguments"])
    if new["name"] == "read_more":
      control._read_more_form(new["arguments"])
  # A replacement this run is not offered says so.
  monkeypatch.delenv("MOBIUS_RUN_TOKEN")
  assert "not offered declare_wait either" in _error(control._call_tool(
    {"name": "wait_for_decision", "arguments": {"chat_id": "c", "question_id": "q"}}))["message"]


def test_a_retired_name_still_explains_itself_when_the_app_catalogue_is_down(monkeypatch):
  control = _owner_control(monkeypatch)
  monkeypatch.setattr(control, "_agent_api_call", lambda *_args, **_kwargs: (_ for _ in ()).throw(
    control.ToolRefusal("upstream_error", "Down.", status=503)))
  error = _error(control._call_tool({"name": "cancel_wait", "arguments": {"wait_id": "w"}}))
  assert error["replaced_by"] == "declare_wait"


def test_list_agents_lists_helpers_or_peers_never_both(monkeypatch):
  control = _owner_control(monkeypatch)
  paths = []
  monkeypatch.setattr(control, "_agent_api_call", lambda method, path, *_a, **_k: paths.append(path) or {
    "peers": [], "items": []})
  assert control._call_tool({"name": "list_agents", "arguments": {}})["isError"] is False
  assert control._call_tool({"name": "list_agents", "arguments": {"peers": False}})["isError"] is False
  assert control._call_tool({"name": "list_agents", "arguments": {"peers": True}})["isError"] is False
  assert paths[-1] == "/api/agent-coordination/room" and paths[0].startswith("/api/delegations?")
  error = _error(control._call_tool({"name": "list_agents", "arguments": {"peers": True, "helper": "x"}}))
  assert error["code"] == "invalid_args" and error["invalid"] == ["helper cannot be combined with peers"]
  error = _error(control._call_tool({"name": "list_agents", "arguments": {"peers": "yes"}}))
  assert error["invalid"] == ["peers must be boolean, not string"]
  assert len(paths) == 3


def test_request_key_names_what_an_inject_lacks_or_does_not_take(monkeypatch):
  control = _owner_control(monkeypatch)
  sent = []
  monkeypatch.setattr(control, "_agent_api_json", lambda *args, **_kwargs: sent.append(args) or {
    "state": "answered_without_card", "answer": {"status": "granted"}})

  def ask(inject):
    return control._call_tool({"name": "request_key", "arguments": {
      "key": "store", "reason": "Upload the build.", "inject": inject}})

  refused = {
    "aws_sigv4": ({"type": "aws_sigv4", "access_key_id": "id", "secret_access_key": "secret"},
                  ["inject (aws_sigv4).region is missing", "inject (aws_sigv4).service is missing"]),
    "header": ({"type": "header", "name": "X-Key", "prefx": "Token "},
               ["inject (header).prefx is not accepted"]),
    "slots": ({"type": "slots", "slots": [{"type": "header", "name": "X"}, {"type": "cookie"}]},
              ["inject.slots[0] (header).template is missing",
               'inject.slots[1].type must be one of "header", "query", "body"']),
    "jwt": ({"type": "jwt_bearer", "private_key": "pem", "claims": {"iss": "a", "iat": 1},
             "exchange": {"installation_id": "1"}},
            ["inject.claims.iat is not accepted", "inject.exchange.kind is missing"]),
  }
  for label, (inject, problems) in refused.items():
    error = _error(ask(inject))
    assert error["code"] == "invalid_args", label
    assert error["invalid"] == problems, label
    assert "secure-input" in error["message"] and "Nothing was asked" in error["message"]
  # An unknown type is refused by the listed enum, before anything runs.
  assert _error(ask({"type": "cookie"}))["invalid"][0].startswith("inject.type must be one of")
  assert sent == []
  for inject in ({"type": "header", "name": "X-Key", "prefix": "Token "},
                 {"type": "query", "name": "api_key"},
                 {"type": "oauth2_refresh", "client_id": "client_id", "client_secret": "client_secret",
                  "refresh_token": "refresh_token", "token_endpoint": "https://oauth2.example.com/token"},
                 {"type": "slots", "slots": [{"type": "body", "format": "json", "field": "k", "part": "secret"}]}):
    assert ask(inject)["isError"] is False, inject
  assert len(sent) == 4


def test_request_key_definition_stays_short_and_points_to_secure_input():
  definition = tool_contract.TOOL_DEFINITIONS["request_key"]
  assert len(json.dumps(definition, ensure_ascii=False)) < 2500
  assert "secure-input" in definition["description"]
  assert "secure-input" in definition["inputSchema"]["properties"]["inject"]["description"]
  skill = (BACKEND / "scripts" / "seed-skills" / "secure-input.md").read_text(encoding="utf-8")
  for shape in ("aws_sigv4", "jwt_bearer", "oauth2_refresh", "{type: slots", "{type: basic",
                "multiline", "secret: false", "refused with exactly what is missing"):
    assert shape in skill, shape
  # Every type the listed enum offers has its fields checked.
  assert set(definition["inputSchema"]["properties"]["inject"]["properties"]["type"]["enum"]) == set(
    tool_contract.KEY_INJECT_FIELDS)
