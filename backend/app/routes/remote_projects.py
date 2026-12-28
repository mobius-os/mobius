"""Reach a project that lives on another Möbius, from this one.

When this Möbius's owner accepts an @handle invitation from a Möbius that
offers remote projects (``project_handle_invites``), the project stays
there: nothing is copied here. This Möbius reaches it for its owner, so
their browser only ever talks to their own Möbius and never holds the
project-only token.

``/api/remote-projects/{invite}/<path>`` is forwarded to
``https://<host>/api/projects/<project>/<path>`` with that token. The host
decides everything: the token works only for that one project and only
within the member's role, so this side keeps no list of allowed routes and a
new member route works here as soon as the host has it. The target host and
project come from the accepted invitation, never from the request.

``/api/remote-projects/{invite}/changes/stream`` relays the project's change
stream (``project_change_stream`` there): the browser says hello with its
own login, and this side says hello to the host with the token instead.
The owner's login and the invitation are checked again every ``RECHECK_S``
while the relay is open: a bad login closes it with ``CLOSE_UNAUTHORIZED``,
access that ended here (invitation removed, expired, no longer remote) with
``CLOSE_ACCESS_ENDED``. The host's ``CLOSE_TOO_MANY`` is passed on so the
browser backs off.

The host's answers are passed on as they are, with two exceptions: its 401
(the token stopped working) becomes 403, so the browser does not mistake it
for its own login ending, and an unreachable host is a 502 naming whose
Möbius it is.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response, WebSocket
from sqlalchemy.orm import Session
from starlette.websockets import WebSocketDisconnect, WebSocketState

from app import agent_relay, auth, models, remote_project_access, settled
from app.agent_roles import AgentKey
from app.database import SessionLocal, get_db
from app.deps import get_current_owner, reject_cross_site, resolve_project_principal
from app.federation_transport import FederationTransportError, federation_request, federation_websocket
from app.routes.project_change_stream import _origin_allowed
from app.timeutil import now_naive_utc

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/remote-projects", tags=["remote-projects"])

# What one forwarded request or answer may carry. The host's own limits are
# lower for everything a member can send (a file is at most 10 MB).
MAX_REQUEST_BYTES = 32 * 1024 * 1024
MAX_RESPONSE_BYTES = 32 * 1024 * 1024
TIMEOUT_S = 60.0
# If-Match / If-None-Match carry a raw-body save's revision check (the host
# refuses a member's file-bytes save without one). X-Mobius-Transaction names a
# save, so the host recognizes one sent again after its answer was lost.
_REQUEST_HEADERS = ("content-type", "accept", "if-match", "if-none-match", "x-mobius-transaction")
_RESPONSE_HEADERS = ("content-type", "content-disposition", "cache-control", "etag", "last-modified")
_PEER_ERRORS = (FederationTransportError, ValueError, httpx.HTTPError, HTTPException)

HELLO_TIMEOUT_S = 10.0
RECHECK_S = 15.0
CLOSE_UNAUTHORIZED = 4401
CLOSE_ACCESS_ENDED = 4403
CLOSE_TOO_MANY = 4429
CLOSE_UNREACHABLE = 4502


@dataclass(frozen=True)
class Remote:
  host: str
  project_id: str
  handle: str
  token: str

  @property
  def base(self) -> str:
    return f"https://{self.host}/api/projects/{self.project_id}"


def remote_for(db: Session, invite_id: str) -> Remote:
  """The project an accepted invitation opens from its host, or why not."""
  from app.routes.project_handle_invites import _unseal
  row = db.get(models.ReceivedProjectInvite, invite_id)
  if row is None or row.status != "accepted" or not row.remote_project_id:
    raise HTTPException(404, "This project isn't shared with you.")
  if not row.remote_project:
    raise HTTPException(409, f"@{row.from_handle}’s Möbius doesn’t offer remote projects yet.")
  token = _unseal(row.access_token_sealed)
  if not token or (row.access_expires_at is not None and row.access_expires_at <= now_naive_utc()):
    raise HTTPException(410, remote_project_access.ended_message(row.from_handle))
  return Remote(row.from_host, str(row.remote_project_id), row.from_handle, token)


def _clean_path(path: str) -> str:
  segments = path.split("/") if path else []
  if any(segment in ("", ".", "..") for segment in segments):
    raise HTTPException(404, "Not found.")
  return "/" + "/".join(segments) if segments else ""


def _accepted_remote(
  invite_id: str, _: models.Owner = Depends(get_current_owner), db: Session = Depends(get_db),
) -> Remote:
  """The forwarded project, looked up in a worker thread.

  FastAPI runs a plain function dependency off the event loop, so a slow read
  here slows only this request. A forwarded call can take up to a minute, so the
  connection goes back to the pool before it starts.
  """
  try:
    return remote_for(db, invite_id)
  finally:
    db.close()


async def _forward(request: Request, remote: Remote, invite_id: str, path: str) -> Response:
  suffix = _clean_path(path)
  body = await request.body()
  if len(body) > MAX_REQUEST_BYTES:
    raise HTTPException(413, "That is too large to send.")
  headers = {name: request.headers[name] for name in _REQUEST_HEADERS if name in request.headers}
  headers["Authorization"] = f"Bearer {remote.token}"
  if path.split("/", 1)[0] == "guest-chats":
    # The owner's chats there run on this Möbius's subscription.
    await agent_relay.ensure_registered(invite_id)
  try:
    answer = await federation_request(
      request.method, remote.base + suffix, params=list(request.query_params.multi_items()) or None,
      content=body or None, headers=headers, max_response_bytes=MAX_RESPONSE_BYTES,
      response_format="binary", timeout_seconds=TIMEOUT_S,
    )
  except _PEER_ERRORS as exc:
    log.info("remote project %s unreachable: %s", invite_id, type(exc).__name__)
    raise HTTPException(502, f"Couldn’t reach @{remote.handle}’s Möbius. Try again soon.") from exc
  if answer.status_code == 401:
    await settled.run_settled(remote_project_access.end_access, invite_id)
    raise HTTPException(403, remote_project_access.ended_message(remote.handle))
  kept = {name: answer.headers[name] for name in _RESPONSE_HEADERS if name in answer.headers}
  kept.setdefault("cache-control", "no-store")
  return Response(content=answer.content, status_code=answer.status_code, headers=kept)


_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE"]


@router.api_route("/{invite_id}", methods=_METHODS, dependencies=[Depends(reject_cross_site)])
async def forward_project(
  invite_id: str, request: Request, remote: Remote = Depends(_accepted_remote),
):
  return await _forward(request, remote, invite_id, "")


@router.api_route("/{invite_id}/{path:path}", methods=_METHODS, dependencies=[Depends(reject_cross_site)])
async def forward_project_route(
  invite_id: str, path: str, request: Request, remote: Remote = Depends(_accepted_remote),
):
  return await _forward(request, remote, invite_id, path)


# -- the change stream ------------------------------------------------------------

def _owner_remote(token: str, invite_id: str) -> Remote:
  """The remote project, for this Möbius's owner only."""
  if AgentKey.from_claims(auth.decode_access_token(token)) is not None:
    raise HTTPException(403, "An agent key cannot open a change stream.")
  with SessionLocal() as db:
    if not resolve_project_principal(token, db).is_owner:
      raise HTTPException(403, "Only this Möbius’s owner reaches its remote projects.")
    return remote_for(db, invite_id)


