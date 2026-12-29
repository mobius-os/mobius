"""Chat route: stop the active agent subprocess."""

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app import guest_requests, schemas
from app.chat import interrupt_turn_for_guest, stop_chat_tree
from app.database import get_db
from app.deps import (
  get_owner_chat_embed_or_guest_principal, is_chat_guest,
  Principal, reject_cross_site, is_owner_input_principal,
  require_chat_embed_operation, require_nondelegated_owner_control,
)
from app.resource_access import require_active_chat_access

router = APIRouter(prefix="/api/chat", tags=["chat"])


@router.post("/stop", dependencies=[Depends(reject_cross_site)])
async def chat_stop(
  body: schemas.ChatStopRequest,
  db: Session = Depends(get_db),
  principal: Principal = Depends(get_owner_chat_embed_or_guest_principal),
):
  """Stops the agent subprocess and settles the chat's queue.

  The owner's typed messages stay queued until the owner sends; rows an app or
  a browser guest queued go with the Stop (`HoldPending`).
  `cleared_pending_cids` is always `[]`: an older cached client resends only
  what it lists, so the queue is never sent twice during a rolling upgrade.

  Once the chat stopped, Stop cancels its direct helpers that are still
  working, each with everything below it, and lists them in
  `cancelled_delegations`. Every helper below the chat is held: nothing starts
  it again by itself and no result wakes the chat until someone resumes it.

  A per-chat Stop that ended the chat's run and settled its queue also
  returns `stop_receipt: {chat_id, run_id}`, the chat's latest run at Stop's
  serialized boundary (`None` if it never ran). It certifies only that run:
  later work (an owner send, a Wait firing, a helper result) runs under
  another run id. An app binds its cancellation to that run, not to a status
  read after this response. The global sweep, an unconfirmed Stop, and a Stop
  that could not hold the queue or close the run return `stop_receipt: None`
  (`ChatStopOutcome`).
  """
  require_nondelegated_owner_control(principal)
  if principal.scope == "app":
    raise HTTPException(status_code=403, detail="App token is not valid here.")
  require_chat_embed_operation(principal, "chat:stop")
  if principal.scope == "chat_embed" and not body.chat_id:
    raise HTTPException(status_code=403, detail="Embedded chat id is required.")
  if body.chat_id:
    require_active_chat_access(db, body.chat_id, principal)
  if is_chat_guest(principal):
    # A guest's Stop ends the turn running now and nothing else.
    guest_requests.allow_only(body, guest_requests.STOP_ALLOWED)
    outcome = await interrupt_turn_for_guest(body.chat_id, db=db)
    db.rollback()
    return {"stopped": outcome.stopped, "cleared_pending_cids": [],
            "cancelled_delegations": [], "stop_receipt": None}
  # This route is the owner's explicit Stop. Planned restart draining bypasses
  # it and therefore leaves durable child tasks parked/resumable.
  outcome = await stop_chat_tree(
    body.chat_id or None, db=db,
    actor="owner" if is_owner_input_principal(principal) else "agent",
    actor_id=principal.run_id or principal.chat_id or principal.embed_session_id,
  )
  db.rollback()
  return {
    "stopped": outcome.chat.stopped,
    "cleared_pending_cids": [],
    "cancelled_delegations": outcome.cancelled,
    "stop_receipt": outcome.chat.receipt,
  }
