"""Provider-neutral Möbius controls are exposed consistently and safely."""

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import app_tools, platform_tools


def test_goal_copy_guidance_separates_owner_text_from_verification_evidence():
  control = _control_module()
  objective = control._TOOL_DEFINITIONS['promote_goal']['inputSchema']['properties']['objective']
  complete = control._TOOL_DEFINITIONS['update_goal']['inputSchema']['properties']['complete']
  assert 'plain-language outcome shown to the owner' in objective['description']
  assert 'verification criteria in tasks' in objective['description']
  assert 'Set true after verifying the whole outcome' in complete['description']
  assert 'evidence in task results and the current state in the chat summary' in complete['description']
  assert 'No separate success summary' in complete['description']
  assert complete['type'] == 'boolean'
  assert complete['enum'] == [True]
  assert 'maxLength' not in complete


def test_no_agent_is_offered_a_chat_note_tool(monkeypatch):
  """The note is saved only as a block in reply text (app.silent_chat_note),
  so no authority level lists, configures or dispatches a tool for it."""
  control = _control_module()
  assert "checkpoint_chat" not in control._TOOL_DEFINITIONS
  assert "checkpoint_chat" not in control._TOOL_HANDLERS
  for names in (
    platform_tools.CONTROL_TOOL_NAMES, platform_tools.OWNER_CONTROL_TOOL_NAMES,
    platform_tools.DELEGATED_CONTROL_TOOL_NAMES,
  ):
    assert "checkpoint_chat" not in names
  monkeypatch.setenv("MOBIUS_RUN_TOKEN", "run")
  result = control._call_tool_as_caller("checkpoint_chat", {"digest_entry": "x"})
  assert result["isError"] is True


def test_notify_owner_leaves_owner_input_cards_to_their_own_notification():
  """A saved card already notifies the owner; the tool must not invite a
  duplicate push for a question."""
  control = _control_module()
  description = control._TOOL_DEFINITIONS["notify_owner"]["description"]
  assert "question that needs them" not in description
  assert "not for anything recorded with owner_input" in description
  assert "showing it sends its own notification" in description
  assert "a finished long task" in description


@pytest.mark.parametrize("top_level,coordination", [(True, True), (True, False), (False, True)])
def test_helpers_are_builtin_without_subagents_app(monkeypatch, top_level, coordination):
  monkeypatch.delenv("MOBIUS_SUBAGENT_HELPER", raising=False)
  monkeypatch.setenv("MOBIUS_RUN_TOKEN", "run" if top_level else "")
  monkeypatch.setenv("MOBIUS_COORDINATION_ENABLED", "1" if coordination else "0")
  control = _control_module()
  monkeypatch.setattr(control, "_app_tool_listings", lambda: [])
  names = platform_tools.expected_control_tool_names(
    top_level=top_level, coordination_enabled=coordination,
  )
  configured = platform_tools.codex_turn_mcp_config(
    None, control_enabled=True, top_level=top_level,
    coordination_enabled=coordination,
  )["mcp_servers"]["mobius_control"]["tools"]
  listed = control._dispatch_message({
    "jsonrpc": "2.0", "id": 1, "method": "tools/list",
  })["result"]["tools"]
  assert tuple(configured) == names == tuple(tool["name"] for tool in listed)
  assert set(platform_tools.HELPER_TOOL_NAMES) <= set(names)
  assert "Delegate to helper agents with spawn_agent" in control._initialize_result({})["instructions"]
  assert "claim_agent_work" in names and "checkpoint_chat" not in names
  assert ("send_agent_message" in names) is (not top_level or coordination)
  peers = next(tool for tool in listed if tool["name"] == "list_agents")["inputSchema"]["properties"]["peers"]
  assert peers["type"] == "boolean"
  assert not {"list_agent_peers", "read_agent_message", "read_work_claim", "update_goal_tasks",
              "wait_for_decision", "cancel_wait"} & set(names)


def test_spawn_defaults_to_actual_calling_turn_and_no_app_owner(monkeypatch):
  control = _control_module()
  monkeypatch.setenv("CHAT_ID", "parent")
  monkeypatch.setenv("MOBIUS_AGENT_PROVIDER", "codex")
  monkeypatch.setenv("MOBIUS_AGENT_MODEL", "gpt-current")
  monkeypatch.setenv("MOBIUS_AGENT_EFFORT", "high")
  calls = []
  def api(method, path, body=None):
    if path.endswith("/capabilities"):
      return {"connections": {"codex": {"configured": True}},
              "models": {"codex": [{"id": "gpt-current", "name": "Current"}]},
              "defaults": {"codex": "other"}}
    calls.append((method, path, body))
    return {"id": "child", "task_key": "review"}
  monkeypatch.setattr(control, "_agent_api_call", api)
  result = control._call_tool({"name": "spawn_agent", "arguments": {
    "name": "review", "task": "Review",
  }})
  assert result["isError"] is False
  assert calls[0][2] == {
    "app_id": None, "parent_chat_id": "parent", "task_key": "review",
    "prompt": "Review", "provider": "codex", "model": "gpt-current",
    "effort": "high", "scope": "write", "notify_parent_on_complete": True,
  }


def test_explicit_app_preference_overrides_turn_without_routing_provider(monkeypatch):
  control = _control_module()
  monkeypatch.setenv("MOBIUS_AGENT_PROVIDER", "codex")
  monkeypatch.setenv("MOBIUS_AGENT_MODEL", "current")
  monkeypatch.setenv("MOBIUS_AGENT_EFFORT", "medium")
  monkeypatch.setattr(control, "_agent_api_call", lambda *args: {
    "connections": {"codex": {"configured": True}},
    "config": {"providers": {"codex": {"enabled": True,
               "default_model": "configured", "default_effort": "high"}}},
    "models": {"codex": [{"id": "configured", "name": "Configured"}]},
  })
  assert control._helper_selection({}) == ("codex", "configured", "high")
  assert control._helper_selection({"model": "Configured", "effort": "low"}) == (
    "codex", "configured", "low")


def test_paused_preference_refuses_implicit_calling_provider_but_explicit_override_works(monkeypatch):
  control = _control_module()
  monkeypatch.setenv("MOBIUS_AGENT_EFFORT", "medium")
  monkeypatch.setenv("MOBIUS_AGENT_PROVIDER", "codex")
  monkeypatch.setenv("MOBIUS_AGENT_MODEL", "current")
  monkeypatch.setattr(control, "_agent_api_call", lambda *args: {
    "connections": {"codex": {"configured": True},
                    "claude": {"configured": True}},
    "config": {"providers": {"codex": {"enabled": False}}},
    "models": {"codex": [{"id": "current"}],
               "claude": [{"id": "sonnet"}]},
    "defaults": {"claude": "sonnet"},
  })
  with pytest.raises(RuntimeError, match="paused"):
    control._helper_selection({})
  assert control._helper_selection({"provider": "codex"}) == (
    "codex", "current", "medium")
  assert control._helper_selection({"provider": "claude"}) == (
    "claude", "sonnet", None)


def test_shared_discovery_does_not_import_backend_dependencies():
  source = platform_tools._control_script()
  result = subprocess.run([
    sys.executable, "-S", "-c",
    "import runpy, sys; runpy.run_path(sys.argv[1], run_name='control_probe'); "
    "assert 'app' not in sys.modules; assert 'sqlalchemy' not in sys.modules",
    source,
  ], capture_output=True, text=True, check=False)
  assert result.returncode == 0, result.stderr


def test_spawn_forwards_an_explicit_goal_task_without_guessing(
  monkeypatch,
):
  monkeypatch.setenv("MOBIUS_AGENT_PROVIDER", "codex")
  monkeypatch.setenv("MOBIUS_AGENT_MODEL", "current")
  monkeypatch.setenv("CHAT_ID", "parent")
  control = _control_module()
  sent = []
  def api(method, path, body=None):
    if path.endswith("/capabilities"):
      return {"connections": {"codex": {"configured": True}},
              "models": {"codex": [{"id": "current"}]}}
    sent.append((method, path, body))
    return {"id": "child", "task_key": "review"}
  monkeypatch.setattr(control, "_agent_api_call", api)
  arguments = {
    "name": "review", "task": "Review",
  }
  control._call_spawn_agent({**arguments, "plan_task": " verify "})
  assert sent[-1][2]["plan_task"] == "verify"
  control._call_spawn_agent(arguments)
  assert "plan_task" not in sent[-1][2]
  for invalid in ("", "  ", 7, None, "x" * 129):
    with pytest.raises(ValueError, match="plan_task"):
      control._call_spawn_agent({**arguments, "plan_task": invalid})
  schema = control._TOOL_DEFINITIONS["spawn_agent"]["inputSchema"]
  assert schema["properties"]["plan_task"]["maxLength"] == 128


def test_spawn_forwards_an_optional_title_and_lists_it(monkeypatch):
  monkeypatch.setenv("MOBIUS_AGENT_PROVIDER", "codex")
  monkeypatch.setenv("MOBIUS_AGENT_MODEL", "current")
  monkeypatch.setenv("CHAT_ID", "parent")
  control = _control_module()
  sent = []
  def api(method, path, body=None):
    if path.endswith("/capabilities"):
      return {"connections": {"codex": {"configured": True}},
              "models": {"codex": [{"id": "current"}]}}
    sent.append(body)
    return {"id": "child", "task_key": "review", "title": "Reviewing the diff"}
  monkeypatch.setattr(control, "_agent_api_call", api)
  view = control._call_spawn_agent({
    "name": "review", "task": "Review", "title": "  Reviewing the diff ",
  })
  assert sent[-1]["title"] == "Reviewing the diff"
  assert view["title"] == "Reviewing the diff"
  control._call_spawn_agent({"name": "review", "task": "Review", "title": " "})
  assert "title" not in sent[-1]
  schema = control._TOOL_DEFINITIONS["spawn_agent"]["inputSchema"]
  assert "title" in schema["properties"] and "title" not in schema["required"]
  assert schema["properties"]["title"]["maxLength"] == 256


def test_claude_pointer_does_not_replace_missing_helpers_with_a_provider_cli():
  text = (Path(__file__).resolve().parents[1] / "scripts/seed-skills/claude.md").read_text()
  assert "current tool list" in text
  assert "continue locally and sequentially" in text
  assert "launch a provider CLI as a substitute" in text
  assert "claude -p" not in text


def test_control_server_configs_share_one_script_and_no_secret_arguments():
  claude = platform_tools.claude_control_servers(enabled=True)
  codex = platform_tools.codex_turn_mcp_config(None, control_enabled=True)

  claude_server = claude[platform_tools.CONTROL_SERVER_NAME]
  codex_server = codex["mcp_servers"][platform_tools.CONTROL_SERVER_NAME]
  assert claude_server["command"] == sys.executable
  assert codex_server["command"] == sys.executable
  assert claude_server["args"] == codex_server["args"]
  assert claude_server["args"][0].endswith("/scripts/mobius_control_mcp.py")
  assert "env" not in claude_server
  assert "env" not in codex_server
  assert "env_vars" not in claude_server
  assert codex_server["env_vars"] == list(platform_tools.CONTROL_ENV_VARS)
  assert set(codex_server["env_vars"]) == {
    "API_BASE_URL", "AGENT_TOKEN", "CHAT_ID", "MOBIUS_RUN_TOKEN",
    "MOBIUS_COORDINATION_ENABLED",
    # Non-secret calling-turn selection and delegation identity.
    "MOBIUS_AGENT_PROVIDER", "MOBIUS_AGENT_MODEL", "MOBIUS_AGENT_EFFORT",
    "MOBIUS_DELEGATION_ID",
    # Non-secret list of the providers spawn_agent offers.
    "MOBIUS_HELPER_PROVIDERS",
    # Non-secret id of the chat's project: whether its memory tool is offered.
    "PROJECT_ID",
    # Non-secret menu of a confined app agent's declared tools.
    "MOBIUS_AGENT_TOOLS", "MOBIUS_AGENT_APP_TOOLS",
    # Non-secret capture context for the screenshot tool.
    "VIEWPORT_WIDTH", "VIEWPORT_HEIGHT", "VIEWPORT_PIXEL_RATIO",
    "AGENT_BROWSER_SESSION", "AGENT_BROWSER_PROFILE", "AGENT_BROWSER_ARGS",
    "AGENT_BROWSER_CONFIG", "AGENT_BROWSER_EXECUTABLE_PATH",
    "MOBIUS_SCREENSHOT_REAL_BROWSER",
  }
  assert "default_tools_approval_mode" not in codex_server
  assert codex_server["tools"] == {
    name: {"approval_mode": "approve"}
    for name in platform_tools.CONTROL_TOOL_NAMES
  }


def test_codex_control_merges_without_mutating_remote_connector_snapshot():
  remote = {"mcp_servers": {"search": {"url": "https://mcp.example/mcp"}}}
  plan = SimpleNamespace(codex_config=remote)

  merged = platform_tools.codex_turn_mcp_config(plan, control_enabled=True)

  assert set(merged["mcp_servers"]) == {"search", "mobius_control"}
  assert remote == {
    "mcp_servers": {"search": {"url": "https://mcp.example/mcp"}},
  }
  assert platform_tools.codex_turn_mcp_config(
    None, control_enabled=False,
  ) is None


def test_codex_waits_for_the_control_server_so_listed_controls_are_callable():
  """Without `required`, Codex ran a resumed turn's first code-mode exec before
  this server listed its tools, so `tools.mcp__mobius_control__*` was not a
  function (reproduced on Codex 0.167.2 with a slow tools/list). Connectors
  stay optional: an unreachable remote must not block the turn."""
  plan = SimpleNamespace(codex_config={"mcp_servers": {"search": {"url": "https://mcp.example/mcp"}}})

  servers = platform_tools.codex_turn_mcp_config(plan, control_enabled=True)["mcp_servers"]

  assert servers[platform_tools.CONTROL_SERVER_NAME]["required"] is True
  assert "required" not in servers["search"]


