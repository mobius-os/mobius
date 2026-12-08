"""Pinned project builds that people can use together without source access."""

from __future__ import annotations

import errno
import hashlib
import mimetypes
import os
import secrets
import shutil
import stat
import uuid
from datetime import timedelta
from pathlib import Path, PurePosixPath

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import auth, models, project_builders
from app.config import get_settings
from app.database import get_db
from app.deps import (
  SharedAppPrincipal, get_current_owner, get_shared_app_principal, reject_cross_site,
  require_installation_owner_control,
)
from app.path_utils import validate_path_within_base
from app.project_retention import PROJECT_LIFECYCLE_LOCK, creation_staging_root, place_and_commit_new_root
from app.shared_app_retention import owned_snapshot_root
from app import shared_app_state
from app.timeutil import SOFT_DELETE_TTL, now_naive_utc


router = APIRouter(prefix="/api/shared-apps", tags=["shared-apps"])
_INVITE_TTL = timedelta(days=7)
_ROLES = {"viewer": 0, "editor": 1, "owner": 2}
_SNAPSHOT_MAX = 100 * 1024 * 1024


class SharedAppCreate(BaseModel):
  model_config = ConfigDict(extra="forbid")
  project_id: str = Field(min_length=1, max_length=64)
  artifact_id: str = Field(min_length=1, max_length=64)
  name: str | None = Field(default=None, max_length=256)


class SharedAppInviteCreate(BaseModel):
  model_config = ConfigDict(extra="forbid")
  invitee_name: str | None = Field(default=None, max_length=128)
  role: str = "editor"

  @field_validator("role")
  @classmethod
  def validate_role(cls, value: str) -> str:
    if value not in {"viewer", "editor"}:
      raise ValueError("role must be viewer or editor")
    return value


class SharedAppInviteRedeem(BaseModel):
  model_config = ConfigDict(extra="forbid")
  invite: str = Field(min_length=20, max_length=256)
  display_name: str = Field(min_length=1, max_length=128)


class SharedStateWrite(BaseModel):
  model_config = ConfigDict(extra="forbid")
  expected_version: str | None = Field(default=None, max_length=128)
  value: object | None = None
  delete: bool = False


class SharedAppMemberUpdate(BaseModel):
  model_config = ConfigDict(extra="forbid")
  role: str

  @field_validator("role")
  @classmethod
  def validate_role(cls, value: str) -> str:
    if value not in {"viewer", "editor"}:
      raise ValueError("role must be viewer or editor")
    return value


def _require_membership_administration(principal: SharedAppPrincipal) -> None:
  # Existing shared-app owners keep their resource-confined member powers.
  # Browser guests and delegated helpers cannot create or revoke independent
  # access; this is the same gate project invites use, so the two cannot drift.
  require_installation_owner_control(principal)


def _invite_hash(secret: str) -> str:
  return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def _instance_for(
  db: Session, instance_id: str, principal: SharedAppPrincipal, role: str = "viewer",
) -> models.SharedAppInstance:
  if not principal.is_owner and principal.instance_id != instance_id:
    raise HTTPException(404, "Shared app not found.")
  if _ROLES.get(principal.role, -1) < _ROLES[role]:
    raise HTTPException(403, "This shared app role cannot do that.")
  row = db.query(models.SharedAppInstance).filter(models.SharedAppInstance.id == instance_id).first()
  if row is None or row.deleted_at is not None:
    raise HTTPException(404, "Shared app not found.")
  return row


def _built_artifact(project: models.Project, artifact_id: str) -> tuple[dict, Path, str]:
  """The artifact entry, its project root and its entry path inside ``output``.

  Nothing here reads ``output``: ``_copy_built_output`` copies it through
  held descriptors, so the paths are only parsed, never resolved.
  """
  artifact = next(
    (item for item in project_builders.read_artifacts(project) if item.get("id") == artifact_id),
    None,
  )
  if artifact is None:
    raise HTTPException(404, "Artifact not found.")
  output_rel = artifact.get("output_rel")
  if not isinstance(output_rel, str) or not output_rel:
    raise HTTPException(422, "Artifact output is invalid.")
  parts = PurePosixPath(output_rel.lstrip("/")).parts
  if (
    parts[:3] != ("artifacts", artifact_id, "output")
    or len(parts) < 4
    or any(part in ("", ".", "..") for part in parts[3:])
  ):
    raise HTTPException(422, "Artifact output is invalid.")
  project_root = (Path(get_settings().data_dir) / project.root_path).resolve()
  return artifact, project_root, PurePosixPath(*parts[3:]).as_posix()


