"""Agents save facts for their project's memory; people have them filed.

Saving is the ``remember_for_project`` tool's. Filing them into the project's
notes happens every night by itself (``project_filing``); its Memory page can
also ask for it now, or take a waiting fact back.
"""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app import models, project_agent_access, project_facts, project_filing, project_knowledge
from app.config import get_settings
from app.database import get_db
from app.deps import (
  Principal, ProjectPrincipal, get_agent_run_principal, get_project_principal, reject_cross_site,
)
from app.routes.projects import _live_project, _project_for, _project_root

router = APIRouter(tags=["project-facts"])


class SavedFact(BaseModel):
  model_config = ConfigDict(extra="forbid")

  fact: str = Field(min_length=1, max_length=20_000)


@router.post("/api/agent/project-facts", dependencies=[Depends(reject_cross_site)])
def save_fact(
  body: SavedFact,
  principal: Principal = Depends(get_agent_run_principal),
  db: Session = Depends(get_db),
):
  """Save one fact for the project of the calling agent's own chat."""
  chat = db.get(models.Chat, principal.chat_id)
  if chat is None or chat.project_id is None:
    raise HTTPException(409, "This chat is not in a project, so there is no project memory to save to.")
  project = _live_project(db, chat.project_id)
  role = project_agent_access.role_for(db, project)
  if role is not None and role.spec.data != "write":
    raise HTTPException(403, "Agents can only read this project, its memory too.")
  knowledge = project_knowledge.read(Path(get_settings().data_dir), project, _project_root(project))
  if knowledge.review_pending:
    raise HTTPException(
      409, "This project's memory is off until its owner turns it on in Settings > Instructions.",
    )
  try:
    saved = project_facts.save(db, project.id, chat.id, body.fact)
  except project_facts.CannotSave as exc:
    raise HTTPException(409, str(exc)) from exc
  return {"saved": saved, "changed": saved != body.fact.strip()}


@router.post(
  "/api/projects/{project_id}/knowledge/notes/file-facts", status_code=202,
  dependencies=[Depends(reject_cross_site)],
)
async def file_facts(
  project_id: str,
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  """Start filing the waiting facts now instead of tonight. It runs on the
  owner's background model, so only they may start it."""
  project = _project_for(db, project_id, principal, "viewer")
  if not principal.is_owner:
    raise HTTPException(403, "Only the project's owner can file its new facts early.")
  project_filing.start(project.id)
  return {"filing": True}


@router.delete(
  "/api/projects/{project_id}/knowledge/notes/waiting/{fact_id}", status_code=204,
  dependencies=[Depends(reject_cross_site)],
)
async def remove_fact(
  project_id: str,
  fact_id: int,
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  """Take back a fact before it becomes a note, for whoever may edit the
  notes. Asynchronous, so no filing starts between the check and the change."""
  project = _project_for(db, project_id, principal, "editor")
  if project_filing.running(project.id):
    raise HTTPException(409, "Facts are being turned into notes right now. Remove it from the notes in a moment.")
  if not project_facts.remove(db, project.id, fact_id):
    raise HTTPException(404, "This fact is not waiting any more. Look for it in the notes.")