def test_isolated_owner_control_omits_peer_messaging_tools(monkeypatch):
  expected = platform_tools.OWNER_CONTROL_TOOL_NAMES
  assert platform_tools.expected_control_tool_names(
    top_level=True, coordination_enabled=False,
  ) == expected
  configured = platform_tools.codex_turn_mcp_config(
    None, control_enabled=True, coordination_enabled=False,
  )
  assert set(configured["mcp_servers"]["mobius_control"]["tools"]) == set(
    expected
  )

  control = _control_module()
  monkeypatch.setenv("MOBIUS_RUN_TOKEN", "run-1")
  monkeypatch.setenv("MOBIUS_COORDINATION_ENABLED", "0")
  assert control._available_tool_names() == expected


def test_isolated_owner_keeps_durable_work_claims_without_peer_messaging(monkeypatch):
  """Restarting into an otherwise idle instance cannot hide claim ownership."""
  monkeypatch.setenv("MOBIUS_RUN_TOKEN", "resumed-owner-run")
  monkeypatch.setenv("MOBIUS_COORDINATION_ENABLED", "0")
  advertised = set(_control_module()._available_tool_names())
  configured = set(platform_tools.codex_turn_mcp_config(
    None, control_enabled=True, coordination_enabled=False,
  )["mcp_servers"]["mobius_control"]["tools"])
  for names in (advertised, configured):
    assert {"claim_agent_work", "finish_agent_work"} <= names
    assert not {"list_agent_peers", "send_agent_message"} & names


def _control_module():
  path = (
    Path(__file__).resolve().parents[1] / "scripts" / "mobius_control_mcp.py"
  )
  spec = importlib.util.spec_from_file_location("mobius_control_mcp_test", path)
  module = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(module)
  return module


@pytest.mark.parametrize("state", ["promoted", "active"])
def test_promote_goal_tool_returns_goal_identity_not_execution_root(monkeypatch, state):
  control = _control_module()
  monkeypatch.setattr(control._GOALS, "promote_goal", lambda objective, tasks=None, **_env: {
    "state": state,
    "objective": objective,
    "goal_id": "goal-1",
    "root_run_id": "root-1",
    "run_id": "run-1",
  })

  assert control._call_promote_goal({"objective": "Ship and verify"}) == {
    "state": state,
    "objective": "Ship and verify",
    "goal_id": "goal-1",
    "run_id": "run-1",
    "next_action": control._GOALS.PLAN_NEXT_ACTION,
    "uncounted_helpers": [],
  }


def test_promote_goal_result_names_the_real_plan_tool():
  """Told only to "publish its Goal plan", agents once invented plan tools."""
  control = _control_module()
  next_action = control._GOALS.PLAN_NEXT_ACTION
  assert "update_goal" in next_action
  assert control.UPDATE_GOAL_TOOL in platform_tools.OWNER_CONTROL_TOOL_NAMES
  # A helper holds update_goal only in its tasks-only view.
  assert control.UPDATE_GOAL_TOOL in platform_tools.DELEGATED_CONTROL_TOOL_NAMES
  assert list(control._CONTRACT.ROLE_DEFINITIONS["helper"]["update_goal"]["inputSchema"]["properties"]) == ["tasks"]


def test_helper_adoption_field_is_only_on_coordinator_task_schemas():
  control = _control_module()
  tools = control._TOOL_DEFINITIONS
  for name in ("promote_goal", "update_goal"):
    assert tools[name]["inputSchema"]["properties"]["tasks"]["items"]["properties"]["helper"]["type"] == "string"
  helper_view = control._CONTRACT.ROLE_DEFINITIONS["helper"]["update_goal"]
  assert "helper" not in helper_view["inputSchema"]["properties"]["tasks"]["items"]["properties"]


def test_promote_goal_with_tasks_publishes_the_plan_in_the_same_call(monkeypatch):
  control = _control_module()
  sent = []
  monkeypatch.setattr(control._GOALS, "promote_goal", lambda objective, tasks, **_env: (
    sent.append((objective, tasks)) or {
    "state": "promoted", "objective": objective,
    "goal_id": "goal-1", "root_run_id": "root-1", "run_id": "run-1",
  }))

  read = []
  monkeypatch.setenv("CHAT_ID", "chat-1")
  monkeypatch.setattr(control, "_agent_api_call", lambda method, path, body: (
    read.append((method, path, body)) or {
      "goal": {"id": "goal-1", "status": "open", "revision": 1},
      "plan": {"tasks": [], "summary": {"completed": 0, "total": 2, "ready": ["a"]}},
    }
  ))

  text = control._call_promote_goal({
    "objective": "Ship", "tasks": [{"id": "a", "title": "A"}],
  })

  assert sent == [("Ship", [{"id": "a", "title": "A"}])]
  assert read == [("POST", "/api/chats/chat-1/goal/update", {})]
  assert text.startswith("Goal promoted. Goal open, revision 1: 0/2 tasks complete.")
  assert "Ready: a." in text


def test_update_goal_reports_compactly_and_rejects_unknown_arguments(monkeypatch):
  control = _control_module()
  monkeypatch.setenv("MOBIUS_RUN_TOKEN", "run-1")  # an owner turn
  monkeypatch.setenv("CHAT_ID", "chat-1")
  monkeypatch.setattr(control, "_agent_api_call", lambda method, path, body: {
    "goal": {"id": "g", "status": "open", "revision": 4, "objective": "Ship"},
    "plan": {
      "tasks": [{"id": "a", "title": "A", "status": "completed", "result": "ok"}],
      "summary": {"completed": 1, "total": 1, "running": [], "ready": []},
    },
  })

  write = control._call_update_goal({"tasks": [{"id": "a", "status": "completed"}]})
  read = control._call_update_goal({})

  assert write == "Goal open, revision 4: 1/1 tasks complete."
  assert read.splitlines()[0] == "Objective: Ship"
  assert "- a [completed]: A — ok" in read
  with pytest.raises(ValueError, match="does not take: owner"):
    control._call_update_goal({"owner": "x"})


def test_goal_report_supplies_completion_keys_without_bloating_progress_updates():
  control = _control_module()
  payload = {
    "goal": {
      "status": "open", "revision": 1,
      "held_work_keys": ["test:verified"],
      "completable_work_keys": ["test:before-goal", "test:verified"],
    },
    "plan": {"tasks": [], "summary": {"can_complete": False, "completion_blockers": ["verify"]}},
  }
  compact = control._goal_report(payload, full=False)
  assert "test:verified" not in compact
  assert "test:before-goal" not in compact
  full = control._goal_report(payload, full=True)
  assert "Completion blocked by: verify" in full
  assert "test:verified" in full
  assert "test:before-goal" in full
  assert "Eligible work_keys for finished_claims (name only work performed):" in full
  assert "Held work_keys" not in full
  payload["plan"]["summary"]["can_complete"] = True
  ready = control._goal_report(payload, full=False)
  assert "Ready to complete after verification" in ready
  assert "test:verified" in ready
  assert "test:before-goal" in ready
  payload["goal"]["status"] = "completed"
  settled = control._goal_report(payload, full=True)
  assert "Ready to complete" not in settled
  assert "test:verified" not in settled
  assert "test:before-goal" not in settled


def test_goal_report_lists_goal_less_completion_keys_without_goal_owned_claims():
  control = _control_module()
  text = control._goal_report({
    "goal": {"status": "open", "revision": 1, "held_work_keys": [],
             "completable_work_keys": ["test:before-goal"]},
    "plan": {"summary": {"can_complete": True}},
  }, full=False)
  assert "Eligible work_keys for finished_claims" in text
  assert "test:before-goal" in text


def test_a_compile_refusal_carries_its_diagnostic_not_just_that_it_failed():
  control = _control_module()
  body = json.dumps({"detail": {
    "code": "compile_failed", "message": "Compilation failed.",
    "stderr": "[PARSE_ERROR] Unexpected token\n   ╭─[ index.jsx:2:47 ]",
  }})

  reason = control._refusal_message(body)

  assert reason.startswith("Compilation failed.\n[PARSE_ERROR] Unexpected token")
  assert "index.jsx:2:47" in reason


def test_a_long_compile_refusal_survives_the_http_error_body_read(monkeypatch):
  import io
  import urllib.error

  control = _control_module()
  monkeypatch.setenv("API_BASE_URL", "http://backend.test")
  monkeypatch.setenv("AGENT_TOKEN", "t")
  stderr = "\n".join(f"[UNRESOLVED_IMPORT] missing-{i} at index.jsx:{i}:1" for i in range(150))
  assert len(stderr) > 4000
  body = json.dumps({"detail": {
    "code": "compile_failed", "message": "Compilation failed.", "stderr": stderr,
  }}).encode()

  def refuse(request, timeout=None):
    raise urllib.error.HTTPError(request.full_url, 422, "Unprocessable", {}, io.BytesIO(body))

  monkeypatch.setattr(control, "urlopen", refuse)
  with pytest.raises(control.ToolRefusal) as caught:
    control._agent_api_json("POST", "/api/apps/x/apply")

  # The backend's typed code is the result's code; its reason reads whole.
  assert (caught.value.code, caught.value.status) == ("compile_failed", 422)
  text = str(caught.value)
  assert text.startswith("Compilation failed.\n[UNRESOLVED_IMPORT] missing-0")
  # The server caps the diagnostic; the client shows what it read whole.
  assert text.endswith(stderr)


def test_only_a_compile_refusal_appends_stderr():
  control = _control_module()
  body = json.dumps({"detail": {"code": "other", "message": "Nope.", "stderr": "secret"}})
  assert control._refusal_message(body) == "Nope."


def test_a_settled_goal_does_not_offer_its_old_next_action(monkeypatch):
  control = _control_module()
  monkeypatch.setenv("MOBIUS_RUN_TOKEN", "run-1")  # an owner turn
  monkeypatch.setenv("CHAT_ID", "chat-1")
  goal = {"id": "g", "revision": 9, "objective": "Ship", "next_action": "Run the probe"}
  for status, shown in (("open", True), ("completed", False)):
    monkeypatch.setattr(control, "_agent_api_call", lambda *a, **k: {
      "goal": {**goal, "status": status}, "plan": None,
    })
    assert ("Next action: Run the probe" in control._call_update_goal({})) is shown


def test_defer_tool_records_a_quiet_hold_not_ready_work_or_a_terminal_outcome(monkeypatch):
  control = _control_module()
  monkeypatch.setenv("MOBIUS_RUN_TOKEN", "run-1")  # an owner turn
  monkeypatch.setenv("CHAT_ID", "chat-1")
  sent = []
  def record(method, path, body):
    sent.append(body)
    return {"goal": {"status": "stopped", "revision": 5,
      "hold": {"cause": "deferred", "reason": "Tests deferred by owner"}},
      "plan": {"tasks": [], "summary": {"ready": ["later"], "running": []}}}
  monkeypatch.setattr(control, "_agent_api_call", record)
  receipt = control._call_update_goal({"defer": "Tests deferred by owner"})
  assert sent == [{"defer": "Tests deferred by owner"}]
  assert "On hold: Tests deferred by owner" in receipt and "End normally" in receipt
  assert "Ready:" not in receipt and "Outcome:" not in receipt
  assert "defer" in control._TOOL_DEFINITIONS[control.UPDATE_GOAL_TOOL]["inputSchema"]["properties"]


def test_spawn_agent_offers_the_live_providers_including_app_ones(monkeypatch):
  """Apps register providers at runtime, so the enum is the run's live list."""
  monkeypatch.setenv("MOBIUS_RUN_TOKEN", "run-1")
  monkeypatch.setenv("MOBIUS_HELPER_PROVIDERS", "claude,codex,acme")
  control = _control_module()
  listed = {tool["name"]: tool for tool in control._tools_list_result()["tools"]}
  provider = listed[control.SPAWN_AGENT_TOOL]["inputSchema"]["properties"]["provider"]
  assert provider["enum"] == ["claude", "codex", "acme"]
  args = {"name": "review", "task": "Check it."}
  assert control._check_arguments(control.SPAWN_AGENT_TOOL, {**args, "provider": "acme"})
  with pytest.raises(control.ToolRefusal):
    control._check_arguments(control.SPAWN_AGENT_TOOL, {**args, "provider": "mobius"})
  # The shared contract definition stays free of any one run's list.
  assert "enum" not in control._TOOL_DEFINITIONS[control.SPAWN_AGENT_TOOL][
    "inputSchema"]["properties"]["provider"]


def test_selectable_provider_ids_follow_the_owner_switch(tmp_path):
  from app import providers
  assert providers.selectable_provider_ids(str(tmp_path)) == list(providers.PROVIDERS)
  (tmp_path / "shared").mkdir()
  (tmp_path / "shared" / "agent-settings.json").write_text(
    json.dumps({"model_providers_enabled": {"codex": False}}), encoding="utf-8",
  )
  assert providers.selectable_provider_ids(str(tmp_path)) == [
    pid for pid in providers.PROVIDERS if pid != "codex"
  ]


def test_a_confined_app_agent_is_offered_only_the_room_providers(monkeypatch, tmp_path):
  """routes/delegations.py refuses an app agent's helper on any other provider."""
  from app import chat, providers
  from app.agent_roles import ROOM_PROVIDERS
  monkeypatch.setitem(providers.PROVIDERS, "app-7", object())
  assert "app-7" in chat.helper_providers_env(str(tmp_path), confined=False).split(",")
  confined = chat.helper_providers_env(str(tmp_path), confined=True).split(",")
  assert confined == [pid for pid in providers.PROVIDERS if pid in ROOM_PROVIDERS]


