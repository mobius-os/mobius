"""Durable, bounded project activity used by live collaboration cursors."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy.orm import Session

from app import models, project_feed


PROJECT_CHANGE_LIMIT = 1000


def append_project_change(
  db: Session,
  *,
  project_id: str,
  kind: str,
  path: str | None,
  prior_path: str | None = None,
  revision: str | None = None,
  base_revision: str | None = None,
  base_path: str | None = None,
  opened_revision: str | None = None,
  txn_id: str | None = None,
  actor_key: str,
  display_name: str,
  builds: bool = True,
  with_member_edits: bool = False,
  seen_at: datetime | None = None,
) -> models.ProjectChange:
  """Append one path-only event and deterministically retain the latest tail.

  ``builds=False`` records a change that only refreshes screens: an agent's
  edits mid-turn (its workspace steps, ``project_watch``). Its results rebuild
  once the turn settles (its last publish, ``agent_run_completed``), never on
  a half-done step. ``with_member_edits``: the change also holds a member's
  edits while credited to someone else (``project_mutations.Change``).
  ``base_path``: where ``base_revision`` was, when not at ``path``.
  ``seen_at``: when a writer of files began looking at the disk, before it
  read any of the versions it names, so whatever the row names was there at
  that time or later. Who may see the change and read those versions is
  decided by it, never by when the row was added (``project_history``):
  someone may join while a change is landing."""
  row = models.ProjectChange(
    project_id=project_id,
    kind=kind,
    path=path,
    prior_path=prior_path,
    revision=revision,
    base_revision=base_revision,
    base_path=base_path,
    opened_revision=opened_revision,
    txn_id=txn_id,
    actor_key=actor_key,
    display_name=display_name,
    seen_at=seen_at,
  )
  db.add(row)
  db.flush()
  cutoff = db.query(models.ProjectChange.id).filter(
    models.ProjectChange.project_id == project_id,
  ).order_by(models.ProjectChange.id.desc()).offset(
    PROJECT_CHANGE_LIMIT - 1,
  ).limit(1).scalar()
  if cutoff is not None:
    db.query(models.ProjectChange).filter(
      models.ProjectChange.project_id == project_id,
      models.ProjectChange.id < cutoff,
    ).delete(synchronize_session=False)
  # Every recorded change wakes the project's followers once this session
  # commits.
  project_feed.note_appended(db, project_id, rebuild=builds)
  # A change that may be a member's makes the next build of the app source
  # it is in wait for the owner's review, from this same commit.
  from app import app_source_review
  app_source_review.note_change(db, project_id, actor_key, with_member_edits=with_member_edits)
  return row


def project_change_view(row: models.ProjectChange) -> dict:
  """Return a JSON-native change view safe for HTTP and the raw system SSE."""
  return {
    "id": row.id,
    "kind": row.kind,
    "path": row.path,
    "prior_path": row.prior_path,
    "revision": row.revision,
    # Files changed together share it: one transaction is all of them.
    "txn_id": row.txn_id,
    "actor_key": row.actor_key,
    "display_name": row.display_name,
    "created_at": row.created_at.isoformat() if row.created_at else None,
  }
