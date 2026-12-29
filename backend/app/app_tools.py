"""Agent tools contributed by installed apps.

An app declares tools in its manifest (`tools`: name, description,
input_schema). Install review freezes them in the accepted capability contract
(`agent.tools`), and that contract, never editable source, is what agent runs
see. Each change to what agents see of them is recorded as the app's next
tool revision (app_tool_revisions.py). The Möbius control server lists those tools beside its own (a shared
Claude host discovers a metadata-only snapshot taken at host startup, before
any child identity is available). Every call checks the live catalogue with
its exact run identity and is forwarded here; the platform then calls the
app's own reviewed service at ``POST /tools/<name>``. There is no second way to run app code.

Every call carries the exact moment it happened: the chat, the physical run,
the provider, and the provider's own id for the model's tool call. A later
reviewer can fork the provider session at that call
(``scripts/fork_chat.py --after-call``) and ask the agent about that moment.
Its ``actor`` is the calling run's, so an app can tell a helper, and refuse
writes for a read-only one. A service that may run provider CLIs also gets
``limited_providers``: the providers whose recent runs hit a usage or rate
limit, so it can skip them instead of failing a call first.
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
from typing import Any

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app import app_approvals, app_consent, app_services, models, provider_availability
# Importing it registers the record of every change to an app's tool surface.
from app import app_tool_revisions  # noqa: F401
from app.app_capabilities import agent_tools_from_contract
from app.deps import Principal
from app.general_memory import provided_by


log = logging.getLogger(__name__)

# Long enough for a tool that runs its own model work (a Memory search). The
# control server and Codex's per-server `tool_timeout_sec` wait slightly
# longer (platform_tools.CONTROL_TOOL_TIMEOUT_SECONDS), so the app's own
# timeout error is what reaches the agent.
TOOL_TIMEOUT_SECONDS = 600
# The key under which each provider sends its own id for the model's tool call
# in the MCP request's `_meta`. Claude: the `tool_use` id. Codex: the id of the
# model's tool-call response item. fork_session.py forks at these ids.
PROVIDER_CALL_ID_KEYS = {
  "claude": "claudecode/toolUseId",
  "codex": "itemId",
}


@dataclass(frozen=True)
class AppTool:
  app_id: int
  # Agent-facing name: `<app slug>_<tool name>`, unique across live apps.
  exposed_name: str
  name: str
  description: str
  input_schema: dict[str, Any]
  # A tool the app's prompt fragment tells every agent to use is loaded up front
  # like the platform's own controls; other app tools stay deferrable.
  always_load: bool = False
  # Owner-declared routine bookkeeping: the chat folds a successful call into
  # the surrounding activity (agent_activity.is_routine_tool).
  routine: bool = False
  # The app may answer a call by asking for the owner's approval first
  # (app_approvals); each approved call then carries the platform's proof of it.
  owner_approval: bool = False
  # The serving app's slug: with ``name``, the tool's identity.
  app_slug: str = ""
  # Served by the app that owns the owner's general memory, which a project
  # can go without (general_memory).
  general_memory: bool = False

  def listing(self) -> dict[str, Any]:
    listing = {
      "name": self.exposed_name,
      "description": self.description,
      "inputSchema": self.input_schema,
    }
    if self.always_load:
      listing["_meta"] = {"anthropic/alwaysLoad": True}
    return listing


def exposed_tool_name(slug: str, name: str) -> str:
  """The agent-facing name of one app's tool: `<app slug>_<tool name>`."""
  return f"{slug.replace('-', '_')}_{name}"


