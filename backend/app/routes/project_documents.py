"""Co-editing one file over a WebSocket (``text_sessions``).

``/api/projects/{id}/document`` speaks CodeMirror's collaboration protocol
(``@codemirror/collab``) in JSON text frames:

- client, first: ``{"type": "hello", "token": "...", "path": "..."}`` (the
  token as for the HTTP routes, never in the URL, and never an agent key);
- server: ``{"type": "doc", "version", "text", "line_break"}`` (the text
  with lines joined by "\\n"; ``line_break`` is the file's own style, which
  the server keeps when it writes: ``lf``, ``crlf``, ``cr``, or ``mixed``,
  a file held exactly, whose editor splits lines at "\\n" only), or ``{"type":
  "unavailable", "reason"}`` and a close when the file cannot be co-edited
  (not text, too large, or a project nobody else works on: those keep the
  ordinary editor);
- client: ``{"type": "push", "version", "updates": [{"clientID",
  "changes"}]}``; server: ``{"type": "push-result", "ok", "version"}``. An
  accepted push was committed before this answer;
- server, to every open editor including the sender: ``{"type": "updates",
  "version", "updates": [...]}``;
- client: ``{"type": "pull", "version"}``; server: ``updates`` after it, or
  ``{"type": "reset", "version", "text", "line_break"}`` when it is too far
  behind;
- client: ``{"type": "cursor", "version", "anchor", "head"}`` (its selection
  at the version it has); server, to every open editor whenever someone
  arrives, leaves or moves: ``{"type": "peers", "version", "peers": [{"id",
  "actor", "name", "anchor"?, "head"?}]}``, positions at ``version``. The
  ``doc`` frame carries the editor's own ``id`` (``you``) and person
  (``actor``), so an editor leaves out the same person's other tabs;
- server, to every open editor, and before ``doc`` to one joining: ``{"type":
  "held", "code", "message"}`` while the session holds typing the write path
  refuses (``text_sessions._hold``). Editors stop editing together, and a
  push meanwhile answers ``refused: "held"`` with the same ``message``.

Access ends a connection at once (close ``CLOSE_ACCESS_ENDED``, after an
``ended`` frame): routes that change access call ``recheck_access``, every
connection re-checks every ``ACCESS_RECHECK_S`` regardless, and every push
checks again. An editor that falls too far behind (``CLOSE_BEHIND``) or
whose session ended (``CLOSE_SESSION_ENDED``) is closed with a code the
browser reconnects after, keeping its unconfirmed typing.

``POST /api/projects/{id}/document/save?path=`` is the owner's way out of
``held``: she writes what the session holds as her own save.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query, WebSocket
from sqlalchemy.orm import Session
from starlette.websockets import WebSocketDisconnect, WebSocketState

from app import auth, text_sessions
from app.agent_roles import AgentKey
from app.database import SessionLocal, get_db
from app.deps import (
  ProjectPrincipal, get_project_principal, reject_cross_site, resolve_project_principal,
)
from app.routes.project_change_stream import (
  CLOSE_ACCESS_ENDED, CLOSE_TOO_MANY, CLOSE_UNAUTHORIZED, HELLO_TIMEOUT_S, _origin_allowed,
)

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/projects", tags=["project-documents"])

CLOSE_UNAVAILABLE = 4404
# A frame or push no editor sends (not JSON, wrong types, a change set that
# does not fit, a broken character): closed for good; the editor saves its
# typing the ordinary way, where it is checked again.
CLOSE_PROTOCOL = 4400
MAX_FRAME_BYTES = 4 * 1024 * 1024
# Text one push may insert (UTF-16 units, as CodeMirror counts).
MAX_EDIT_UNITS = 1024 * 1024
MAX_UPDATES_PER_PUSH = 1000
MAX_PER_PERSON = 16  # one person's open editors of one project
MAX_PER_PROJECT = 128
ACCESS_RECHECK_S = 30.0


@dataclass(frozen=True)
class _Opening:
  actor: str
  by: str
  root: Path
  path: str
  joined: datetime | None  # when this member joined; None for the owner


def _open_access(token: str, project_id: str, path: str) -> _Opening:
  """Who may co-edit this file; raises HTTPException (refused) or
  ``SessionUnavailable`` (edited the ordinary way)."""
  from app import project_agent_access, project_files
  from app.routes.projects import _change_actor, _project_for, _resolve_project_path, joined_at
  # Agent keys never open a WebSocket (``AgentKeyScope``), but that
  # middleware reads only the header and ``?token=``, never this hello.
  if AgentKey.from_claims(auth.decode_access_token(token)) is not None:
    raise HTTPException(403, "An agent key cannot edit together.")
  with SessionLocal() as db:
    principal = resolve_project_principal(token, db)
    project = _project_for(db, project_id, principal, "editor")
    actor, by = _change_actor(principal)
    if not project_agent_access.is_shared(db, project.id):
      raise text_sessions.SessionUnavailable("This project is edited the ordinary way.")
    root, target = _resolve_project_path(project, path)
    rel = target.relative_to(root).as_posix()
    if not target.exists():
      # A path the file had before a rename (an editor that has not heard
      # yet): it joins the file where it is now.
      now_at = project_files.follow(db, str(project.id), rel)
      if now_at is None or not (root / now_at).exists():
        raise text_sessions.SessionUnavailable("This file was deleted.")
      root, target = _resolve_project_path(project, now_at)
      rel = target.relative_to(root).as_posix()
    return _Opening(actor, by, root, rel, joined_at(db, principal))


def _access(token: str, project_id: str) -> None:
  """Raises HTTPException once the token may no longer edit the project."""
  from app.routes.projects import _project_for
  with SessionLocal() as db:
    _project_for(db, project_id, resolve_project_principal(token, db), "editor")


# Open editors per person and per project, so one person cannot exhaust the
# server's sessions.
_counts: dict[tuple, int] = {}


def _count_keys(project_id: str, opening: _Opening) -> list[tuple[tuple, int]]:
  return [(("person", project_id, opening.actor), MAX_PER_PERSON), (("project", project_id), MAX_PER_PROJECT)]


def _admit(project_id: str, opening: _Opening) -> bool:
  keys = _count_keys(project_id, opening)
  if any(_counts.get(key, 0) >= limit for key, limit in keys):
    return False
  for key, _limit in keys:
    _counts[key] = _counts.get(key, 0) + 1
  return True


def _release(project_id: str, opening: _Opening) -> None:
  for key, _limit in _count_keys(project_id, opening):
    left = _counts.get(key, 1) - 1
    if left <= 0:
      _counts.pop(key, None)
    else:
      _counts[key] = left


class _Connection:
  def __init__(self, project_id: str, token: str) -> None:
    self.project_id = project_id
    self.token = token
    self.loop = asyncio.get_running_loop()
    self.recheck = asyncio.Event()


# Every open co-editing connection, by project, so a change of access
# reaches them at once (``recheck_access``), not at their next keystroke.
_connections: dict[str, set[_Connection]] = {}


def recheck_access(project_id: str) -> None:
  """Have every co-editing connection of a project check its access now (a
  member removed or made a viewer, a project deleted). Callable from any
  thread."""
  for connection in list(_connections.get(str(project_id), ())):
    connection.loop.call_soon_threadsafe(connection.recheck.set)


def recheck_all() -> None:
  """Every project's connections check their access now (a sign-out
  everywhere)."""
  for project_id in list(_connections):
    recheck_access(project_id)


def clean_updates(raw) -> list[dict] | None:
  """A push's updates rebuilt from their known fields only (an editor label
  and its changes), or None when any is malformed. Nothing a sender adds (a
  name, an actor) travels further."""
  if not isinstance(raw, list) or not 0 < len(raw) <= MAX_UPDATES_PER_PUSH:
    return None
  updates = []
  inserted = 0
  for update in raw:
    if not isinstance(update, dict):
      return None
    client, changes = update.get("clientID"), update.get("changes")
    if not isinstance(client, str) or not 0 < len(client) <= 64 or not isinstance(changes, list):
      return None
    units = text_sessions.inserted_units(changes)
    if units is None:
      return None
    inserted += units
    if inserted > MAX_EDIT_UNITS:
      return None
    updates.append({"clientID": client, "changes": changes})
  return updates


@router.post("/{project_id}/document/save", dependencies=[Depends(reject_cross_site)])
async def save_held_document(
  project_id: str,
  path: str = Query(min_length=1, max_length=2048),
  principal: ProjectPrincipal = Depends(get_project_principal),
  db: Session = Depends(get_db),
):
  """The owner writes typing a file's co-editing session holds for want of
  members' room (``text_sessions.save_held``). ``held``: what is still held."""
  from app.routes.projects import _change_actor, _project_for, _resolve_project_path, _storage_refusals
  project = _project_for(db, project_id, principal, "editor")
  if not principal.is_owner:
    raise HTTPException(403, "Only the project owner can save this for everyone.")
  root, target = _resolve_project_path(project, path)
  actor, by = _change_actor(principal)
  try:
    with _storage_refusals():
      held = await text_sessions.save_held(str(project.id), root, target.relative_to(root).as_posix(), actor, by)
  except text_sessions.SessionUnavailable as exc:
    raise HTTPException(409, str(exc)) from None
  except text_sessions.SessionClosed:
    raise HTTPException(409, "This file is just being closed. Try again.") from None
  return {"held": held}


