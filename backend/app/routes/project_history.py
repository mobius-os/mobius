"""A project file's earlier versions, and files deleted from the project.

Anyone who may read the project may list a file's versions
(``project_history``), read one, and list the files deleted from it. Bringing
a version back is a save of that version through the project's write path,
by the person who brings it back: their role must allow editing, it is kept
and recorded like any edit (so it can itself be undone), and it is checked
against the revision they last saw, so it never replaces an edit they have
not seen. A deleted file is brought back the same way, with no revision
(the name must still be free).

A member sees only what was in the project while they were a member
(``project_history``): the owner may have removed something before sharing
the project, and sharing it does not bring that back within reach.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app import models, project_history, project_versions, workspace_files
from app.database import get_db
from app.deps import ProjectPrincipal, get_project_principal, reject_cross_site
from app.routes.projects import _project_for, _project_root, _resolve_project_path, _save_project_file

router = APIRouter(prefix="/api/projects", tags=["project-history"])

LIST_LIMIT = 200


class VersionRestore(BaseModel):
  model_config = ConfigDict(extra="forbid")

  path: str = Field(min_length=1, max_length=2048)
  revision: str = Field(min_length=64, max_length=64)
  # The file's revision as the person last saw it; null for a deleted file.
  expected_revision: str | None = Field(max_length=64)


def _iso(value: datetime | None) -> str | None:
  return value.replace(tzinfo=UTC).isoformat() if value is not None else None


def _since(db: Session, principal: ProjectPrincipal) -> datetime | None:
  """When the caller's view of the project's history begins: the owner sees
  all of it, a member what happened while they were one."""
  if principal.is_owner:
    return None
  member = db.get(models.ProjectMember, principal.member_id)
  return member.joined_at if member is not None else datetime.max


def _version_view(project_id: str, version: project_history.Version, current: str | None) -> dict:
  return {
    "revision": version.revision,
    "path": version.path,
    "actor_key": version.actor_key,
    "display_name": version.display_name,
    "at": _iso(version.at),
    "ended": version.ended,
    "ended_by": version.ended_by,
    "ended_at": _iso(version.ended_at),
    "current": version.ended is None and version.revision == current,
    "kept": project_versions.holds(project_id, version.revision),
  }


def _file_and_current(db: Session, project_id: str, principal: ProjectPrincipal, path: str, role: str):
  project = _project_for(db, project_id, principal, role)
  root, target = _resolve_project_path(project, path)
  if target == root:
    raise HTTPException(400, "A project root is not a file.")
  return project, root, target, target.relative_to(root).as_posix(), workspace_files.file_revision(target)


def _kept_version_of(
  db: Session, project_id: str, principal: ProjectPrincipal, path: str, revision: str, current: str | None,
) -> bytes:
  if not project_history.is_version_of(db, project_id, path, revision, current, _since(db, principal)):
    raise HTTPException(404, "That version is not in this file's history.")
  content = project_versions.read(project_id, revision)
  if content is None:
    raise HTTPException(410, "That version is no longer kept.")
  return content


@router.get("/{project_id}/file/versions")
def list_file_versions(
  project_id: str,
  path: str = Query(min_length=1, max_length=2048),
  limit: int = Query(default=50, ge=1, le=LIST_LIMIT),
  offset: int = Query(default=0, ge=0),
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  """The file's versions, newest first: who made each, when, whether it is
  still kept, and how it ended (``edited``, ``deleted``, ``clash``; null
  while the file still holds it). ``truncated``: more follow ``offset +
  limit``."""
  project, _root, _target, path, current = _file_and_current(db, project_id, principal, path, "viewer")
  versions = project_history.file_versions(db, project.id, path, current, _since(db, principal))
  return {
    "path": path,
    "current_revision": current,
    "versions": [_version_view(project.id, version, current) for version in versions[offset:offset + limit]],
    "truncated": len(versions) > offset + limit,
  }


@router.get("/{project_id}/file/versions/{revision}")
def read_file_version(
  project_id: str,
  revision: str,
  path: str = Query(min_length=1, max_length=2048),
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  """One listed version, served as ``GET /file`` serves the file: text as
  JSON, anything else as its bytes."""
  project, _root, _target, path, current = _file_and_current(db, project_id, principal, path, "viewer")
  content = _kept_version_of(db, project.id, principal, path, revision, current)
  payload, media_type = workspace_files.content_payload(content, path)
  if payload is not None:
    return payload
  return Response(content, media_type=media_type, headers={"ETag": revision})


@router.post("/{project_id}/file/restore", dependencies=[Depends(reject_cross_site)])
async def restore_file_version(
  project_id: str,
  body: VersionRestore,
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  """Make a listed version the file's content again: a save by the caller,
  refused (409 ``file_revision_conflict``) when the file is no longer
  ``expected_revision``."""
  def chosen():
    project, root, target, path, current = _file_and_current(db, project_id, principal, body.path, "editor")
    return project, root, target, _kept_version_of(db, project.id, principal, path, body.revision, current)

  # Off the event loop: it reads the change log and inflates the version.
  project, root, target, content = await asyncio.to_thread(chosen)
  return await _save_project_file(
    db, project, principal, root, target, content, body.expected_revision, force=False,
  )


@router.get("/{project_id}/deleted-files")
def list_deleted_files(
  project_id: str,
  limit: int = Query(default=50, ge=1, le=LIST_LIMIT),
  offset: int = Query(default=0, ge=0),
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  """Files deleted from the project and not back since, newest first, each
  with the version it held (restore it with ``POST file/restore``)."""
  project = _project_for(db, project_id, principal, "viewer")
  files = project_history.deleted_files(db, project.id, _project_root(project), _since(db, principal))
  return {"files": [{
    "path": entry.path,
    "revision": entry.revision,
    "deleted_by": entry.display_name,
    "actor_key": entry.actor_key,
    "deleted_at": _iso(entry.at),
    "kept": project_versions.holds(project.id, entry.revision),
  } for entry in files[offset:offset + limit]], "truncated": len(files) > offset + limit}
