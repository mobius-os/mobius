"""The sign-in behind a permission card (``connector_confirmations``).

A permission an agent needs is asked as an owner-only question card in its
chat. The owner's Allow on that card opens the provider's sign-in for the
permission: the shell asks this route for its URL from the same click. Only
direct owner input may, so an agent can never grant itself a permission.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException

from app import connector_confirmations as confirmations
from app import models
from app.deps import get_current_owner_for_owner_input, reject_cross_site

router = APIRouter(
  prefix="/api/connector-confirmations",
  tags=["connector-confirmations"],
  dependencies=[Depends(reject_cross_site)],
)


@router.post("/sign-in/{sign_in_id}")
async def start_permission_sign_in(
  sign_in_id: str,
  _owner: models.Owner = Depends(get_current_owner_for_owner_input),
):
  authorize_url = await confirmations.start_sign_in(sign_in_id)
  if authorize_url is None:
    raise HTTPException(status_code=404, detail="This permission request has ended.")
  return {"authorize_url": authorize_url}


@router.post("/sign-in/{sign_in_id}/closed")
async def permission_sign_in_closed(
  sign_in_id: str,
  _owner: models.Owner = Depends(get_current_owner_for_owner_input),
):
  """The owner closed the sign-in window: the waiting call stops waiting."""
  return {"ok": confirmations.close_sign_in(sign_in_id)}
