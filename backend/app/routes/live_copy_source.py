"""What a collaborator's own Möbius reads and sends to keep a live copy.

A member invited by @handle may work on this project entirely in their own
Möbius (``live_copy_sync`` there). It reads and writes the files through the
ordinary member file API with their project-only token. These routes add
only what that needs on top of the editor role:

- a one-time ``snapshot`` and a revision ``manifest`` of the files the role
  can already read file by file;
- ``renew``: a fresh project-only token for a still-valid one, so a copy
  keeps working past the token's 30 days while the person is a member.
  Every request (renewal included) checks the membership, so removing the
  person still ends access at once;
- ``clashes`` (feature ``live_copy_clashes``): the copy found that both sides
  changed the same lines of a file. The newer edit stays here at once and
  this Möbius records the clash (``edit_clashes``), telling the person whose
  edit was replaced; the copy reads its owner's notes through the ordinary
  ``/clashes`` routes.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
from datetime import UTC, datetime
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app import (
  auth, edit_clashes, fs_locks, models,
  project_scan, project_versions, project_writes,
)
from app.database import get_db
from app.deps import ProjectPrincipal, get_project_principal, reject_cross_site
from app.routes.projects import (
  _project_for, _project_root, _publish_change_rows, _reported_author, _resolve_project_path,
)
from app.timeutil import now_naive_utc

router = APIRouter(prefix="/api/projects", tags=["live-copy-source"])

# Advertised in an invitation's /check answer: an invitee's Möbius that
# understands it works in a live copy instead of the hosted workspace.
FEATURE = "live_copy"
# Also advertised (in /check and every manifest): a copy may report same-line
# clashes here instead of keeping its own side.
CLASH_FEATURE = "live_copy_clashes"
SNAPSHOT_FORMAT = "mobius-live-copy-v1"
SNAPSHOT_MAX_BYTES = 10 * 1024 * 1024
# Each version a clash report carries is bounded: a clash keeps them in the
# database.
CLASH_MAX_BYTES = 256 * 1024

# Owner-side revision caches, one per project root, so a manifest rereads
# only files whose size or modification time changed.
_caches: dict[str, project_scan.RevisionCache] = {}
# The owner's .gitignore is not applied here: a path the copy's rules have
# not caught up on would otherwise look deleted. The copy filters by its own.
_NO_IGNORES = project_scan.IgnoreRules()


class StrictBody(BaseModel):
  model_config = ConfigDict(extra="forbid")


_B64_MAX = (CLASH_MAX_BYTES // 3 + 1) * 4


class ClashReport(StrictBody):
  path: str = Field(min_length=1, max_length=2048)
  # Base64 file versions: the one both sides started from (absent when the
  # file is new on both) and the copy's.
  base: str | None = Field(default=None, max_length=_B64_MAX)
  ours: str = Field(max_length=_B64_MAX)
  # The shared file the copy read; a newer one means it must look again.
  theirs_revision: str = Field(pattern=r"^[0-9a-f]{64}$")
  ours_changed_at: datetime
  # Why the copy did not combine them although their lines did not clash
  # (the combination broke the file).
  problem: str | None = Field(default=None, max_length=1000)


def _latest_change(db: Session, project_id: str) -> int:
  return db.query(models.ProjectChange.id).filter(
    models.ProjectChange.project_id == project_id,
  ).order_by(models.ProjectChange.id.desc()).limit(1).scalar() or 0


def _scan(root: Path) -> project_scan.Scan:
  cache = _caches.setdefault(str(root), project_scan.RevisionCache())
  return project_scan.scan(root, _NO_IGNORES, cache)


@router.get("/{project_id}/live-copy/manifest")
def live_copy_manifest(
  project_id: str,
  response: Response,
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  """Every synced file's revision. ``cursor`` is read first, so a change
  made while the files are read is also in the change log after it."""
  project = _project_for(db, project_id, principal, "editor")
  cursor = _latest_change(db, project.id)
  root = _project_root(project)
  # Never part of a changeset (``project_writes.consistent``).
  result = project_writes.consistent(str(project.id), lambda: _scan(root))
  response.headers["Cache-Control"] = "no-store"
  return {
    "cursor": cursor,
    "complete": result.complete,
    "files": result.files,
    "oversized": sorted(result.oversized),
    "features": [CLASH_FEATURE],
  }


@router.get("/{project_id}/live-copy/snapshot")
def live_copy_snapshot(
  project_id: str,
  response: Response,
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  """The project's synced files in one answer, to start a live copy."""
  project = _project_for(db, project_id, principal, "editor")
  cursor = _latest_change(db, project.id)
  root = _project_root(project)

  def read_all() -> list[dict]:
    result = _scan(root)
    if not result.complete:
      raise HTTPException(413, "This project has too many files for a live copy.")
    files = []
    total = 0
    for path in sorted(result.files):
      try:
        data = (root / path).read_bytes()
      except OSError:
        continue
      total += len(data)
      if total > SNAPSHOT_MAX_BYTES:
        raise HTTPException(413, "This project’s files exceed the 10 MB live copy limit.")
      files.append({"path": path, "content": base64.b64encode(data).decode("ascii")})
    return files

  # Never part of a changeset (``project_writes.consistent``).
  files = project_writes.consistent(str(project.id), read_all)
  response.headers["Cache-Control"] = "no-store"
  return {
    "format": SNAPSHOT_FORMAT,
    "name": project.name,
    "project_type": project.project_type,
    "cursor": cursor,
    "files": files,
  }


