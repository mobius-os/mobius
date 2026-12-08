"""Provider-neutral tool configuration owned by the Möbius platform.

Remote connectors are optional owner capabilities. These local tools are a
different class: run-bound control primitives plus one provider-neutral peer
network shared by top-level chats and durable delegated agents.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any


CONTROL_SERVER_NAME = "mobius_control"
GOAL_TOOL_NAME = "promote_goal"
UPDATE_GOAL_TOOL_NAME = "update_goal"
# Result-bearing read of this agent's own scoped Goal brief, for coordinators
# and helpers alike.
READ_GOAL_TOOL_NAME = "read_goal"
UPDATE_GOAL_TASKS_TOOL_NAME = "update_goal_tasks"
WAIT_TOOL_NAME = "declare_wait"
WAIT_FOR_DECISION_TOOL_NAME = "wait_for_decision"
CANCEL_WAIT_TOOL_NAME = "cancel_wait"
# An agent asks to use a key; saves a key card when the owner must answer.
# A platform-authored owner ask outside `owner_input`: its card is saved
# mid-turn and ends the turn (see routes/key_requests.py). Shared-project
# deletion confirmation below uses the same retained saved-card mechanism.
KEY_TOOL_NAME = "request_key"
# A shared project's room asks the owner before its agent's copy removes many
# files at once (deletion_cards); project_agent_access offers these two.
DELETION_CONFIRMATION_TOOL_NAME = "request_deletion_confirmation"
SETTLE_DELETIONS_TOOL_NAME = "settle_deletions"
DELETION_TOOL_NAMES = (DELETION_CONFIRMATION_TOOL_NAME, SETTLE_DELETIONS_TOOL_NAME)
CHECKPOINT_CHAT_TOOL_NAME = "checkpoint_chat"
NOTIFY_OWNER_TOOL_NAME = "notify_owner"
OPEN_ITEM_TOOL_NAME = "open_item"
# Edits the chat's durable owner-input request list without ending the turn:
# questions, approvals, restarts and secrets alike.
OWNER_INPUT_TOOL_NAME = "owner_input"
# App building is ordinary work a helper may do too; owner-facing interaction
# (pushes, workspace placement, cards) stays with the top-level turn.
APP_BUILD_TOOL_NAMES = ("list_apps", "apply_app", "screenshot")
LIST_PEERS_TOOL_NAME = "list_agent_peers"
SEND_MESSAGE_TOOL_NAME = "send_agent_message"
READ_MESSAGE_TOOL_NAME = "read_agent_message"
CLAIM_WORK_TOOL_NAME = "claim_agent_work"
FINISH_WORK_TOOL_NAME = "finish_agent_work"
READ_CLAIM_TOOL_NAME = "read_work_claim"
SPAWN_AGENT_TOOL_NAME = "spawn_agent"
MESSAGE_AGENT_TOOL_NAME = "message_agent"
STOP_AGENT_TOOL_NAME = "stop_agent"
LIST_AGENTS_TOOL_NAME = "list_agents"
# Delegated-only: a helper asks its own parent one correlated question per run.
# Only a top-level chat turns a question into an owner card.
ASK_PARENT_TOOL_NAME = "ask_parent"
# Möbius-owned helpers replace the providers' built-in helper tools for every
# agent, including helpers themselves (nesting).
HELPER_TOOL_NAMES = (
  SPAWN_AGENT_TOOL_NAME,
  MESSAGE_AGENT_TOOL_NAME,
  STOP_AGENT_TOOL_NAME,
  LIST_AGENTS_TOOL_NAME,
)
PEER_TOOL_NAMES = (
  LIST_PEERS_TOOL_NAME,
  SEND_MESSAGE_TOOL_NAME,
  READ_MESSAGE_TOOL_NAME,
)
WORK_OWNERSHIP_TOOL_NAMES = (
  CLAIM_WORK_TOOL_NAME,
  FINISH_WORK_TOOL_NAME,
  READ_CLAIM_TOOL_NAME,
)
OWNER_CONTROL_TOOL_NAMES = (
  *HELPER_TOOL_NAMES,
  GOAL_TOOL_NAME,
  UPDATE_GOAL_TOOL_NAME,
  READ_GOAL_TOOL_NAME,
  WAIT_TOOL_NAME,
  WAIT_FOR_DECISION_TOOL_NAME,
  CANCEL_WAIT_TOOL_NAME,
  OWNER_INPUT_TOOL_NAME,
  KEY_TOOL_NAME,
  *WORK_OWNERSHIP_TOOL_NAMES,
  CHECKPOINT_CHAT_TOOL_NAME,
  NOTIFY_OWNER_TOOL_NAME,
  OPEN_ITEM_TOOL_NAME,
  *APP_BUILD_TOOL_NAMES,
)
DELEGATED_CONTROL_TOOL_NAMES = (
  *HELPER_TOOL_NAMES, ASK_PARENT_TOOL_NAME, *PEER_TOOL_NAMES,
  *WORK_OWNERSHIP_TOOL_NAMES, CHECKPOINT_CHAT_TOOL_NAME, READ_GOAL_TOOL_NAME,
  UPDATE_GOAL_TASKS_TOOL_NAME,
  *APP_BUILD_TOOL_NAMES,
)
CONTROL_TOOL_NAMES = (*OWNER_CONTROL_TOOL_NAMES, *PEER_TOOL_NAMES)
# A confined app agent gets exactly the control tools its declared agent tools
# name (agent_roles.TOOLS), through this setting; it is the menu, while the
# agent key's allow-list is the enforcement.
APP_AGENT_TOOLS_ENV = "MOBIUS_AGENT_TOOLS"
# Other apps' tools it may call, by agent-facing name (app_tools).
APP_AGENT_APP_TOOLS_ENV = "MOBIUS_AGENT_APP_TOOLS"
OPEN_PAGE_TOOL_NAME = "open_page"
APP_SCREENSHOT_TOOL_NAME = "app_screenshot"
# Bookkeeping whose successful call has nothing for the owner to act on. The
# chat folds it into the surrounding activity (agent_activity.is_routine_tool);
# apps declare the same for their own tools with `tools[].routine`.
ROUTINE_CONTROL_TOOL_NAMES = frozenset({CHECKPOINT_CHAT_TOOL_NAME})
# Above app_tools.TOOL_TIMEOUT_SECONDS and the control server's own HTTP wait,
# so the innermost limit is the one that reports.
CONTROL_TOOL_TIMEOUT_SECONDS = 630
CONTROL_ENV_VARS = (
  "API_BASE_URL",
  "AGENT_TOKEN",
  "CHAT_ID",
  "MOBIUS_RUN_TOKEN",
  "MOBIUS_COORDINATION_ENABLED",
  # spawn_agent defaults a helper to the delegating agent's own provider.
  "MOBIUS_AGENT_PROVIDER",
  "MOBIUS_AGENT_MODEL",
  "MOBIUS_AGENT_EFFORT",
  "MOBIUS_DELEGATION_ID",
  APP_AGENT_TOOLS_ENV,
  APP_AGENT_APP_TOOLS_ENV,
  # The screenshot tool captures at the owner's viewport in this chat's
  # browser session. agent-browser relaunches that session's browser on a
  # blank page when a command's launch identity differs, so the capture must
  # carry the turn's exact profile, flags, config and executable.
  "VIEWPORT_WIDTH",
  "VIEWPORT_HEIGHT",
  "VIEWPORT_PIXEL_RATIO",
  "AGENT_BROWSER_SESSION",
  "AGENT_BROWSER_PROFILE",
  "AGENT_BROWSER_ARGS",
  "AGENT_BROWSER_CONFIG",
  "AGENT_BROWSER_EXECUTABLE_PATH",
  "MOBIUS_SCREENSHOT_REAL_BROWSER",
)


def _control_script() -> str:
  return str(
    Path(__file__).resolve().parents[1] / "scripts" / "mobius_control_mcp.py"
  )


def expected_control_tool_names(
  *, top_level: bool, coordination_enabled: bool = True,
  app_agent_tools: tuple[str, ...] | None = None,
) -> tuple[str, ...]:
  """Tools available at this authority level."""
  if app_agent_tools is not None:
    names = app_agent_tools
  elif not top_level:
    names = DELEGATED_CONTROL_TOOL_NAMES
  elif coordination_enabled:
    names = CONTROL_TOOL_NAMES
  else:
    names = OWNER_CONTROL_TOOL_NAMES
  return names


def claude_control_servers(*, enabled: bool) -> dict[str, dict[str, Any]]:
  """Return Claude's stdio configuration for ordinary owner turns."""
  if not enabled:
    return {}
  return {
    CONTROL_SERVER_NAME: {
      "type": "stdio",
      "command": sys.executable,
      "args": [_control_script()],
      # Milliseconds; the same wall-clock limit Codex gets as tool_timeout_sec.
      "timeout": CONTROL_TOOL_TIMEOUT_SECONDS * 1000,
    },
  }