@router.websocket("/{project_id}/document")
async def document_stream(websocket: WebSocket, project_id: str) -> None:
  await websocket.accept()
  if not _origin_allowed(websocket):
    await websocket.close(code=CLOSE_UNAUTHORIZED)
    return
  try:
    hello = json.loads(await asyncio.wait_for(websocket.receive_text(), HELLO_TIMEOUT_S))
    if not isinstance(hello, dict):
      raise ValueError("bad hello")
    token, path = hello.get("token"), hello.get("path")
    if hello.get("type") != "hello" or not isinstance(token, str) or not token \
        or not isinstance(path, str) or not path or len(path) > 2048:
      raise ValueError("bad hello")
    opening = await asyncio.to_thread(_open_access, token, project_id, path)
    if not _admit(project_id, opening):
      await websocket.close(code=CLOSE_TOO_MANY)
      return
    try:
      session, listener = await text_sessions.join(project_id, opening.root, opening.path, opening.actor, opening.by)
    except BaseException:
      _release(project_id, opening)
      raise
  except text_sessions.SessionUnavailable as exc:
    await websocket.send_text(json.dumps({"type": "unavailable", "reason": str(exc)}))
    await websocket.close(code=CLOSE_UNAVAILABLE)
    return
  except (asyncio.TimeoutError, ValueError, KeyError, TypeError, WebSocketDisconnect, HTTPException):
    if websocket.client_state == WebSocketState.CONNECTED:
      await websocket.close(code=CLOSE_UNAUTHORIZED)
    return
  connection = _Connection(project_id, token)
  _connections.setdefault(project_id, set()).add(connection)
  tasks: list[asyncio.Task] = []
  close_code = None
  try:
    async with session.lock:
      if session.held is not None:
        # Before the text, so the editor does not join a session holding
        # typing it has not written (``held`` above).
        await websocket.send_text(json.dumps(session.held))
      await websocket.send_text(json.dumps({
        "type": "doc", "version": session.version, "text": session.text, "line_break": session.line_break,
        "you": listener.id, "actor": listener.actor,
      }))
      text_sessions.announce(session)
    tasks = [
      asyncio.ensure_future(_receive(websocket, session, connection, listener, opening)),
      asyncio.ensure_future(_forward(websocket, listener)),
      asyncio.ensure_future(_guard(connection, listener)),
      asyncio.ensure_future(listener.ended.wait()),
    ]
    done, _pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    close_code = listener.close_code
    for task in done:
      error = None if task.cancelled() else task.exception()
      if isinstance(error, text_sessions.SessionClosed):
        close_code = text_sessions.CLOSE_SESSION_ENDED
      elif error is not None and not isinstance(error, WebSocketDisconnect):
        # Closed with 1011 and the editor reconnects; a failure here is
        # otherwise invisible.
        log.error("co-editing connection for %s in %s failed", opening.path, project_id, exc_info=error)
  except WebSocketDisconnect:
    pass
  finally:
    for task in tasks:
      task.cancel()
    text_sessions.leave(session, listener)
    _release(project_id, opening)
    connections = _connections.get(project_id)
    if connections is not None:
      connections.discard(connection)
      if not connections:
        _connections.pop(project_id, None)
  if websocket.client_state == WebSocketState.CONNECTED:
    # Anything else that ended it (an error): the browser reconnects.
    close_code = close_code if close_code is not None else 1011
    try:
      if close_code == CLOSE_ACCESS_ENDED:
        await asyncio.wait_for(websocket.send_text('{"type":"ended"}'), 2)
      await asyncio.wait_for(websocket.close(code=close_code), 2)
    except (asyncio.TimeoutError, RuntimeError, WebSocketDisconnect):
      pass  # a peer that stopped reading; the server drops it