def test_platform_control_tools_are_marked_always_loaded(monkeypatch):
  """Claude Code defers MCP tools behind a search round trip by default, so the
  control tools every owner turn is told to use carry the always-load meta."""
  monkeypatch.setenv("MOBIUS_RUN_TOKEN", "run-1")
  control = _control_module()

  tools = control._tools_list_result()["tools"]

  assert tools and all(
    tool["_meta"]["anthropic/alwaysLoad"] is True for tool in tools
  )
  # The meta is added to the listing, not baked into the shared definition.
  assert "_meta" not in control._TOOL_DEFINITIONS[control.PROMOTE_GOAL_TOOL]
  assert all(set(tool["_meta"]) == {"anthropic/alwaysLoad"} for tool in tools)


def test_promote_goal_tool_preserves_helper_rejection(monkeypatch):
  control = _control_module()

  def reject(_objective, _tasks=None, **_env):
    raise SystemExit("goal promotion failed: wrong physical run")

  monkeypatch.setattr(control._GOALS, "promote_goal", reject)
  with pytest.raises(RuntimeError, match="wrong physical run"):
    control._promote_goal("Ship and verify")


def test_control_protocol_advertises_every_run_bound_tool(monkeypatch):
  monkeypatch.setenv("MOBIUS_RUN_TOKEN", "run-1")
  monkeypatch.delenv("MOBIUS_COORDINATION_ENABLED", raising=False)
  control = _control_module()
  # This platform-only contract assumes a successfully empty app catalogue.
  monkeypatch.setattr(control, "_app_tool_listings", lambda: [])

  initialized = control._dispatch_message({
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {"protocolVersion": "2025-06-18"},
  })
  assert initialized["result"]["protocolVersion"] == "2025-06-18"
  assert initialized["result"]["capabilities"] == {
    "tools": {"listChanged": False},
  }
  instructions = initialized["result"]["instructions"]
  assert "agents in other Möbius chats" in instructions
  # Möbius-owned helpers replace the providers' built-in helper tools.
  assert "spawn_agent" in instructions
  assert "arrive in this chat automatically" in instructions

  listed = control._dispatch_message({
    "jsonrpc": "2.0", "id": 2, "method": "tools/list",
  })
  tools = {
    tool["name"]: tool for tool in listed["result"]["tools"]
  }
  assert tuple(tools) == platform_tools.CONTROL_TOOL_NAMES
  assert tools[platform_tools.GOAL_TOOL_NAME]["inputSchema"]["required"] == [
    "objective",
  ]
  # Questions, approvals, restarts and secrets are all asked through one
  # tool that never ends the turn; the four card-saving tools are gone.
  assert not {
    "request_question", "request_approval", "request_restart", "request_secret",
  } & set(tools)
  owner_input = tools[platform_tools.OWNER_INPUT_TOOL_NAME]
  assert owner_input["inputSchema"]["properties"]["kind"]["enum"] == [
    "question", "approval", "restart", "secret", "edit_mode",
  ]
  properties = owner_input["inputSchema"]["properties"]
  assert "platform derives the exact restart" in properties["kind"]["description"]
  assert "never restart yourself" in properties["kind"]["description"]
  assert "never to you" in properties["kind"]["description"]
  assert "Only question requests can be resolved" in properties["source"]["description"]
  wait_schema = tools[platform_tools.WAIT_TOOL_NAME]["inputSchema"]
  # Each form names its own requirements (the handler refuses a wrong
  # combination by name), so the schema itself requires nothing.
  assert "required" not in wait_schema
  assert set(wait_schema["properties"]) == {
    "description",
    "condition_owner",
    "command",
    "delay_secs",
    "interval_secs",
    "deadline_secs",
    "github_checks",
    "decision",
    "cancel",
  }
  assert "owner_input request" in (
    wait_schema["properties"]["condition_owner"]["description"]
  )
  assert wait_schema["additionalProperties"] is False
  assert wait_schema["properties"]["github_checks"]["required"] == [
    "repository", "pull_request", "head_sha",
  ]
  # Expose the owning route's existing limits before an agent spends a call
  # discovering them in a 422 (condition_owner was previously unbounded here).
  for name, length in (("description", 500), ("condition_owner", 160), ("command", 4000)):
    assert wait_schema["properties"][name]["maxLength"] == length
  for name, minimum, maximum in (("delay_secs", 60, 604800),
                                  ("interval_secs", 60, 86400),
                                  ("deadline_secs", 1, 604800)):
    assert wait_schema["properties"][name]["minimum"] == minimum
    assert wait_schema["properties"][name]["maximum"] == maximum
  assert "server restarts" in tools[platform_tools.WAIT_TOOL_NAME]["description"]
  assert "silent exit 1" in tools[platform_tools.WAIT_TOOL_NAME]["description"]
  # Human decisions use saved cards, not command/timer approval polling.
  assert "Never poll for an approval" in (
    tools[platform_tools.WAIT_TOOL_NAME]["description"]
  )
  assert "does not inherit turn-only API credentials" in (
    tools[platform_tools.WAIT_TOOL_NAME]["description"]
  )
  wait_description = tools[platform_tools.WAIT_TOOL_NAME]["description"]
  assert "Prefer a command when readiness is observable" in wait_description
  assert "no safe read-only check is available" in wait_description
  cancel = wait_schema["properties"]["cancel"]
  assert cancel["type"] == "string" and cancel["maxLength"] == 64
  assert "active_waits" in cancel["description"]
  assert wait_schema["properties"]["decision"]["required"] == ["chat_id", "question_id"]
  assert set(platform_tools.PEER_TOOL_NAMES) <= set(tools)
  assert set(platform_tools.WORK_OWNERSHIP_TOOL_NAMES) <= set(tools)
  assert "read_agent_messages" not in tools
  send_schema = tools[platform_tools.SEND_MESSAGE_TOOL_NAME]["inputSchema"]
  assert send_schema["required"] == ["body"]
  assert set(send_schema["properties"]["kind"]["enum"]) == {
    "note", "finding", "request", "blocker", "handoff",
  }
  assert set(send_schema["properties"]["delivery"]["enum"]) == {
    "next_turn", "interrupt",
  }
  assert send_schema["properties"]["delivery"]["default"] == "next_turn"
  send_description = tools[platform_tools.SEND_MESSAGE_TOOL_NAME]["description"]
  assert "kind states what the message means" in send_description
  assert "next_turn is the default" in send_description
  assert "Use interrupt only when" in send_description
  assert "Broadcasts are always next_turn" in send_description
  assert "instead of checking for replies" in send_description


def test_isolated_owner_control_does_not_advertise_peer_tools(monkeypatch):
  monkeypatch.setenv("MOBIUS_RUN_TOKEN", "isolated-owner-run")
  monkeypatch.setenv("MOBIUS_COORDINATION_ENABLED", "0")
  control = _control_module()

  initialized = control._dispatch_message({
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {"protocolVersion": "2025-06-18"},
  })
  instructions = initialized["result"]["instructions"]
  assert "spawn_agent" in instructions
  assert "peer tools" not in instructions
  assert "agents in other Möbius chats" not in instructions


def test_peer_tool_refusal_names_the_gate_and_the_alternative(monkeypatch):
  """An agent without peer tools (a confined room) learns why and what to use instead."""
  monkeypatch.setenv("MOBIUS_RUN_TOKEN", "confined-run")
  monkeypatch.setenv("MOBIUS_COORDINATION_ENABLED", "0")
  # A confined app agent whose role grants helpers but no peer network.
  monkeypatch.setenv("MOBIUS_AGENT_TOOLS", ",".join(platform_tools.HELPER_TOOL_NAMES))
  control = _control_module()

  for name, arguments in (("list_agents", {"peers": True}), ("send_agent_message", {"body": "x"})):
    refused = control._call_tool_as_caller(name, arguments)
    assert refused["isError"] is True
    error = json.loads(refused["content"][0]["text"])["error"]
    assert error["code"] == "not_available_in_role"
    assert "confined agent" in error["message"]
    assert "another agent is live" not in error["message"]
    assert "message_agent" in error["message"]

  # An owner turn with coordination off is told plainly, not called confined.
  monkeypatch.delenv("MOBIUS_AGENT_TOOLS")
  refused = control._call_tool_as_caller("list_agents", {"peers": True})
  error = json.loads(refused["content"][0]["text"])["error"]
  assert error["code"] == "not_available_in_role"
  assert "Peer coordination is off" in error["message"]

  other = control._call_tool_as_caller("unknown_tool", {})
  assert "peer" not in other["content"][0]["text"].lower()


def test_peer_tool_descriptions_cut_coordination_calls():
  """Descriptions steer agents to paths, quiet delivery, and one-call approval."""
  control = _control_module()
  tools = control._TOOL_DEFINITIONS
  send = tools[control.SEND_AGENT_MESSAGE_TOOL]
  assert "by absolute path" in send["description"]
  assert "never paste or chunk" in send["description"]
  assert "unreachable" in send["description"]
  assert "never paste" in send["inputSchema"]["properties"]["body"]["description"]
  approval = tools[control.OWNER_INPUT_TOOL]["description"]
  assert "do not call claim_agent_work first" in approval
  assert "nothing is recorded and the result (held_by_peer or completed)" in approval
  assert "needs no owner approval" in tools[control.CLAIM_AGENT_WORK_TOOL]["description"]
  finish = tools[control.FINISH_AGENT_WORK_TOOL]["description"]
  assert "Usually unnecessary" in finish and "finished_claims" in finish
  spawn = tools[control.SPAWN_AGENT_TOOL]["description"]
  assert "never poll" in spawn and "does not see this" in spawn
  for name in (
    control.SEND_AGENT_MESSAGE_TOOL,
    control.CLAIM_AGENT_WORK_TOOL, control.FINISH_AGENT_WORK_TOOL,
    control.READ_MORE_TOOL, *platform_tools.HELPER_TOOL_NAMES,
  ):
    assert len(tools[name]["description"]) <= 1000, name


def test_constitution_routes_each_agent_network_to_its_owner():
  core = (
    Path(__file__).resolve().parents[2] / "skill" / "core.md"
  ).read_text(encoding="utf-8")

  # Delegation is platform-owned even with no installed apps. Native provider
  # helpers and peer messaging remain distinct authority paths.
  assert "built-in `spawn_agent`" in core
  assert "no app installation is required" in core
  assert "`delegation` skill" in core
  assert "do not substitute a provider CLI" in core
  assert "built-in helper tools" in " ".join(core.split()) and "switched off" in core
  assert "other Möbius chats" in core
  assert core.index("`list_agents` with `peers: true`") < core.index("`send_agent_message`")
  # Owner chats always have the peer tools (chat._coordination_tools_enabled);
  # an empty peer list, not a missing tool, means nobody is reachable.
  flat = " ".join(core.split())
  assert "They are always offered; when that list returns no peers" in flat
  assert "offered only while another agent is live" not in flat
  assert "ordinary chat-message API" in core


def test_bookkeeping_batch_guidance_preserves_durability():
  core = (
    Path(__file__).resolve().parents[2] / "skill" / "core.md"
  ).read_text(encoding="utf-8")
  assert "batch independent informational" in core
  assert "already-needed tool work in the same model step" in core
  assert "Await every\n  result and handle failures" in core
  assert "never delay a required save just to form a batch" in core
  # Recording an owner request no longer ends the turn, so it may be batched
  # like any other call; the old "separate and last" rule is retired.
  assert "Owner-input cards remain separate and last" not in core
  assert "measure saved model calls and input/cache tokens" in core


def test_delegated_control_server_advertises_only_peer_and_ownership_tools(monkeypatch):
  monkeypatch.delenv("MOBIUS_RUN_TOKEN", raising=False)
  control = _control_module()
  # This platform-only contract assumes a successfully empty app catalogue.
  monkeypatch.setattr(control, "_app_tool_listings", lambda: [])

  listed = control._dispatch_message({
    "jsonrpc": "2.0", "id": 1, "method": "tools/list",
  })
  assert tuple(
    tool["name"] for tool in listed["result"]["tools"]
  ) == platform_tools.DELEGATED_CONTROL_TOOL_NAMES
  assert platform_tools.WAIT_TOOL_NAME not in {
    tool["name"] for tool in listed["result"]["tools"]
  }
  helper_goal = next(tool for tool in listed["result"]["tools"] if tool["name"] == "update_goal")
  assert list(helper_goal["inputSchema"]["properties"]) == ["tasks"]
  assert platform_tools.OWNER_INPUT_TOOL_NAME not in {
    tool["name"] for tool in listed["result"]["tools"]
  }
  denied = control._call_tool({
    "name": platform_tools.GOAL_TOOL_NAME,
    "arguments": {"objective": "Escape child scope"},
  })
  assert denied["isError"] is True
  assert "unavailable" in denied["content"][0]["text"]

  denied_wait = control._call_tool({
    "name": platform_tools.WAIT_TOOL_NAME,
    "arguments": {"description": "Escape child lifecycle", "delay_secs": 60},
  })
  assert denied_wait["isError"] is True
  assert "unavailable" in denied_wait["content"][0]["text"]
  denied_cancel = control._call_tool({
    "name": platform_tools.WAIT_TOOL_NAME, "arguments": {"cancel": "wait-1"},
  })
  assert denied_cancel["isError"] is True
  assert "unavailable" in denied_cancel["content"][0]["text"]
  # The retired name names its replacement, and that the helper lacks it too.
  retired = json.loads(control._call_tool({
    "name": "cancel_wait", "arguments": {"wait_id": "wait-1"},
  })["content"][0]["text"])["error"]
  assert retired["code"] == "unknown_tool" and retired["replaced_by"] == "declare_wait"
  assert "This run is not offered declare_wait either" in retired["message"]