_LINK_REFUSAL = "Shared builds cannot contain symbolic links."


def _copy_built_output(project_root: Path, artifact_id: str, entry_rel: str, dest: Path) -> None:
  """Copy ``artifacts/<id>/output`` into the new folder ``dest`` without following links.

  Every member's agent can rename anything in the project, so a path checked
  first and copied later could be a link by then. The walk holds each folder
  open, opens every name ``O_NOFOLLOW`` relative to it, and counts the size
  limit on the bytes it actually copies.
  """
  try:
    output_fd = project_builders.open_project_dir(project_root, "artifacts", artifact_id, "output")
  except OSError as exc:
    if exc.errno == errno.ELOOP:
      raise HTTPException(422, _LINK_REFUSAL) from exc
    raise HTTPException(409, "Build the artifact before sharing it.") from exc
  copied = 0

  def copy_dir(dir_fd: int, target: Path) -> None:
    nonlocal copied
    target.mkdir()
    for name in os.listdir(dir_fd):
      try:
        fd = os.open(
          name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dir_fd,
        )
      except OSError as exc:
        if exc.errno == errno.ELOOP:
          raise HTTPException(422, _LINK_REFUSAL) from exc
        raise
      try:
        mode = os.fstat(fd).st_mode
        if stat.S_ISDIR(mode):
          copy_dir(fd, target / name)
        elif stat.S_ISREG(mode):
          with open(target / name, "xb") as out:
            while chunk := os.read(fd, 1024 * 1024):
              copied += len(chunk)
              if copied > _SNAPSHOT_MAX:
                raise HTTPException(413, "This build is too large to share as an app.")
              out.write(chunk)
        else:
          raise HTTPException(422, "Shared builds can contain only files and folders.")
      finally:
        os.close(fd)

  try:
    copy_dir(output_fd, dest)
  finally:
    os.close(output_fd)
  entry = dest / entry_rel
  if entry.is_symlink() or not entry.is_file():
    raise HTTPException(409, "Build the artifact before sharing it.")


def _view(row: models.SharedAppInstance, principal: SharedAppPrincipal) -> dict:
  return {
    "id": row.id,
    "name": row.name,
    "project_id": row.project_id if principal.is_owner else None,
    "artifact_id": row.artifact_id if principal.is_owner else None,
    "entry_path": row.entry_path,
    "role": principal.role,
    "member_id": principal.member_id,
    "created_at": row.created_at,
    "updated_at": row.updated_at,
  }


def _snapshot_build_root(row: models.SharedAppInstance) -> Path:
  root = owned_snapshot_root(str(row.id), row.snapshot_path)
  if root is None:
    raise HTTPException(500, "Shared app storage is misconfigured.")
  build = root / "build"
  if root.is_symlink() or build.is_symlink():
    raise HTTPException(500, "Shared app storage is misconfigured.")
  return build


@router.post("", status_code=201, dependencies=[Depends(reject_cross_site)])
def create_shared_app(
  body: SharedAppCreate,
  response: Response,
  owner: models.Owner = Depends(get_current_owner),
  db: Session = Depends(get_db),
):
  with PROJECT_LIFECYCLE_LOCK:
    return _create_shared_app(body, response, owner, db)


