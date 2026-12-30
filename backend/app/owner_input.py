"""Shell-level contract for chats waiting on their owner.

Owner-input events carry state only: the kind of interaction that is waiting
and, for durable questions, the exact id used by the question lifecycle.
Secure field metadata and values stay on the chat-scoped secure-input channel.

A saved owner-input card is also the single source of its owner notification:
the platform sends it once when the card is committed, so agents never send
their own "needs your answer" push. Open requests are pushed when a turn end
shows them, and only for a request revision the owner has not been shown
(`owner_input_requests.stage_turn_end_show`).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from typing import Any, Literal
from uuid import NAMESPACE_URL, uuid5

from app.broadcast import get_system_broadcast

log = logging.getLogger(__name__)

OwnerInputKind = Literal["question", "secure_input"]
_QUESTION_ID_UNSET = object()


def publish_owner_input_changed(
  chat_id: str,
  input_kind: OwnerInputKind | None,
  *,
  question_id: str | None | object = _QUESTION_ID_UNSET,
) -> None:
  """Tell every shell whether a chat is waiting for owner involvement.

  ``questionId`` is optional rather than always nullable. Question producers
  include it so the shell can patch the durable question projection; secure
  inputs omit it so they never overwrite an unrelated question lifecycle.
  Open requests publish ``inputKind`` alone: they never travel as
  ``questionId``, which the shell treats as the barring card that locks the
  composer.
  """
  event = {
    "type": "chat_owner_input_changed",
    "chatId": chat_id,
    "inputKind": input_kind,
  }
  if question_id is not _QUESTION_ID_UNSET:
    event["questionId"] = question_id
  from app import project_guest_chats
  if project_guest_chats.is_member_chat(chat_id):
    return  # a project member answers in their own chat; the owner never sees it
  get_system_broadcast().publish(event)


OWNER_INPUT_NOTIFICATION_TITLE = "Möbius needs your answer"
_OWNER_INPUT_NOTIFICATION_TAG = "owner-input"
_BODY_MAX = 80


def _card_summary(questions: Sequence[dict[str, Any]]) -> str | None:
  """The first question's prompt, shortened for a lock-screen line."""
  for question in questions:
    text = str(
      question.get("question") or question.get("text") or question.get("header") or ""
    ).strip()
    if text:
      return text if len(text) <= _BODY_MAX else text[:_BODY_MAX - 1].rstrip() + "…"
  return None


async def notify_owner_requests(chat_id: str, shown: Sequence[dict[str, Any]]) -> None:
  """Push the requests a turn end showed the owner for the first time at
  their revision. The notification id names exactly those revisions, so a
  repeated turn end never pushes them twice."""
  identity = ",".join(sorted(f"{item['id']}@{item['revision']}" for item in shown))
  await notify_owner_input_card(
    chat_id, f"requests:{chat_id}:{identity}",
    [{"question": item["prompt"]} for item in shown],
  )


async def notify_owner_input_card(
  chat_id: str, question_id: str, questions: Sequence[dict[str, Any]],
) -> None:
  """Send the one owner notification for a newly saved owner-input card.

  The notification id derives from the card's question id, so the card owns
  exactly one history row however often its save path runs. The stable tag
  lets a newer card's push replace an older one from the same chat on the
  device. Presence suppression in ``push`` keeps it quiet while the owner is
  already watching the chat.
  """
  from app import models, push
  from app.database import SessionLocal

  with SessionLocal() as db:
    owner_id = db.query(models.Owner.id).scalar()
    if owner_id is None or db.get(models.ProjectGuestChat, chat_id) is not None:
      return  # a project member's own chat is not the owner's to answer
    await push.notify_owner_async(
      db,
      owner_id,
      title=OWNER_INPUT_NOTIFICATION_TITLE,
      body=_card_summary(questions),
      source_type="agent",
      source_id=chat_id,
      target=f"/shell/?chat={chat_id}&focus=question",
      tag=_OWNER_INPUT_NOTIFICATION_TAG,
      notification_id=str(uuid5(NAMESPACE_URL, f"owner-input:{question_id}")),
    )


# How the turn below names why it runs (`ContinuationCard`).
QUESTION_CLOSED_REASON = "question_closed"


async def continue_without_answer(chat_id: str, request_ids: Sequence[str]) -> bool:
  """Continue the Goal that these questions, closed because the only person
  who could answer them is gone (`owner_input_requests.stage_member_gone`),
  were the last next step of. Returns whether a turn started.

  An answer starts the turn that uses it. A closed question starts nothing by
  itself, so a Goal waiting on it alone would stop without anyone being told.
  Anything else that moves the Goal keeps it: another open question, a wait, a
  helper, a hold, or a running turn, which settles the Goal as it ends. A
  turn's end decides that under the chat's queue lock, so what is read here
  under the same lock is final.
  """
  if not request_ids:
    return False
  import app.chat_queue as chat_queue
  from app.chat import is_chat_running
  from app.chat_start import start_programmatic_chat_turn
  try:
    async with chat_queue.get_lock(chat_id):
      if is_chat_running(chat_id):
        return False
      stranded = await asyncio.to_thread(_goal_left_waiting, chat_id, list(request_ids))  # unsettled: read-only (the Goal and what moves it)
      if stranded is None:
        return False
      return await start_programmatic_chat_turn(
        chat_id=chat_id, hidden=True, message_kind="continuation",
        continuation_reason=QUESTION_CLOSED_REASON, **stranded,
      )
  except Exception:
    # The Goal reads Interrupted, with Resume, and its next turn is told of
    # the closed question all the same.
    log.warning("could not continue chat=%s without its answer", chat_id, exc_info=True)
    return False


def _goal_left_waiting(chat_id: str, request_ids: list[str]) -> dict[str, Any] | None:
  """The start of the turn that continues this chat's open Goal, when these
  closed requests were its and nothing else moves it now."""
  from app import models
  from app.chat import programmatic_start_blocker
  from app.chat_handoffs import goal_handoffs
  from app.database import SessionLocal
  from app.goal_plans import paused_goal_run
  from app.owner_input_requests import requests_of_goal

  with SessionLocal() as db:
    chat = db.query(models.Chat).filter(
      models.Chat.id == chat_id, models.Chat.deleted_at.is_(None),
    ).first()
    if chat is None or programmatic_start_blocker(db, chat_id):
      return None
    run = paused_goal_run(db, chat_id)
    goal = db.get(models.ChatGoal, run.goal_id) if run is not None and run.goal_id else None
    if goal is None or goal.status != "open" or goal_handoffs(db, goal).next_step_owner.kind != "none":
      return None
    closed = requests_of_goal(db, goal.id, db.query(models.OwnerInputRequest).filter(
      models.OwnerInputRequest.id.in_(request_ids),
      models.OwnerInputRequest.chat_id == chat_id,
    ).order_by(models.OwnerInputRequest.created_at, models.OwnerInputRequest.id).all())
    if not closed:
      return None
    named = "\n".join(f"- {row.key}: {(row.outcome_json or {}).get('reason')}" for row in closed)
    return {
      "title": "Question closed", "provider": chat.provider or "claude",
      "source_work_id": run.id, "goal_id": goal.id,
      "content": (
        "These questions of yours closed without an answer, because the only person who could "
        f"answer them is gone:\n{named}\nYour Goal was waiting on nothing else, so continue it "
        "now: ask someone else in this chat or everyone, or go on without the answer and say what "
        "you assumed."
      ),
    }
