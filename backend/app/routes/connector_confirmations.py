"""The sign-in behind a permission card (``connector_confirmations``).

A permission an agent needs is asked as an owner-only question card in its
chat. The owner's Allow on that card opens the provider's sign-in for the
permission: the shell asks this route for its URL from the same click. Only
direct owner input may, so an agent can never grant itself a permission.

The owner's automatic approval rules (``connection_auto_approvals``) live here
too: anyone allowed to manage connections may read them, and only direct owner
input may change one, so an agent can never approve its own held action.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app import connection_auto_approvals as auto_approvals
from app import connector_confirmations as confirmations
from app import models
from app.database import get_db
from app.deps import (
  get_current_owner_for_owner_input,
  get_owner_or_app_with_connections_manage,
  reject_cross_site,
)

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


class RuleRef(BaseModel):
  service: str = Field(min_length=1, max_length=128)
  tool: str = Field(min_length=1, max_length=128)


class RulesBody(BaseModel):
  app_id: int
  rules: list[RuleRef] = Field(min_length=1, max_length=64)
  enabled: bool


@router.get("/rules")
async def list_auto_approval_rules(
  _owner: models.Owner = Depends(get_owner_or_app_with_connections_manage),
  db: Session = Depends(get_db),
):
  """Each app whose chats may use a service that holds actions, with its rules."""
  return auto_approvals.overview(db)


@router.put("/rules")
async def set_auto_approval_rules(
  body: RulesBody,
  _owner: models.Owner = Depends(get_current_owner_for_owner_input),
  db: Session = Depends(get_db),
):
  """Turn one app's listed rules on or off together. Direct owner input only."""
  app = db.get(models.App, body.app_id)
  if app is None or app.deleted_at is not None:
    raise HTTPException(status_code=404, detail="That app is not installed.")
  try:
    auto_approvals.set_rules(db, app, [(r.service, r.tool) for r in body.rules], body.enabled)
  except ValueError as exc:
    raise HTTPException(status_code=400, detail=str(exc)) from exc
  return auto_approvals.overview(db)