def _create_shared_app(
  body: SharedAppCreate,
  response: Response,
  owner: models.Owner,
  db: Session,
):
  project = db.query(models.Project).filter(
    models.Project.id == body.project_id, models.Project.deleted_at.is_(None),
  ).first()
  if project is None:
    raise HTTPException(404, "Project not found.")
  existing = db.query(models.SharedAppInstance).filter(
    models.SharedAppInstance.project_id == project.id,
    models.SharedAppInstance.artifact_id == body.artifact_id,
    models.SharedAppInstance.deleted_at.is_(None),
  ).order_by(models.SharedAppInstance.updated_at.desc()).first()
  principal = SharedAppPrincipal(owner=owner, role="owner", display_name=owner.username)
  if existing is not None:
    response.status_code = 200
    return _view(existing, principal)
  artifact, project_root, entry_rel = _built_artifact(project, body.artifact_id)
  instance_id = str(uuid.uuid4())
  snapshot_rel = (Path("shared") / "app-instances" / instance_id / "build").as_posix()
  instance_root = (Path(get_settings().data_dir) / snapshot_rel).resolve().parent
  with creation_staging_root(instance_root) as staging:
    try:
      _copy_built_output(project_root, body.artifact_id, entry_rel, staging / "build")
      row = models.SharedAppInstance(
        id=instance_id,
        project_id=project.id,
        artifact_id=body.artifact_id,
        name=(body.name or artifact.get("name") or project.name)[:256],
        entry_path=entry_rel,
        snapshot_path=snapshot_rel,
      )
      db.add(row)
      place_and_commit_new_root(db, staging, instance_root)
    except Exception:
      db.rollback()
      raise
  return _view(row, principal)


@router.get("")
def list_shared_apps(
  owner: models.Owner = Depends(get_current_owner),
  db: Session = Depends(get_db),
):
  principal = SharedAppPrincipal(owner=owner, role="owner", display_name=owner.username)
  rows = db.query(models.SharedAppInstance).filter(
    models.SharedAppInstance.deleted_at.is_(None),
  ).order_by(models.SharedAppInstance.updated_at.desc()).all()
  return [_view(row, principal) for row in rows]


@router.post("/invites/redeem", dependencies=[Depends(reject_cross_site)])
def redeem_shared_app_invite(body: SharedAppInviteRedeem, db: Session = Depends(get_db)):
  with PROJECT_LIFECYCLE_LOCK:
    return _redeem_shared_app_invite(body, db)


def _redeem_shared_app_invite(body: SharedAppInviteRedeem, db: Session):
  now = now_naive_utc()
  invite = db.query(models.SharedAppInvite).filter(
    models.SharedAppInvite.token_hash == _invite_hash(body.invite),
    models.SharedAppInvite.revoked_at.is_(None),
    models.SharedAppInvite.consumed_at.is_(None),
    models.SharedAppInvite.expires_at > now,
  ).first()
  if invite is None:
    raise HTTPException(410, "This app invitation is invalid or has expired.")
  instance = db.query(models.SharedAppInstance).filter(
    models.SharedAppInstance.id == invite.instance_id,
    models.SharedAppInstance.deleted_at.is_(None),
  ).first()
  if instance is None:
    raise HTTPException(410, "This shared app is no longer available.")
  owner = db.query(models.Owner).first()
  if owner is None:
    raise HTTPException(503, "The app owner is unavailable.")
  member_id = str(uuid.uuid4())
  member = models.SharedAppMember(
    id=member_id, instance_id=instance.id, display_name=body.display_name,
    role=invite.role, token_epoch=0, joined_at=now,
  )
  db.add(member)
  db.flush()
  claimed = db.query(models.SharedAppInvite).filter(
    models.SharedAppInvite.id == invite.id,
    models.SharedAppInvite.consumed_at.is_(None),
    models.SharedAppInvite.revoked_at.is_(None),
  ).update({
    models.SharedAppInvite.consumed_at: now,
    models.SharedAppInvite.accepted_member_id: member_id,
  }, synchronize_session=False)
  if claimed != 1:
    db.rollback()
    raise HTTPException(410, "This app invitation has already been used.")
  try:
    db.commit()
  except IntegrityError as exc:
    db.rollback()
    raise HTTPException(409, "Shared app access could not be created.") from exc
  token = auth.create_shared_app_collaborator_token(
    owner_username=owner.username, owner_epoch=owner.token_epoch,
    instance_id=instance.id, member_id=member_id, member_epoch=0,
  )
  return {
    "access_token": token, "token_type": "bearer",
    "instance": _view(instance, SharedAppPrincipal(
      owner=owner, role=member.role, instance_id=instance.id,
      member_id=member.id, display_name=member.display_name,
    )),
  }


