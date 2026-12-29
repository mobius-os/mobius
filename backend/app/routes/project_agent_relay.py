"""A guest's own Möbius registering as the model relay for their runs.

When a guest accepts an invitation to a project that stays here, their own
Möbius generates a secret and registers here: where it relays model
requests, and the secret this Möbius presents to ask it for a per-run ticket
(``agent_relay``). The host's Agent Gateway then forwards a guest run's model
requests there instead of adding the owner's login, so the guest's own
subscription pays for their agent.
"""

from __future__ import annotations

from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from app import models
from app.database import get_db
from app.deps import ProjectPrincipal, get_project_principal, reject_cross_site
from app.net_utils import validate_url_safe
from app.routes.project_handle_invites import _seal
from app.routes.projects import member_host

router = APIRouter(prefix="/api/projects", tags=["project-agent-relay"])


class RelayRegistration(BaseModel):
  model_config = ConfigDict(extra="forbid")
  url: str = Field(min_length=1, max_length=512)
  secret: str = Field(min_length=20, max_length=512)


def _relay_url(value: str) -> str:
  """The guest's relay base URL: a public https address, no credentials."""
  url = value.strip().rstrip("/")
  parts = urlsplit(url)
  if (
    parts.scheme != "https" or not parts.hostname
    or parts.username or parts.password or parts.query or parts.fragment
  ):
    raise HTTPException(422, "That relay address is not usable.")
  return url


@router.post("/{project_id}/agent-relay", dependencies=[Depends(reject_cross_site)])
def register_agent_relay(
  project_id: str,
  body: RelayRegistration,
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  """A guest's Möbius registers as the relay for their runs in this project.
  A plain def: the address check resolves DNS and the save commits, both in
  a worker thread rather than on the event loop.

  Which Möbius is theirs is the member's own word. An invitation that takes
  over their place was delivered to the one they named before (``/send``), so naming
  another cuts that tie: it starts a new place instead."""
  if principal.is_owner or not principal.member_id:
    raise HTTPException(403, "Only a project guest registers a relay.")
  member = db.get(models.ProjectMember, principal.member_id)
  if (
    member is None or member.revoked_at is not None
    or str(member.project_id) != project_id
  ):
    raise HTTPException(401, "Project access has been revoked.")
  url = _relay_url(body.url)
  # This Möbius will send a guest's model requests to that address, so it must
  # be a public one: checked the same way every federation call is.
  try:
    validate_url_safe(url)
  except HTTPException as exc:
    raise HTTPException(422, "That relay address is not usable.") from exc
  # The address check can take a while: compare with what is there now.
  db.commit()
  db.execute(text("BEGIN IMMEDIATE"))
  db.refresh(member)
  if member.revoked_at is not None:
    raise HTTPException(401, "Project access has been revoked.")
  before = member_host(member)
  member.relay_url = url
  member.relay_secret_sealed = _seal(body.secret)
  if member_host(member) != before:
    db.query(models.ProjectInvite).filter(
      models.ProjectInvite.accepted_member_id == member.id,
      models.ProjectInvite.kind == "handle", models.ProjectInvite.consumed_at.is_(None),
    ).update({models.ProjectInvite.accepted_member_id: None}, synchronize_session=False)
  db.commit()
  return {"ok": True}
