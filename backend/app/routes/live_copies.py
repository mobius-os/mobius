"""This Möbius's live copies of projects shared with its owner by @handle.

A live copy is an ordinary local project kept in step with the shared one by
``live_copy_sync``. These routes add what its workspace shows on top of the
ordinary project screen: the sync state, and a way to sync now.
"""

from __future__ import annotations

from datetime import UTC
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app import live_copy_sync, models
from app.database import get_db
from app.deps import get_current_owner, reject_cross_site

router = APIRouter(prefix="/api/live-copies", tags=["live-copies"])

def _iso(value) -> str | None:
  return value.replace(tzinfo=UTC).isoformat() if value is not None else None


def _link(db: Session, project_id: str) -> models.ProjectLiveCopy:
  link = db.get(models.ProjectLiveCopy, project_id)
  project = db.get(models.Project, project_id)
  if link is None or project is None or project.deleted_at is not None:
    raise HTTPException(404, "This project is not a live copy.")
  return link


def status_view(link: models.ProjectLiveCopy) -> dict[str, Any]:
  return {
    "project_id": link.project_id,
    "from_handle": link.from_handle,
    "state": link.state,
    "detail": link.detail,
    "last_synced_at": _iso(link.last_synced_at),
  }


@router.get("/{project_id}")
def live_copy_status(
  project_id: str,
  _: models.Owner = Depends(get_current_owner),
  db: Session = Depends(get_db),
):
  return status_view(_link(db, project_id))


@router.post("/{project_id}/sync", status_code=202, dependencies=[Depends(reject_cross_site)])
async def sync_live_copy_now(
  project_id: str,
  _: models.Owner = Depends(get_current_owner),
  db: Session = Depends(get_db),
):
  link = _link(db, project_id)
  # On the event loop: nudge sets the sync loop's asyncio events.
  live_copy_sync.nudge(project_id)
  return status_view(link)