@router.get("/{instance_id}")
def get_shared_app(
  instance_id: str,
  principal: SharedAppPrincipal = Depends(get_shared_app_principal),
  db: Session = Depends(get_db),
):
  return _view(_instance_for(db, instance_id, principal), principal)


@router.put("/{instance_id}/release", dependencies=[Depends(reject_cross_site)])
def publish_shared_app_release(
  instance_id: str,
  principal: SharedAppPrincipal = Depends(get_shared_app_principal),
  db: Session = Depends(get_db),
):
  with PROJECT_LIFECYCLE_LOCK:
    return _publish_shared_app_release(instance_id, principal, db)


def _publish_shared_app_release(
  instance_id: str, principal: SharedAppPrincipal, db: Session,
):
  row = _instance_for(db, instance_id, principal, "owner")
  project = db.query(models.Project).filter(
    models.Project.id == row.project_id,
    models.Project.deleted_at.is_(None),
  ).first()
  if project is None:
    raise HTTPException(409, "The source project is no longer available.")
  artifact, project_root, entry_rel = _built_artifact(project, row.artifact_id)
  target = _snapshot_build_root(row)
  staging = target.parent / f".{target.name}.next-{uuid.uuid4().hex}"
  backup = target.parent / f".{target.name}.previous-{uuid.uuid4().hex}"
  try:
    _copy_built_output(project_root, row.artifact_id, entry_rel, staging)
    if target.exists():
      target.rename(backup)
    staging.rename(target)
    row.entry_path = entry_rel
    row.name = str(artifact.get("name") or row.name)[:256]
    row.updated_at = now_naive_utc()
    db.commit()
  except Exception:
    db.rollback()
    shutil.rmtree(staging, ignore_errors=True)
    if target.exists() and backup.exists():
      shutil.rmtree(target, ignore_errors=True)
    if backup.exists():
      backup.rename(target)
    raise
  shutil.rmtree(backup, ignore_errors=True)
  return _view(row, principal)


@router.delete("/{instance_id}", status_code=204, dependencies=[Depends(reject_cross_site)])
def delete_shared_app(
  instance_id: str,
  principal: SharedAppPrincipal = Depends(get_shared_app_principal),
  db: Session = Depends(get_db),
):
  # Removal revokes every member and invite, so it is membership administration.
  _require_membership_administration(principal)
  with PROJECT_LIFECYCLE_LOCK:
    row = _instance_for(db, instance_id, principal, "owner")
    now = now_naive_utc()
    row.deleted_at = now
    db.query(models.SharedAppInvite).filter(
      models.SharedAppInvite.instance_id == row.id,
      models.SharedAppInvite.revoked_at.is_(None),
    ).update({models.SharedAppInvite.revoked_at: now}, synchronize_session=False)
    db.query(models.SharedAppMember).filter(
      models.SharedAppMember.instance_id == row.id,
      models.SharedAppMember.revoked_at.is_(None),
    ).update({
      models.SharedAppMember.revoked_at: now,
      models.SharedAppMember.token_epoch: models.SharedAppMember.token_epoch + 1,
    }, synchronize_session=False)
    db.commit()