def _refusal_code(exc: HTTPException) -> int:
  """4401 only when the browser's own login is not good enough (bad, signed
  out, an agent key, not the owner); 4403 when the remote access ended here:
  the invitation is gone (404), expired (410) or its sender no longer offers
  remote projects (409), none of which a reconnect with the same login fixes."""
  return CLOSE_UNAUTHORIZED if exc.status_code in (401, 403) else CLOSE_ACCESS_ENDED


@router.websocket("/{invite_id}/changes/stream")
async def remote_change_stream(websocket: WebSocket, invite_id: str) -> None:
  """Relay the host's change stream. Same protocol as the host's own:
  the browser's hello carries its login to this Möbius; frames from the host
  are passed on only when they are JSON objects."""
  await websocket.accept()
  if not _origin_allowed(websocket):
    await websocket.close(code=CLOSE_UNAUTHORIZED)
    return
  try:
    hello = json.loads(await asyncio.wait_for(websocket.receive_text(), HELLO_TIMEOUT_S))
    if not isinstance(hello, dict) or hello.get("type") != "hello":
      raise ValueError("bad hello")
    token, after = hello.get("token"), hello.get("after")
    if not isinstance(token, str) or not token or (after is not None and (type(after) is not int or after < 0)):
      raise ValueError("bad hello")
    remote = await asyncio.to_thread(_owner_remote, token, invite_id)
  except HTTPException as exc:
    if websocket.client_state == WebSocketState.CONNECTED:
      await websocket.close(code=_refusal_code(exc))
    return
  except (asyncio.TimeoutError, ValueError, KeyError, TypeError, WebSocketDisconnect):
    if websocket.client_state == WebSocketState.CONNECTED:
      await websocket.close(code=CLOSE_UNAUTHORIZED)
    return
  code = CLOSE_UNREACHABLE
  try:
    async with federation_websocket(f"{remote.base}/changes/stream") as upstream:
      await upstream.send(json.dumps({"type": "hello", "token": remote.token, "after": after}))
      code = await _pump(websocket, upstream, token, invite_id)
  except WebSocketDisconnect:
    return
  except Exception as exc:  # noqa: BLE001 - unreachable, refused or closed: the browser reconnects
    log.info("remote project %s change stream unavailable: %s", invite_id, type(exc).__name__)
  if websocket.client_state == WebSocketState.CONNECTED:
    await websocket.close(code=code)


