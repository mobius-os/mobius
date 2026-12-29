"""A shared chat's public read-only link: no sign-in, allow-listed, live.

Every response is built by ``chat_public_view`` (an allow-list), carries no
owner token, is never cached or indexed, and sends no referrer. Requests are
rate limited per link and overall; visitors are not stored. Turning the link
off (or deleting the chat) ends open streams at their next check, within a
couple of seconds.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import time

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from slowapi import Limiter

from app import chat_public_view, models, reply_view
from app.database import SessionLocal
from app.net_utils import rate_limit_client
from app.streaming import ClosingStreamingResponse

router = APIRouter(prefix="/api/public-chats", tags=["public-chats"])

PRIVATE_HEADERS = {
  "Cache-Control": "no-store",
  "X-Robots-Tag": "noindex, nofollow, noarchive",
  "Referrer-Policy": "no-referrer",
  "X-Content-Type-Options": "nosniff",
}
GONE = "This link isn't available."
# How often an open page's stream re-checks the link and the chat.
CHECK_SECONDS = 2.0
# The page re-reads the whole view on each `changed`, so while a reply is being
# saved it is told no more often than this: well within one visitor's reads.
CHANGED_EVERY_SECONDS = 5.0
STREAM_SECONDS = 30 * 60
_clock = time.monotonic

# One visitor (net_utils.rate_limit_client, aware of this platform's proxy)
# gets a share well under the link's and the overall allowance, so one person
# with a link cannot use them up for everyone. All three limits sit on one
# Limiter, each with its own key: slowapi checks only the first Limiter that
# runs on a request, so a second Limiter's limits would never apply. Keyed by
# endpoint, not URL: the URL holds the link token, which would make every
# limit per link (and give a visitor a fresh allowance for each token).
# The visitor's own limit is written last because slowapi checks from the bottom
# up and counts a request before refusing it: checked first, a refused request
# takes nothing from the link's or everybody's allowance.
limiter = Limiter(key_func=rate_limit_client, key_style="endpoint")


def _link_key(request) -> str:
  return "public-chat:" + request.path_params.get("token", "")


def _everyone_key(request) -> str:
  return "public-chat"

# Open live streams at once: per visitor, per link and in all. A stream holds
# a connection for up to STREAM_SECONDS, so this bounds what one person can
# keep open regardless of the request rate.
STREAMS_PER_CLIENT = 3
STREAMS_PER_LINK = 50
STREAMS_OVERALL = 300
_open_streams: dict[str, int] = {}
BUSY = "Too many open pages for this link. Close one and try again."


def _take_stream(keys: list[str]) -> bool:
  limits = [STREAMS_PER_CLIENT, STREAMS_PER_LINK, STREAMS_OVERALL]
  if any(_open_streams.get(key, 0) >= limit for key, limit in zip(keys, limits)):
    return False
  for key in keys:
    _open_streams[key] = _open_streams.get(key, 0) + 1
  return True


def _give_stream(keys: list[str]) -> None:
  for key in keys:
    left = _open_streams.get(key, 0) - 1
    if left > 0:
      _open_streams[key] = left
    else:
      _open_streams.pop(key, None)


def _read(token: str):
  with SessionLocal() as db:
    share = chat_public_view.share_for_token(db, token)
    if share is None:
      return None
    return chat_public_view.project(db, share, token)


@router.get("/{token}")
@limiter.limit("1200/minute", key_func=_everyone_key)
@limiter.limit("120/minute", key_func=_link_key)
@limiter.limit("30/minute")
async def read_public_chat(request: Request, token: str):
  payload = await asyncio.to_thread(_read, token)
  if payload is None:
    raise HTTPException(404, GONE, headers=PRIVATE_HEADERS)
  return JSONResponse(payload, headers=PRIVATE_HEADERS)


def _image(token: str, name: str):
  with SessionLocal() as db:
    share = chat_public_view.share_for_token(db, token)
    return reply_view.shown_image(db, share.chat_id, name) if share is not None else None


@router.get("/{token}/media/{name}")
@limiter.limit("2400/minute", key_func=_everyone_key)
@limiter.limit("240/minute", key_func=_link_key)
@limiter.limit("120/minute")
async def read_public_image(request: Request, token: str, name: str):
  path = await asyncio.to_thread(_image, token, name)
  if path is None:
    raise HTTPException(404, GONE, headers=PRIVATE_HEADERS)
  return FileResponse(str(path), media_type=reply_view.IMAGE_TYPES[path.suffix.lower()],
                      headers=PRIVATE_HEADERS)


def _state(token: str):
  """The link's chat and its last change, or None once the link is gone."""
  with SessionLocal() as db:
    share = chat_public_view.share_for_token(db, token)
    if share is None:
      return None
    chat = db.get(models.Chat, share.chat_id)
    return share.chat_id, (chat.updated_at.isoformat() if chat.updated_at else ""), chat.pending_revision