@router.post("/{instance_id}/recover", dependencies=[Depends(reject_cross_site)])
def recover_shared_app(
  instance_id: str,
  owner: models.Owner = Depends(get_current_owner),
  db: Session = Depends(get_db),
):
  with PROJECT_LIFECYCLE_LOCK:
    cutoff = now_naive_utc() - SOFT_DELETE_TTL
    row = db.query(models.SharedAppInstance).filter(
      models.SharedAppInstance.id == instance_id,
      models.SharedAppInstance.deleted_at.isnot(None),
      models.SharedAppInstance.deleted_at >= cutoff,
    ).first()
    if row is None:
      raise HTTPException(404, "Shared app not found or recovery expired.")
    # A Project and its shared apps are one recovery unit: recovering one alone
    # would leave a live instance for the project's TTL purge to destroy.
    project = db.query(models.Project).filter(
      models.Project.id == row.project_id,
    ).first()
    if project is None:
      raise HTTPException(409, "The source project is no longer available.")
    if project.deleted_at is not None:
      raise HTTPException(409, detail={
        "code": "project_deleted",
        "message": "Recover this shared app through its project.",
        "project_id": project.id,
      })
    active = db.query(models.SharedAppInstance.id).filter(
      models.SharedAppInstance.project_id == row.project_id,
      models.SharedAppInstance.artifact_id == row.artifact_id,
      models.SharedAppInstance.deleted_at.is_(None),
    ).first()
    if active is not None:
      raise HTTPException(409, "A newer shared app already exists for this creation.")
    row.deleted_at = None
    row.updated_at = now_naive_utc()
    db.commit()
    return _view(row, SharedAppPrincipal(
      owner=owner, role="owner", display_name=owner.username,
    ))


@router.get("/{instance_id}/output/{path:path}")
def get_shared_app_output(
  instance_id: str,
  path: str,
  principal: SharedAppPrincipal = Depends(get_shared_app_principal),
  db: Session = Depends(get_db),
):
  row = _instance_for(db, instance_id, principal)
  root = _snapshot_build_root(row)
  rel = (path or "").lstrip("/")
  try:
    target = validate_path_within_base(rel, root)
  except ValueError as exc:
    raise HTTPException(400, "Invalid shared app output path.") from exc
  if target.is_symlink() or not target.is_file():
    raise HTTPException(404, "Shared app file not found.")
  return FileResponse(target, media_type=mimetypes.guess_type(target.name)[0] or "application/octet-stream")


@router.get("/{instance_id}/state")
def get_shared_app_state(
  instance_id: str,
  principal: SharedAppPrincipal = Depends(get_shared_app_principal),
  db: Session = Depends(get_db),
):
  row = _instance_for(db, instance_id, principal)
  return shared_app_state.read_snapshot(db, row)


@router.get("/{instance_id}/changes")
def get_shared_app_changes(
  instance_id: str,
  after: int | None = Query(default=None, ge=0),
  principal: SharedAppPrincipal = Depends(get_shared_app_principal),
  db: Session = Depends(get_db),
):
  return shared_app_state.list_changes(
    db, _instance_for(db, instance_id, principal), after,
  )


@router.put("/{instance_id}/state/{path:path}", dependencies=[Depends(reject_cross_site)])
def put_shared_app_state(
  instance_id: str,
  path: str,
  body: SharedStateWrite,
  principal: SharedAppPrincipal = Depends(get_shared_app_principal),
  db: Session = Depends(get_db),
):
  row = _instance_for(db, instance_id, principal, "editor")
  return shared_app_state.write_state(
    db, row, principal,
    path=path, value=body.value, delete=body.delete,
    expected_version=body.expected_version,
  )


@router.get("/{instance_id}/collaboration")
def get_shared_app_collaboration(
  instance_id: str,
  principal: SharedAppPrincipal = Depends(get_shared_app_principal),
  db: Session = Depends(get_db),
):
  row = _instance_for(db, instance_id, principal)
  members = db.query(models.SharedAppMember).filter(
    models.SharedAppMember.instance_id == row.id,
    models.SharedAppMember.revoked_at.is_(None),
  ).order_by(models.SharedAppMember.joined_at.asc()).all()
  payload = {
    "role": principal.role,
    "members": [
      {"id": "owner", "display_name": principal.owner.username, "role": "owner", "you": principal.is_owner},
      *[
        {"id": item.id, "display_name": item.display_name, "role": item.role, "you": item.id == principal.member_id}
        for item in members
      ],
    ],
  }
  if principal.is_owner:
    payload["invites"] = [{
      "id": item.id,
      "invitee_name": item.invitee_name,
      "role": item.role,
      "expires_at": item.expires_at,
    } for item in db.query(models.SharedAppInvite).filter(
      models.SharedAppInvite.instance_id == row.id,
      models.SharedAppInvite.revoked_at.is_(None),
      models.SharedAppInvite.consumed_at.is_(None),
      models.SharedAppInvite.expires_at > now_naive_utc(),
    ).order_by(models.SharedAppInvite.created_at.desc()).all()]
  return payload


