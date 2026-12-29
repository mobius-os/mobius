"""Open your chats in a remote project from your own Möbius.

A member's chat in a remote project (``remote_projects``) lives on the
host and opens in the ordinary embedded chat frame. That frame calls the
host's chat routes with the chat-only session the host's
``app-chat-embeds/session`` exchange returns (``routes/chat_embed``). Its
browser only ever talks to this Möbius, so this side passes those calls on:

``POST /api/remote-project-chats/{invite}/relay`` (this Möbius's owner)
  returns ``root``, the path the frame uses in place of ``/api``, for an
  hour.

``/api/remote-project-chats/{invite}/{key}/<path>``
  is forwarded to ``https://<host>/api/<path>`` with the frame's own
  bearer, and the answer is streamed back as it arrives, so a reply shows
  word by word. Images and file links carry ``key`` in their path, which is
  why it is a path segment and not a header.

The frame is an opaque sandbox holding only the host's session, so this
side cannot authenticate it with its owner's login. ``key`` is what makes the
route usable only from its owner's screen: it is signed by this Möbius for
one invitation and expires, and only the owner can get one. A request with
any other key never leaves this Möbius. The host still decides everything
else: the session works only for that one chat and only within its role.
This side never adds the member's project token here.

Two things are this Möbius's own rather than the host's. The session
exchange's ``theme`` is replaced with this Möbius's, so the chat looks like
the screen around it. And the model picker's three reads (the model list,
which providers are signed in, and the owner's picker preferences) are
answered here, never forwarded: the member's runs are paid for by this
Möbius's own subscription (``agent_relay``), so these are the models they can
use. For the same reason, an action in the frame that asks for AI work in one
of the owner's chats (a message, an answer, a condense: ``RUN_ACTIONS``) is
noted, for the invitation the frame opened, before it is passed on
(``agent_relay.record_owner_action``): the host may start runs on this
Möbius's subscription only in a chat its owner asked for one in lately, under
the membership the host's relay belongs to. Anything else, such as reading a
chat or pausing its work, opens nothing.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app import agent_relay, frame_relay, models, settled
from app.database import get_db
from app.deps import get_current_owner, reject_cross_site
from app.federation_transport import federation_stream
from app.routes.auth import provider_statuses
from app.routes.remote_projects import MAX_REQUEST_BYTES, _clean_path, remote_for
from app.routes.settings import get_model_prefs, list_model_registry

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/remote-project-chats", tags=["remote-project-chats"])

KEY_TTL_S = frame_relay.KEY_TTL_S
_PURPOSE = "remote-project-chat"


def relay_key(invite_id: str, *, now: float | None = None) -> tuple[str, int]:
  """A key for one invitation's chat calls, and when it expires (epoch seconds)."""
  return frame_relay.relay_key(_PURPOSE, invite_id, now=now)


def key_valid(invite_id: str, key: str, *, now: float | None = None) -> bool:
  return frame_relay.key_valid(_PURPOSE, invite_id, key, now=now)


@router.post("/{invite_id}/relay", dependencies=[Depends(reject_cross_site)])
def open_relay(
  invite_id: str,
  _: models.Owner = Depends(get_current_owner),
  db: Session = Depends(get_db),
):
  """Where the owner's chat frame sends its calls for this remote project."""
  remote_for(db, invite_id)
  key, expires = relay_key(invite_id)
  return {"root": f"/api/remote-project-chats/{invite_id}/{key}", "expires_at": expires}


async def _own_answer(suffix: str, request: Request, db: Session) -> dict | None:
  """This Möbius's answer to one of the model picker's reads, or None for
  any other call."""
  if request.method != "GET":
    return None
  if suffix == "/models":
    owner = db.query(models.Owner).first()
    refresh = request.query_params.get("refresh") == "true"
    return (await list_model_registry(refresh=refresh, _=owner)).model_dump()
  if suffix == "/auth/providers/status":
    return await provider_statuses(for_owner=False)
  if suffix == "/owner/model-prefs":
    return get_model_prefs(owner=db.query(models.Owner).first())
  return None


# The chat calls, after ``/chats/<id>/``, by which the owner asks for AI work
# there. Each one ends in a run or a summary on this Möbius's subscription.
RUN_ACTIONS = frozenset({"messages", "input-requests/answers", "question-answers", "compact"})


def _acted_in(method: str, suffix: str) -> str | None:
  """The chat a call from the frame asks for AI work in, or None."""
  segments = suffix.split("/")
  if (
    method == "POST" and len(segments) > 3 and segments[1] == "chats"
    and len(segments[2]) <= 64 and "/".join(segments[3:]) in RUN_ACTIONS
  ):
    return segments[2]
  return None


@router.api_route("/{invite_id}/{key}/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def forward_chat_call(invite_id: str, key: str, path: str, request: Request, db: Session = Depends(get_db)):
  if not key_valid(invite_id, key):
    raise HTTPException(403, "Open this chat from your own Möbius again.")
  remote = remote_for(db, invite_id)
  suffix = _clean_path(path)
  own = await _own_answer(suffix, request, db)
  if own is not None:
    return JSONResponse(own, headers={"cache-control": "no-store"})
  # A reply can stream for many minutes; hold no database connection.
  db.close()
  body = await request.body()
  if len(body) > MAX_REQUEST_BYTES:
    raise HTTPException(413, "That is too large to send.")
  chat_id = _acted_in(request.method, suffix)
  if chat_id:
    # Before the host hears of it: the run it starts asks for its ticket at once.
    await settled.run_settled(agent_relay.record_owner_action, invite_id, chat_id)
  return await frame_relay.forward(
    request, host=remote.host, suffix=suffix, body=body,
    unreachable=HTTPException(502, f"Couldn’t reach @{remote.handle}’s Möbius. Try again soon."),
    what=f"remote project chat {invite_id}", stream=federation_stream,
  )