@router.get("/{token}/events")
@limiter.limit("600/minute", key_func=_everyone_key)
@limiter.limit("30/minute", key_func=_link_key)
@limiter.limit("10/minute")
async def follow_public_chat(request: Request, token: str):
  """Only ``{"type": "changed"}``: the page refetches the allow-listed view.
  No event of the chat itself is ever forwarded."""
  first = await asyncio.to_thread(_state, token)
  if first is None:
    raise HTTPException(404, GONE, headers=PRIVATE_HEADERS)
  keys = [f"client:{_stream_visitor(request)}", f"link:{token}", "all"]
  if not _take_stream(keys):
    raise HTTPException(429, BUSY, headers={**PRIVATE_HEADERS, "Retry-After": "30"})
  return _HeldStream(_events(request, token, first), keys, media_type="text/event-stream",
                     headers=PRIVATE_HEADERS)


def _stream_visitor(request: Request) -> str:
  """Who an open stream counts against: the rate-limit visitor, widened to
  the /56 for IPv6, since one home connection is often given a whole /56 and
  would otherwise get a fresh share for each of its /64s."""
  visitor = rate_limit_client(request)
  if "/" in visitor:
    try:
      return str(ipaddress.ip_network(visitor, strict=False).supernet(new_prefix=56))
    except ValueError:
      return visitor
  return visitor


class _HeldStream(ClosingStreamingResponse):
  """Gives the stream's counts back however the response ends, also when its
  start never reaches the visitor and the body is never begun."""

  def __init__(self, body, keys: list[str], **kwargs):
    super().__init__(body, **kwargs)
    self._keys = keys

  async def __call__(self, scope, receive, send):
    try:
      await super().__call__(scope, receive, send)
    finally:
      _give_stream(self._keys)


async def _events(request, token: str, first: tuple):
  """The stream's body: ``changed`` when the chat moves, ``gone`` when the
  link does."""
  from app.broadcast import get_broadcast
  chat_id, last = first[0], first[1:]
  yield "retry: 5000\n\n"
  started = _clock()
  told_at = started - CHANGED_EVERY_SECONDS
  while _clock() - started < STREAM_SECONDS:
    if await request.is_disconnected():
      return
    broadcast = get_broadcast(chat_id)
    # A running reply is saved as it goes; look more often, tell no more often.
    await asyncio.sleep(CHECK_SECONDS / 2 if broadcast is not None and broadcast.running else CHECK_SECONDS)
    state = await asyncio.to_thread(_state, token)
    if state is None:
      yield "data: " + json.dumps({"type": "gone"}) + "\n\n"
      return
    # Every saved change to the transcript or the queue moves one of these.
    if state[1:] != last and _clock() - told_at >= CHANGED_EVERY_SECONDS:
      last, told_at = state[1:], _clock()
      yield "data: " + json.dumps({"type": "changed"}) + "\n\n"
