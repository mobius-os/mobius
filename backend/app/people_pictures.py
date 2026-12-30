"""People's profile pictures by @handle, for the chats they share.

The account directory names a handle's deployments and nothing else, so the
picture is the one its owner publishes from her own Möbius: Social's public
avatar route, which answers only while she is a member. Someone who publishes
none has no picture here, and the screen shows their initials.

The bytes come from a Möbius this owner does not control: fetched through the
SSRF-safe transport, small, and only of an image type a browser draws as a
picture (never SVG).
"""
from __future__ import annotations

import asyncio
import logging
import re
import time

from fastapi import HTTPException, Response

from app import federation_transport
from app.database import SessionLocal
from app.handle_delivery import HOST_RE, MAX_HOSTS

log = logging.getLogger("moebius.people_pictures")

_PUBLISHED_PATH = "/api/app-services/social/avatar"
_TYPES = frozenset({"image/png", "image/jpeg", "image/webp", "image/gif"})
# Social publishes a rendition at most 128px wide, a few kilobytes.
_MAX_BYTES = 256 * 1024
_TIMEOUT_S = 6.0
# How long an answer stands: a picture, a confirmed absence, a failed look.
_HOLD_S = 6 * 60 * 60
_NONE_HOLD_S = 15 * 60
_FAILED_HOLD_S = 60
_MAX_PEOPLE = 64
HANDLE_RE = r"@?[A-Za-z0-9_.-]{1,40}"

# handle -> (stands until, content or None, its type).
_pictures: dict[str, tuple[float, bytes | None, str]] = {}
_looking: dict[str, asyncio.Task] = {}
# A chat's people are its host's to name: a few looks at a time, whoever asks.
_turns = asyncio.Semaphore(4)


async def _published(owner_id: int, handle: str) -> tuple[bytes, str] | None:
  from app.routes.identity import resolve_handle_hosts
  with SessionLocal() as db:
    hosts = await resolve_handle_hosts(db, owner_id, handle) or []
  failed = None
  for host in [host.lower() for host in hosts if re.fullmatch(HOST_RE, host.lower())][:MAX_HOSTS]:
    try:
      answer = await federation_transport.federation_request(
        "GET", f"https://{host}{_PUBLISHED_PATH}", max_response_bytes=_MAX_BYTES,
        response_format="binary", timeout_seconds=_TIMEOUT_S,
      )
    except Exception as exc:  # unreachable, refused by policy, or too large
      failed = exc
      continue
    kind = answer.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if answer.status_code == 200 and kind in _TYPES and answer.content:
      return answer.content, kind
    if answer.status_code >= 500:
      failed = RuntimeError(f"answered {answer.status_code}")
  if failed is not None:
    raise failed
  return None


async def _look(owner_id: int, handle: str) -> None:
  prior = _pictures.pop(handle, None)
  try:
    async with _turns:
      found = await _published(owner_id, handle)
    entry = (time.monotonic() + (_HOLD_S if found else _NONE_HOLD_S), *(found or (None, "")))
  except HTTPException as exc:
    gone = exc.status_code in (400, 404)  # nobody has this handle
    entry = (time.monotonic() + (_NONE_HOLD_S if gone else _FAILED_HOLD_S), *(prior[1:] if prior and not gone else (None, "")))
  except Exception as exc:
    log.info("no picture for @%s: %s", handle, exc)
    entry = (time.monotonic() + _FAILED_HOLD_S, *(prior[1:] if prior else (None, "")))
  while len(_pictures) >= _MAX_PEOPLE:
    _pictures.pop(next(iter(_pictures)))
  _pictures[handle] = entry


async def picture_response(owner_id: int, handle: str) -> Response:
  """``handle``'s picture, or 404 when they have none to show. Many rows ask
  at once; one look answers them all."""
  if not re.fullmatch(HANDLE_RE, handle):
    raise HTTPException(404, "No picture.")
  handle = handle.lstrip("@").lower()
  entry = _pictures.get(handle)
  if entry is None or entry[0] <= time.monotonic():
    task = _looking.get(handle)
    if task is None:
      task = _looking[handle] = asyncio.create_task(_look(owner_id, handle))
      task.add_done_callback(lambda _done: _looking.pop(handle, None))
    # One caller going away never ends the look for the others.
    await asyncio.shield(task)
    entry = _pictures.get(handle)
  if entry is None or entry[1] is None:
    raise HTTPException(404, "No picture.")
  return Response(entry[1], media_type=entry[2], headers={
    "Cache-Control": "private, max-age=3600", "X-Content-Type-Options": "nosniff",
  })
