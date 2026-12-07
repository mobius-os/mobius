"""Owner routes for seeing what uses memory, by chat, and stopping one chat's share.

Reading is open to the owner and their top-level agent, like other
installation telemetry. Stopping ends another chat's work, so only the
owner's own input may do it: never an agent, helper, app or guest.
"""

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app import models
from app.database import get_db
from app.deps import (
  get_current_owner_for_lifecycle_control,
  get_current_owner_for_owner_input,
  reject_cross_site,
)
from app.memory_consumers import memory_consumers, stop_chat_processes

router = APIRouter(prefix="/api/memory", tags=["memory"])


@router.get("/consumers")
def list_memory_consumers(
  db: Session = Depends(get_db),
  _owner: models.Owner = Depends(get_current_owner_for_lifecycle_control),
):
  """Memory per chat, largest first, plus the Möbius bucket and totals."""
  return memory_consumers(db)


@router.post(
  "/consumers/{chat_id}/stop",
  dependencies=[Depends(reject_cross_site)],
)
async def stop_memory_consumer(
  chat_id: str,
  db: Session = Depends(get_db),
  _owner: models.Owner = Depends(get_current_owner_for_owner_input),
):
  """Stop one chat's turn and processes; the chat and transcript stay.

  Only a chat can be stopped. Möbius and its services have no chat id, so
  this route cannot reach them. A deleted chat keeps its row, so its leftover
  processes can still be stopped; an id with no chat row is a 404 before any
  process is scanned.
  """
  if db.query(models.Chat.id).filter(models.Chat.id == chat_id).first() is None:
    raise HTTPException(status_code=404, detail="No such chat.")
  return await stop_chat_processes(chat_id, db)
