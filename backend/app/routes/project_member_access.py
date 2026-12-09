"""Access for a member who works on this project from their own Möbius.

Someone invited by @handle opens the project from their own Möbius: it
stays here, and their Möbius reaches it through the ordinary member routes
with the project-only token it received when the invitation was accepted
(``project_handle_invites``). That token lasts 30 days, so their Möbius
exchanges it for a fresh one before it runs out (``remote_project_access``
there). Every request, renewal included, checks the membership, so removing
the person still ends access at once.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy.orm import Session

from app import auth, models
from app.database import get_db
from app.deps import ProjectPrincipal, get_project_principal, reject_cross_site
from app.routes.projects import _project_for

router = APIRouter(prefix="/api/projects", tags=["project-member-access"])

# Advertised in an invitation's /check answer: the invitee's Möbius opens
# the project from here, with nothing copied, and renews its access here.
FEATURE = "remote_project"


def handle_member(db: Session, project_id: str, principal: ProjectPrincipal, minimum_role: str) -> models.ProjectMember:
  """The member reaching this project from their own Möbius: only someone
  who joined by @handle has one."""
  _project_for(db, project_id, principal, minimum_role)
  member = db.get(models.ProjectMember, principal.member_id) if principal.member_id else None
  if member is None or not member.handle:
    raise HTTPException(403, "Only a member working from their own Möbius can do this.")
  return member


def fresh_token(principal: ProjectPrincipal, member: models.ProjectMember, response: Response) -> dict[str, str]:
  """A new project-only token for the same membership. It carries the same
  membership epoch, so revoking the member still voids it."""
  token = auth.create_project_collaborator_token(
    owner_username=principal.owner.username,
    owner_epoch=principal.owner.token_epoch,
    project_id=str(member.project_id),
    member_id=str(member.id),
    member_epoch=int(member.token_epoch or 0),
  )
  response.headers["Cache-Control"] = "no-store"
  return {"access_token": token, "token_type": "bearer"}


@router.post("/{project_id}/member-access/renew", dependencies=[Depends(reject_cross_site)])
def renew_member_access(
  project_id: str,
  response: Response,
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  """Exchange a valid project token for a fresh one, whatever the member's
  role. Reaching here already proved the token unexpired and the membership
  live (``get_project_principal``)."""
  return fresh_token(principal, handle_member(db, project_id, principal, "viewer"), response)
