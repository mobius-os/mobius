"""Saved owner approvals, using the ordinary question/answer lifecycle.

Creation acknowledges a committed card, never an approval. The agent ends its
turn after this receipt; the existing answer queue owns the continuation.
There is no human timeout, held request, new table, or approval executor.
"""

from __future__ import annotations

import json
from copy import deepcopy
from typing import Annotated, Literal
from uuid import NAMESPACE_URL, uuid5

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.orm import Session

from app import transcript_rows
from app import chat_queue, key_request_cards, key_vault, models, questions, secure_inputs
from app.chat_event_sink import get_active_sink
from app.database import get_db
from app.deps import Principal, get_agent_run_principal, reject_cross_site, require_update_repair_dispatch
from app.owner_input import publish_owner_input_changed
from app.resource_access import get_active_chat_for_principal
from app.agent_work_claims import claim_work

router = APIRouter(prefix="/api/chats", tags=["owner-approvals"])

# The turn's closing message travels with the card that ends the turn, so it
# reaches the owner as reliably as the card itself. It is not card identity:
# an identical retry with reworded prose addresses the same saved card, and the
# first saved message is kept, so a retry can never revise what the owner read.
CLOSING_MESSAGE_MAX_CHARS = 20_000
ClosingMessage = Annotated[str | None, Field(max_length=CLOSING_MESSAGE_MAX_CHARS)]


class ApprovalOption(BaseModel):
  model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
  label: str = Field(min_length=1, max_length=100)
  description: str = Field(min_length=1, max_length=500)
  on_answer: Literal["resume", "close"] | None = None


class ApprovalRequest(BaseModel):
  model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
  question: str = Field(min_length=1, max_length=2000)
  options: list[ApprovalOption] = Field(min_length=2, max_length=3)
  work_key: str = Field(min_length=3, max_length=256)
  message: ClosingMessage = None

  @model_validator(mode="after")
  def unique_options(self):
    if len({option.label for option in self.options}) != len(self.options):
      raise ValueError("approval options must have distinct labels")
    return self


class QuestionSpec(BaseModel):
  model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
  id: str | None = Field(default=None, min_length=1, max_length=80)
  header: str | None = Field(default=None, min_length=1, max_length=80)
  question: str = Field(min_length=1, max_length=2000)
  options: list[ApprovalOption] = Field(default_factory=list, max_length=3)

  @model_validator(mode="after")
  def distinct_option_labels(self):
    # A saved answer is the chosen label text bound to its option identity, so
    # two options with one label would make the answer ambiguous.
    if len({option.label for option in self.options}) != len(self.options):
      raise ValueError("question options must have distinct labels")
    return self


class QuestionRequest(BaseModel):
  model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
  questions: list[QuestionSpec] = Field(min_length=1, max_length=10)
  message: ClosingMessage = None

  @model_validator(mode="after")
  def distinct_questions(self):
    ids = [q.id or f"question-{index}" for index, q in enumerate(self.questions, 1)]
    if len(set(ids)) != len(ids):
      raise ValueError("question ids must be distinct")
    if len({q.question for q in self.questions}) != len(self.questions):
      raise ValueError("question prompts must be distinct")
    return self

  def canonical_payload(self) -> dict:
    grouped = len(self.questions) > 1
    return {"questions": [
      {
        **question.model_dump(exclude_none=True),
        "id": question.id or f"question-{index}",
        "header": question.header or (
          f"Question {index}" if grouped else "Your choice"
        ),
      }
      for index, question in enumerate(self.questions, 1)
    ]}


class RestartRequest(BaseModel):
  """The server, not the caller, derives the exact restart action."""

  model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
  message: ClosingMessage = None


class KeyRequest(BaseModel):
  """An agent's ask to use a key on sites; the vault validates the fields."""

  model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
  key: str = Field(min_length=1, max_length=64)
  # The vault keeps at most this much of a reason (MAX_REASON).
  reason: str = Field(min_length=1, max_length=300)
  sites: list[dict] = Field(default_factory=list, max_length=20)
  inject: dict | None = None
  # The parts a new key is pasted as (names, labels, secrecy; never values).
  parts: list[dict] | None = Field(default=None, max_length=8)
  message: ClosingMessage = None


class TurnEndRequest(BaseModel):
  model_config = ConfigDict(extra="forbid")
  receipt_id: str = Field(min_length=1, max_length=64)


