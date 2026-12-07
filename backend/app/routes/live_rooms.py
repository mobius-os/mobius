"""Live rooms over a WebSocket: ``/api/apps/{app_id}/live/{room}``.

The trust model, admission limits and delivery rules live in
``app/live_rooms.py``; this module authorizes sockets and speaks the wire
protocol. Like the project change stream, the bearer travels in the first
frame rather than the URL, so it never lands in access logs.

Wire protocol (JSON text frames; binary frames are a protocol violation):

  client, first frame within HELLO_TIMEOUT_S:
    {"t":"hello","token":<bearer>,"public":bool?,"name":str?,"max":int?}
    ``token`` is this app's frame token (role owner) or a public-app token
    for its current publication (role guest). ``public`` picks the public
    room of that name; guests must set it. ``max`` sizes a room its first
    owner member creates (2..16, default 8). Nothing is relayed and no room
    is touched before the hello is authorized.
  server -> client
    {"t":"welcome","you":{id,name,role},"members":[{id,name,role}],"max":n,"public":bool}
    {"t":"presence","members":[{id,name,role}]}   (the whole current roster)
    {"t":"msg","from":id,"role":role,"data":<any>}
  client -> server
    {"t":"send","data":<any>,"to":[id,...]?}   (``to`` omitted = everyone else)
    {"t":"sync"}                               (ask for the roster again)

Close codes are the ``CLOSE_*`` constants in ``app/live_rooms.py``. Access
is checked again every ``RECHECK_S`` and when the bearer expires, with the
same check as the hello; a member that fails it leaves the room at once and
is closed with ``CLOSE_UNAUTHORIZED``. Stopping publication therefore ends
every guest's session within ``RECHECK_S``.

Origin is not checked: app frames are opaque (``Origin: null``) on every
site, and the bearer, never ambient, is the authority.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
import time

from fastapi import APIRouter, HTTPException, WebSocket
from starlette.websockets import WebSocketDisconnect, WebSocketState

from app import auth, deps
from app.agent_roles import AgentKey
from app.database import SessionLocal
from app.live_rooms import (
  CLOSE_BAD_REQUEST,
  CLOSE_TOO_LARGE,
  CLOSE_UNAUTHORIZED,
  GUEST,
  MAX_DIRECT_TARGETS,
  MAX_MESSAGE_BYTES,
  OWNER,
  Grant,
  LiveRefusal,
  Member,
  hub,
)

router = APIRouter(tags=["live-rooms"])

HELLO_TIMEOUT_S = 10.0
RECHECK_S = 15.0
_ROOM = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")


def authorize(token: str, app_id: int) -> Grant:
  """The grant ``token`` holds in ``app_id``'s rooms; ``HTTPException`` if none.

  Only two bearers qualify: this app's own frame token (``owner``) and a
  public-app token for the app's current publication (``guest``). Each is
  resolved through the same dependency the app's HTTP routes use, so
  sign-out, uninstall, consent and publication changes all apply.
  """
  payload = auth.decode_access_token(token) if token else None
  if not payload:
    raise HTTPException(401, "Valid app token required.")
  # AgentKeyScope refuses agent keys on WebSockets, but reads only the
  # header and ?token=, never this hello.
  if AgentKey.from_claims(payload) is not None:
    raise HTTPException(403, "An agent key cannot join a live room.")
  scope = payload.get("scope")
  with SessionLocal() as db:
    if scope == "app" and payload.get("app_id") == app_id:
      deps.resolve_owner_or_app(token, db)
      role = OWNER
    elif scope == "public_app":
      deps.resolve_public_app_token(token, db, expected_app_id=app_id)
      role = GUEST
    else:
      raise HTTPException(401, "Valid app token required.")
  expires = payload.get("exp")
  return Grant(
    app_id=app_id,
    role=role,
    bearer=hashlib.sha256(token.encode("utf-8")).hexdigest()[:24],
    expires_at=float(expires) if isinstance(expires, (int, float)) else math.inf,
  )


async def _read(ws: WebSocket) -> tuple[dict, int]:
  """The next client frame as a JSON object and its size in UTF-8 bytes;
  ``LiveRefusal`` on a protocol violation."""
  message = await ws.receive()
  if message["type"] == "websocket.disconnect":
    raise WebSocketDisconnect(message.get("code", 1000))
  text = message.get("text")
  if text is None:
    raise LiveRefusal(CLOSE_BAD_REQUEST)
  # Characters never outnumber UTF-8 bytes, so the cheap check goes first.
  size = len(text.encode("utf-8")) if len(text) <= MAX_MESSAGE_BYTES else len(text)
  if size > MAX_MESSAGE_BYTES:
    raise LiveRefusal(CLOSE_TOO_LARGE)
  try:
    value = json.loads(text, parse_constant=_reject_constant)
  except (ValueError, RecursionError):
    raise LiveRefusal(CLOSE_BAD_REQUEST) from None
  if not isinstance(value, dict):
    raise LiveRefusal(CLOSE_BAD_REQUEST)
  return value, size


def _reject_constant(name: str):
  raise ValueError(f"{name} is not JSON")


def _targets(to: object) -> list[str] | None:
  """No `to` means everyone else; anything else must name member ids.

  A malformed `to` is refused rather than read as "everyone": a message meant
  for one member must never reach the whole room.
  """
  if to is None:
    return None
  if not isinstance(to, list) or not all(isinstance(t, str) for t in to):
    raise ValueError("to must be a list of member ids")
  return to[:MAX_DIRECT_TARGETS]


async def _receive(ws: WebSocket, member: Member) -> None:
  """Relay the member's frames; ends only by raising."""
  while True:
    frame, size = await _read(ws)
    if not member.allow(size):
      continue  # over budget: shed, never queue
    kind = frame.get("t")
    if kind == "send":
      try:
        hub.relay(member, frame.get("data"), _targets(frame.get("to")))
      except (ValueError, RecursionError):
        raise LiveRefusal(CLOSE_BAD_REQUEST) from None
    elif kind == "sync":
      member.owe_roster()


