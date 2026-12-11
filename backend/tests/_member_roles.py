"""Members are one kind now (routes/projects MEMBER_ROLE); tests that check
how a narrower legacy role is still enforced set it on the member directly."""

from __future__ import annotations


def set_member_role(member_id: str, role: str) -> None:
  if role == "maintainer":
    return
  from app import models
  from app.database import SessionLocal
  with SessionLocal() as db:
    db.get(models.ProjectMember, member_id).role = role
    db.commit()


def set_handle_member_role(project_id: str, handle: str, role: str) -> None:
  if role == "maintainer":
    return
  from app import models
  from app.database import SessionLocal
  with SessionLocal() as db:
    member = db.query(models.ProjectMember).filter_by(
      project_id=project_id, handle=handle.lstrip("@"), revoked_at=None,
    ).order_by(models.ProjectMember.joined_at.desc()).first()
    member.role = role
    db.commit()
