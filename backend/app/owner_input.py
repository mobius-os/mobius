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
import time
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Literal
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import or_

from app.broadcast import get_system_broadcast

if TYPE_CHECKING:
  from sqlalchemy.orm import Session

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
  """Continue the work that waited on these questions, closed because the only
  person who could answer them is gone (`owner_input_requests.stage_member_gone`).
  Returns whether a turn started now.

  An answer starts the turn that uses it. A closed question starts nothing by
  itself, so work waiting on it alone would stop without anyone being told.
  Work that something else moves is left to that (`_left_waiting`). As with an
  answer, a running turn or a hold on the chat comes first: the continuation
  waits for it in the queue, where it is dropped if the work was taken up
  meanwhile (`closed_question_blocker`). Turns begin and end under the chat's
  queue lock, so what is read here under it is final.
  """
  if not request_ids:
    return False
  import app.chat_queue as chat_queue
  from app.chat import is_chat_running, is_draining
  from app.chat_start import start_programmatic_chat_turn
  from app.chat_writer import AppendPending, await_ack, get_writer
  try:
    async with chat_queue.get_lock(chat_id):
      left = await asyncio.to_thread(_work_left_waiting, chat_id, list(request_ids))  # unsettled: read-only (the work and what moves it)
      if left is None:
        return False
      if left.held or is_chat_running(chat_id) or is_draining():
        await await_ack(get_writer().submit(AppendPending(
          chat_id=chat_id, run_token="", user_msg=left.message,
        )))
        return False
      message = left.message
      return await start_programmatic_chat_turn(
        chat_id=chat_id, title="Question closed", content=message["content"], provider=left.provider,
        hidden=True, message_kind=message["kind"], continuation_reason=message["continuation_reason"],
        source_work_id=message["source_work_id"], goal_id=message["goal_id"],
      )
  except Exception:
    # A Goal reads Interrupted, with Resume, and the next turn is told of the
    # closed question all the same.
    log.warning("could not continue chat=%s without its answer", chat_id, exc_info=True)
    return False


def closed_question_blocker(db: Session, chat_id: str, message: dict[str, Any]) -> str | None:
  """Why a queued row that continues work after its question closed no longer
  runs: read again when it would start, as the turn it waited for may have
  finished that work, or left it to something else."""
  from app.continuations import continuation_reason

  if continuation_reason(message) != QUESTION_CLOSED_REASON:
    return None
  waiting = _left_waiting(
    db, chat_id, message.get("goal_id"), message.get("source_work_id"), but=message.get("cid"))
  return None if waiting else "taken_up"


@dataclass(frozen=True)
class _LeftWaiting:
  message: dict[str, Any]  # the hidden row that continues the work
  provider: str
  held: bool  # the chat may not start it now


def _work_left_waiting(chat_id: str, request_ids: list[str]) -> _LeftWaiting | None:
  """How to continue the work these closed questions left with no next step:
  the Goal that waited on them, else the plain work that asked."""
  from app import models
  from app.chat import programmatic_start_blocker
  from app.database import SessionLocal
  from app.owner_input_requests import requests_of_goal

  with SessionLocal() as db:
    chat = db.query(models.Chat).filter(
      models.Chat.id == chat_id, models.Chat.deleted_at.is_(None),
    ).first()
    if chat is None:
      return None
    closed = db.query(models.OwnerInputRequest).filter(
      models.OwnerInputRequest.id.in_(request_ids), models.OwnerInputRequest.chat_id == chat_id,
    ).order_by(models.OwnerInputRequest.created_at, models.OwnerInputRequest.id).all()
    goals = db.query(models.ChatGoal).filter_by(chat_id=chat_id, status="open").all()
    waited = [(goal.id, requests_of_goal(db, goal.id, closed)) for goal in goals]
    of_goals = {row.id for _goal, rows in waited for row in rows}
    waited.append((None, [row for row in closed if row.goal_id is None and row.id not in of_goals]))
    for goal_id, rows in waited:
      if not rows or not _left_waiting(db, chat_id, goal_id, rows[-1].created_by_run_id):
        continue
      named = "\n".join(f"- {row.key}: {(row.outcome_json or {}).get('reason')}" for row in rows)
      return _LeftWaiting(
        message={
          "role": "user", "hidden": True, "kind": "continuation", "continuation_reason": QUESTION_CLOSED_REASON,
          "cid": f"question-closed:{rows[-1].id}", "ts": int(time.time() * 1000),
          "source_work_id": rows[-1].created_by_run_id, "goal_id": goal_id,
          "content": (
            "These questions of yours closed without an answer, because the only person who could "
            f"answer them is gone:\n{named}\n{'Your Goal' if goal_id else 'The work you asked them for'} "
            "was waiting on nothing else, so continue it now: ask someone else in this chat or "
            "everyone, or go on without the answer and say what you assumed."
          ),
        },
        provider=chat.provider or "claude", held=bool(programmatic_start_blocker(db, chat_id)),
      )
  return None


def _left_waiting(
  db: Session, chat_id: str, goal_id: str | None, asked_by: str | None, *, but: str | None = None,
) -> bool:
  """Whether nothing moves this Goal, or the plain work of the turn
  ``asked_by``, once a running turn has ended: no other open question, wait,
  helper, hold or queued turn (``but`` is the queued row that asks)."""
  from app import models
  from app.chat_handoffs import goal_handoffs, native_handoffs
  from app.owner_input_requests import open_requests

  if goal_id is not None:
    goal = db.get(models.ChatGoal, goal_id)
    chat = db.get(models.Chat, chat_id)
    if goal is None or goal.status != "open" or chat is None or chat.dismissed_goal_id == goal_id:
      return False
    handoffs = goal_handoffs(db, goal)
  else:
    asking = db.get(models.ChatRun, asked_by) if asked_by else None
    if asking is None:
      return False
    root = asking.root_run_id or asking.id
    still_asked = [row.created_by_run_id for row in open_requests(db, chat_id) if row.goal_id is None]
    if db.query(models.ChatRun.id).filter(
      models.ChatRun.id.in_(still_asked), or_(models.ChatRun.id == root, models.ChatRun.root_run_id == root),
    ).first():
      return False
    handoffs = native_handoffs(db, chat_id, goal_id=None, root_run_id=root)
  handoffs = replace(handoffs, running=False, queued=tuple(cid for cid in handoffs.queued if cid != but))
  return handoffs.next_step_owner.kind == "none"
