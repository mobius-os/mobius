"""Durable, bounded project activity used by live collaboration cursors."""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy.orm import Session

from app import models, project_feed


PROJECT_CHANGE_LIMIT = 1000
# How a change names the agent that made it. Everyone in the project reads
# changes, and a chat's title belongs to whoever may open the chat.
PROJECT_AGENT = "Project agent"


def append_project_change(
  db: Session,
  *,
  project_id: str,
  kind: str,
  path: str | None,
  prior_path: str | None = None,
  revision: str | None = None,
  base_revision: str | None = None,
  opened_revision: str | None = None,
  txn_id: str | None = None,
  actor_key: str,
  display_name: str,
  builds: bool = True,
  author_keys: Sequence[str] = (),
) -> models.ProjectChange:
  """Append one path-only event and deterministically retain the latest tail.

  ``builds=False`` records a change that only refreshes screens: an agent's
  edits mid-turn (its workspace steps, ``project_watch``). Its results rebuild
  once the turn settles (its last publish, ``agent_run_completed``), never on
  a half-done step. ``author_keys``: everyone whose edits it holds, when
  ``actor_key`` is only one of them (``project_mutations.Change``)."""
  row = models.ProjectChange(
    project_id=project_id,
    kind=kind,
    path=path,
    prior_path=prior_path,
    revision=revision,
    base_revision=base_revision,
    opened_revision=opened_revision,
    txn_id=txn_id,
    actor_key=actor_key,
    author_keys=list(author_keys) or None,
    display_name=display_name,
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
  app_source_review.note_change(db, project_id, (actor_key, *author_keys))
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
    # Rows from before agents were recorded this way hold the chat's title.
    "display_name": PROJECT_AGENT if row.actor_key.startswith("agent:") else row.display_name,
    "created_at": row.created_at.isoformat() if row.created_at else None,
  }