def codex_turn_mcp_config(
  connector_plan: Any | None,
  *,
  control_enabled: bool,
  top_level: bool = True,
  coordination_enabled: bool = True,
  app_tool_names: tuple[str, ...] = (),
  app_agent_tools: tuple[str, ...] | None = None,
) -> dict[str, Any] | None:
  """Merge local control tools with one detached Codex connector snapshot.

  ``app_tool_names`` are the install-reviewed tools live apps serve through the
  same control server (app/app_tools.py); they are approved by exact name like
  the platform's own primitives. The app still receives ``actor.access`` for
  the published service contract; new helpers use the trusted mode.
  """
  servers: dict[str, Any] = {}
  if connector_plan is not None and connector_plan.codex_config:
    configured = connector_plan.codex_config.get("mcp_servers")
    if isinstance(configured, dict):
      servers.update(configured)
  if control_enabled:
    tool_names = expected_control_tool_names(
      top_level=top_level,
      coordination_enabled=coordination_enabled,
      app_agent_tools=app_agent_tools,
    )
    servers[CONTROL_SERVER_NAME] = {
      "command": sys.executable,
      "args": [_control_script()],
      # Delegated Codex turns deliberately use ApprovalMode.deny_all so a
      # child can never escape its sandbox.  Codex applies that same policy to
      # MCP calls unless the server config explicitly pre-approves them.  The
      # control server is a platform-owned, run-bound capability whose own
      # routes enforce exact chat/run authority, so approve only today's
      # named primitives rather than setting a blanket server default that
      # would silently bless a future tool.
      "tools": {
        name: {"approval_mode": "approve"}
        for name in (*tool_names, *app_tool_names)
      },
      # Codex intentionally starts stdio MCP children with a minimal
      # environment. Forward only the run-bound names this trusted local
      # control needs; unlike an `env` mapping, `env_vars` keeps their values
      # out of thread configuration and process arguments.
      "env_vars": list(CONTROL_ENV_VARS),
      "startup_timeout_sec": 30,
      # Codex otherwise starts a turn without waiting for this server, and a
      # code-mode `exec` run before it answers tools/list finds no Möbius
      # controls (`tools.mcp__mobius_control__* is not a function`). That
      # window is widest on the runs a restart resumes together. Required
      # makes thread start wait for the listing, and fail with Codex's
      # "required MCP servers failed to initialize" rather than silently
      # running without controls when it never comes.
      "required": True,
      # Codex otherwise abandons any MCP call after 60 seconds; installed-app
      # tools may legitimately run for minutes (app_tools.TOOL_TIMEOUT_SECONDS).
      "tool_timeout_sec": CONTROL_TOOL_TIMEOUT_SECONDS,
    }
  return {"mcp_servers": servers} if servers else None