@router.post("/{chat_id}/turn-end", dependencies=[Depends(reject_cross_site)])
async def end_codex_turn(
  chat_id: str,
  body: TurnEndRequest,
  principal: Principal = Depends(get_agent_run_principal),
  db: Session = Depends(get_db),
):
  """Post-tool rendezvous: interrupt before the completed tool resumes Codex.

  Only a saved card or recorded question this exact run produced ends it.
  """
  from app.runner_registry import RunnerKind, registry

  if principal.chat_id != chat_id:
    raise HTTPException(403, "Agent run belongs to another chat.")
  get_active_chat_for_principal(db, chat_id, principal, load_fields=())
  sink = get_active_sink(chat_id)
  handle = registry.get_handle(chat_id, RunnerKind.CODEX_SDK)
  if (sink is None or sink.run_token != principal.run_id
      or not sink.ends_turn(body.receipt_id) or handle is None):
    raise HTTPException(409, "This turn did not produce that turn-ending result.")
  db.close()  # No database connection is needed while waiting on the provider.
  interrupt = handle.begin_finish_after_owner_card()
  try:
    if interrupt is not None:
      await interrupt
    else:
      await handle.wait_for_owner_card_end()
  except Exception as exc:
    raise HTTPException(503, "Could not end the turn.") from exc
  return {"ended": handle.owner_card_requested}


@router.post("/{chat_id}/question", dependencies=[Depends(reject_cross_site)])
async def request_question(
  chat_id: str,
  body: QuestionRequest,
  principal: Principal = Depends(get_agent_run_principal),
  db: Session = Depends(get_db),
):
  return await save_owner_question(
    chat_id, body.canonical_payload(), principal, db, closing_message=body.message,
  )


@router.post("/{chat_id}/approval", dependencies=[Depends(reject_cross_site)])
async def request_approval(
  chat_id: str,
  body: ApprovalRequest,
  principal: Principal = Depends(get_agent_run_principal),
  db: Session = Depends(get_db),
):
  public_body = body.model_dump(exclude={"work_key", "message"}, exclude_none=True)
  work_key = body.work_key
  if principal.app_agent is not None:
    # A confined agent's claim stays inside its own app (or project) and
    # chat, so it can never reserve owner work another chat is about to do.
    work_key = f"{principal.app_agent.subject}:chat:{chat_id}:{work_key}"
  return await save_owner_question(chat_id, {
    "questions": [{"id": "approval", "header": "Approval", **public_body}],
    "action_key": work_key,
  }, principal, db, identity_payload=body.model_dump(exclude={"message"}, exclude_none=True),
     approval_work_key=work_key,
     approval_summary=body.question[:500], closing_message=body.message)


def _live_chat_title(db: Session, chat_id: str) -> str | None:
  """``chat_id``'s title as an agent is told it, or None when that chat is deleted."""
  row = db.query(models.Chat.title).filter(
    models.Chat.id == chat_id, models.Chat.deleted_at.is_(None),
  ).first()
  return None if row is None else (row[0] or "Untitled chat")