def test_owner_input_offers_no_restart_identity_and_passes_requests_through(monkeypatch):
  """A restart request carries only its intent: the platform derives the
  exact action when the card is shown, so the schema has no command, commit
  or option identity for it (the route refuses any other field for kind
  restart). The tool forwards the request as is and never ends the turn."""
  control = _control_module()
  schema = control._TOOL_DEFINITIONS["owner_input"]["inputSchema"]
  assert schema["additionalProperties"] is False
  assert not {
    "commit", "source_boot_id", "action_id", "option_id", "restart_option_id", "message",
  } & set(schema["properties"])
  monkeypatch.setenv("MOBIUS_RUN_TOKEN", "run-1")
  sent = _recording_api(monkeypatch, control, reply={"open": [], "next_action": "Keep going."})

  response = control._call_tool({
    "name": platform_tools.OWNER_INPUT_TOOL_NAME,
    "arguments": {"op": "add", "key": "restart", "kind": "restart"},
  })

  assert response["isError"] is False
  assert sent == [("POST", "/api/chats/chat-1/input-requests",
                   {"op": "add", "key": "restart", "kind": "restart"})]


def test_control_protocol_returns_tool_success_without_framework_wrapping(
  monkeypatch,
):
  monkeypatch.setenv("MOBIUS_RUN_TOKEN", "run-1")
  control = _control_module()
  monkeypatch.setattr(control, "_promote_goal", lambda objective: {
    "state": "promoted",
    "objective": objective,
    "goal_id": "goal-1",
    "run_id": "run-1",
    "next_action": (
      "If this outcome has multiple verifiable stages or branches, publish "
      "its Goal plan now. The Goal record does not execute a prose checklist."
    ),
  })

  response = control._dispatch_message({
    "jsonrpc": "2.0",
    "id": 3,
    "method": "tools/call",
    "params": {
      "name": platform_tools.GOAL_TOOL_NAME,
      "arguments": {"objective": "  Ship and verify  "},
    },
  })

  result = response["result"]
  assert result["isError"] is False
  assert json.loads(result["content"][0]["text"]) == {
    "state": "promoted",
    "objective": "Ship and verify",
    "goal_id": "goal-1",
    "run_id": "run-1",
    "next_action": (
      "If this outcome has multiple verifiable stages or branches, publish "
      "its Goal plan now. The Goal record does not execute a prose checklist."
    ),
  }


def test_control_protocol_declares_wait_through_the_canonical_client(monkeypatch):
  monkeypatch.setenv("MOBIUS_RUN_TOKEN", "run-1")
  control = _control_module()
  calls = []

  def fake_call(method, path, payload=None, **_env):
    calls.append((method, path, payload))
    return {"id": "wait-1", "status": "armed"}

  monkeypatch.setattr(control._WAITS, "_call", fake_call)
  response = control._dispatch_message({
    "jsonrpc": "2.0",
    "id": 4,
    "method": "tools/call",
    "params": {
      "name": platform_tools.WAIT_TOOL_NAME,
      "arguments": {
        "description": "  CI becomes green  ",
        "condition_owner": "  GitHub checks  ",
        "command": "gh pr checks 123 --watch=false >/dev/null",
        "interval_secs": 120,
        "deadline_secs": 3600,
      },
    },
  })

  result = response["result"]
  assert result["isError"] is False
  assert json.loads(result["content"][0]["text"]) == {
    "id": "wait-1", "status": "armed",
  }
  assert calls == [("POST", "/api/chat-waits", {
    "description": "CI becomes green",
    "condition_owner": "GitHub checks",
    "kind": "command",
    "github_checks": None,
    "command": "gh pr checks 123 --watch=false >/dev/null",
    "delay_secs": None,
    "interval_secs": 120,
    "deadline_secs": 3600,
  })]

  missing_owner = control._call_tool({
    "name": platform_tools.WAIT_TOOL_NAME,
    "arguments": {
      "description": "CI becomes green",
      "command": "false",
      "deadline_secs": 3600,
    },
  })
  assert missing_owner["isError"] is True
  assert "condition_owner" in missing_owner["content"][0]["text"]

  missing_deadline = control._call_tool({
    "name": platform_tools.WAIT_TOOL_NAME,
    "arguments": {
      "description": "CI becomes green",
      "condition_owner": "GitHub checks",
      "command": "false",
    },
  })
  assert missing_deadline["isError"] is True
  assert "deadline_secs" in missing_deadline["content"][0]["text"]

  invalid = control._call_tool({
    "name": platform_tools.WAIT_TOOL_NAME,
    "arguments": {"description": "ambiguous"},
  })
  assert invalid["isError"] is True
  assert "exactly one" in invalid["content"][0]["text"]


def test_top_level_control_cancels_exact_wait_through_the_canonical_client(
  monkeypatch,
):
  monkeypatch.setenv("MOBIUS_RUN_TOKEN", "run-1")
  control = _control_module()
  calls = []

  def fake_call(method, path, payload=None, **_env):
    calls.append((method, path, payload))
    return {"id": "wait-1", "status": "cancelled"}

  monkeypatch.setattr(control._WAITS, "_call", fake_call)
  response = control._dispatch_message({
    "jsonrpc": "2.0",
    "id": 5,
    "method": "tools/call",
    "params": {
      "name": platform_tools.WAIT_TOOL_NAME,
      "arguments": {"cancel": "  wait-1  "},
    },
  })

  result = response["result"]
  assert result["isError"] is False
  assert json.loads(result["content"][0]["text"]) == {
    "id": "wait-1", "status": "cancelled",
  }
  assert calls == [("POST", "/api/chat-waits/wait-1/cancel", None)]

  invalid = control._call_tool({
    "name": platform_tools.WAIT_TOOL_NAME,
    "arguments": {"cancel": "   "},
  })
  assert invalid["isError"] is True
  assert "exact wait_id" in invalid["content"][0]["text"]


def test_coordination_tools_validate_discovery_and_send(monkeypatch):
  monkeypatch.delenv("MOBIUS_RUN_TOKEN", raising=False)
  control = _control_module()
  calls = []
  def fake_api(method, path, payload=None):
    calls.append((method, path, payload))
    if path == "/api/agent-coordination/room":
      return {
        "scope": {"kind": "delegation", "id": "goal-1"},
        "peers": [{"id": "peer-1", "name": "Peer", "online": True}],
      }
    if method == "POST":
      return {
        "messages": [{"id": "sent-1"}],
        "recipient_count": 1,
        "recipient_names": ["Peer"],
      }
    raise AssertionError(f"unexpected coordination request: {method} {path}")

  monkeypatch.setattr(control, "_agent_api_call", fake_api)
  assert set(control._TOOL_DEFINITIONS[
    platform_tools.LIST_AGENTS_TOOL_NAME
  ]["inputSchema"]["properties"]) == {"helper", "peers"}
  assert "read_agent_messages" not in control._TOOL_DEFINITIONS
  listed = json.loads(control._call_tool({
    "name": "list_agents", "arguments": {"peers": True}})["content"][0]["text"])
  assert listed["scope"]["id"] == "goal-1"
  assert listed["peers"] == [{"id": "peer-1", "name": "Peer", "online": True}]
  assert "messages" not in listed
  sent = control._call_send_agent_message({
    "recipients": ["peer-1"],
    "kind": "finding",
    "body": "  The fixture requires UTF-8.  ",
    "send_id": "fixture-send-1",
  })
  assert sent == {
    "messages": [{"id": "sent-1"}],
    "recipient_count": 1,
    "recipient_names": ["Peer"],
  }
  assert calls[0][1] == "/api/agent-coordination/room"
  assert calls[1] == (
    "POST",
    "/api/agent-coordination/messages",
    {
      "recipients": ["peer-1"],
      "broadcast": False,
      "kind": "finding",
      "delivery": "next_turn",
      "body": "The fixture requires UTF-8.",
      "send_id": "fixture-send-1",
    },
  )

  invalid = control._call_tool({
    "name": platform_tools.SEND_MESSAGE_TOOL_NAME,
    "arguments": {"body": "nowhere"},
  })
  assert invalid["isError"] is True
  assert "exactly one" in invalid["content"][0]["text"]

  invalid_broadcast = control._call_tool({
    "name": platform_tools.SEND_MESSAGE_TOOL_NAME,
    "arguments": {
      "broadcast": True, "delivery": "interrupt", "body": "too broad",
    },
  })
  assert invalid_broadcast["isError"] is True
  assert "cannot interrupt" in invalid_broadcast["content"][0]["text"]


def test_send_agent_message_reports_wrong_keys_and_target_shape_without_echoing_values():
  control = _control_module()
  with pytest.raises(ValueError) as wrong:
    control._call_send_agent_message({"helper": "secret-helper", "message": "secret-body"})
  assert "invalid keys: helper, message" in str(wrong.value)
  assert "recipients (agent/chat ids), body" in str(wrong.value)
  assert "message_agent(helper, message)" in str(wrong.value)
  assert "secret-helper" not in str(wrong.value)
  assert "secret-body" not in str(wrong.value)

  with pytest.raises(ValueError) as target:
    control._call_send_agent_message({"recipients": "secret-peer", "body": "note"})
  assert "list of agent/chat ids" in str(target.value)
  assert "secret-peer" not in str(target.value)

  send = control._TOOL_DEFINITIONS["send_agent_message"]
  followup = control._TOOL_DEFINITIONS["message_agent"]
  assert "A finished helper is unreachable: send to its parent" in send["description"]
  assert "follow up with message_agent" in send["description"]
  assert "live helper" in followup["description"]


def test_agent_prose_fields_carry_no_guessed_length_budgets():
  control = _control_module()
  spawn = control._TOOL_DEFINITIONS["spawn_agent"]["inputSchema"]["properties"]
  update = control._TOOL_DEFINITIONS["update_goal"]["inputSchema"]["properties"]
  task = update["tasks"]["items"]["properties"]
  assert "maxLength" not in spawn["task"]
  assert "maxItems" not in update["tasks"]
  assert "maxItems" not in update["finished_claims"]
  for name in ("next_action", "cancel", "defer"):
    assert "maxLength" not in update[name]
  for name in ("reason", "efforts", "unmet_outcome"):
    assert "maxLength" not in update["cannot_complete"]["properties"][name]
  for name in ("title", "completion_condition", "note", "result"):
    assert "maxLength" not in task[name]


def test_mcp_send_passes_through_backend_compact_receipt(monkeypatch):
  control = _control_module()
  body = "x" * 4000
  rows = [{
    "id": f"sent-{index}",
    "kind": "handoff",
    "recipient_chat_id": f"peer-{index}",
    "recipient_name": f"Peer {index}",
    "broadcast": False,
    "body": body,
  } for index in range(24)]
  compact = {
    "messages": [rows[0]],
    "recipient_count": 24,
    "recipient_names": [f"Peer {index}" for index in range(24)],
    "woken": [],
  }
  monkeypatch.setattr(control, "_agent_api_call", lambda *_args, **_kwargs: compact)

  receipt = control._call_send_agent_message({
    "recipients": [f"peer-{index}" for index in range(24)],
    "kind": "handoff", "delivery": "interrupt",
    "body": body, "send_id": "one-send",
  })

  assert receipt is compact
  assert receipt["recipient_count"] == 24
  assert receipt["recipient_names"] == [f"Peer {index}" for index in range(24)]
  assert len(receipt["messages"]) == 1
  assert json.dumps(receipt).count(body) == 1


def test_control_stdio_process_survives_tool_errors_and_keeps_serving():
  script = Path(platform_tools._control_script())
  env = dict(os.environ)
  for key in platform_tools.CONTROL_ENV_VARS:
    env.pop(key, None)
  # Keep this a top-level control process so the Goal tool is advertised;
  # leave its API credentials absent to exercise the intended tool error.
  env["MOBIUS_RUN_TOKEN"] = "stdio-test-run"
  messages = [
    {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
      "protocolVersion": "2025-11-25",
    }},
    {"jsonrpc": "2.0", "method": "notifications/initialized"},
    {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
      "name": platform_tools.LIST_AGENTS_TOOL_NAME,
      "arguments": {"peers": True},
    }},
    {"jsonrpc": "2.0", "id": 3, "method": "ping"},
  ]

  completed = subprocess.run(
    [sys.executable, str(script)],
    input="".join(json.dumps(message) + "\n" for message in messages),
    text=True,
    capture_output=True,
    check=True,
    timeout=10,
    env=env,
  )

  responses = [json.loads(line) for line in completed.stdout.splitlines()]
  # Independent requests may finish out of order; ids, not line position,
  # associate each response with its request. Errors must not lose the ping.
  assert sorted(response["id"] for response in responses) == [1, 2, 3]
  by_id = {response["id"]: response for response in responses}
  assert by_id[2]["result"]["isError"] is True
  assert "missing environment" in by_id[2]["result"]["content"][0]["text"]
  assert by_id[3]["result"] == {}
  assert completed.stderr == ""


def test_owner_input_options_offer_no_quiet_close():
  """Every answer to a request reaches the agent, so an option cannot close
  it without a reply."""
  control = _control_module()
  schema = control._TOOL_DEFINITIONS[control.OWNER_INPUT_TOOL]["inputSchema"]
  option = schema["properties"]["options"]["items"]
  assert set(option["properties"]) == {"label", "description"}


def test_owner_input_requires_only_the_operation():
  control = _control_module()
  definition = control._TOOL_DEFINITIONS[control.OWNER_INPUT_TOOL]
  assert definition["inputSchema"]["required"] == ["op"]


def test_no_control_tool_ends_the_turn_at_a_card():
  """Asking the owner never ends a turn: requests are shown when the turn
  ends by itself, so no tool tells the agent to stop at a card or carries a
  closing message for one."""
  control = _control_module()
  owner_input = control._TOOL_DEFINITIONS[control.OWNER_INPUT_TOOL]
  assert "without ending your turn" in owner_input["description"]
  assert "message" not in owner_input["inputSchema"]["properties"]
  for name, definition in control._TOOL_DEFINITIONS.items():
    assert "This tool call ends the turn" not in definition["description"], name
  assert not hasattr(control, "SAVED_CARD_TERMINAL_INSTRUCTION")


