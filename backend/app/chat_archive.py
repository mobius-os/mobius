"""Owner chat archiving: filing a chat away without touching its history.

An archived chat stays a complete, working chat. Archiving never stops a run,
cancels a wait, releases a claim, or expires anything; it only moves the chat
from the drawer's Recents to its Archived section and out of the recent-chat
continuity new sessions receive. That is the difference from deletion, which
ends the chat's work and starts a recovery window.

Ordinary archive state changes belong to the owner's explicit archive/restore
actions, and to the owner sending a message into an archived chat (which restores
it, the way replying to an archived conversation brings it back elsewhere).
Narrow completion owners may also mark a resolver for filing after its
authoritative update transaction succeeds, or a chat explicitly opted into
one-shot filing after successful Goal completion. That outcome usually lands
mid-turn, while the chat still has to report it and may still ask the owner
something, so they never archive directly: the marked chat stays in Recents
until it has finished (``_is_finished``), and the minute sweep then files it.
The owner writing in or pinning a marked chat takes it back into use and drops the
mark; answering its question or resuming its turn is part of finishing and keeps it.
Ordinary turns, failed or held Goals, agents, helpers, waits, and app activity
do not archive a chat.
"""

import asyncio

from app import drawer_pins, models
from app.broadcast import get_system_broadcast
from app.database import SessionLocal
from app.timeutil import now_naive_utc
from sqlalchemy import Text, cast
from sqlalchemy.orm import Session

# Agent-settings marker of a chat whose job succeeded and that is filed once it
# has finished. Archiving by any path consumes it, so a restored chat stays put.
FILE_WHEN_FINISHED = "archive_when_finished"


def publish_archive_changed(chat: models.Chat) -> None:
  """Tell every open shell to re-read this one chat's row."""
  get_system_broadcast().publish(
    {"type": "chat_archive_changed", "chatId": str(chat.id)}
  )


def archive_chat(db: Session, chat: models.Chat) -> None:
  """Archive ``chat`` and unpin it; already-archived chats keep their stamp.

  Pinned is a promise to keep something in view, which contradicts filing it
  away, so archiving clears the pin inside the drawer's shared pin boundary.
  Restoring does not re-pin.
  """
  if chat.archived_at is not None:
    return
  with drawer_pins.serialized_write():
    _stage_archived(chat)
    db.commit()
  publish_archive_changed(chat)


def _stage_archived(chat: models.Chat) -> None:
  """Caller holds the drawer pin lock through commit and publishes afterward."""
  chat.archived_at = now_naive_utc()
  chat.pinned_at = None
  _set_marker(chat, False)


def is_marked(chat: models.Chat) -> bool:
  """Whether the chat will be filed once it has finished."""
  from app.chat_visibility import coerce_agent_settings
  return coerce_agent_settings(chat.agent_settings_json).get(FILE_WHEN_FINISHED) is True


def _set_marker(chat: models.Chat, marked: bool) -> None:
  from app.chat_visibility import coerce_agent_settings
  if is_marked(chat) == marked:
    return
  settings = coerce_agent_settings(chat.agent_settings_json)
  settings = {key: value for key, value in settings.items() if key != FILE_WHEN_FINISHED}
  if marked:
    settings[FILE_WHEN_FINISHED] = True
  chat.agent_settings_json = settings or None


def unarchive_chat(db: Session, chat: models.Chat) -> None:
  """Return an archived chat to Recents at its existing activity position."""
  if chat.archived_at is None:
    return
  chat.archived_at = None
  db.commit()
  publish_archive_changed(chat)


def restore_on_accepted_input(
  chat: models.Chat, requested: bool, *, typed: bool = False,
) -> None:
  """Join an accepted owner input's writer transaction; never commit here.

  The writer calls this only after its command's duplicate and validation
  gates. The route publishes the drawer change after the writer ack. ``typed``
  is a message the owner wrote, as opposed to an answer the chat asked for.
  """
  if not requested:
    return
  if chat.archived_at is not None:
    chat.archived_at = None
  if typed:
    _set_marker(chat, False)