@router.post("/{chat_id}/key-request", dependencies=[Depends(reject_cross_site)])
async def request_key(
  chat_id: str,
  body: KeyRequest,
  principal: Principal = Depends(get_agent_run_principal),
  db: Session = Depends(get_db),
):
  """Ask the vault; when the owner must answer, save the ask as this turn's card.

  A key the agent may already use where it asked answers at once, with no
  card, and the turn continues.
  """
  from app.routes.keys import agent_asks

  if principal.chat_id != chat_id:
    raise HTTPException(status_code=403, detail="Agent run belongs to another chat.")
  ask = body.model_dump(exclude={"message"}, exclude_none=True)

  answer = await agent_asks(ask, principal)
  if (answer.get("status") == "granted"
      and await key_request_cards.locked_now(answer.get("key") or ask["key"])):
    # Allowed but locked: only the owner's vault password opens it, typed on
    # the Unlock card Möbius draws, never on anything the agent wrote.
    receipt = await save_owner_question(
      chat_id, key_request_cards.unlock_card_payload(
        answer.get("key") or ask["key"], ask.get("reason") or "", ask.get("sites") or [],
      ),
      principal, db, closing_message=body.message,
    )
    return {**receipt, "answer": {**answer, "status": "locked"}}
  if not key_request_cards.needs_owner(answer):
    return {"state": "answered_without_card", "answer": answer}
  waiting = await key_request_cards.waiting_elsewhere(answer, chat_id)
  if waiting is not None:
    # One request per key speaks for every agent; it is answered on the card
    # in the chat that asked, if that chat still shows one, or in Settings ›
    # Keys, which lists every waiting request.
    holder = waiting.get("chat_id")
    title = (_live_chat_title(db, holder)
             if holder and key_request_cards.holds_open_card(db, holder, waiting["id"]) else None)
    return {
      "state": "answered_without_card", "answer": answer,
      "waiting_chat_id": holder if title is not None else None,
      "note": key_request_cards.elsewhere_note(title),
    }
  try:
    receipt = await save_owner_question(
      chat_id, key_request_cards.card_payload(answer),
      principal, db, closing_message=body.message,
    )
  except Exception:
    # The turn stopped, or the card could not be saved: unless this chat
    # still shows a card for it, withdraw this chat's request, so the owner
    # isn't asked for something no agent is waiting on.
    db.rollback()
    try:
      stored = await key_request_cards.stored_request(answer)
    except HTTPException:
      stored = None  # the vault is down: the request shows in Settings › Keys
    if (stored is not None and stored.get("chat_id") == chat_id
        and not key_request_cards.holds_open_card(db, chat_id, answer["id"])):
      await key_vault.withdraw_request(answer["id"], stored.get("ticket"))
    raise
  return {**receipt, "answer": answer}


@router.post("/{chat_id}/restart-request", dependencies=[Depends(reject_cross_site)])
async def request_restart(
  chat_id: str,
  body: RestartRequest,
  principal: Principal = Depends(get_agent_run_principal),
  db: Session = Depends(get_db),
):
  """Save one platform-owned Restart card for a normal activation."""
  if principal.chat_id != chat_id:
    raise HTTPException(status_code=403, detail="Agent run belongs to another chat.")
  require_update_repair_dispatch(db, chat_id)
  from app import restart_ledger
  from app.platform_restart import (
    CONDITION_VERSION,
    pending_restart_paths,
    restart_condition_id,
    uncommitted_restart_paths,
  )

  source_boot_id = restart_ledger.current_boot_id()
  if not source_boot_id:
    raise HTTPException(
      status_code=409,
      detail={
        "code": "platform_source_is_not_loaded",
        "message": "Möbius is not running a restart-loadable platform boot.",
      },
    )
  action_id = restart_condition_id(source_boot_id, principal.run_id)
  requirement = {
    "version": CONDITION_VERSION,
    "source_boot_id": source_boot_id,
    "action_id": action_id,
    "paths": pending_restart_paths(),
  }
  restart_now_id = str(uuid5(NAMESPACE_URL, f"{action_id}:restart-now"))

  def summarize(paths: list[str]) -> str:
    summary = ", ".join(paths[:3])
    if len(paths) > 3:
      summary += f", and {len(paths) - 3} more"
    return summary

  paths = requirement["paths"]
  question = (
    f"Restart to load the tested platform changes in {summarize(paths)}?"
    if paths else "Restart Möbius now?"
  )
  uncommitted = uncommitted_restart_paths()
  if uncommitted:
    question += (
      f" It will also load uncommitted edits in {summarize(uncommitted)}, "
      "which may be another chat's unfinished work."
    )
  question += (
    " This interrupts active turns and Möbius may be unavailable for "
    "tens of seconds."
  )
  payload = {
    "questions": [{
      "id": "restart",
      "header": "Restart Möbius",
      "question": question,
      "options": [
        {
          "id": restart_now_id,
          "label": "Restart now",
          "on_answer": "close",
          "description": "Drain active work and restart once to load the current platform source.",
        },
      ],
    }],
    "platform_action": {
      "version": 2,
      "type": "restart",
      "action_id": action_id,
      "restart_option_id": restart_now_id,
      "requirement": requirement,
      "status": "awaiting_owner",
    },
  }
  return await save_owner_question(
    chat_id,
    payload,
    principal,
    db,
    identity_payload={"type": "request_restart", "source_boot_id": source_boot_id},
    activation_requirement=requirement,
    closing_message=body.message,
  )


