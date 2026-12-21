"""When Apply builds an app's source only as the tree its owner reviewed.

Members of a project on an app's source folder can write all of it (its
service, schedule, skills and Python packages), and Apply runs what it
builds as the backend user (``routes.apps._owner_reviewed_tree``). So Apply
asks for the owner's review while a project on the folder is confined
(shared now, or since the owner last trusted it), and while the folder
carries an edit that may be a member's (``models.AppSourceReview``):

- noted with every recorded project change, in that change's own commit
  (``note_change``): any change that holds a member's edits, whoever it is
  credited to (a co-editing checkpoint credits whoever typed most, and can
  land after the member left and the project was trusted again), and any
  change at all while the project is confined;
- kept with the folder, not the project: retention can delete the project
  while its edits stay unbuilt there, and trusting the project again is
  about agents and Git settings, not those edits;
- ended only by a build of a tree the review let through (``reviewed``),
  including one that needed no new commit.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from app import models, project_agent_access, source_dirs
from app.config import get_settings
from app.timeutil import now_naive_utc


def note_change(db: Session, project_id: str, actor_key: str, *, with_member_edits: bool = False) -> None:
  """A change was recorded in the project (the caller commits): note it on
  the app source the project works on, when it may carry a member's edit.
  ``with_member_edits``: it holds a member's edits under someone else's name."""
  from app.routes.projects import _project_root
  project = db.get(models.Project, project_id)
  if project is None:
    return
  root = _project_root(project)
  if source_dirs.source_dir_kind(root, get_settings().data_dir) != "app":
    return
  by_member = with_member_edits or actor_key.startswith("member:")
  if not by_member and not project_agent_access.is_confined(db, project):
    return
  at = now_naive_utc()
  db.execute(insert(models.AppSourceReview).values(source_dir=str(root), changed_at=at)
    .on_conflict_do_update(index_elements=["source_dir"], set_={"changed_at": at}))


def required(db: Session, source_dir: str | Path) -> bool:
  """Whether Apply builds this source only as a tree the owner reviewed."""
  from app.routes.projects import _project_root
  root = Path(source_dir).resolve()
  if db.get(models.AppSourceReview, str(root)) is not None:
    return True
  return any(
    _project_root(project) == root and project_agent_access.is_confined(db, project)
    for project in db.query(models.Project).filter(models.Project.deleted_at.is_(None))
  )


def reviewed(db: Session, source_dir: str | Path, checked_at: datetime) -> None:
  """Apply built the source as checked at ``checked_at``: edits noted until
  then are in what it built. One noted since stays."""
  db.query(models.AppSourceReview).filter(
    models.AppSourceReview.source_dir == str(Path(source_dir).resolve()),
    models.AppSourceReview.changed_at <= checked_at,
  ).delete(synchronize_session=False)
  db.commit()