def test_control_cli_gate_and_unknown_tool(monkeypatch, capsys):
  """The shell seam reuses the server's authority gating for every primitive.

  Codex model gateways may drop the dynamic MCP namespace, so every control
  primitive must stay reachable through the CLI without a second implementation.
  """
  control = _control_module()
  monkeypatch.delenv("MOBIUS_RUN_TOKEN", raising=False)
  result = control._call_tool({"name": "owner_input", "arguments": {"op": "list"}})
  assert result["isError"] is True
  assert "unavailable" in result["content"][0]["text"]

  monkeypatch.setenv("MOBIUS_RUN_TOKEN", "run-token")
  monkeypatch.setenv("MOBIUS_COORDINATION_ENABLED", "0")
  # Authority gating owns the check order: an unknown name reads as
  # unavailable rather than leaking which names exist.
  result = control._call_tool({"name": "unknown_tool", "arguments": {}})
  assert result["isError"] is True
  assert "unavailable" in result["content"][0]["text"]


def test_control_cli_usage_errors_and_success(monkeypatch, capsys):
  control = _control_module()
  monkeypatch.setenv("MOBIUS_RUN_TOKEN", "run-token")
  assert control._cli_call(["call"]) == 2
  assert control._cli_call(["call", "owner_input", "--args-json", "{"]) == 2
  assert control._cli_call(["call", "unknown_tool", "--args-json", "{}"]) == 1
  monkeypatch.setitem(
    control._TOOL_HANDLERS,
    "owner_input",
    lambda arguments: {"state": "saved", "arguments": arguments},
  )
  assert control._cli_call([
    "call", "owner_input", "--args-json", '{"op": "list"}',
  ]) == 0
  assert json.loads(capsys.readouterr().out.splitlines()[-1]) == {
    "state": "saved", "arguments": {"op": "list"},
  }


@pytest.mark.parametrize("arguments", [["cal", "owner_input"], ["--help"]])
def test_control_cli_unknown_subcommand_never_enters_stdio_server(arguments):
  script = (
    Path(__file__).resolve().parents[1] / "scripts" / "mobius_control_mcp.py"
  )
  result = subprocess.run(
    [sys.executable, str(script), *arguments],
    input="",
    capture_output=True,
    text=True,
    timeout=5,
    check=False,
  )

  assert result.returncode == 2
  assert "usage: mobius_control_mcp.py call" in result.stderr


def _control_with_app_tools(monkeypatch, listed):
  control = _control_module()
  monkeypatch.setenv("MOBIUS_RUN_TOKEN", "run-token")
  calls = []

  def fake_api(method, path, payload=None, *, timeout=10):
    calls.append((method, path, payload, timeout))
    if method == "GET" and path == control.APP_TOOLS_PATH:
      return {"tools": listed}
    return {"result": "Logged.", "is_error": False}

  monkeypatch.setattr(control, "_agent_api_call", fake_api)
  return control, calls


def test_control_server_lists_installed_app_tools_beside_its_own(monkeypatch):
  app_tool = {
    "name": "reflection_log_friction", "description": "Log friction.",
    "inputSchema": {"type": "object"},
  }
  shadow = {**app_tool, "name": "owner_input"}
  control, _calls = _control_with_app_tools(monkeypatch, [app_tool, shadow])

  names = [tool["name"] for tool in control._tools_list_result()["tools"]]

  assert names[-1] == "reflection_log_friction"
  # An app can never replace a platform primitive.
  assert names.count("owner_input") == 1


def test_control_server_forwards_app_tool_calls_with_the_providers_meta(monkeypatch):
  control, calls = _control_with_app_tools(monkeypatch, [{
    "name": "reflection_log_friction", "description": "Log friction.",
    "inputSchema": {"type": "object"},
  }])

  result = control._call_tool({
    "name": "reflection_log_friction",
    "arguments": {"friction": "retried a flaky command"},
    "_meta": {"claudecode/toolUseId": "toolu_9"},
  })

  assert result == {
    "content": [{"type": "text", "text": "Logged."}], "isError": False,
  }
  method, path, payload, timeout = calls[-1]
  assert (method, path) == ("POST", control.APP_TOOLS_PATH + "call")
  assert payload == {
    "name": "reflection_log_friction",
    "arguments": {"friction": "retried a flaky command"},
    "meta": {"claudecode/toolUseId": "toolu_9"},
  }
  assert timeout == control.APP_TOOL_CALL_TIMEOUT_SECONDS


def test_unlisted_names_are_never_forwarded_to_apps(monkeypatch):
  control, calls = _control_with_app_tools(monkeypatch, [])
  result = control._call_tool({"name": "reflection_log_friction", "arguments": {}})
  assert result["isError"] is True
  assert "unavailable" in result["content"][0]["text"]
  assert all(method == "GET" for method, *_ in calls)


def test_app_tool_timeouts_are_ordered_service_then_control_then_provider():
  """The control script's HTTP wait sits between the service's own timeout and
  the provider-facing tool timeout, so the app's own timeout error is what the
  agent sees rather than a control or provider cutoff."""
  from app import app_tools

  control = _control_module()

  assert (
    app_tools.TOOL_TIMEOUT_SECONDS
    < control.APP_TOOL_CALL_TIMEOUT_SECONDS
    < platform_tools.CONTROL_TOOL_TIMEOUT_SECONDS
  )


def _recording_api(monkeypatch, control, reply=None):
  sent = []
  def call(method, path, payload=None, *, timeout=10):
    sent.append((method, path, payload))
    return reply if reply is not None else {}
  monkeypatch.setenv("CHAT_ID", "chat-1")
  monkeypatch.setattr(control, "_agent_api_call", call)
  monkeypatch.setattr(control, "_agent_api_json", call)
  return sent


def test_notify_owner_defaults_the_tap_to_this_chat_inside_the_installed_app(monkeypatch):
  control = _control_module()
  sent = _recording_api(monkeypatch, control)

  text = control._call_notify_owner({"title": "Ready", "body": "Your app is built."})

  assert sent == [("POST", "/api/notifications/send", {
    "source_id": "chat-1", "target": "/shell/?chat=chat-1",
    "title": "Ready", "body": "Your app is built.",
  })]
  assert "/shell/?chat=chat-1" in text
  control._call_notify_owner({"title": "t", "body": "b", "target": "/shell/?app=7"})
  assert sent[-1][2]["target"] == "/shell/?app=7"
  with pytest.raises(ValueError, match="needs: body"):
    control._call_notify_owner({"title": "t"})


def test_open_item_places_beside_this_chat_in_the_background_by_default(monkeypatch):
  control = _control_module()
  sent = _recording_api(monkeypatch, control)

  control._call_open_item({"kind": "app", "id": 42})

  assert sent == [("POST", "/api/notify", {
    "type": "open_item", "itemKind": "app", "itemId": "42",
    "sourceKind": "chat", "sourceId": "chat-1",
    "placement": "beside-source", "activation": "background",
  })]


def test_open_item_settings_only_navigates_to_the_named_section(monkeypatch):
  control = _control_module()
  sent = _recording_api(monkeypatch, control)

  receipt = control._call_open_item({"kind": "settings", "id": "ai-providers"})
  control._call_open_item({"kind": "settings"})

  assert sent == [
    ("POST", "/api/notify", {
      "type": "open_item", "itemKind": "settings", "itemId": "ai-providers",
    }),
    ("POST", "/api/notify", {"type": "open_item", "itemKind": "settings"}),
  ]
  assert "they still make any change there themselves" in receipt


def test_open_item_settings_refuses_a_background_open(monkeypatch):
  control = _control_module()
  sent = _recording_api(monkeypatch, control)

  with pytest.raises(ValueError, match="foreground only"):
    control._call_open_item({"kind": "settings", "id": "github", "activation": "background"})
  with pytest.raises(ValueError, match="needs: id"):
    control._call_open_item({"kind": "app"})
  assert sent == []


def test_owner_input_secret_never_offers_reveal():
  """A secret request is always sealed: the tool offers no reveal mode (the
  route refuses one), and its values never pass through it."""
  control = _control_module()
  schema = control._TOOL_DEFINITIONS["owner_input"]["inputSchema"]
  assert "mode" not in schema["properties"]
  assert "values" not in schema["properties"]
  assert schema["properties"]["preset"]["enum"] == ["owner_credentials"]
  assert schema["properties"]["command"]["type"] == "array"


def test_list_apps_narrows_by_one_exact_filter(monkeypatch):
  control = _control_module()
  _recording_api(monkeypatch, control, reply=[
    {"id": 1, "name": "Notes", "slug": "notes", "source_dir": "/data/apps/notes"},
    {"id": 2, "name": "Notes", "slug": "notes-2", "source_dir": "/data/apps/notes-2"},
  ])

  assert control._call_list_apps({"slug": "notes-2", "with_source_dir": True}) == [
    {"id": 2, "name": "Notes", "slug": "notes-2", "source_dir": "/data/apps/notes-2"},
  ]
  assert [app["id"] for app in control._call_list_apps({"name": "Notes"})] == [1, 2]
  with pytest.raises(ValueError, match="at most one"):
    control._call_list_apps({"slug": "a", "name": "b"})


def test_list_apps_official_shows_what_the_app_store_offers_and_what_is_installed(monkeypatch):
  control = _control_module()
  raw = "https://raw.githubusercontent.com/mobius-os"
  apps = [
    {"id": 7, "slug": "store", "manifest_url": f"{raw}/app-store/main#manifest-id=store"},
    {"id": 8, "slug": "workout", "manifest_url": f"{raw}/App-Workout/main#manifest-id=workout"},
    # Built here: it shares its name with the official app, not its source.
    {"id": 9, "slug": "habits", "manifest_url": None},
    # Installed before the app moved to its present repository.
    {"id": 10, "slug": "social", "manifest_url": "https://raw.githubusercontent.com/hamzamerzic/app-social/main"},
    # The Store's and Habits' paths on another host are neither of them.
    {"id": 11, "slug": "store-2", "manifest_url": "https://apps.example/mobius-os/app-store/main"},
    {"id": 12, "slug": "habits-2", "manifest_url": "https://apps.example/mobius-os/app-habits/main"},
    # Its listing names the repository it was installed from.
    {"id": 13, "slug": "pages", "manifest_url": f"{raw}/app-artifacts/main#manifest-id=artifacts"},
  ]
  def listing(repository, app_id, name, description, **more):
    return {"repository": repository, "manifest": {"id": app_id, "name": name, "description": description, **more}}

  listed = [
    # What the Store shows says more than the manifest's own line.
    listing("mobius-os/app-workout", "workout", "Workout", "A gym app.", store={"description": "Log every set."}),
    listing("mobius-os/app-habits", "habits", "Habits", "Track habits."),
    # Found by the same search, but not ours.
    listing("someone/mobius-os-notes", "os-notes", "OS Notes", "Notes for mobius-os fans."),
    listing("mobius-os/app-social", "social", "Social", "Your people."),
  ]
  second_page = [
    listing("mobius-os/app-pages", "pages", "Pages", "Mockups and reports.", store={"category": "creativity"},
            previous_manifest_url=f"{raw}/app-artifacts/main/mobius.json"),
  ]
  search = "/api/community/apps?q=mobius-os&limit=100&offset="
  replies = {
    "/api/apps/": apps,
    f"{search}0": {"items": listed, "next_offset": 100}, f"{search}100": {"items": second_page, "next_offset": None},
  }
  monkeypatch.setattr(control, "_agent_api_json", lambda method, path, **_: replies[path])

  assert control._call_list_apps({"official": True}) == [
    {"name": "Workout", "description": "Log every set.", "installed": True,
     "store_page": "/shell/?app=7&intent=app:gym"},
    {"name": "Habits", "description": "Track habits.", "installed": False,
     "store_page": "/shell/?app=7&intent=app:habits"},
    {"name": "Social", "description": "Your people.", "installed": True,
     "store_page": "/shell/?app=7&intent=app:social"},
    {"name": "Pages", "description": "Mockups and reports.", "installed": True,
     "store_page": "/shell/?app=7&intent=app:pages"},
  ]
  with pytest.raises(ValueError, match="takes no filter"):
    control._call_list_apps({"official": True, "slug": "habits"})
  listed.clear()
  second_page.clear()
  with pytest.raises(RuntimeError, match="no official apps"):
    control._call_list_apps({"official": True})
  del apps[0]
  with pytest.raises(RuntimeError, match="App Store is not installed"):
    control._call_list_apps({"official": True})


def test_apply_app_publishes_the_directory_and_returns_where_to_open_it(
  monkeypatch, tmp_path,
):
  control = _control_module()
  sent = _recording_api(monkeypatch, control, reply={
    "mode": "updated", "warnings": [],
    "app": {"id": 9, "name": "Notes", "slug": "notes", "source_dir": str(tmp_path)},
  })

  receipt = control._call_apply_app({"source_dir": str(tmp_path)})

  assert sent == [("POST", "/api/apps/apply", {
    "source_dir": str(tmp_path.resolve()), "chat_id": "chat-1",
  })]
  assert receipt["app_id"] == 9 and receipt["open_path"] == "/shell/?app=9"
  with pytest.raises(ValueError, match="existing absolute directory"):
    control._call_apply_app({"source_dir": "relative/path"})


def test_helpers_may_build_apps_but_not_reach_the_owner(monkeypatch):
  control = _control_module()
  for name in platform_tools.APP_BUILD_TOOL_NAMES:
    assert name in platform_tools.DELEGATED_CONTROL_TOOL_NAMES
  for name in (
    control.NOTIFY_OWNER_TOOL, control.OPEN_ITEM_TOOL, control.OWNER_INPUT_TOOL,
  ):
    assert name in platform_tools.OWNER_CONTROL_TOOL_NAMES
    assert name not in platform_tools.DELEGATED_CONTROL_TOOL_NAMES