async def save_owner_question(
  chat_id: str, payload: dict, principal: Principal, db: Session, *,
  secure_request: dict | None = None, identity_payload: dict | None = None,
  approval_work_key: str | None = None,
  approval_summary: str | None = None,
  activation_requirement: dict | None = None,
  closing_message: str | None = None,
):
  """One save-before-receipt owner for every terminal question card."""
  if principal.chat_id != chat_id:
    raise HTTPException(status_code=403, detail="Agent run belongs to another chat.")
  # An identical retry in the same physical turn addresses the same card,
  # including when the first HTTP response was lost after commit.
  question_id = str(uuid5(NAMESPACE_URL, json.dumps(
    [chat_id, principal.run_id, identity_payload if identity_payload is not None else payload], sort_keys=True,
  )))
  # Every answer path (owner tap, another agent, a quiet close) names an exact
  # saved option rather than inferring it from label text. Platform-derived
  # identities such as Restart's action-bound option are kept.
  payload = deepcopy(payload)
  for question in payload.get("questions", []):
    for index, option in enumerate(question.get("options", [])):
      option.setdefault("id", str(index))
  activation_wait = None
  if activation_requirement is not None:
    wait_id = f"activation-{question_id}"
    action = payload.get("platform_action")
    if not isinstance(action, dict):
      raise HTTPException(500, detail="Restart card action metadata is missing.")
    action["wait_id"] = wait_id
    activation_wait = {
      "id": wait_id,
      "description": "Load the exact committed platform changes",
      "condition_owner": "Möbius startup",
      "condition_json": activation_requirement,
      "root_run_id": None,
      "goal_id": None,
      "linked_question_id": question_id,
    }
  async with chat_queue.get_transition_lock(chat_id):
    async with chat_queue.get_lock(chat_id):
      chat = get_active_chat_for_principal(db, chat_id, principal)
      db.refresh(chat)
      run = db.get(models.ChatRun, principal.run_id)
      sink = get_active_sink(chat_id)
      if (run is None or run.status != "running" or sink is None
          or sink.run_token != principal.run_id):
        raise HTTPException(status_code=409, detail="This agent turn is no longer current.")
      if activation_wait is not None:
        activation_wait["created_by_run_id"] = run.id
        activation_wait["root_run_id"] = run.root_run_id or run.id
        activation_wait["goal_id"] = run.goal_id
      for message in reversed(transcript_rows.history(chat)):
        for block in message.get("blocks") or []:
          if block.get("type") == "question" and block.get("question_id") == question_id:
            if block.get("answers"):
              state = "answered"
            elif chat.pending_question_id == question_id:
              state = "waiting_for_owner"
            else:
              raise HTTPException(status_code=409, detail="This approval is no longer open.")
            return _receipt(
              state, question_id,
              platform_restart=activation_requirement is not None,
            )
      if (chat.pending_question_id is not None or questions.is_waiting(chat_id)
          or secure_inputs.has_open_request(chat_id)):
        raise HTTPException(status_code=409, detail="Answer the open question before asking another.")
      # A rejected/stale card must not mutate workspace ownership. Claim only
      # after the exact run, sink, retry identity, and single-card admission
      # have all passed under the same lifecycle locks. The first chat saves
      # the sole card; a later caller follows the claim and continues cardless.
      # A failed save keeps the claim for the identical retry; the owning
      # Goal's end or chat deletion settles it if no retry comes.
      if approval_work_key is not None:
        try:
          claim = claim_work(
            db,
            owner_id=principal.owner.id,
            chat_id=principal.chat_id,
            run_id=principal.run_id,
            work_key=approval_work_key,
            summary=approval_summary or payload["questions"][0]["question"][:500],
          )
        except ValueError as exc:
          raise HTTPException(409, str(exc)) from exc
        if (claim["state"] == "completed"
            or claim["owner_chat_id"] != principal.chat_id):
          return _approval_follower_result(claim)
      try:
        await sink.publish_question({
          "type": "question",
          "question_id": question_id,
          "response_mode": "continuation",
          **payload,
          **({"message": closing_message} if closing_message else {}),
        }, **(
          {"secure_request": secure_request}
          if secure_request is not None
          else {"activation_wait": activation_wait}
            if activation_wait is not None
            else {}
        ))
      except Exception as exc:
        raise HTTPException(
          status_code=503, detail="Could not save the approval card; retry the same request.",
        ) from exc
      publish_owner_input_changed(chat_id, "question", question_id=question_id)
      return _receipt(
        "waiting_for_owner", question_id,
        platform_restart=activation_requirement is not None,
      )


