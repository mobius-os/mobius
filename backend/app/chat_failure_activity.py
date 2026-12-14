"""Durable, race-safe drawer attention for genuine chat-run failures."""

from sqlalchemy import update
from sqlalchemy.orm import Session

from app import models
from app.chat_visibility import visible_in_owner_drawer


def mark_failed(
  db: Session,
  *,
  chat_id: str,
  run_id: str,
  failed_at,
) -> None:
  """Mark one newly terminal failure inside the caller's transaction.

  Chat-run terminal transitions are serialized by ``chat_writer``, so the
  singleton row can use an ordinary read/update without adding another lock.
  A repeated close for the same exact run is idempotent.
  """
  state = db.get(models.ChatFailureActivity, chat_id)
  if state is None:
    db.add(models.ChatFailureActivity(
      chat_id=chat_id,
      run_id=run_id,
      failed_at=failed_at,
      unseen=True,
    ))
    return
  if state.run_id == run_id:
    return
  state.run_id = run_id
  state.failed_at = failed_at
  state.activity_version = int(state.activity_version or 0) + 1
  state.unseen = True


def mark_seen(db: Session, chat_id: str, seen_through_version: int) -> None:
  """Acknowledge only the failure version the opening shell observed."""
  db.execute(
    update(models.ChatFailureActivity)
    .where(
      models.ChatFailureActivity.chat_id == chat_id,
      models.ChatFailureActivity.activity_version <= seen_through_version,
    )
    .values(unseen=False)
  )


def unseen_versions(db: Session, chat_ids=None) -> dict[str, int]:
  """Return the compact unread-failure projection for owner chat rows.

  Without ``chat_ids`` this answers for every live chat, hidden ones included.
  """
  query = db.query(
    models.ChatFailureActivity.chat_id,
    models.ChatFailureActivity.activity_version,
  ).filter(models.ChatFailureActivity.unseen.is_(True))
  if chat_ids is None:
    query = query.join(
      models.Chat, models.Chat.id == models.ChatFailureActivity.chat_id,
    ).filter(models.Chat.deleted_at.is_(None))
  else:
    ids = [str(chat_id) for chat_id in chat_ids]
    if not ids:
      return {}
    query = query.filter(models.ChatFailureActivity.chat_id.in_(ids))
  return {row.chat_id: row.activity_version for row in query.all()}


def drawer_unseen_chat_ids(db: Session) -> set[str]:
  """Chats with an unseen failure the owner's drawer shows normally.

  Unseen failures are not few: most land on hidden helper and app chats the
  owner never opens, so a caller choosing which chats to add to the drawer's
  row read uses this narrower set (a hidden chat waiting on its owner is added
  for that reason instead).
  """
  rows = db.query(
    models.ChatFailureActivity.chat_id,
    models.Chat.created_by_app_id,
    models.Chat.agent_settings_json,
  ).join(
    models.Chat, models.Chat.id == models.ChatFailureActivity.chat_id,
  ).filter(
    models.ChatFailureActivity.unseen.is_(True),
    models.Chat.deleted_at.is_(None),
  ).all()
  return {row.chat_id for row in rows if visible_in_owner_drawer(row)}