def test_screenshot_returns_the_image_and_the_owner_embed_line(monkeypatch, tmp_path):
  control = _control_module()
  shot = tmp_path / "shot.png"
  shot.write_bytes(b"\x89PNG fake")
  calls = []

  class Done:
    returncode = 0
    stdout = (
      f"{shot}\nPASTE into your reply (the partner cannot see the PNG otherwise): "
      "![screenshot](/api/chats/c/media/shot.png)\n"
    )
    stderr = ""

  monkeypatch.setattr(control.subprocess, "run", lambda command, **kw: calls.append(command) or Done())

  result = control._call_tool({"name": "screenshot", "arguments": {
    "route": "/app/4", "content_only": True,
  }})

  assert calls[0][-2:] == ["--content-only", "/app/4"]
  image, note = result["content"]
  assert image["type"] == "image" and image["mimeType"] == "image/png"
  assert "![screenshot](/api/chats/c/media/shot.png)" in note["text"]
  refused = control._call_tool({"name": "screenshot", "arguments": {"route": "https://x"}})
  assert refused["isError"] is True
  direct = control._call_tool({"name": "screenshot", "arguments": {"app_id": 42}})
  assert direct["isError"] is False
  assert calls[-1][-1] == "/shell/?app=42"
  before = len(calls)
  for arguments in ({}, {"route": "/", "app_id": 42}, {"app_id": "memory"},
                    {"app_id": True}, {"app_id": 0}):
    invalid = control._call_tool({"name": "screenshot", "arguments": arguments})
    assert invalid["isError"] is True
  assert len(calls) == before


def test_screenshot_in_a_read_only_sandbox_says_why_it_cannot_capture(monkeypatch):
  control = _control_module()

  class Denied:
    returncode = 1
    stdout = ""
    stderr = "mkdir: cannot create directory '/data/chats/x/media': Permission denied"

  monkeypatch.setattr(control.subprocess, "run", lambda command, **kw: Denied())
  result = control._call_tool({"name": "screenshot", "arguments": {"route": "/"}})

  assert result["isError"] is True
  assert "needs write access" in result["content"][0]["text"]


@pytest.mark.parametrize(("body", "reason"), [
  ('{"detail":{"code":"invalid_plan","message":"depends_on for a must be a list of ids","task_id":"a"}}',
   "depends_on for a must be a list of ids"),
  ('{"detail":"A recipient is not an addressable Möbius peer."}',
   "A recipient is not an addressable Möbius peer."),
  ('{"detail":[{"loc":["body","tasks",0,"id"],"msg":"Field required"}]}',
   "tasks 0 id: Field required"),
  ("<html>Bad Gateway</html>", "<html>Bad Gateway</html>"),
])
def test_refusals_read_as_their_reason_not_the_wire_envelope(body, reason):
  control = _control_module()
  assert control._refusal_message(body) == reason
  assert "{" not in control._refusal_message(body) or body.startswith("<")


def test_a_non_json_error_page_is_shown_as_a_marked_head():
  control = _control_module()
  page = "<html>" + "gateway " * 5000 + "</html>"
  rendered = control._refusal_message(page)
  assert rendered.startswith("<html>gateway")
  assert rendered.endswith(f"[excerpt of a {len(page)}-character non-JSON error body]")
  assert len(rendered) < 2100


def test_a_refusal_cut_at_the_transport_read_is_labelled_truncated(monkeypatch):
  import io
  import urllib.error

  control = _control_module()
  monkeypatch.setenv("API_BASE_URL", "http://backend.test")
  monkeypatch.setenv("AGENT_TOKEN", "t")
  body = json.dumps({"detail": "R" * 200_000}).encode()

  def refuse(request, timeout=None):
    raise urllib.error.HTTPError(request.full_url, 422, "Unprocessable", {}, io.BytesIO(body))

  monkeypatch.setattr(control, "urlopen", refuse)
  with pytest.raises(RuntimeError) as caught:
    control._agent_api_json("POST", "/api/x")
  assert "truncated at the 65536-byte read" in str(caught.value)
  assert "non-JSON" not in str(caught.value)


def _next_page(footer):
  """The read_more call a page's last line names."""
  return {"cursor": footer.split('read_more(cursor="', 1)[1].split('")', 1)[0]}


def _cursor_state(footer):
  import base64
  cursor = _next_page(footer)["cursor"]
  return json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))


def _read_all_pages(control, name, arguments):
  call = {"name": name, "arguments": arguments}
  pieces = []
  while True:
    text = control._call_tool(call)["content"][0]["text"]
    # The whole result, footer included, fits the smallest provider's limit.
    assert len(text.encode("utf-8", "surrogatepass")) <= control._CONTEXT_BUDGET.READ_PAGE_BYTES
    if not text.endswith("]") or "[Result characters" not in text.rsplit("\n", 1)[-1]:
      return pieces + [text]
    text, footer = text.rsplit("\n", 1)
    pieces.append(text)
    if "end of result" in footer:
      return pieces
    call = {"name": "read_more", "arguments": _next_page(footer)}


def test_pages_of_a_plan_that_changed_in_between_are_refused(monkeypatch):
  control = _control_module()
  monkeypatch.setenv("CHAT_ID", "chat-1")
  monkeypatch.setenv("MOBIUS_RUN_TOKEN", "run-1")
  tasks = [{"id": f"t{index:04d}", "status": "pending", "title": "x" * 200} for index in range(800)]
  payload = {"goal": {"status": "open", "revision": 3, "objective": "Ship"},
             "plan": {"tasks": tasks, "summary": {"total": 800}}}
  monkeypatch.setattr(control, "_agent_api_call", lambda *args, **kwargs: payload)
  first = control._call_tool({"name": "update_goal", "arguments": {}})["content"][0]["text"]
  page = _next_page(first.rsplit("\n", 1)[1])
  payload["goal"]["revision"] = 4
  tasks[0]["title"] = "changed"
  refused = control._call_tool({"name": "read_more", "arguments": page})
  assert refused["isError"]
  assert json.loads(refused["content"][0]["text"])["error"]["code"] == "stale"


def test_a_long_plan_report_reads_in_pages_and_reassembles_exactly(monkeypatch):
  control = _control_module()
  monkeypatch.setenv("CHAT_ID", "chat-1")
  monkeypatch.setenv("MOBIUS_RUN_TOKEN", "run-1")
  tasks = [{"id": f"t{index:04d}", "status": "pending", "title": f"Task {index} " + "x" * 200}
           for index in range(800)]
  payload = {"goal": {"status": "open", "revision": 3, "objective": "Ship"},
             "plan": {"tasks": tasks, "summary": {"total": 800}}}
  sent = []
  monkeypatch.setattr(control, "_agent_api_call",
                      lambda method, path, body=None: sent.append(body) or payload)
  full = control._goal_report(payload, full=True)
  assert len(full) > 2 * control._CONTEXT_BUDGET.READ_PAGE_BYTES

  assert "".join(_read_all_pages(control, "update_goal", {})) == full
  # Every page is the plain read: no change is ever sent or re-run for a page.
  assert all(body == {} for body in sent)
  # A page is only ever the plain read: neither a change nor a cursor that
  # carries one re-runs it.
  refused = control._call_tool({"name": "update_goal",
                                "arguments": {"offset": 5, "next_action": "x"}})
  assert refused["isError"]
  assert json.loads(refused["content"][0]["text"])["error"]["unknown"] == ["offset"]
  forged = control._call_tool({"name": "read_more", "arguments": {
    "cursor": __import__("base64").urlsafe_b64encode(json.dumps({
      "tool": "update_goal", "args": {"complete": True}, "offset": 0}).encode()).decode()}})
  assert json.loads(forged["content"][0]["text"])["error"]["code"] == "invalid_cursor"
  assert all(body == {} for body in sent)

  small = {"goal": {"status": "open", "revision": 1, "objective": "Ship"},
           "plan": {"tasks": tasks[:3], "summary": {"total": 3}}}
  monkeypatch.setattr(control, "_agent_api_call", lambda *args, **kwargs: small)
  assert control._call_tool({"name": "update_goal", "arguments": {}})["content"][0]["text"] == (
    control._goal_report(small, full=True))


def test_read_goal_pages_a_long_task_view_and_a_long_field(monkeypatch):
  control = _control_module()
  monkeypatch.setenv("CHAT_ID", "chat-1")
  monkeypatch.setenv("MOBIUS_RUN_TOKEN", "run-1")
  view = {"role": "coordinator", "helpers": [], "goal": {
    "focus": "parent", "children": [{"id": f"c{index}", "title": "T" * 300} for index in range(400)]}}
  note = "".join(f"{index:07d}" for index in range(30_000))
  monkeypatch.setattr(control, "_agent_api_call", lambda method, path: (
    {"field": "note", "task": "parent", "text": note} if "field=" in path else view))

  joined = "".join(_read_all_pages(control, "read_goal", {"task": "parent"}))
  assert json.loads(joined) == view
  # An explicit null is not repeated into the next-page call.
  first = control._call_tool({"name": "read_goal", "arguments": {"task": "parent", "field": None}})
  footer = first["content"][0]["text"].rsplit("\n", 1)[1]
  assert _cursor_state(footer)["args"] == {"task": "parent"}
  assert "".join(_read_all_pages(control, "read_goal", {"task": "parent", "field": "note"})) == note


def test_a_change_reply_bounds_what_it_echoes():
  control = _control_module()
  running = [f"t{index:04d}" for index in range(3000)]
  payload = {"goal": {"status": "cannot_complete", "revision": 9, "result": "R" * 100_000},
             "plan": {"tasks": [], "summary": {"total": 3000, "running": running}}}
  reply = control._goal_report(payload, full=False)
  assert len(reply.encode()) < control._CONTEXT_BUDGET.READ_PAGE_BYTES
  assert "update_goal with no arguments shows it whole" in reply
  payload["goal"]["status"] = "open"
  reply = control._goal_report(payload, full=False)
  assert "and 2950 more (update_goal with no arguments lists them all)" in reply
  # The paged full report still lists everything.
  assert all(task in control._goal_report(payload, full=True) for task in running[-3:])


def test_read_pages_are_sized_in_bytes_so_cjk_text_fits_one_result(monkeypatch):
  control = _control_module()
  monkeypatch.setenv("CHAT_ID", "chat-1")
  monkeypatch.setenv("MOBIUS_RUN_TOKEN", "run-1")
  note = "目標達成のための詳細な記録。" * 6_000  # 3 bytes per character
  monkeypatch.setattr(control, "_agent_api_call", lambda method, path: (
    {"field": "note", "task": "a", "text": note}))
  pages = _read_all_pages(control, "read_goal", {"task": "a", "field": "note"})
  assert "".join(pages) == note
  assert len(pages) > 1
  assert all(len(page.encode()) <= control._CONTEXT_BUDGET.READ_PAGE_BYTES for page in pages)


def test_the_pager_carries_a_lone_surrogate_through(monkeypatch):
  control = _control_module()
  monkeypatch.setenv("CHAT_ID", "chat-1")
  monkeypatch.setenv("MOBIUS_RUN_TOKEN", "run-1")
  # Pages are sized and fingerprinted as surrogate-passing UTF-8, like the brief.
  note = "half \ud800 pair"
  monkeypatch.setattr(control, "_agent_api_call", lambda method, path: (
    {"field": "note", "task": "a", "text": note * 20_000} if "field=" in path
    else {"role": "coordinator", "helpers": [], "goal": {"focus": "a", "note": note}}))
  view = control._call_tool({"name": "read_goal", "arguments": {"task": "a"}})
  assert not view.get("isError"), view
  pages = _read_all_pages(control, "read_goal", {"task": "a", "field": "note"})
  assert "".join(pages) == note * 20_000


def test_read_goal_only_adds_the_no_goal_fallback_to_whole_views(monkeypatch):
  control = _control_module()
  monkeypatch.setenv("CHAT_ID", "chat-1")
  monkeypatch.setattr(control, "_agent_api_call", lambda method, path: (
    {"field": "objective", "task": None, "text": "Ship it"} if "field=" in path
    else {"role": "coordinator", "goal": None, "helpers": []}))
  assert control._call_read_goal({"field": "objective"}) == "Ship it"
  # field=null is the whole view, never a missing-text failure.
  assert control._call_read_goal({"task": "a", "field": None})["goal"] == "This chat has no Goal."
  assert control._call_read_goal({"task": "a"})["goal"] == "This chat has no Goal."


def test_a_refusal_reason_is_shown_whole():
  control = _control_module()
  reason = "R" * 5000
  assert control._refusal_message(json.dumps({"detail": reason})) == reason
  issues = [{"loc": ["body", f"field{index}"], "msg": "Field required"} for index in range(8)]
  rendered = control._refusal_message(json.dumps({"detail": issues}))
  assert rendered.count("Field required") == 8
  assert "field7: Field required" in rendered


def test_owner_input_description_holds_mechanics_and_leaves_policy_to_core():
  """The description says what each op does, returns and enforces; when to
  ask and how to treat an open request is core.md's policy, said once."""
  control = _control_module()
  definition = control._TOOL_DEFINITIONS[control.OWNER_INPUT_TOOL]
  tool = " ".join(definition["description"].split())
  assert len(tool.split()) <= 160
  assert "adding an open key revises it, so a retry never duplicates" in tool
  assert "A refused call records nothing" in tool
  assert "Only the owner settles approval, restart, edit_mode and secret requests" in tool
  assert "withdrawing it releases the claim" in tool
  for policy in ("never ask again", "writes instead", "do not act on", "next_action"):
    assert policy not in tool, policy
  properties = definition["inputSchema"]["properties"]
  # Edits return what happened and the open list, nothing more.
  assert "created, revised, unchanged, resolved or withdrawn" in properties["op"]["description"]
  assert "and the open list" in properties["op"]["description"]
  # The request is named by key only; id stays in results for sealed submits.
  assert "id" not in properties and "header" not in properties
  assert properties["options"]["items"]["required"] == ["label"]
  assert "platform-maintenance" in properties["kind"]["description"]
  assert "secure-input" in properties["kind"]["description"]
  assert "none can be completed" in properties["blocks"]["properties"]["tasks"]["description"]
  assert "a note, not enforced" in properties["blocks"]["properties"]["work"]["description"]