async def _forward(websocket: WebSocket, listener: text_sessions.Listener) -> None:
  while True:
    await websocket.send_text(await listener.next())


async def _guard(connection: _Connection, listener: text_sessions.Listener) -> None:
  """End the connection as soon as its access ends: when told to look
  (``recheck_access``), and every ``ACCESS_RECHECK_S`` for anything else
  (a sign-out, an expired pass)."""
  while True:
    try:
      await asyncio.wait_for(connection.recheck.wait(), ACCESS_RECHECK_S)
    except asyncio.TimeoutError:
      pass
    connection.recheck.clear()
    try:
      await asyncio.to_thread(_access, connection.token, connection.project_id)
    except HTTPException:
      listener.end(CLOSE_ACCESS_ENDED)
      return


async def _receive(
  websocket: WebSocket, session: text_sessions.Session, connection: _Connection,
  listener: text_sessions.Listener, opening: _Opening,
) -> None:
  """Read the editor's messages. Ending the connection is only ever asked
  for here (``listener.end``): the handler closes it, once."""
  while True:
    raw = await websocket.receive_text()
    if len(raw) > MAX_FRAME_BYTES:
      listener.end(CLOSE_PROTOCOL)
      return
    try:
      message = json.loads(raw)
    except ValueError:
      message = None
    if not isinstance(message, dict):
      listener.end(CLOSE_PROTOCOL)
      return
    kind = message.get("type")
    if kind == "push":
      try:
        await asyncio.to_thread(_access, connection.token, connection.project_id)
      except HTTPException:
        listener.end(CLOSE_ACCESS_ENDED)
        return
      version = message.get("version")
      updates = clean_updates(message.get("updates"))
      if type(version) is not int or updates is None:
        listener.end(CLOSE_PROTOCOL)
        return
      try:
        result = await text_sessions.push(session, version, updates, opening.actor, opening.by)
      except text_sessions.MalformedPush:
        listener.end(CLOSE_PROTOCOL)
        return
      answer = {"type": "push-result", "ok": result.accepted, "version": result.version}
      if result.refused:
        answer["refused"] = result.refused
      if result.refused == "held" and session.held is not None:
        answer["message"] = session.held["message"]
      await websocket.send_text(json.dumps(answer))
    elif kind == "pull":
      version = message.get("version")
      if type(version) is int:
        await websocket.send_text(json.dumps(await text_sessions.pull(session, version, opening.joined)))
    elif kind == "cursor":
      fields = [message.get(name) for name in ("version", "anchor", "head")]
      if all(type(value) is int and value >= 0 for value in fields):
        await text_sessions.set_cursor(session, listener, *fields)
