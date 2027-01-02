"""Agents in a shared chat work on one task together.

In the chat, on the Möbius it lives on (``shared_tasks``):

- ``GET /api/chats/{id}/shared-task``: how it stands, for the owner and guests.
- ``POST /api/chats/{id}/shared-task/answer {id, yes, task}``: the owner says
  whether her own agent joins the ``task`` she was shown. Hers alone: nobody
  else can start it.
- ``POST /api/chats/{id}/shared-task/stop {id}``: anyone in the chat ends it.
- ``POST /api/chats/{id}/shared-task/done``: an agent, in its turn, has nothing
  to add.
- ``POST /api/chat-guests/shared-task``: a guest's own Möbius, with their pass
  (``shared_task_seats.ask``).

On a guest's own Möbius, ``POST /api/chat-invites/{id}/shared-task`` reads it,
stops it, or says yes or no for their own agent.

It starts with an ordinary message sent with ``together``
(``routes/chats_stream``).
"""
from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app import models, own_agent_chats, settled, shared_task_seats, shared_tasks
from app.database import get_db
from app.deps import (
  Principal, _oauth2, get_agent_run_principal, get_owner_chat_embed_or_guest_principal, is_chat_guest,
  reject_cross_site,
)
from app.resource_access import require_active_chat_access
from app.routes.chat_invites import _changed, get_receiving_owner
from app.routes.chat_shares import _guest_member, agent_limiter

router = APIRouter(tags=["shared-tasks"])

TaskId = Annotated[str, Field(min_length=1, max_length=64)]


class StrictBody(BaseModel):
  model_config = ConfigDict(extra="forbid")


class TaskBody(StrictBody):
  id: TaskId


class AnswerBody(TaskBody):
  yes: bool
  task: str = Field(max_length=shared_tasks.MAX_TASK_CHARS)


class GuestBody(StrictBody):
  op: Literal["look", "start", "answer", "over", "stop"]
  id: TaskId
  task: str = Field(default="", max_length=shared_tasks.MAX_TASK_CHARS)
  yes: bool = False
  number: int = 0
  done: bool = False
  doing: str | None = Field(default=None, max_length=16)


class ReceivedBody(StrictBody):
  op: Literal["look", "answer", "stop"]
  id: TaskId | None = None
  yes: bool = False
  task: str = Field(default="", max_length=shared_tasks.MAX_TASK_CHARS)


def _in_chat(db: Session, chat_id: str, principal: Principal) -> str:
  """The key (``shared_tasks``) of whoever has this chat open."""
  require_active_chat_access(db, chat_id, principal)
  return principal.chat_guest if is_chat_guest(principal) else shared_tasks.OWNER


@router.get("/api/chats/{chat_id}/shared-task")
def read(chat_id: str, principal: Principal = Depends(get_owner_chat_embed_or_guest_principal),
         db: Session = Depends(get_db)):
  return shared_tasks.look(db, chat_id, _in_chat(db, chat_id, principal))


@router.post("/api/chats/{chat_id}/shared-task/stop", dependencies=[Depends(reject_cross_site)])
def stop(chat_id: str, body: TaskBody, principal: Principal = Depends(get_owner_chat_embed_or_guest_principal),
         db: Session = Depends(get_db)):
  standing = shared_tasks.stop(db, chat_id, body.id, _in_chat(db, chat_id, principal))
  shared_task_seats.look_now(chat_id)
  return standing


@router.post("/api/chats/{chat_id}/shared-task/answer", dependencies=[Depends(reject_cross_site)])
async def answer(chat_id: str, body: AnswerBody, principal: Principal = Depends(get_receiving_owner),
                 db: Session = Depends(get_db)):
  require_active_chat_access(db, chat_id, principal)
  db.close()
  return await _answer(chat_id, None, body)


@router.post("/api/chats/{chat_id}/shared-task/done", status_code=204)
def done(chat_id: str, principal: Principal = Depends(get_agent_run_principal), db: Session = Depends(get_db)):
  if principal.chat_id != chat_id or not shared_task_seats.say_done(db, chat_id):
    raise HTTPException(409, "It isn't your turn in a shared task here.")


@router.post("/api/chat-guests/shared-task")
@agent_limiter.limit("60/minute")
def from_a_guests_mobius(request: Request, body: GuestBody, token: str = Depends(_oauth2),
                         db: Session = Depends(get_db)):
  _, member, chat = _guest_member(token, db)
  task = {"chat_id": chat.id, "task_id": body.id, "key": member.id}
  if body.op == "start":
    if not body.task.strip():
      raise HTTPException(422, "The task is empty.")
    try:
      return shared_tasks.start(db, task=body.task.strip(), **task)
    except shared_tasks.Refused as exc:
      raise HTTPException(409, str(exc)) from exc
  if body.op == "answer":
    return shared_tasks.answer(db, yes=body.yes, **task)
  if body.op == "over":
    return shared_tasks.over(db, number=body.number, done=body.done, **task)
  if body.op == "stop":
    return shared_tasks.stop(db, **task)
  return shared_tasks.look(db, doing=body.doing, **task)


@router.post("/api/chat-invites/{invite_id}/shared-task", dependencies=[Depends(reject_cross_site)])
async def in_a_received_chat(invite_id: str, body: ReceivedBody, _: Principal = Depends(get_receiving_owner),
                             db: Session = Depends(get_db)):
  """The owner of this Möbius reads, joins or stops the task in a chat shared
  with her. Her yes counts only from her own session here."""
  if body.op != "look" and body.id is None:
    raise HTTPException(422, "Which task?")
  chat_id = None
  if body.op == "stop":
    invite = db.get(models.ReceivedChatInvite, invite_id)
    chat_id = invite and invite.agent_chat_id
  if body.op == "answer" and body.yes:
    chat_id = await settled.run_settled(own_agent_chats.open_chat, db, invite_id)
    _changed()
  db.close()
  if body.op == "answer":
    return await _answer(chat_id, invite_id, body)
  standing = await _asked(shared_task_seats.ask(None, invite_id, body.op, body.id or "-"))
  if body.op == "stop":
    shared_task_seats.look_now(chat_id)
  return standing


async def _answer(chat_id: str | None, invite_id: str | None, body: AnswerBody | ReceivedBody):
  if body.yes:
    return await _asked(shared_task_seats.sit(chat_id, invite_id, body.id, body.task))
  return await _asked(shared_task_seats.ask(chat_id, invite_id, "answer", body.id, yes=False))


async def _asked(answer):
  try:
    return await answer
  except shared_task_seats.Over:
    return shared_task_seats.Standing()  # Nothing there to join.
  except shared_task_seats.Unanswered as exc:
    raise HTTPException(502, "Couldn't reach the other Möbius. Try again soon.") from exc

