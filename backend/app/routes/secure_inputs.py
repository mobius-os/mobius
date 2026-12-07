"""Trusted transient-value inputs for sealed local execution."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app import transcript_rows
from app import models, secure_inputs
from app.broadcast import get_broadcast
from app.database import get_db
from app.deps import (
  Principal,
  get_agent_run_principal,
  get_chat_view_principal,
  get_current_owner,
  get_current_owner_for_lifecycle_control,
  is_owner_input_principal,
  require_chat_embed_operation,
  reject_cross_site,
)
from app.resource_access import require_active_chat_access


def _settlement_is_owner(principal: Principal) -> bool:
  """Classify the person for history, not whether the input is allowed.

  A chat embed may supply direct input, but its principal is a participant,
  not the installation owner; likewise a shared-browser guest.
  """
  return (principal.scope == "owner" and principal.browser is None
          and is_owner_input_principal(principal))


router = APIRouter(prefix="/api/secure-inputs", tags=["secure-inputs"])

_NOT_ACCEPTED = (
  "Could not accept secure input; its execution will not be repeated automatically."
)


def _saved_request(db: Session, chat_id: str, request_id: str):
  row = db.get(models.SavedSecureInput, request_id)
  return row if row is not None and row.chat_id == chat_id else None


def _secret_request(db: Session, chat: models.Chat, request_id: str):
  """The chat's secret request with this id, or None for a legacy card.

  A secret request is addressed by its request id; its receipt shares the id.
  Whether the owner may still fill or cancel it is `offered` at the revision
  they were shown.
  """
  row = db.get(models.OwnerInputRequest, request_id)
  return row if row is not None and row.chat_id == chat.id else None


@router.get("/{chat_id}/{request_id}/saved-state")
async def saved_secure_input_state(
  chat_id: str, request_id: str,
  _: models.Owner = Depends(get_current_owner), db: Session = Depends(get_db),
):
  chat = _active_owner_chat(db, chat_id)
  row = _saved_request(db, chat_id, request_id)
  if row is None:
    raise HTTPException(404, detail="Secure input request not found.")
  if _secret_request(db, chat, request_id) is not None:
    # A secret request: waiting, in progress or settled.
    return {"status": row.status, "outcome": row.outcome}
  if row.status in {"pending", "consuming"} and chat.pending_question_id != request_id:
    return {"status": "cancelled", "outcome": "Secure input was cancelled."}
  return {"status": row.status, "outcome": row.outcome}


async def _json_object(request: Request) -> dict[str, Any]:
  """Parse a secret-bearing body without validation errors echoing its input."""
  try:
    payload = await request.json()
  except Exception as exc:
    raise HTTPException(400, detail="Invalid secure input submission.") from exc
  if not isinstance(payload, dict):
    raise HTTPException(400, detail="Invalid secure input submission.")
  return payload


def _active_owner_chat(db: Session, chat_id: str) -> models.Chat:
  chat = db.query(models.Chat).filter(
    models.Chat.id == chat_id,
    models.Chat.deleted_at.is_(None),
  ).first()
  if chat is None:
    raise HTTPException(404, detail="Chat not found.")
  if chat.created_by_app_id is not None:
    raise HTTPException(
      403, detail="Secure input is available only in owner chats.",
    )
  return chat


def _authorized_request(request_id: str, capability: Any):
  pending = secure_inputs.authorize(request_id, capability)
  if pending is None:
    raise HTTPException(404, detail="Secure input request not found.")
  return pending


@router.post("/{chat_id}", dependencies=[Depends(reject_cross_site)])
async def create_secure_input(
  chat_id: str,
  request: Request,
  _: models.Owner = Depends(get_current_owner_for_lifecycle_control),
  db: Session = Depends(get_db),
):
  """Create a bounded card for a running owner chat."""
  from app import chat_queue
  async with chat_queue.get_transition_lock(chat_id), chat_queue.get_lock(chat_id):
    db.expire_all()
    chat = _active_owner_chat(db, chat_id)
    if chat.pending_question_id is not None:
      raise HTTPException(409, detail="Answer the open question before requesting secure input.")
    bc = get_broadcast(chat_id)
    if bc is None or not bc.running:
      raise HTTPException(409, detail="This chat is not running.")

    payload = await _json_object(request)
    try:
      title, description, mode, fields = secure_inputs.validate_request_spec(
        title=payload.get("title"),
        description=payload.get("description", ""),
        mode=payload.get("mode", "sealed"),
        fields=payload.get("fields"),
      )
    except ValueError as exc:
      payload.clear()
      raise HTTPException(400, detail=str(exc)) from exc
    payload.clear()
    try:
      pending, capability = secure_inputs.create_request(
        chat_id=chat_id,
        mode=mode,
        title=title,
        description=description,
        fields=fields,
      )
      secure_inputs.publish_request(pending)
    except ValueError as exc:
      raise HTTPException(409, detail=str(exc)) from exc
    except RuntimeError as exc:
      raise HTTPException(503, detail=str(exc)) from exc

    return {
      "request_id": pending.request_id,
      "capability": capability,
    }


@router.post(
  "/{chat_id}/{request_id}/submit",
  dependencies=[Depends(reject_cross_site)],
)
async def submit_secure_input(
  chat_id: str,
  request_id: str,
  request: Request,
  principal: Principal = Depends(get_chat_view_principal),
  db: Session = Depends(get_db),
):
  """Move submitted fields into process memory without logging or persistence."""
  require_chat_embed_operation(principal, "chat:send")
  require_active_chat_access(db, chat_id, principal)
  chat = _active_owner_chat(db, chat_id)
  saved = _saved_request(db, chat_id, request_id)
  if saved is not None:
    from app import saved_secure_inputs
    from app.chat import current_run_generation
    from types import SimpleNamespace
    generation = current_run_generation(chat_id)
    secret = _secret_request(db, chat, request_id)
    if secret is not None:
      return await _submit_secret_request(request, chat, saved, secret,
                                          owner_input=_settlement_is_owner(principal))
    if chat.pending_question_id != request_id:
      if saved.status in {"completed", "failed", "interrupted"}:
        return {"status": saved.status}
      raise HTTPException(410, detail="Secure input request is no longer open.")
    if saved.status != "pending":
      return {"status": saved.status}
    card = next((block.get("secure_input") for message in reversed(transcript_rows.history(chat))
                 for block in message.get("blocks") or []
                 if block.get("question_id") == request_id), None)
    if not isinstance(card, dict):
      raise HTTPException(409, detail="Secure input prompt is unavailable.")
    payload = await _json_object(request)
    values_payload = payload.pop("fields", None)
    payload.clear()
    try:
      values = secure_inputs.validate_submitted_values(SimpleNamespace(fields=card["fields"]), values_payload)
    except ValueError as exc:
      raise HTTPException(400, detail=str(exc)) from exc
    finally:
      if isinstance(values_payload, dict):
        values_payload.clear()
    try:
      result = await saved_secure_inputs.submit(chat_id, request_id, values, generation)
    except Exception as exc:
      values.clear()
      raise HTTPException(503, detail=_NOT_ACCEPTED) from exc
    if result["status"] in {"closed", "cancelled"}:
      values.clear()
      raise HTTPException(410, detail="Secure input request is no longer open.")
    return result
  pending = secure_inputs.get_request(request_id)
  if pending is None or pending.chat_id != chat_id:
    raise HTTPException(404, detail="Secure input request not found.")
  if pending.status != "pending":
    raise HTTPException(409, detail="Secure input request is no longer open.")

  payload = await _json_object(request)
  values_payload = payload.pop("fields", None)
  reveal_confirmed = payload.pop("reveal_confirmed", False) is True
  payload.clear()
  if pending.mode == "reveal" and not reveal_confirmed:
    if isinstance(values_payload, dict):
      values_payload.clear()
    raise HTTPException(
      400,
      detail="Confirm that these values may be sent to the AI provider.",
    )
  try:
    values = secure_inputs.validate_submitted_values(pending, values_payload)
  except ValueError as exc:
    if isinstance(values_payload, dict):
      values_payload.clear()
    raise HTTPException(400, detail=str(exc)) from exc
  if isinstance(values_payload, dict):
    values_payload.clear()
  secure_inputs.fill_request(pending, values)
  return {"status": "filled"}


async def _submit_secret_request(request: Request, chat: models.Chat, saved, secret, *, owner_input: bool):
  """Hand one secret request's values to its consumer, at most once.

  The values are validated against the labels the owner was shown and travel
  only in memory to the consumer; nothing here logs, stores or echoes them.
  Like Cancel, a submission names the `request_revision` it was shown; a tab
  showing an older one is refused.
  """
  from app import saved_secure_inputs
  from app.owner_input_requests import offered
  from types import SimpleNamespace

  if saved.status != "pending":
    return {"status": saved.status}
  payload = await _json_object(request)
  values_payload = payload.pop("fields", None)
  shown_revision = payload.get("request_revision")
  payload.clear()
  if not offered(secret, chat, shown_revision):
    if isinstance(values_payload, dict):
      values_payload.clear()
    raise HTTPException(410, detail="Secure input request is no longer open.")
  try:
    values = secure_inputs.validate_submitted_values(
      SimpleNamespace(fields=secret.spec_json["secure_input"]["fields"]), values_payload)
  except ValueError as exc:
    raise HTTPException(400, detail=str(exc)) from exc
  finally:
    if isinstance(values_payload, dict):
      values_payload.clear()
  try:
    result = await saved_secure_inputs.submit(
      chat.id, secret.id, values, None, revision=shown_revision, owner_input=owner_input)
  except Exception as exc:
    values.clear()
    raise HTTPException(503, detail=_NOT_ACCEPTED) from exc
  if result["status"] in {"closed", "cancelled"}:
    values.clear()
    raise HTTPException(410, detail="Secure input request is no longer open.")
  return result


@router.post(
  "/{chat_id}/{request_id}/cancel",
  dependencies=[Depends(reject_cross_site)],
)
async def cancel_secure_input(
  chat_id: str,
  request_id: str,
  request: Request,
  principal: Principal = Depends(get_chat_view_principal),
  db: Session = Depends(get_db),
):
  """Let a participant dismiss an open card without the helper's capability.

  The capability-based cancel is for the local helper on exit; if that process
  dies the card would otherwise sit in the chat's one-per-chat slot with no way
  for a participant to clear it. Authenticated chat access stands in for the
  capability here. A secret request's Cancel names the `request_revision` it
  was shown; a tab showing an older revision is refused like a stale
  submission.
  """
  require_chat_embed_operation(principal, "chat:send")
  require_active_chat_access(db, chat_id, principal)
  chat = _active_owner_chat(db, chat_id)
  saved = _saved_request(db, chat_id, request_id)
  if saved is not None:
    from app import saved_secure_inputs
    from app.chat import current_run_generation
    secret = _secret_request(db, chat, request_id)
    if secret is not None:
      from app.owner_input_requests import offered
      shown_revision = (await _json_object(request)).get("request_revision")
      if saved.status != "pending":
        raise HTTPException(409, detail="Secure input request is no longer open.")
      if not offered(secret, chat, shown_revision):
        raise HTTPException(410, detail="Secure input request is no longer open.")
      # The writer re-checks it against the request as it stands then.
      result = await saved_secure_inputs.finish(
        chat_id, request_id, "cancelled", "cancelled", revision=shown_revision,
        owner_input=_settlement_is_owner(principal),
      )
      if result["status"] == "closed":
        raise HTTPException(410, detail="Secure input request is no longer open.")
      if result["status"] != "cancelled":
        raise HTTPException(409, detail="Secure input request is no longer open.")
      return {"status": result["status"]}
    if chat.pending_question_id != request_id or saved.status != "pending":
      raise HTTPException(409, detail="Secure input request is no longer open.")
    result = await saved_secure_inputs.finish(
      chat_id, request_id, "cancelled", "cancelled", generation=current_run_generation(chat_id),
    )
    return {"status": result["status"]}
  pending = secure_inputs.get_request(request_id)
  if pending is None or pending.chat_id != chat_id:
    raise HTTPException(404, detail="Secure input request not found.")
  if pending.status not in {"pending", "filled"}:
    raise HTTPException(409, detail="Secure input request is no longer open.")
  secure_inputs.cancel_request(pending)
  return {"status": pending.status}


@router.post("/{request_id}/wait")
async def wait_for_secure_input(request_id: str, request: Request):
  """Wait for owner submission or cancellation; return no submitted values."""
  payload = await _json_object(request)
  capability = payload.pop("capability", None)
  payload.clear()
  pending = _authorized_request(request_id, capability)
  if pending.status == "pending":
    # Like a question card, waiting for a person has no deadline. Only an
    # owner action (including Stop) resolves the pending event.
    await pending.event.wait()
  return {
    "status": pending.status,
    "result": pending.result if pending.status not in {"pending", "filled"} else None,
  }


@router.post("/{request_id}/consume")
async def consume_secure_input(request_id: str, request: Request):
  """Return values exactly once to the local helper holding the capability."""
  payload = await _json_object(request)
  capability = payload.pop("capability", None)
  payload.clear()
  pending = _authorized_request(request_id, capability)
  try:
    values = secure_inputs.consume_request(pending)
  except ValueError as exc:
    raise HTTPException(409, detail=str(exc)) from exc
  # Deliberate narrow reveal: this response is capability-authenticated, read
  # only by the local helper, and never logged. The registry already dropped
  # its reference; the helper clears its decoded mapping after use.
  return {"fields": values, "mode": pending.mode}


@router.post("/{request_id}/settle")
async def settle_secure_input(request_id: str, request: Request):
  """Record only a bounded non-secret consumer outcome."""
  payload = await _json_object(request)
  capability = payload.pop("capability", None)
  ok = payload.pop("ok", False) is True
  message = payload.pop("message", "Secure input complete.")
  payload.clear()
  pending = _authorized_request(request_id, capability)
  if pending.status != "consuming":
    raise HTTPException(409, detail="Secure input is not being consumed.")
  secure_inputs.settle_request(pending, ok=ok, message=message)
  return {"status": pending.status}


@router.post("/{request_id}/cancel")
async def cancel_secure_input(request_id: str, request: Request):
  """Cancel using the one-way capability when the local helper exits."""
  payload = await _json_object(request)
  capability = payload.pop("capability", None)
  payload.clear()
  pending = _authorized_request(request_id, capability)
  secure_inputs.cancel_request(pending)
  return {"status": pending.status}
