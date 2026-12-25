"""A member's own access to a project: keeping it fresh, and leaving.

Someone invited by @handle opens the project from their own Möbius: it
stays here, and their Möbius reaches it through the ordinary member routes
with the project-only token it received when the invitation was accepted
(``project_handle_invites``). Someone who joined by link keeps the same kind
of token in their browser (``ProjectShare.jsx``). That token lasts 30 days,
so either one exchanges it for a fresh one while they keep coming back
(``remote_project_access`` on a member's Möbius). Every request, renewal
included, checks the membership, so removing the person, or their leaving,
still ends access at once.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy.orm import Session

from app import auth, models
from app.database import get_db
from app.deps import ProjectPrincipal, get_project_principal, reject_cross_site
from app.routes.projects import _project_for, end_project_membership, notify_member_change

router = APIRouter(prefix="/api/projects", tags=["project-member-access"])

# Advertised in an invitation's /check answer: the invitee's Möbius opens
# the project from here, with nothing copied, and renews its access here.
FEATURE = "remote_project"


def project_member(db: Session, project_id: str, principal: ProjectPrincipal, minimum_role: str) -> models.ProjectMember:
  """The member this session belongs to; the owner has no membership."""
  _project_for(db, project_id, principal, minimum_role)
  member = db.get(models.ProjectMember, principal.member_id) if principal.member_id else None
  if member is None:
    raise HTTPException(403, "Only a project member can do this.")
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
  return fresh_token(principal, project_member(db, project_id, principal, "viewer"), response)


@router.post(
  "/{project_id}/member-access/leave", status_code=204,
  dependencies=[Depends(reject_cross_site)],
)
def leave_project(
  project_id: str,
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  """The member leaves: their membership ends here exactly as if the owner
  removed them, on every device they used. That holds while the project is
  deleted too, so recovering it does not bring them back."""
  member = db.get(models.ProjectMember, principal.member_id) if principal.member_id else None
  if member is None:
    raise HTTPException(403, "Only a project member can do this.")
  # The session names one project (``get_project_principal`` checked the
  # membership is live there); another stays as unknown as it is elsewhere.
  if principal.project_id != project_id:
    raise HTTPException(404, "Project not found.")
  if not end_project_membership(db, project_id, member, left_at_epoch=principal.member_epoch):
    return Response(status_code=204)  # ended already, by whoever says so
  project = db.get(models.Project, project_id)
  owner = db.query(models.Owner).first()
  if project is not None and owner is not None:
    notify_member_change(db, owner, project, member, change="left")
  return Response(status_code=204)