@router.post("/{instance_id}/invites", dependencies=[Depends(reject_cross_site)])
def create_shared_app_invite(
  instance_id: str,
  body: SharedAppInviteCreate,
  principal: SharedAppPrincipal = Depends(get_shared_app_principal),
  db: Session = Depends(get_db),
):
  with PROJECT_LIFECYCLE_LOCK:
    return _create_shared_app_invite(instance_id, body, principal, db)


def _create_shared_app_invite(
  instance_id: str,
  body: SharedAppInviteCreate,
  principal: SharedAppPrincipal,
  db: Session,
):
  _require_membership_administration(principal)
  row = _instance_for(db, instance_id, principal, "owner")
  secret = secrets.token_urlsafe(32)
  now = now_naive_utc()
  invite = models.SharedAppInvite(
    id=str(uuid.uuid4()), instance_id=row.id, token_hash=_invite_hash(secret),
    invitee_name=body.invitee_name, role=body.role,
    created_at=now, expires_at=now + _INVITE_TTL,
  )
  db.add(invite)
  db.commit()
  return {
    "id": invite.id,
    "invitee_name": invite.invitee_name,
    "role": invite.role,
    "expires_at": invite.expires_at,
    "join_url": get_settings().frontend_origin.rstrip("/") + "/app-invite#" + secret,
  }


@router.delete(
  "/{instance_id}/invites/{invite_id}", status_code=204,
  dependencies=[Depends(reject_cross_site)],
)
def revoke_shared_app_invite(
  instance_id: str,
  invite_id: str,
  principal: SharedAppPrincipal = Depends(get_shared_app_principal),
  db: Session = Depends(get_db),
):
  _require_membership_administration(principal)
  row = _instance_for(db, instance_id, principal, "owner")
  invite = db.query(models.SharedAppInvite).filter(
    models.SharedAppInvite.id == invite_id,
    models.SharedAppInvite.instance_id == row.id,
    models.SharedAppInvite.revoked_at.is_(None),
    models.SharedAppInvite.consumed_at.is_(None),
  ).first()
  if invite is None:
    raise HTTPException(404, "Invitation not found.")
  invite.revoked_at = now_naive_utc()
  db.commit()


@router.patch(
  "/{instance_id}/members/{member_id}", dependencies=[Depends(reject_cross_site)],
)
def update_shared_app_member(
  instance_id: str,
  member_id: str,
  body: SharedAppMemberUpdate,
  principal: SharedAppPrincipal = Depends(get_shared_app_principal),
  db: Session = Depends(get_db),
):
  _require_membership_administration(principal)
  row = _instance_for(db, instance_id, principal, "owner")
  member = db.query(models.SharedAppMember).filter(
    models.SharedAppMember.id == member_id,
    models.SharedAppMember.instance_id == row.id,
    models.SharedAppMember.revoked_at.is_(None),
  ).first()
  if member is None:
    raise HTTPException(404, "Member not found.")
  member.role = body.role
  db.commit()
  return {"id": member.id, "display_name": member.display_name, "role": member.role}


@router.delete(
  "/{instance_id}/members/{member_id}", status_code=204,
  dependencies=[Depends(reject_cross_site)],
)
def revoke_shared_app_member(
  instance_id: str,
  member_id: str,
  principal: SharedAppPrincipal = Depends(get_shared_app_principal),
  db: Session = Depends(get_db),
):
  _require_membership_administration(principal)
  row = _instance_for(db, instance_id, principal, "owner")
  member = db.query(models.SharedAppMember).filter(
    models.SharedAppMember.id == member_id,
    models.SharedAppMember.instance_id == row.id,
    models.SharedAppMember.revoked_at.is_(None),
  ).first()
  if member is None:
    raise HTTPException(404, "Member not found.")
  member.revoked_at = now_naive_utc()
  member.token_epoch += 1
  db.commit()
