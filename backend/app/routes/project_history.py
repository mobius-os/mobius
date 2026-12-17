"""A project's History: list its changes, open one, undo one.

Anyone who may read the project may list its changes (``project_history``)
and open one: its files, each with a diff from what it held before the change
to what the change left. Undoing a change is one changeset through the
project's write path by the person who undoes it, so it needs editing rights,
is recorded like any edit (as a History entry that says what it undid) and can
itself be undone. It takes every chosen file back to what it held before the
change in one transaction, or nothing: a file is undone only while it still
holds what the change left (checked again under the project's lock), and a
file changed since, or whose earlier version is no longer kept, is refused by
name, never written over. The person chooses whether to undo the other files
without it.

A member sees only changes begun since they joined (``project_history``): the
owner may have removed something before sharing the project, and sharing it
does not bring that back within reach. Nor does it name the owner's agents:
a chat of hers she has not shared is "an agent of the owner" to a member.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app import models, project_git, project_guest_chats, project_history, project_mutations, project_versions
from app.database import get_db
from app.deps import ProjectPrincipal, get_project_principal, reject_cross_site
from app.routes.projects import (
  CHANGESET_MAX_BYTES, _change_actor, _project_for, _project_root, _publish_landed, _resolve_project_path,
)

router = APIRouter(prefix="/api/projects", tags=["project-history"])

LIST_LIMIT = 200
# A change's diffs: each version read up to the Changes diff's limit, and at
# most this much in all for one change.
DIFF_SIDE_MAX = project_git._DIFF_OUTPUT_MAX
DIFF_BUDGET = 8 * DIFF_SIDE_MAX

Entry = models.ProjectHistoryEntry

# The owner's agent goes by its chat's name, which a member learns only once
# she shares that chat (``project_guest_chats``); until then it is this, as
# on the project's agent screen.
HIDDEN_AGENT = "an agent of the owner"


class Undo(BaseModel):
  model_config = ConfigDict(extra="forbid")

  # The change's files to take back (by their path after the change).
  paths: list[str] = Field(min_length=1, max_length=1000)
  # What each of them held after the change as the person saw it (null:
  # absent): a change that grew since is not undone unseen.
  expected: dict[str, str | None] = Field(max_length=1000)


def _iso(value: datetime | None) -> str | None:
  return value.replace(tzinfo=UTC).isoformat() if value is not None else None


def _since(db: Session, principal: ProjectPrincipal) -> datetime | None:
  """When the caller's view of the project's history begins: the owner sees
  all of it, a member what happened while they were one."""
  if principal.is_owner:
    return None
  member = db.get(models.ProjectMember, principal.member_id)
  return member.joined_at if member is not None else datetime.max


def _visible_entry(db: Session, project_id: str, entry_id: int, since: datetime | None) -> models.ProjectHistoryEntry:
  entry = project_history.visible(db, project_id, since).filter(Entry.id == entry_id).first()
  if entry is None:
    raise HTTPException(404, "That change is not in this project's history.")
  return entry


def _hidden_chats(db: Session, principal: ProjectPrincipal, entries) -> set[str]:
  """The owner's chats among those that made ``entries`` whose names the
  caller may not see: for a member, those she did not share."""
  if principal.is_owner:
    return set()
  chats = {entry.actor_key.removeprefix("agent:") for entry in entries if entry.actor_key.startswith("agent:")}
  return chats - project_guest_chats.owner_shared_ids(db, chats)


def _who(entry: models.ProjectHistoryEntry, hidden: set[str]) -> dict:
  hide = entry.actor_key.startswith("agent:") and entry.actor_key.removeprefix("agent:") in hidden
  return {
    "actor_key": entry.actor_key, "display_name": HIDDEN_AGENT if hide else entry.display_name,
    "agent_of": entry.agent_of,
  }


def _entry_view(
  entry: models.ProjectHistoryEntry, files: list, undid: models.ProjectHistoryEntry | None, hidden: set[str],
) -> dict:
  """Who, when and what: a folder renamed or deleted, else the first file
  (``status`` when it is the only one) and how many."""
  folder = next((row for row in files if row.folder), None)
  first = folder or (files[0] if files else None)
  count = sum(1 for row in files if not row.folder)
  return {
    "id": entry.id,
    **_who(entry, hidden),
    "first_at": _iso(entry.first_at),
    "last_at": _iso(entry.last_at),
    "undo_of": entry.undo_of,
    "undid": _who(undid, hidden) if undid is not None else None,
    "file_count": count,
    "path": first.path if first else None,
    "prior_path": first.prior_path if first else None,
    "status": first.status if first is not None and (folder is not None or count == 1) else None,
    "folder": folder is not None,
  }


def _undone(db: Session, project_id: str, entries, since: datetime | None) -> dict[int, models.ProjectHistoryEntry]:
  """The entries these undid, among those the caller sees."""
  ids = {entry.undo_of for entry in entries if entry.undo_of is not None}
  if not ids:
    return {}
  return {entry.id: entry for entry in project_history.visible(db, project_id, since).filter(Entry.id.in_(ids))}


def _kept(project_id: str, row: models.ProjectHistoryFile) -> bool:
  """Whether undoing the file can bring back what it held before."""
  return row.folder or row.before_revision is None or project_versions.holds(project_id, row.before_revision)


def _no_diff(truncated: bool) -> dict:
  return {"patch": "", "additions": 0, "deletions": 0, "binary": False, "truncated": truncated}


def _patch(project_id: str, row: models.ProjectHistoryFile, budget: int) -> tuple[dict, int]:
  """The file's diff (none for a folder), and how much of ``budget``
  reading its versions used."""
  if row.folder:
    return _no_diff(False), 0
  sides, used = [], 0
  for revision in (row.before_revision, row.after_revision):
    content = None
    if revision is not None:
      content = project_versions.read_at_most(project_id, revision, min(DIFF_SIDE_MAX, budget - used))
      if content is None:  # too large to show, not kept, or past this change's budget
        return _no_diff(True), used
      used += len(content)
    sides.append(content)
  return project_history.file_patch(row, *sides, DIFF_SIDE_MAX), used


@router.get("/{project_id}/history")
def list_history(
  project_id: str,
  path: str | None = Query(default=None, min_length=1, max_length=2048),
  limit: int = Query(default=50, ge=1, le=LIST_LIMIT),
  offset: int = Query(default=0, ge=0),
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  """The project's changes, newest first; with ``path``, those that changed
  the file now there (or last there), followed back through renames.
  ``truncated``: more follow ``offset + limit``."""
  project = _project_for(db, project_id, principal, "viewer")
  since = _since(db, principal)
  query = project_history.visible(db, project.id, since)
  if path is not None:
    root, target = _resolve_project_path(project, path)
    query = query.filter(Entry.id.in_(project_history.touching(db, project.id, target.relative_to(root).as_posix())))
  entries = query.offset(offset).limit(limit + 1).all()
  shown = entries[:limit]
  files = project_history.files_of(db, [entry.id for entry in shown])
  undone = _undone(db, project.id, shown, since)
  hidden = _hidden_chats(db, principal, [*shown, *undone.values()])
  return {
    "entries": [_entry_view(entry, files.get(entry.id, []), undone.get(entry.undo_of), hidden) for entry in shown],
    "truncated": len(entries) > limit,
  }


@router.get("/{project_id}/history/{entry_id}")
def read_history_entry(
  project_id: str,
  entry_id: int,
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  """One change: each file with its status, the versions before and after,
  its diff (as the Changes diff: cut past the same size, ``binary`` when
  either side is not text), whether its earlier version is ``kept``, and
  ``changed_since``: the latest later change to it (who and when), if any.
  ``undoable`` is whether undoing would take it back now."""
  project = _project_for(db, project_id, principal, "viewer")
  since = _since(db, principal)
  entry = _visible_entry(db, project.id, entry_id, since)
  files = project_history.files_of(db, [entry.id]).get(entry.id, [])
  later = project_history.changed_since(db, entry, files)
  undid = _undone(db, project.id, [entry], since).get(entry.undo_of)
  hidden = _hidden_chats(db, principal, [entry, *later.values(), *([undid] if undid else [])])
  views, budget = [], DIFF_BUDGET
  for row in files:
    patch, used = _patch(project.id, row, budget)
    budget -= used
    then, kept = later.get(row.id), _kept(project.id, row)
    views.append({
      "path": row.path,
      "prior_path": row.prior_path,
      "status": row.status,
      "folder": row.folder,
      "before_revision": row.before_revision,
      "after_revision": row.after_revision,
      "kept": kept,
      "changed_since": {**_who(then, hidden), "entry_id": then.id, "at": _iso(then.last_at)} if then else None,
      "undoable": not row.folder and kept and then is None,
      **patch,
    })
  return {**_entry_view(entry, files, undid, hidden), "files": views}


def _undo_change(row: models.ProjectHistoryFile, before: bytes | None) -> project_mutations.Change:
  """Take one file back to what it held before the change, only while it
  holds what the change left (a renamed file goes back to its old name)."""
  if row.status == project_history.RENAMED:
    return project_mutations.Change(
      path=row.prior_path, from_path=row.path, content=before, base_revision=row.after_revision,
      expected_revision=row.after_revision, check_expected=True,
    )
  return project_mutations.Change(
    path=row.path, content=before, base_revision=row.after_revision,
    expected_revision=row.after_revision, check_expected=True,
  )


@router.post("/{project_id}/history/{entry_id}/undo", dependencies=[Depends(reject_cross_site)])
async def undo_history_entry(
  project_id: str,
  entry_id: int,
  body: Undo,
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  """Take the chosen files of a change back to what they held before it, as
  one changeset by the caller (see the module docstring). Refused, with
  nothing undone: 409 ``changed_since`` naming the files changed since (or
  whose earlier version is no longer kept, or a folder), 409
  ``file_revision_conflict`` when one changed while this ran, 409
  ``move_blocked`` when a renamed file's old name is taken, 413 past what
  one changeset may carry."""
  def plan():
    project = _project_for(db, project_id, principal, "editor")
    entry = _visible_entry(db, project.id, entry_id, _since(db, principal))
    files = {row.path: row for row in project_history.files_of(db, [entry.id]).get(entry.id, [])}
    unknown = [path for path in body.paths if path not in files]
    if unknown:
      raise HTTPException(404, f"{unknown[0]} is not in that change.")
    unseen = [path for path in body.paths if path not in body.expected]
    if unseen:
      raise HTTPException(400, f"Say what {unseen[0]} held after the change (expected).")
    rows = [files[path] for path in dict.fromkeys(body.paths)]
    later = project_history.changed_since(db, entry, list(files.values()))
    blocked = [
      row.path for row in rows
      if row.folder or row.id in later or body.expected[row.path] != row.after_revision or not _kept(project.id, row)
    ]
    contents: dict[str, bytes | None] = {}
    size = 0
    for row in [] if blocked else rows:
      content = None
      if row.before_revision is not None:
        content = project_versions.read_at_most(project.id, row.before_revision, project_versions.MAX_VERSION_BYTES)
        if content is None:  # held, but damaged: as good as gone
          blocked.append(row.path)
          continue
        size += len(content)
        if size > CHANGESET_MAX_BYTES:  # before reading more of them
          raise HTTPException(413, "That is too much to undo at once. Undo fewer files at a time.")
      contents[row.path] = content
    if blocked:
      raise HTTPException(status_code=409, detail={
        "code": "changed_since",
        "message": f"{', '.join(blocked)} changed since, or what it held before is no longer kept. Nothing was undone.",
        "paths": blocked,
      })
    return project, _project_root(project), [_undo_change(row, contents[row.path]) for row in rows]

  # Off the event loop: it reads History and inflates the earlier versions.
  project, root, changes = await asyncio.to_thread(plan)
  actor, by = _change_actor(principal)
  try:
    _txn, outcomes = await project_mutations.apply_changeset(
      project_id=str(project.id), root=root, changes=changes, actor_key=actor, display_name=by,
      origin=project_history.Origin(undo_of=entry_id),
    )
  except project_mutations.ExpectedRevisionChanged as exc:
    raise HTTPException(status_code=409, detail={
      "code": "file_revision_conflict",
      "message": f"{exc.path} changed elsewhere. Nothing was undone.",
      "path": exc.path, "expected_revision": exc.expected, "current_revision": exc.current,
      **({"current_path": exc.moved_to} if exc.moved_to else {}),
    }) from None
  except project_mutations.MoveBlocked as exc:
    raise HTTPException(status_code=409, detail={
      "code": "move_blocked", "message": f"{exc.path} already exists. Nothing was undone.", "path": exc.path,
    }) from None
  except project_mutations.AuthorMayNotWrite:
    raise HTTPException(403, "You can no longer edit this project. Nothing was undone.") from None
  _publish_landed(db, project.id, outcomes)
  undo = db.query(Entry.id).filter(Entry.project_id == project.id, Entry.undo_of == entry_id).order_by(
    Entry.id.desc(),
  ).limit(1).scalar()
  return {"ok": True, "entry_id": undo, "paths": [outcome.path for outcome in outcomes]}