def _approval_follower_result(claim: dict) -> dict:
  """No card: another chat owns this exact action, or it already completed."""
  if claim["state"] == "completed":
    claim["next_action"] = (
      "No approval card was saved and your turn continues. This exact action "
      "already completed; do not repeat it. Reconcile your Goal with the "
      "recorded outcome."
    )
  else:
    claim["next_action"] = (
      "No approval card was saved and your turn continues. "
      f"{claim['owner_name']} owns this exact action and its approval. Do "
      "not request approval for or perform it yourself. Continue independent "
      "work and settle the overlapping plan task; your Goal stays yours."
    )
    if claim.get("follow_status") in ("followed", "result_owed"):
      claim["next_action"] += (
        " Your open Goal follows this acquisition and will receive its result."
      )
    else:
      claim["next_action"] += (
        " No Goal follow was created ("
        + str(claim.get("follow_status") or "no_open_top_level_goal")
        + "); tell your coordinator if this work belongs to its Goal."
      )
  return claim


def _receipt(
  state: str, question_id: str, *, platform_restart: bool = False,
) -> dict:
  return {
    "state": state,
    "question_id": question_id,
    "next_action": (
      "The turn is over: the card was saved and the response is cut here, so "
      "nothing further can be delivered. This receipt is not "
      "approval and not an answer. The platform handles an eventual Restart "
      "now choice and resumes this work after a later ready boot; the agent "
      "then verifies whether its changes loaded. Do not issue or replay a "
      "restart command."
      if platform_restart else
      "The turn is over: the card was saved and the response is cut here, so nothing "
      "further can be delivered. This receipt is not approval and not an answer. The owner's answer "
      "is saved and normally resumes the chat; explicit close choices need no reply. Do not poll or "
      "wait on a process, and do not perform the proposed action yet."
    ),
  }


@router.post("/{chat_id}/deletion-confirmation", dependencies=[Depends(reject_cross_site)])
async def request_deletion_confirmation(
  chat_id: str,
  principal: Principal = Depends(get_agent_run_principal),
  db: Session = Depends(get_db),
):
  """Save a card asking the owner about the removals the agent's copy held
  back (``deletion_cards``). The receipt is not an answer; see
  settle_deletions."""
  from app import agent_workspaces, deletion_cards
  workspace = agent_workspaces.active(chat_id)
  paths = agent_workspaces.held_deletions(workspace) if workspace is not None else []
  if not paths:
    raise HTTPException(409, detail="No removals are waiting for the owner's OK.")
  action = deletion_cards.deletion_action(paths, agent_workspaces.deletion_digest(paths))
  receipt = await save_owner_question(
    chat_id, deletion_cards.deletion_card_payload(paths, agent_workspaces.removed_earlier(workspace)),
    principal, db,
    identity_payload={"type": "confirm_deletions", "digest": action["digest"]},
  )
  deletion_cards.remember(receipt["question_id"], chat_id, action)
  return receipt


@router.post(
  "/{chat_id}/deletion-confirmation/{question_id}/settle",
  dependencies=[Depends(reject_cross_site)],
)
async def settle_deletions(
  chat_id: str,
  question_id: str,
  principal: Principal = Depends(get_agent_run_principal),
  db: Session = Depends(get_db),
):
  """Carry out the owner's tap on this chat's removal card, once."""
  from app import agent_workspaces, deletion_cards
  if principal.chat_id != chat_id:
    raise HTTPException(403, detail="Agent run belongs to another chat.")
  chat = get_active_chat_for_principal(db, chat_id, principal)
  card = questions.saved_question(chat, question_id)
  db.close()
  if card is None:
    raise HTTPException(404, detail="No removal card with that id in this chat.")
  choice = deletion_cards.chosen(card, question_id, chat_id)
  if choice is None:
    raise HTTPException(403, detail="The owner has not answered this card with a choice, so nothing changed.")
  workspace = agent_workspaces.active(chat_id)
  if workspace is None:
    raise HTTPException(409, detail="This chat is not working in a shared project's workspace now.")
  action, option = choice
  try:
    return await deletion_cards.settle_deletions(question_id, workspace, action, option)
  except deletion_cards.AlreadySettled as done:
    raise HTTPException(409, detail={"message": "This card was already carried out.", "result": done.record})
