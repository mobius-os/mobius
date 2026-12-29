"""Run-bound listing and calls for tools contributed by installed apps."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app import app_services, app_tools, general_memory, models
from app.database import get_db
from app.deps import Principal, get_agent_run_principal, reject_cross_site


router = APIRouter(prefix="/api/agent/app-tools", tags=["app-tools"])


class AppToolCall(BaseModel):
  model_config = ConfigDict(extra="forbid")

  name: str = Field(min_length=1, max_length=128)
  arguments: dict[str, Any] = Field(default_factory=dict)
  # The MCP request's `_meta`, verbatim. Only the provider's own call id is
  # read from it (see app_tools.PROVIDER_CALL_ID_KEYS).
  meta: dict[str, Any] = Field(default_factory=dict)


def _offered(principal: Principal, tools: list[app_tools.AppTool]) -> list[app_tools.AppTool]:
  """Every live tool for an ordinary run; for a confined app agent, only the
  other apps' tools its app declared (agent_roles.AgentKey.app_tools)."""
  if principal.app_agent is None:
    return tools
  declared = principal.app_agent.app_tools
  return [tool for tool in tools if (tool.app_slug, tool.name) in declared]


@router.get("/")
def list_app_tools(
  principal: Principal = Depends(get_agent_run_principal),
  db: Session = Depends(get_db),
) -> dict[str, Any]:
  return {"tools": [tool.listing() for tool in _offered(principal, app_tools.live_app_tools(db))]}


@router.post("/call", dependencies=[Depends(reject_cross_site)])
async def call_app_tool(
  body: AppToolCall,
  principal: Principal = Depends(get_agent_run_principal),
  db: Session = Depends(get_db),
) -> dict[str, Any]:
  live = app_tools.live_app_tools(db)
  if principal.app_agent is not None and body.name not in {
    tool.exposed_name for tool in _offered(principal, live)
  }:
    raise HTTPException(status_code=403, detail="That tool is not one of this app's agent tools.")
  if (
    any(tool.general_memory for tool in live if tool.exposed_name == body.name)
    and general_memory.withheld_project(db, db.get(models.Chat, principal.chat_id)) is not None
  ):
    return {"result": general_memory.REFUSAL, "is_error": True}
  moment = app_tools.call_moment(
    db, chat_id=principal.chat_id, run_id=principal.run_id, meta=body.meta,
  )
  result, is_error = await app_tools.call_app_tool(
    db,
    principal.owner,
    exposed_name=body.name,
    arguments=body.arguments,
    moment=moment,
    actor=app_services.request_actor(db, principal),
  )
  return {"result": result, "is_error": is_error}