def live_app_tools(db: Session) -> list[AppTool]:
  """Reviewed tools of every live app with an accepted service, oldest first."""
  rows = (
    db.query(models.App)
    .filter(
      models.App.deleted_at.is_(None),
      models.App.capability_contract.isnot(None),
    )
    .order_by(models.App.id.asc())
    .all()
  )
  tools: list[AppTool] = []
  seen: set[str] = set()
  for app in rows:
    contract = app.capability_contract
    if not isinstance(contract, dict) or not isinstance(contract.get("service"), dict):
      continue
    if app_consent.dormant(app):
      continue
    for declaration in agent_tools_from_contract(contract):
      exposed = exposed_tool_name(app.slug, declaration["name"])
      if exposed in seen:
        # Two apps whose slugs differ only by `-`/`_`. The older install keeps
        # the name; the newer one's tool is unavailable until renamed.
        log.warning("duplicate app tool name %s from app id=%s", exposed, app.id)
        continue
      seen.add(exposed)
      tools.append(AppTool(
        app_id=app.id,
        exposed_name=exposed,
        name=declaration["name"],
        description=declaration["description"],
        input_schema=declaration["input_schema"],
        always_load=declaration.get("always_load") is True,
        routine=declaration.get("routine") is True,
        owner_approval=declaration.get("owner_approval") is True,
        app_slug=app.slug,
        general_memory=provided_by(contract),
      ))
  return tools


def call_moment(
  db: Session, *, chat_id: str, run_id: str, meta: Any,
) -> dict[str, Any]:
  """The exact point in one provider session at which a tool was called."""
  run = db.get(models.ChatRun, run_id)
  provider = run.provider if run is not None and run.chat_id == chat_id else None
  key = PROVIDER_CALL_ID_KEYS.get(provider or "")
  call_id = meta.get(key) if key and isinstance(meta, dict) else None
  return {
    "chat_id": chat_id,
    "run_id": run_id,
    "provider": provider,
    # None when the provider did not identify the call; the moment is then
    # still a faithful record, just not a fork point.
    "call_id": call_id if isinstance(call_id, str) and call_id else None,
  }


async def call_app_tool(
  db: Session,
  principal: Principal,
  *,
  exposed_name: str,
  arguments: dict[str, Any],
  moment: dict[str, Any],
  actor: dict[str, Any],
) -> tuple[Any, bool]:
  """Call one live app tool through its service; return (result, is_error).

  ``actor`` is the calling run as every service request states it
  (app_services.request_actor): an active helper is ``delegated`` and uses
  one trusted mode. A retired delegated identity reports ``access: "read"``
  defensively; this is not a selectable read-only helper boundary.

  A tool with ``owner_approval`` that the owner was already asked about for
  this exact call is not run again until they answer; their tick is then used
  once and reaches the service as ``approval``.
  """
  tool = next(
    (item for item in live_app_tools(db) if item.exposed_name == exposed_name),
    None,
  )
  if tool is None:
    raise HTTPException(404, "App tool not found.")
  app = db.get(models.App, tool.app_id)
  request = {"arguments": arguments, "call": moment}
  if tool.owner_approval:
    asked = app_approvals.waiting(db, principal.chat_id, app, tool.name, exposed_name, arguments)
    if asked is not None:
      return asked, False
    asked_version = (app.runtime_revision, app.token_nonce)
    approval = app_approvals.spend(db, principal.chat_id, app, tool.name, arguments)
    if approval is not None:
      request["approval"] = approval
      # The commit that used the tick expired what the call below still reads,
      # and an update may have landed since: that version was not approved.
      db.refresh(app)
      db.refresh(principal.owner)
      if (app.runtime_revision, app.token_nonce) != asked_version:
        return f"{app.name} was updated during this call, so nothing was done. Call the tool again.", True
  if app_services.runs_provider_clis(app.capability_contract.get("service") or {}):
    request["limited_providers"] = provider_availability.limited_providers(db)
  db.close()  # A tool can run for minutes; it needs no connection of ours.
  status, body, _headers, media_type = await app_services.invoke_service(
    app,
    principal.owner,
    {
      "schema": 1,
      "method": "POST",
      "path": f"/tools/{tool.name}",
      "query": {},
      "headers": {},
      "body": request,
      "public": False,
      "actor": actor,
    },
    timeout_seconds=TOOL_TIMEOUT_SECONDS,
    lane="tools",
  )
  if media_type is not None:
    return "App tool returned binary data.", True
  if status >= 400:
    detail = body.get("detail") if isinstance(body, dict) else body
    return detail or "App tool failed.", True
  if tool.owner_approval and isinstance(body, dict) and set(body) == {"needs_approval"}:
    try:
      return app_approvals.ask(
        db, principal, app, tool.name, exposed_name, arguments, body["needs_approval"]), False
    except app_approvals.ApprovalError as exc:
      return str(exc), True
  return body, False
