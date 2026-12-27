"""The small note someone gets when the newer of two clashing edits replaced theirs.

Only the person whose edit was replaced sees it (``edit_clashes``): "Bring
mine back" lands their version again, "OK" closes the note.
"""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict
from sqlalchemy.orm import Session

from app import edit_clashes
from app.database import get_db
from app.deps import ProjectPrincipal, get_project_principal, reject_cross_site
from app.routes.projects import (
  _presence_actor, _project_for, _project_root, _publish_change_rows, _storage_refusals,
)

router = APIRouter(prefix="/api/projects", tags=["project-clashes"])


class NoteAnswer(BaseModel):
  model_config = ConfigDict(extra="forbid")

  action: Literal["restore", "dismiss"]


@router.get("/{project_id}/clashes")
def list_replaced_notes(
  project_id: str,
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  """The caller's own notes about edits of theirs that were replaced."""
  project = _project_for(db, project_id, principal, "editor")
  rows = edit_clashes.open_notes(db, project.id, _presence_actor(principal))
  return {"notes": [edit_clashes.note_view(db, row) for row in rows]}


@router.post("/{project_id}/clashes/{clash_id}", dependencies=[Depends(reject_cross_site)])
async def answer_replaced_note(
  project_id: str,
  clash_id: str,
  body: NoteAnswer,
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  """Bring the replaced edit back, or close the note."""
  project = _project_for(db, project_id, principal, "editor")
  actor = _presence_actor(principal)
  try:
    if body.action == "dismiss":
      edit_clashes.dismiss(db, project.id, clash_id, actor)
    else:
      with _storage_refusals():
        changes = await edit_clashes.bring_back(
          str(project.id), _project_root(project), clash_id, actor,
          principal.display_name or principal.owner.username or "Collaborator",
        )
      _publish_change_rows(db, project.id, changes)
  except edit_clashes.NoteGone as exc:
    raise HTTPException(409, str(exc)) from exc
  return {"ok": True}
