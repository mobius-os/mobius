"""Run-bound saves of the working agent's chat note (``save_checkpoint``)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from app import chat_queue, models, project_history, settled
from app.broadcast import get_system_broadcast
from app.chat_continuity import apply_checkpoint, note_path, write_note
from app.chat_titles import renamed_event
from app.chat_writer import AuthorizeCheckpoint, await_ack, get_writer
from app.config import get_settings
from app.database import SessionLocal
from app.deps import Principal, get_agent_principal, reject_cross_site


router = APIRouter(tags=["chat-continuity"])

# What each refusal code from ``AuthorizeCheckpoint`` means to the agent that
# was refused, so a 409 is a one-read diagnosis.
_STALE_RUN_REASONS = {
  "chat_inactive": "the chat is no longer active",
  "run_unknown": "this run is not recorded for the chat",
  "run_not_running": "this run is no longer marked running",
  "run_not_owner": "the server no longer holds this run as the chat's owner (for example after a restart)",
  "run_not_latest": "a newer run exists for this chat",
}


class CheckpointBody(BaseModel):
  model_config = ConfigDict(extra="forbid")

  title: str | None = Field(default=None, max_length=200)
  # Distinct names, not plain summary/digest: chats keep the prompt they
  # started with, so a save written for an older field meaning is refused
  # by name instead of landing in the wrong layer.
  chat_summary: str | None = None
  digest_entry: str | None = None
  # Names this turn's version in its project's history (``project_history``).
  project_change: str | None = Field(default=None, max_length=500)


def _save_note(data_dir: str, chat_id: str, body: CheckpointBody) -> dict | None:
  with SessionLocal() as db:
    chat = db.get(models.Chat, chat_id)
    if chat is None:
      return None
    path = note_path(data_dir, chat_id)
    try:
      existing = path.read_text(encoding="utf-8")
    except FileNotFoundError:
      existing = None
    write_note(path, apply_checkpoint(
      existing, name=chat.title or "",
      summary=(body.chat_summary or "").strip() or None,
      digest=(body.digest_entry or "").strip() or None,
    ))
    return renamed_event(chat)


class CheckpointRefused(Exception):
  """The chat's live-run check refused a save; ``str()`` is the agent-facing reason."""


async def save_checkpoint(chat_id: str, run_token: str, body: CheckpointBody) -> None:
  """Apply one save from the chat's live run to its note and name.

  The one application path for a chat-note block (``app.silent_chat_note``)
  and this module's run-bound route, so both validate and store identically.
  The per-chat transition lock serializes saves with each other and with
  deletion; the writer admits only the chat's current run.
  """
  title = " ".join((body.title or "").split()) or None
  project_change = " ".join((body.project_change or "").split())
  if not (title or project_change or (body.chat_summary or "").strip() or (body.digest_entry or "").strip()):
    return
  async with chat_queue.get_transition_lock(chat_id):
    result = await await_ack(get_writer().submit(AuthorizeCheckpoint(
      chat_id=chat_id, run_token=run_token, title=title,
    )))
    if result.get("status") != "ok":
      reason = _STALE_RUN_REASONS.get(result.get("reason"), "it is not the chat's live run")
      raise CheckpointRefused(f"This run can no longer save this chat: {reason}.")
    if project_change:
      project_history.name_turn(chat_id, project_change)
      if not (title or (body.chat_summary or "").strip() or (body.digest_entry or "").strip()):
        return  # only the project's: a member's private chat gets no note among the owner's
    renamed = await settled.run_settled(
      _save_note, get_settings().data_dir, chat_id, body,
    )
  if renamed is not None and result.get("title_applied"):
    get_system_broadcast().publish(renamed)


@router.post(
  "/api/chat/continuity/checkpoints",
  status_code=204,
  dependencies=[Depends(reject_cross_site)],
)
async def checkpoint_chat(
  body: CheckpointBody,
  principal: Principal = Depends(get_agent_principal),
):
  """Apply one save from the chat's live run (see ``save_checkpoint``)."""
  try:
    await save_checkpoint(principal.chat_id or "", principal.run_id or "", body)
  except CheckpointRefused as exc:
    raise HTTPException(status_code=409, detail=str(exc)) from None
  return None