def test_restart_guidance_registers_each_chat_without_duplicating_the_executor():
  """Peer coordination around a restart is policy, kept in the skill; the
  tool points there and says only that the platform runs the restart."""
  control = _control_module()
  kind = control._TOOL_DEFINITIONS[control.OWNER_INPUT_TOOL]["inputSchema"]["properties"]["kind"]
  assert "never restart yourself" in kind["description"]
  root = Path(__file__).resolve().parents[2]
  core = " ".join((root / "skill/core.md").read_text().split())
  maintenance = (root / "backend/scripts/seed-skills/platform-maintenance.md").read_text()
  flat = " ".join(maintenance.split())
  assert "Each chat whose work needs a restart records its own request." in core
  assert "Every chat that still owes activation and verification records its own" in maintenance
  assert "restart request, even if another chat already shows one." in maintenance
  assert "never a peer handoff instead" in flat
  assert "a later ready boot resumes every still-registered chat" in flat
  assert "admits one restart per worker" in flat
  # A restart is shown beside every open request and never holds the chat.
  assert "request beside every other open one" in maintenance
  assert "own Restart card" not in maintenance and "holds the chat until" not in maintenance
  assert "not duplicate restart\n   executors" in maintenance


def test_legacy_preference_and_alias_remain_explicit_overrides(monkeypatch):
  control = _control_module()
  monkeypatch.setenv("MOBIUS_AGENT_PROVIDER", "codex")
  monkeypatch.setenv("MOBIUS_AGENT_MODEL", "caller")
  monkeypatch.setenv("MOBIUS_AGENT_EFFORT", "medium")
  capability = {
    "connections": {"codex": {"configured": True}},
    "config": {"enabled": True, "default": "configured"},
    "models": {"codex": [{"id": "configured", "name": "Configured"}]},
    "aliases": {"codex": {"configured": ["reviewer"]}},
  }
  monkeypatch.setattr(control, "_agent_api_call", lambda *a: capability)
  assert control._helper_selection({}) == ("codex", "configured", "medium")
  assert control._helper_selection({"model": "reviewer"}) == ("codex", "configured", "medium")
  capability["config"]["enabled"] = False
  with pytest.raises(RuntimeError, match="paused"):
    control._helper_selection({})
  assert control._helper_selection({"provider": "codex"}) == ("codex", "configured", "medium")


def test_builtin_delegation_guidance_is_available_without_an_app():
  root = Path(__file__).resolve().parents[1] / "scripts/seed-skills"
  text = (root / "delegation.md").read_text()
  assert "installing Subagents is optional" in text
  assert "calling turn" in text
  assert "Never poll" in text
  assert "provider CLI" in text
  assert "no `access` selector" in text
  assert "State read-only limits in the task" in text
  assert "read-only children" not in text
  assert "complete `delegation`" in (root / "claude.md").read_text()


def test_completion_tool_sends_a_flag_and_returns_only_a_receipt(monkeypatch):
  control = _control_module()
  monkeypatch.setenv("MOBIUS_RUN_TOKEN", "run-1")  # an owner turn
  monkeypatch.setenv("CHAT_ID", "chat-1")
  sent = []
  def record(method, path, body):
    sent.append(body)
    return {"goal": {"status": "completed", "revision": 2, "result": None},
            "plan": {"tasks": [], "summary": {"completed": 1, "total": 1}}}
  monkeypatch.setattr(control, "_agent_api_call", record)
  receipt = control._call_update_goal({"complete": True})
  assert sent == [{"complete": True}]
  assert receipt == "Goal completed, revision 2: 1/1 tasks complete."


def test_legacy_success_text_is_readable_but_not_repeated_in_write_receipts():
  control = _control_module()
  payload = {"goal": {"status": "completed", "revision": 2,
                      "result": "Historical result"}, "plan": None}
  assert "Historical result" not in control._goal_report(payload, full=False)
  assert "Historical result" in control._goal_report(payload, full=True)
  payload["goal"]["status"] = "cannot_complete"
  assert "Historical result" in control._goal_report(payload, full=False)


def test_helper_checklist_tool_is_task_only_and_returns_a_compact_receipt(monkeypatch):
  """A helper's update_goal is its task-only view: the outcome stays the coordinator's."""
  monkeypatch.delenv('MOBIUS_RUN_TOKEN', raising=False)
  control = _control_module()
  monkeypatch.setattr(control, '_app_tool_listings', lambda: [])
  assert 'update_goal' in platform_tools.expected_control_tool_names(top_level=False)
  listed = {tool['name']: tool for tool in control._tools_list_result()['tools']}
  schema = listed['update_goal']['inputSchema']
  assert set(schema['properties']) == {'tasks'} and schema['required'] == ['tasks']
  assert schema['additionalProperties'] is False
  assert 'helper' not in schema['properties']['tasks']['items']['properties']
  assert 'parent accepts' in listed['update_goal']['description']
  monkeypatch.setenv('CHAT_ID', 'helper-chat')
  calls = []
  receipt = {'goal_id': 'g', 'revision': 4, 'tasks': [{'id': 'branch-check', 'status': 'running'}]}
  def request(*args):
    calls.append(args)
    return receipt
  monkeypatch.setattr(control, '_agent_api_call', request)
  patch = {'tasks': [{'id': 'branch-check', 'status': 'running'}]}
  result = control._call_tool({'name': 'update_goal', 'arguments': patch})
  assert json.loads(result['content'][0]['text']) == receipt
  assert calls == [('POST', '/api/chats/helper-chat/goal/tasks', patch)]
  # Outcome fields, a plain plan read and helper adoption stay the coordinator's.
  for arguments, fact in (
    ({**patch, 'complete': True}, ('unknown', ['complete'])),
    ({}, ('missing', ['tasks'])),
    ({'tasks': [{'id': 'branch-check', 'helper': 'review'}]}, ('invalid', ['tasks[0].helper is not accepted'])),
  ):
    error = json.loads(control._call_tool({'name': 'update_goal', 'arguments': arguments})['content'][0]['text'])['error']
    assert error['code'] == 'invalid_args' and error[fact[0]] == fact[1], error
  assert len(calls) == 1
  # The retired name still reaches no one, and names its replacement.
  error = json.loads(control._call_tool({'name': 'update_goal_tasks', 'arguments': patch})['content'][0]['text'])['error']
  assert error['replaced_by'] == 'update_goal' and error['call'] == {'name': 'update_goal', 'arguments': patch}
  assert [call for call in calls if call[1].endswith('/goal/tasks')] == calls[:1]


def test_helper_checklist_edits_use_the_calling_turn_identity_on_a_shared_host(
  monkeypatch, tmp_path,
):
  # A shared helper host's process environment is the host's; the scoped
  # /goal/tasks route requires the URL chat to be the bearer's own chat.
  control = _control_module()
  for name in ('MOBIUS_RUN_TOKEN', control.CALLER_ENV_FILE_ENV):
    monkeypatch.delenv(name, raising=False)
  monkeypatch.setenv('API_BASE_URL', 'http://api.test')
  monkeypatch.setenv('CHAT_ID', 'host-chat')
  monkeypatch.setenv('AGENT_TOKEN', 'host-token')
  monkeypatch.setenv(control.HELPER_HOST_ENV, 'host-digest')
  turn_env = tmp_path / 'turn.env'
  turn_env.write_text('export CHAT_ID=turn-chat\nexport AGENT_TOKEN=turn-token\n')
  sent = []

  class Response:
    def __enter__(self):
      return self
    def __exit__(self, *_exc):
      return False
    def read(self):
      return b'{"goal_id": "g", "revision": 2, "tasks": []}'

  def urlopen(request, timeout):
    sent.append((request.full_url, request.get_header('Authorization')))
    return Response()

  monkeypatch.setattr(control, 'urlopen', urlopen)
  patch = {'tasks': [{'id': 'branch-check', 'status': 'running'}]}
  result = control._call_tool({'name': 'update_goal', 'arguments': {
    **patch, control.CALLER_ENV_ARGUMENT: str(turn_env),
  }})

  assert not result.get('isError'), result
  assert sent == [('http://api.test/api/chats/turn-chat/goal/tasks', 'Bearer turn-token')]
  assert os.environ['CHAT_ID'] == 'host-chat'



def test_read_more_returns_a_peer_note_plain_and_pages_a_long_one(monkeypatch):
  """The backend serves one byte page at a time; the tool names the next one."""
  from urllib.parse import parse_qs, urlparse

  control = _control_module()
  monkeypatch.setenv("CHAT_ID", "chat-1")
  monkeypatch.setenv("MOBIUS_RUN_TOKEN", "run-1")
  note = "".join(f"{index:07d}\n" for index in range(5_000))
  paths = []

  def backend(method, path):
    paths.append((method, path))
    offset = int(parse_qs(urlparse(path).query).get("offset", ["0"])[0])
    end = min(offset + 10_000, len(note))
    return {"id": "note/1", "kind": "finding", "body": note[offset:end], "offset": offset,
            "total_bytes": len(note), "next_offset": end if end < len(note) else None}

  monkeypatch.setattr(control, "_agent_api_call", backend)
  pieces, name, arguments = [], "read_more", {"message_id": "note/1"}
  while True:
    text = control._call_tool({"name": name, "arguments": arguments})["content"][0]["text"]
    body, footer = text.rsplit("\n", 1)
    pieces.append(body)
    if "read_more(" not in footer:
      assert "end of note" in footer
      break
    assert _cursor_state(footer)["args"] == {"message_id": "note/1"}
    name, arguments = "read_more", _next_page(footer)
  assert "".join(pieces) == note
  assert paths[0] == ("GET", "/api/agent-coordination/messages/note%2F1")
  assert paths[1] == ("GET", "/api/agent-coordination/messages/note%2F1?offset=10000")

  monkeypatch.setattr(control, "_agent_api_call", lambda *_args: {
    "id": "n", "body": "Short", "offset": 0, "total_bytes": 5, "next_offset": None})
  assert control._call_tool({"name": "read_more",
                             "arguments": {"message_id": "n"}})["content"][0]["text"] == "Short"
  refused = control._call_tool({"name": "read_more", "arguments": {"id": "n"}})
  assert refused["isError"]
  assert json.loads(refused["content"][0]["text"])["error"]["unknown"] == ["id"]
  # A weaker model's empty call names every form; two forms at once are refused.
  for arguments, fact in (({}, ("missing", ["cursor", "message_id", "work_key"])),
                          ({"message_id": "n", "work_key": "pr:1", "field": "outcome"},
                           ("invalid", ["message_id cannot be combined with work_key",
                                        "work_key cannot be combined with message_id"])),
                          ({"message_id": "n", "field": "outcome"},
                           ("invalid", ["field is not accepted with message_id"]))):
    error = json.loads(control._call_tool({"name": "read_more", "arguments": arguments})["content"][0]["text"])["error"]
    assert error["code"] == "invalid_args" and error[fact[0]] == fact[1], error
  assert platform_tools.READ_MORE_TOOL_NAME in platform_tools.PEER_TOOL_NAMES
  # A note sent before revision 2 named read_agent_message: its call still
  # explains the new shape, and a cursor it issued still reads the next page.
  error = json.loads(control._call_tool({"name": "read_agent_message", "arguments": {
    "message_id": "n"}})["content"][0]["text"])["error"]
  assert error["call"] == {"name": "read_more", "arguments": {"message_id": "n"}}
  import base64
  legacy = base64.urlsafe_b64encode(json.dumps({
    "tool": "read_agent_message", "args": {"message_id": "n"}, "offset": 3}).encode()).decode().rstrip("=")
  monkeypatch.setattr(control, "_agent_api_call", lambda *_args: {
    "id": "n", "body": "rt", "offset": 3, "total_bytes": 5, "next_offset": None})
  assert control._call_tool({"name": "read_more", "arguments": {"cursor": legacy}})["content"][0]["text"].startswith("rt\n")


def test_a_send_keeps_one_send_id_and_bounds_what_it_returns(monkeypatch):
  control = _control_module()
  sent = []
  recipients = [f"peer-{index:03d}" for index in range(120)]

  def backend(method, path, body=None):
    sent.append(body)
    return {"messages": [], "recipient_count": 120, "recipient_names": recipients,
            "interrupt_requested": recipients[:100], "queued": [], "unreachable": recipients[100:],
            "unreachable_reasons": {chat_id: "the chat is deleted" for chat_id in recipients[100:]}}

  monkeypatch.setattr(control, "_agent_api_call", backend)
  result = control._call_send_agent_message({"recipients": recipients, "body": "Note"})
  shown = control._CONTEXT_BUDGET.REPLY_IDS
  assert result["recipient_names"] == recipients[:shown] and result["recipient_names_more"] == 70
  assert len(result["interrupt_requested"]) == shown and result["interrupt_requested_more"] == 50
  assert result["unreachable"] == recipients[100:] and "unreachable_more" not in result
  assert set(result["unreachable_reasons"]) == set(recipients[100:])
  assert sent[0]["send_id"]

  def times_out(method, path, body=None):
    sent.append(body)
    raise control.TransportFailure("coordination request failed: request timed out")

  monkeypatch.setattr(control, "_agent_api_call", times_out)
  with pytest.raises(RuntimeError) as timed_out:
    control._call_send_agent_message({"recipients": ["peer"], "body": "Note"})
  send_id = sent[-1]["send_id"]
  assert f"send_id={send_id}" in str(timed_out.value)
  assert "may already be stored" in str(timed_out.value)
  # A lost answer stays a lost answer: the model must check before retrying.
  assert timed_out.value.code == "outcome_unknown"
  with pytest.raises(RuntimeError):
    control._call_send_agent_message({"recipients": ["peer"], "body": "Note", "send_id": send_id})
  assert sent[-1]["send_id"] == send_id

  def resets(method, path, body=None):
    sent.append(body)
    raise control.TransportFailure("coordination request failed: Connection reset by peer")

  monkeypatch.setattr(control, "_agent_api_call", resets)
  with pytest.raises(RuntimeError) as reset:
    control._call_send_agent_message({"recipients": ["peer"], "body": "Note"})
  assert f"send_id={sent[-1]['send_id']}" in str(reset.value)

  # A body cut short after the server answered is a transport failure too.
  import http.client

  class CutShort:
    def __enter__(self):
      return self

    def __exit__(self, *_args):
      return False

    def read(self):
      raise http.client.IncompleteRead(b"{", 10)

  monkeypatch.setattr(control, "urlopen", lambda *_args, **_kwargs: CutShort())
  monkeypatch.setenv("API_BASE_URL", "http://backend.invalid")
  monkeypatch.setenv("AGENT_TOKEN", "token")
  with pytest.raises(control.TransportFailure):
    control._agent_api_json("POST", "/api/agent-coordination/messages", {})

  def refuses(method, path, body=None):
    raise RuntimeError("Refused (422): body must not be blank")

  monkeypatch.setattr(control, "_agent_api_call", refuses)
  with pytest.raises(RuntimeError) as refused:
    control._call_send_agent_message({"recipients": ["peer"], "body": "Note"})
  assert "send_id=" not in str(refused.value)