async def _deliver(ws: WebSocket, member: Member) -> int:
  while (frame := await member.next_frame()) is not None:
    await ws.send_text(frame)
  return member.close_code


async def _guard(token: str, grant: Grant) -> int:
  """Return ``CLOSE_UNAUTHORIZED`` once the bearer expires or is revoked."""
  while True:
    # One second past expiry, so the expired bearer is certain to fail.
    await asyncio.sleep(min(RECHECK_S, max(0.0, grant.expires_at - time.time()) + 1))
    try:
      await asyncio.to_thread(authorize, token, grant.app_id)
    except HTTPException:
      return CLOSE_UNAUTHORIZED


async def _serve(ws: WebSocket, member: Member, token: str) -> int | None:
  """Run one member until it leaves (None) or must be closed (a code)."""
  tasks = [
    asyncio.ensure_future(_receive(ws, member)),
    asyncio.ensure_future(_deliver(ws, member)),
    asyncio.ensure_future(_guard(token, member.grant)),
  ]
  try:
    done, _pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
  finally:
    # Not awaited: awaiting here while the server cancels this handler would
    # turn its cancellation into an error (as project_change_stream does).
    for task in tasks:
      task.cancel()
  outcomes = [(task, task.exception()) for task in tasks if task in done]
  for task, error in outcomes:
    if isinstance(error, LiveRefusal):
      return error.code
    if error is None:
      return task.result()
  for _task, error in outcomes:
    if not isinstance(error, (WebSocketDisconnect, OSError, RuntimeError)):
      raise error
  return None  # the socket went away mid-read or mid-send


async def _close(ws: WebSocket, code: int) -> None:
  if ws.client_state == WebSocketState.CONNECTED:
    try:
      await ws.close(code=code)
    except (RuntimeError, OSError, WebSocketDisconnect):
      pass  # the client closed first


@router.websocket("/api/apps/{app_id}/live/{room}")
async def live_room(ws: WebSocket, app_id: int, room: str) -> None:
  await ws.accept()
  try:
    hello, _size = await asyncio.wait_for(_read(ws), HELLO_TIMEOUT_S)
  except asyncio.TimeoutError:
    await _close(ws, CLOSE_UNAUTHORIZED)
    return
  except LiveRefusal as refusal:
    await _close(ws, refusal.code)
    return
  except WebSocketDisconnect:
    return
  token = hello.get("token")
  if hello.get("t") != "hello" or not isinstance(token, str) or not token:
    await _close(ws, CLOSE_UNAUTHORIZED)
    return
  if not _ROOM.fullmatch(room):
    await _close(ws, CLOSE_BAD_REQUEST)
    return
  try:
    grant = await asyncio.to_thread(authorize, token, app_id)
  except HTTPException:
    await _close(ws, CLOSE_UNAUTHORIZED)
    return
  try:
    member = hub.join(
      grant, room, public=hello.get("public") is True,
      name=hello.get("name"), max_members=hello.get("max"),
    )
  except LiveRefusal as refusal:
    await _close(ws, refusal.code)
    return
  try:
    code = await _serve(ws, member, token)
  finally:
    hub.leave(member)
  if code is not None:
    await _close(ws, code)
