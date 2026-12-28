"""A shared project's agent asking Möbius for what its room cannot do itself.

The agent works in its own copy of the project inside the project's room
(``project_agent_access``). Its key reaches these routes only for its own
chat (``project_agent_access.room_routes``):

- ``GET /{chat}/notes``: from Codex's tool hook, publish what the tool
  changed and take in others' changes (``agent_workspaces.step_note``).
  Claude's hook does the same in-process. ``until`` is when that hook stops
  holding the agent's next command back (``time.monotonic``): the step
  changes nothing in the copy after it, however late it runs.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException

from app.deps import get_agent_principal

router = APIRouter(prefix="/api/project-agent", tags=["project-agent"])


@router.get("/{chat_id}/notes")
async def agent_project_note(chat_id: str, until: float, principal=Depends(get_agent_principal)) -> dict:
  """A note on what changed, or nothing when the chat works in no copy."""
  from app import agent_workspaces
  if principal.chat_id != chat_id:
    raise HTTPException(403, "This note belongs to another chat.")
  if agent_workspaces.active(chat_id) is None:
    return {"note": None}
  return {"note": await agent_workspaces.step_note(chat_id, until=until)}