async def _pump(websocket: WebSocket, upstream, token: str, invite_id: str) -> int:
  """Pass the host's frames on until either side leaves or access here ends.
  Returns the close code for the browser."""
  gone = asyncio.ensure_future(_until_disconnected(websocket))
  guard = asyncio.ensure_future(_guard(token, invite_id))
  try:
    while True:
      frame = asyncio.ensure_future(upstream.recv())
      await asyncio.wait({frame, gone, guard}, return_when=asyncio.FIRST_COMPLETED)
      if gone.done():
        frame.cancel()
        raise WebSocketDisconnect()
      if guard.done():
        frame.cancel()
        code = guard.result()
        if code == CLOSE_ACCESS_ENDED:
          await websocket.send_text(json.dumps({"type": "ended"}))
        return code
      try:
        raw = frame.result()
      except Exception:  # noqa: BLE001 - the host closed the stream
        code = getattr(upstream, "close_code", None)
        if code == CLOSE_TOO_MANY:
          return CLOSE_TOO_MANY
        return CLOSE_ACCESS_ENDED if code in (CLOSE_UNAUTHORIZED, CLOSE_ACCESS_ENDED) else CLOSE_UNREACHABLE
      try:
        message = json.loads(raw) if isinstance(raw, str) else None
      except ValueError:
        message = None
      if not isinstance(message, dict):
        continue
      await websocket.send_text(json.dumps(message))
      if message.get("type") == "ended":
        return CLOSE_ACCESS_ENDED
  finally:
    gone.cancel()
    guard.cancel()


async def _guard(token: str, invite_id: str) -> int:
  """Return the close code once the owner's login or the remote access ends."""
  while True:
    await asyncio.sleep(RECHECK_S)
    try:
      await asyncio.to_thread(_owner_remote, token, invite_id)
    except HTTPException as exc:
      return _refusal_code(exc)


async def _until_disconnected(websocket: WebSocket) -> None:
  while True:
    message = await websocket.receive()
    if message["type"] == "websocket.disconnect":
      return