def _copy_member(db: Session, project_id: str, principal: ProjectPrincipal) -> models.ProjectMember:
  """The member whose own Möbius keeps a live copy: only someone who joined
  by @handle has one."""
  _project_for(db, project_id, principal, "editor")
  member = db.get(models.ProjectMember, principal.member_id) if principal.member_id else None
  if member is None or not member.handle:
    raise HTTPException(403, "Only a member working from their own Möbius keeps a live copy.")
  return member


@router.post("/{project_id}/live-copy/renew", dependencies=[Depends(reject_cross_site)])
def renew_live_copy_access(
  project_id: str,
  response: Response,
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  """Exchange a valid project token for a fresh one. Reaching here already
  proved the token unexpired and the membership live (``get_project_principal``);
  the new token carries the same membership epoch, so revoking still voids it."""
  member = _copy_member(db, project_id, principal)
  token = auth.create_project_collaborator_token(
    owner_username=principal.owner.username,
    owner_epoch=principal.owner.token_epoch,
    project_id=str(member.project_id),
    member_id=str(member.id),
    member_epoch=int(member.token_epoch or 0),
  )
  response.headers["Cache-Control"] = "no-store"
  return {"access_token": token, "token_type": "bearer"}


def _decoded(value: str | None) -> bytes | None:
  if value is None:
    return None
  try:
    return base64.b64decode(value, validate=True)
  except (ValueError, binascii.Error) as exc:
    raise HTTPException(422, "The file versions could not be read.") from exc


@router.post("/{project_id}/live-copy/clashes", dependencies=[Depends(reject_cross_site)])
async def report_live_copy_clash(
  project_id: str,
  body: ClashReport,
  request: Request,
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  """Both sides changed the same lines of one file. The newer edit stays
  here at once (``kept``: ``ours`` = the copy's, ``theirs`` = this
  project's) and the person whose edit it replaced is told."""
  member = _copy_member(db, project_id, principal)
  project = _project_for(db, project_id, principal, "editor")
  if not project_scan.eligible(body.path):
    raise HTTPException(422, "Only project files take part in a live copy.")
  base, ours = _decoded(body.base), _decoded(body.ours)
  if max(len(base or b""), len(ours or b"")) > CLASH_MAX_BYTES:
    raise HTTPException(413, "That file is too large to keep as a clash.")
  root, target = _resolve_project_path(project, body.path)
  path = target.relative_to(root).as_posix()
  now = now_naive_utc()
  ours_at = body.ours_changed_at
  if ours_at.tzinfo is not None:
    ours_at = ours_at.astimezone(UTC).replace(tzinfo=None)
  # A clock running ahead never makes an edit newer than now.
  author = _reported_author(request, principal) or str(member.display_name)
  mine = edit_clashes.Edit(f"member:{member.id}", author, min(ours_at, now), ours)
  async with fs_locks.source_dir_lock(str(root)):
    current = target.read_bytes() if target.is_file() else None
    if current is None or project_versions.revision_of(current) != body.theirs_revision:
      raise HTTPException(409, "The shared file changed again. Look again.")
    if len(current) > CLASH_MAX_BYTES:
      raise HTTPException(413, "That file is too large to keep as a clash.")
    actor, by, at = edit_clashes.last_edit(db, project.id, path, target)
    theirs = edit_clashes.Edit(actor, by, at, current)
    newer, older = (mine, theirs) if mine.at >= theirs.at else (theirs, mine)
    landed = None
    if newer is mine and ours is not None:
      # The copy's edit lands as the newer one: the write and its clash are
      # one recoverable operation (see project_writes).
      landed = await asyncio.to_thread(project_writes.land, project_writes.Write(
        project_id=str(project.id), root=root, path=path, content=ours,
        actor_key=mine.actor, display_name=mine.by,
        clash=project_writes.ClashSpec(
          older=(theirs.actor, theirs.by, theirs.at),
          base_revision=project_versions.revision_of(base) if base is not None else None,
          problem=body.problem or "",
        ),
        clash_base=base,
      ))
    else:
      await asyncio.to_thread(
        edit_clashes.record_clash, project_id=project.id, root=root, path=path,
        base=base, older=older, newer=newer, problem=body.problem or "",
      )
  if landed is not None:
    _publish_change_rows(db, project.id, [landed.change_id])
  return {"kept": "ours" if newer is mine else "theirs", "revision": project_versions.revision_of(newer.content)}
