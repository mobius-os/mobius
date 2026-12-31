"""Push a project's changes to everyone working on it, as they happen.

``/api/projects/{id}/changes/stream`` is a WebSocket carrying exactly what
the polling route ``GET /changes`` serves (``projects.change_page``): change
-log entries after a cursor, never file contents (clients read those through
the file API). The change log stays the source of truth; this only removes
the wait between a change and a client's next look.

Protocol (JSON text frames):

- client, first frame within ``HELLO_TIMEOUT_S``:
  ``{"type": "hello", "token": "...", "after": <cursor or null>}``. The
  token travels in the frame, not the URL, so it never lands in access logs;
  it is the same owner or project-scoped bearer the HTTP routes accept, but
  never an agent key, which no WebSocket accepts.
- server: ``{"type": "changes", "cursor", "changes", "truncated"}`` at once
  (a ``null`` ``after`` only establishes the cursor, as with polling), then
  whenever the log moves past the cursor. Clients keep the highest cursor
  and ignore entries at or below it, so a duplicate or reordered frame
  changes nothing; ``truncated`` asks for a full refresh as with polling.
- server: ``{"type": "touched", "topics": [...]}`` when something other
  than files changed (``project_feed.TOPICS``: chats, members, results), so
  the client reads those again. A hint only; nothing is lost without it.
- server: ``{"type": "ping"}`` every ``PING_S`` so proxies keep it open.
- server closes with ``CLOSE_ACCESS_ENDED`` when access ends (membership
  removed, token revoked, project deleted), ``CLOSE_UNAUTHORIZED`` for a bad
  hello, ``CLOSE_TOO_MANY`` above the per-person connection limit.

Wakes come from ``project_feed`` on every committed change-log row; a
``SAFETY_S`` check bounds any wake that is lost. Access is checked again on
every wake and every safety check, so removing someone closes their streams
within moments (``project_feed.wake`` on removal makes it immediate).

A browser's Origin must be this Möbius (or absent, as for another Möbius's
server-side client); cross-site pages cannot open a stream with a token
they could not have read anyway, but the check keeps the rule plain.
"""

from __future__ import annotations

import asyncio
import json
import logging
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, WebSocket
from starlette.websockets import WebSocketDisconnect, WebSocketState

from app import auth, project_feed
from app.agent_roles import AgentKey
from app.config import get_settings
from app.database import SessionLocal
from app.deps import resolve_project_principal

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/projects", tags=["project-change-stream"])

HELLO_TIMEOUT_S = 10.0
SAFETY_S = 15.0
PING_S = 25.0
MAX_STREAMS_PER_PERSON = 12
CLOSE_UNAUTHORIZED = 4401
CLOSE_ACCESS_ENDED = 4403
CLOSE_TOO_MANY = 4429

_open: dict[tuple[str, str], int] = {}


def open_stream_count() -> int:
  """How many change-stream WebSockets are open right now, across everyone."""
  return sum(_open.values())


def _origin_allowed(websocket: WebSocket) -> bool:
  origin = websocket.headers.get("origin")
  if not origin:
    return True
  allowed = {urlsplit(get_settings().frontend_origin).netloc}
  host = websocket.headers.get("host")
  if host:
    allowed.add(host)
  return urlsplit(origin).netloc in allowed


def _page(token: str, project_id: str, after: int | None) -> tuple[str, dict]:
  """(person key, page) for a token still allowed on the project; raises
  ``HTTPException`` when it is not."""
  from app.routes.projects import _presence_actor, _project_for, change_page, joined_at
  # Agent keys never open a WebSocket (``AgentKeyScope``), but that
  # middleware reads only the header and ``?token=``, never this hello. A
  # project room key is the owner's bearer narrowed only by that allow-list,
  # so without this it would read every project's change log.
  if AgentKey.from_claims(auth.decode_access_token(token)) is not None:
    raise HTTPException(403, "An agent key cannot open a change stream.")
  with SessionLocal() as db:
    principal = resolve_project_principal(token, db)
    project = _project_for(db, project_id, principal, "viewer")
    return _presence_actor(principal), change_page(db, project, after, joined_at(db, principal))


@router.websocket("/{project_id}/changes/stream")
async def project_change_stream(websocket: WebSocket, project_id: str) -> None:
  await websocket.accept()
  if not _origin_allowed(websocket):
    await websocket.close(code=CLOSE_UNAUTHORIZED)
    return
  try:
    hello = json.loads(await asyncio.wait_for(websocket.receive_text(), HELLO_TIMEOUT_S))
    if not isinstance(hello, dict):  # valid JSON but not an object: refuse, don't crash
      raise ValueError("bad hello")
    token = hello["token"] if hello.get("type") == "hello" else ""
    after = hello.get("after")
    if not isinstance(token, str) or not token or (after is not None and (type(after) is not int or after < 0)):
      raise ValueError("bad hello")
    person, page = await asyncio.to_thread(_page, token, project_id, after)
  except (asyncio.TimeoutError, ValueError, KeyError, TypeError, WebSocketDisconnect, HTTPException):
    if websocket.client_state == WebSocketState.CONNECTED:
      await websocket.close(code=CLOSE_UNAUTHORIZED)
    return
  key = (project_id, person)
  if _open.get(key, 0) >= MAX_STREAMS_PER_PERSON:
    await websocket.close(code=CLOSE_TOO_MANY)
    return
  _open[key] = _open.get(key, 0) + 1
  try:
    with project_feed.Follow(project_id, topics=True) as follow:
      await _serve(websocket, follow, token, project_id, page)
  except WebSocketDisconnect:
    pass
  finally:
    left = _open.get(key, 1) - 1
    if left <= 0:
      _open.pop(key, None)
    else:
      _open[key] = left


async def _serve(websocket: WebSocket, follow: project_feed.Follow, token: str, project_id: str, page: dict) -> None:
  loop = asyncio.get_running_loop()
  # The client sends nothing after its hello; reading notices it leaving.
  gone = asyncio.ensure_future(_until_disconnected(websocket))
  try:
    await websocket.send_text(json.dumps({"type": "changes", **page}, default=str))
    cursor = page["cursor"]
    last_sent = loop.time()
    while not gone.done():
      waiting = asyncio.ensure_future(follow.changed(min(SAFETY_S, PING_S)))
      await asyncio.wait({waiting, gone}, return_when=asyncio.FIRST_COMPLETED)
      if gone.done():
        waiting.cancel()
        return
      try:
        _person, page = await asyncio.to_thread(_page, token, project_id, cursor)
      except HTTPException:
        await websocket.send_text(json.dumps({"type": "ended"}))
        await websocket.close(code=CLOSE_ACCESS_ENDED)
        return
      if page["changes"] or page["truncated"]:
        await websocket.send_text(json.dumps({"type": "changes", **page}, default=str))
        cursor = page["cursor"]
        last_sent = loop.time()
      topics = follow.take_topics()
      if topics:
        await websocket.send_text(json.dumps({"type": "touched", "topics": topics}))
        last_sent = loop.time()
      elif loop.time() - last_sent >= PING_S:
        await websocket.send_text('{"type":"ping"}')
        last_sent = loop.time()
  finally:
    gone.cancel()


async def _until_disconnected(websocket: WebSocket) -> None:
  while True:
    message = await websocket.receive()
    if message["type"] == "websocket.disconnect":
      return