def keep_pinned_chat(db: Session, chat: models.Chat) -> None:
  """Drop the mark of a chat the owner pins, inside the pin's transaction.

  Caller holds the drawer pin lock and has already written the pin, so this
  reads the settings as committed and no other write can land before the commit.
  """
  db.flush()
  db.refresh(chat, ["agent_settings_json"])
  _set_marker(chat, False)


def stage_file_when_finished(chat: models.Chat) -> None:
  """Mark a chat whose job succeeded, inside the caller's transaction.

  Caller holds the drawer pin lock through commit, which serializes this with
  the other writers of a chat's filing state.
  """
  if chat.deleted_at is None and chat.archived_at is None:
    _set_marker(chat, True)


def stage_file_after_goal_completion(db: Session, chat_id: str) -> None:
  """Consume a one-shot opt-in in the successful Goal transaction.

  Nothing here marks a turn, failed Goal, or stopped Goal as success.
  """
  from app.chat_visibility import coerce_agent_settings

  chat = db.get(models.Chat, chat_id)
  if chat is None:
    return
  settings = coerce_agent_settings(chat.agent_settings_json)
  if settings.get("archive_on_goal_complete") is not True:
    return
  chat.agent_settings_json = {
    key: value for key, value in settings.items() if key != "archive_on_goal_complete"
  } or None
  stage_file_when_finished(chat)


def _marked_chat_ids() -> list[str]:
  with SessionLocal() as db:
    return [row.id for row in db.query(models.Chat.id).filter(
      models.Chat.deleted_at.is_(None),
      models.Chat.archived_at.is_(None),
      cast(models.Chat.agent_settings_json, Text).contains(FILE_WHEN_FINISHED),
    )]


async def archive_finished_chats() -> list[str]:
  """File every marked chat that has finished; the rest wait for a later sweep.

  Finding the marked chats reads every chat, so that runs in a worker thread.
  """
  marked = await asyncio.to_thread(_marked_chat_ids)
  return [chat_id for chat_id in marked if _archive_if_finished(chat_id)]


def _archive_if_finished(chat_id: str) -> bool:
  """Runs on the event loop without awaiting, so no turn can start between the
  check and the commit."""
  with SessionLocal() as db:
    with drawer_pins.serialized_write():
      chat = db.get(models.Chat, chat_id)
      if (chat is None or chat.deleted_at is not None or not is_marked(chat)
          or not _is_finished(db, chat)):
        return False
      _stage_archived(chat)
      db.commit()
    publish_archive_changed(chat)
  return True


def _is_finished(db: Session, chat: models.Chat) -> bool:
  """Whether nothing is left to happen in this chat, on either side.

  Its last turn completed, no message is queued, the owner owes it no answer
  (a "Not now" keeps the question open) and it owes the owner none, no Wait or
  helper will resume it, and its Goal is settled. A failed or stopped turn is
  not a finish: the owner should still see it.
  """
  from app import run_state, secure_inputs
  from app.chat import is_chat_busy
  from app.chat_waits import outstanding_waits_for_chat
  from app.delegations import background_helper_chat_ids

  last = run_state.latest_run(db, chat.id)
  if last is None or last.status != "completed" or is_chat_busy(db, chat):
    return False
  if chat.pending_messages or chat.pending_question_id is not None:
    return False
  if secure_inputs.has_open_request(chat.id):
    return False
  request = models.OwnerInputRequest
  unsettled = request.status == "open"
  if last.ended_at is not None:
    # An answer given after the last turn is still owed its own turn.
    unsettled |= (request.status == "answered") & (request.answered_at > last.ended_at)
  if db.query(request.id).filter(request.chat_id == chat.id, unsettled).first() is not None:
    return False
  if outstanding_waits_for_chat(db, chat.id) or background_helper_chat_ids(db, [chat.id]):
    return False
  goal = db.query(models.ChatGoal.status).filter(
    models.ChatGoal.chat_id == chat.id,
  ).order_by(models.ChatGoal.created_at.desc(), models.ChatGoal.id.desc()).first()
  return goal is None or goal.status not in ("open", "stopped")