def test_a_lost_key_request_answer_says_how_to_recover_the_saved_card(monkeypatch):
  control = _control_module()
  monkeypatch.setenv("CHAT_ID", "chat-1")

  def times_out(method, path, payload=None, *, timeout=10):
    raise control.TransportFailure("coordination request failed: request timed out")

  monkeypatch.setattr(control, "_agent_api_json", times_out)
  with pytest.raises(RuntimeError) as lost:
    control._call_request_key({"key": "WEATHER_KEY", "reason": "Fetch the forecast"})
  message = str(lost.value)
  assert "request timed out" in message
  assert "No key was granted" in message
  assert "retry this exact request to recover its receipt" in message

  def refuses(method, path, payload=None, *, timeout=10):
    raise RuntimeError("Refused (422): reason must not be blank")

  monkeypatch.setattr(control, "_agent_api_json", refuses)
  with pytest.raises(RuntimeError) as refused:
    control._call_request_key({"key": "WEATHER_KEY", "reason": " "})
  assert "retry" not in str(refused.value)


def test_peer_and_claim_tools_carry_no_size_or_count_caps(monkeypatch):
  control = _control_module()
  send = control._TOOL_DEFINITIONS["send_agent_message"]["inputSchema"]["properties"]
  claim = control._TOOL_DEFINITIONS["claim_agent_work"]["inputSchema"]["properties"]
  finish = control._TOOL_DEFINITIONS["finish_agent_work"]["inputSchema"]["properties"]
  assert "maxLength" not in send["body"] and "maxItems" not in send["recipients"]
  assert "maxLength" not in claim["summary"] and "maxLength" not in finish["outcome"]
  assert claim["takeover_reason"] == {"type": "string", "minLength": 10}
  sent = []
  monkeypatch.setattr(control, "_agent_api_call",
                      lambda method, path, body=None: sent.append(body) or {"messages": []})
  recipients = [f"peer-{index}" for index in range(100)]
  control._call_send_agent_message({"recipients": recipients, "body": "x" * 50_000})
  assert sent[0]["recipients"] == recipients and len(sent[0]["body"]) == 50_000


def test_read_more_pages_one_claim_text(monkeypatch):
  control = _control_module()
  monkeypatch.setenv("CHAT_ID", "chat-1")
  monkeypatch.setenv("MOBIUS_RUN_TOKEN", "run-1")
  outcome = "".join(f"{index:07d}\n" for index in range(20_000))
  paths = []
  monkeypatch.setattr(control, "_agent_api_call", lambda method, path: (
    paths.append(path) or {"text": outcome}))
  arguments = {"work_key": "pr:1#merge", "field": "outcome"}
  assert "".join(_read_all_pages(control, "read_more", arguments)) == outcome
  assert set(paths) == {"/api/agent-coordination/work-claims/text?work_key=pr%3A1%23merge&field=outcome"}
  refused = control._call_tool({"name": "read_more", "arguments": {"work_key": "pr:1"}})
  assert refused["isError"]
  assert json.loads(refused["content"][0]["text"])["error"]["missing"] == ["field"]
  digested = {**arguments, "digest": "abc123def456"}
  paths.clear()
  control._call_tool({"name": "read_more", "arguments": digested})
  assert paths[0].endswith("&field=outcome&digest=abc123def456")
  paths.clear()
  for bad in ({**arguments, "field": 3}, {**arguments, "digest": ""}):
    refused = control._call_tool({"name": "read_more", "arguments": bad})
    assert json.loads(refused["content"][0]["text"])["error"]["code"] == "invalid_args"
  assert paths == []
  # A claim text is read only by a run that holds work claims.
  monkeypatch.setenv("MOBIUS_AGENT_TOOLS", "read_more")
  refused = control._call_tool({"name": "read_more", "arguments": arguments})
  assert json.loads(refused["content"][0]["text"])["error"]["code"] in {"not_available_in_role", "unknown_tool"}
  assert paths == []


def test_helper_uses_service_retirement_mapping_only_for_its_provider(monkeypatch):
  control = _control_module()
  monkeypatch.setenv('MOBIUS_AGENT_PROVIDER', 'mobius')
  monkeypatch.setenv('MOBIUS_AGENT_MODEL', 'retired')
  monkeypatch.setenv('MOBIUS_AGENT_EFFORT', 'low')
  monkeypatch.setattr(control, '_agent_api_call', lambda *args: {
    'connections': {'mobius': {'configured': True}},
    'models': {'mobius': [{'id': 'active', 'name': 'Active'}]},
    'replacements': {'mobius': {'retired': 'active'}},
  })
  assert control._helper_selection({}) == ('mobius', 'active', 'low')


def test_work_report_tool_keeps_reader_summary_separate_from_uncapped_evidence(monkeypatch):
  control = _control_module()
  definition = control._TOOL_DEFINITIONS["finish_agent_work"]
  properties = definition["inputSchema"]["properties"]
  assert "maxLength" not in properties["outcome"]
  report_schema = properties["work_report"]
  assert report_schema["required"] == ["purpose", "result"]
  assert set(report_schema["properties"]) == {"purpose", "result", "next_step"}
  assert "does not imply installed" in definition["description"]
  calls = []
  monkeypatch.setattr(control, "_agent_api_call",
    lambda method, path, body: calls.append((method, path, body)) or {"state": "completed"})
  payload = {"work_key": "test:report", "outcome": "Technical evidence" * 1000,
             "work_report": {"purpose": "Compare options", "result": "Three options compared."}}
  control._call_finish_agent_work(payload)
  assert calls == [("POST", "/api/agent-coordination/work-claims/finish", payload)]


def test_goal_completion_exposes_the_same_exact_work_report_contract(monkeypatch):
  control = _control_module()
  monkeypatch.setenv("MOBIUS_RUN_TOKEN", "run-1")  # an owner turn
  properties = control._TOOL_DEFINITIONS['update_goal']['inputSchema']['properties']
  report_schema = properties['claim_reports']['additionalProperties']
  assert report_schema == control._TOOL_DEFINITIONS['finish_agent_work']['inputSchema']['properties']['work_report']
  calls = []
  monkeypatch.setattr(control, '_update_goal', lambda arguments: calls.append(arguments) or 'Saved')
  payload = {'complete': True, 'finished_claims': ['test:report'],
             'claim_reports': {'test:report': {'purpose': 'Compare routes', 'result': 'Compared.'}}}
  control._call_update_goal(payload)
  assert calls == [payload]
  from app.routes.goal_plans import GoalUpdateRequest
  assert GoalUpdateRequest.model_validate(payload).claim_reports['test:report'].result == 'Compared.'
  with pytest.raises(ValueError):
    GoalUpdateRequest.model_validate({**payload, 'finished_claims': []})


@pytest.mark.parametrize("marked", ["1", None])
def test_a_warm_owner_process_lists_the_owner_form_before_any_caller(monkeypatch, marked):
  """A kept Claude process lists its tools with no run token; only a process
  its launcher marks top-level may show update_goal's coordinator fields."""
  control = _control_module()
  monkeypatch.setattr(control, "_app_tool_listings", lambda: [])
  monkeypatch.delenv("MOBIUS_RUN_TOKEN", raising=False)
  monkeypatch.setenv(control.HELPER_HOST_ENV, "1")
  if marked:
    monkeypatch.setenv(control.TOP_LEVEL_HOST_ENV, marked)
  else:
    monkeypatch.delenv(control.TOP_LEVEL_HOST_ENV, raising=False)
  listed = {tool["name"]: tool for tool in control._tools_list_result()["tools"]}
  offered = set(listed["update_goal"]["inputSchema"]["properties"])
  assert ("complete" in offered) is (marked == "1")


@pytest.mark.parametrize("name", [
  "request_question", "request_approval", "request_restart", "request_secret",
])
def test_a_retired_card_tool_call_is_refused_and_saves_nothing(monkeypatch, name):
  """The card tools are retired; a call saves nothing and names owner_input."""
  control = _control_module()
  monkeypatch.setenv("CHAT_ID", "chat-1")
  monkeypatch.setenv("MOBIUS_RUN_TOKEN", "run-1")
  calls = []
  monkeypatch.setattr(control, "_agent_api_json", lambda *args, **kwargs: calls.append(args))

  result = control._call_tool_as_caller(name, {})

  assert result["isError"] is True
  error = json.loads(result["content"][0]["text"])["error"]
  assert error["code"] == "unknown_tool" and error["replaced_by"] == "owner_input"
  kind = name.removeprefix("request_")
  assert error["call"] == {"name": "owner_input", "arguments": {"kind": kind}}
  assert f'call owner_input(kind="{kind}")' in error["message"]
  assert calls == []


def test_engines_without_tool_search_reach_connections_for_tools_on_demand():
  """Only the broker URL changes: the same servers, capability names and
  limits, so the same connections reach the engine (connectors.summarize_tool)."""
  plan = SimpleNamespace(codex_config={"mcp_servers": {
    "mobius_connector_4_gmail": {
      "url": "http://127.0.0.1:8000/api/connectors/4/broker",
      "bearer_token_env_var": "MOBIUS_CONNECTOR_CAPABILITY_4_GMAIL",
      "startup_timeout_sec": 30, "tool_timeout_sec": 1260,
    },
  }})
  searching = platform_tools.codex_turn_mcp_config(plan, control_enabled=False)
  assert searching == {"mcp_servers": plan.codex_config["mcp_servers"]}
  on_demand = platform_tools.codex_turn_mcp_config(
    plan, control_enabled=False, app_tools_on_demand=True,
  )["mcp_servers"]
  assert on_demand == {"mobius_connector_4_gmail": {
    **plan.codex_config["mcp_servers"]["mobius_connector_4_gmail"],
    "url": "http://127.0.0.1:8000/api/connectors/4/broker?tools=on_demand",
  }}
  # The plan itself is untouched: a Claude turn or another thread reads it unchanged.
  assert "?" not in plan.codex_config["mcp_servers"]["mobius_connector_4_gmail"]["url"]


def test_a_write_answers_only_what_its_call_did_not_say(monkeypatch):
  """Receipts reach every later turn, so they carry the outcome, not an echo."""
  control = _control_module()
  monkeypatch.setenv("CHAT_ID", "me")
  monkeypatch.setenv("MOBIUS_RUN_TOKEN", "run-1")
  row = {"id": "claim-1", "work_key": "pr:1", "summary": "Merge it", "owner_chat_id": "me",
         "owner_name": "My chat", "revision": 3, "acquisition_id": "a", "owner_goal_id": "g",
         "notification_pending": False, "takeover_reason": None, "completed_at": None}
  answers = {"state": "claimed"}
  monkeypatch.setattr(control, "_agent_api_call", lambda *_a: {**row, **answers})

  claim = {"work_key": "pr:1", "summary": "Merge it"}
  assert control._call_claim_agent_work(claim) == {"id": "claim-1", "state": "claimed"}
  # Another chat's claim still says whose it is and what to do.
  answers = {"state": "held_by_peer", "owner_chat_id": "peer", "owner_name": "Peer",
             "summary": "Merge that", "next_action": "Do not duplicate it.",
             "follow_status": "followed"}
  assert control._call_claim_agent_work(claim) == {
    "id": "claim-1", "state": "held_by_peer", "owner_chat_id": "peer", "owner_name": "Peer",
    "summary": "Merge that", "next_action": "Do not duplicate it.",
    "follow_status": "followed"}
  answers = {"state": "released", "completed_at": "2026-12-23T00:00:00", "outcome": "Not needed"}
  assert control._call_finish_agent_work(
    {"work_key": "pr:1", "outcome": "Not needed", "release": True}
  ) == {"id": "claim-1", "summary": "Merge it", "state": "released",
        "completed_at": "2026-12-23T00:00:00"}

  wait = {"id": "wait-1", "chat_id": "me", "description": "Checks finish", "command": "exit 0",
          "condition_owner": "CI", "kind": "command", "status": "armed", "can_withdraw": True,
          "checks_count": 0, "last_exit_code": 0, "deadline_at": "2026-12-23T00:00:00",
          "met_at": None}
  monkeypatch.setattr(control, "_declare_wait", lambda *_a, **_k: dict(wait))
  assert control._call_declare_wait({
    "description": "Checks finish", "command": "exit 0", "condition_owner": "CI",
    "deadline_secs": 60,
  }) == {"id": "wait-1", "kind": "command", "status": "armed", "last_exit_code": 0,
         "deadline_at": "2026-12-23T00:00:00"}
