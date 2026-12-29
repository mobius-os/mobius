"""Pass an embedded chat frame's calls on to the Möbius that holds the chat.

Shared by remote project chats (``routes/remote_project_chats``) and chats
other people shared with this owner (``routes/chat_invites``). The frame is
an opaque sandbox holding only the host's chat-only session; its browser only
ever talks to this Möbius, which forwards each call to the host with the
frame's own bearer and streams the answer back as it arrives.

``key`` (a path segment, so images and file links carry it) is what makes a
relay usable only from its owner's screen: signed by this Möbius for one
purpose and id, and expiring. A request with any other key never leaves this
Möbius. The host still decides everything else.
"""
from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import json
import logging
import time
from typing import Callable

import httpx
from fastapi import HTTPException, Request, Response
from fastapi.responses import StreamingResponse

from app.config import get_settings
from app.federation_transport import FederationTransportError, federation_stream
from app.theme import theme_data

log = logging.getLogger(__name__)

KEY_TTL_S = 60 * 60
# Waiting for the host to answer, or for the next part of a reply. The
# host's chat stream sends a keepalive well within this.
READ_TIMEOUT_S = 120.0
SESSION_PATH = "/app-chat-embeds/session"
REQUEST_HEADERS = (
  "authorization", "content-type", "accept", "x-mobius-embed-instance", "x-mobius-stream-snapshot",
)
# The session exchange's answer is read whole (to give it this Möbius's
# theme), so it is read only up to this; a real answer is a few KiB.
SESSION_MAX_BYTES = 256 * 1024
# Types a relay with ``attachments`` lets the browser show in place; any other
# answer (HTML, SVG, PDF, text, ...) is offered as a download. JSON and event
# streams are read by the frame's own code, never shown.
SHOWN_IN_PLACE = ("image/", "audio/", "video/")
READ_BY_CODE = ("application/json", "text/event-stream")
RESPONSE_HEADERS = (
  "content-type", "content-disposition", "cache-control", "etag", "last-modified",
  "retry-after", "x-accel-buffering", "x-tool-output-complete",
)


def _signature(purpose: str, item_id: str, expires: int) -> str:
  digest = hmac.new(
    get_settings().secret_key.encode(), f"{purpose}\0{item_id}\0{expires}".encode(), hashlib.sha256,
  ).digest()
  return base64.urlsafe_b64encode(digest).decode().rstrip("=")


def relay_key(purpose: str, item_id: str, *, now: float | None = None) -> tuple[str, int]:
  """A key for one item's frame calls, and when it expires (epoch seconds)."""
  expires = int(now if now is not None else time.time()) + KEY_TTL_S
  return f"{expires}.{_signature(purpose, item_id, expires)}", expires


def key_valid(purpose: str, item_id: str, key: str, *, now: float | None = None) -> bool:
  expires_text, _, signature = key.partition(".")
  if not expires_text.isdigit() or not signature:
    return False
  expires = int(expires_text)
  if expires <= (now if now is not None else time.time()):
    return False
  return hmac.compare_digest(signature, _signature(purpose, item_id, expires))


def own_theme(body: bytes) -> bytes:
  """The session exchange's answer with this Möbius's theme, so the chat
  looks like the screen around it."""
  try:
    session = json.loads(body)
  except ValueError:
    return body
  if not isinstance(session, dict):
    return body
  session["theme"] = theme_data(get_settings().data_dir)
  return json.dumps(session).encode()


def _as_attachment(kept: dict) -> None:
  """Offer anything but a picture, sound or video as a download (an SVG
  counts as not a picture: it can carry script)."""
  kind = kept.get("content-type", "").split(";")[0].strip().lower()
  if kind in READ_BY_CODE or (kind.startswith(SHOWN_IN_PLACE) and kind != "image/svg+xml"):
    return
  given = kept.get("content-disposition", "")
  _, sep, params = given.partition(";")
  kept["content-disposition"] = "attachment" + (sep + params if sep else "")


async def _read_capped(upstream, limit: int) -> bytes | None:
  """The whole answer, or None once it passes ``limit`` bytes."""
  declared = upstream.headers.get("content-length", "")
  if declared.isdigit() and int(declared) > limit:
    return None
  parts, total = [], 0
  # Raw, as everything else is passed on: the host was asked for identity
  # encoding, and nothing here inflates what it sends.
  async for chunk in upstream.aiter_raw():
    total += len(chunk)
    if total > limit:
      return None
    parts.append(chunk)
  return b"".join(parts)


async def forward(
  request: Request, *, host: str, suffix: str, body: bytes, unreachable: HTTPException,
  what: str, stream: Callable = None, max_bytes: int | None = None,
  stream_seconds: float | None = None, attachments: bool = False,
) -> Response:
  """Forward one frame call to ``https://<host>/api<suffix>`` and pass the
  answer back, streamed. ``stream`` is the transport (``federation_stream``
  unless a caller names its own).

  Optional guards for a host this owner does not control: ``max_bytes`` caps
  any answer that is not an event stream (one declared bigger is a 502, one
  that grows past it is cut off); ``stream_seconds`` ends an event stream
  after that long (the frame reconnects by itself and catches up);
  ``attachments`` offers anything but pictures, sound and video as a
  download."""
  stream = stream or federation_stream
  headers = {name: request.headers[name] for name in REQUEST_HEADERS if name in request.headers}
  # Pass the body on exactly as it arrives; this Möbius compresses for the
  # browser itself.
  headers["accept-encoding"] = "identity"
  url = f"https://{host}/api{suffix}"
  params = list(request.query_params.multi_items()) or None
  # The host's answer outlives this function when it streams: whoever
  # finishes passing it on closes it.
  held = contextlib.AsyncExitStack()
  try:
    upstream = await held.enter_async_context(stream(
      request.method, url, params=params, content=body or None, headers=headers,
      timeout_seconds=READ_TIMEOUT_S,
    ))
  except (FederationTransportError, ValueError, httpx.HTTPError) as exc:
    log.info("%s unreachable: %s", what, type(exc).__name__)
    raise unreachable from exc
  kept = {name: upstream.headers[name] for name in RESPONSE_HEADERS if name in upstream.headers}
  kept.setdefault("cache-control", "no-store")
  if attachments:
    _as_attachment(kept)
  kind = kept.get("content-type", "").split(";")[0].strip().lower()
  is_event_stream = kind == "text/event-stream"

  if suffix == SESSION_PATH and request.method == "POST":
    try:
      answer = await _read_capped(upstream, SESSION_MAX_BYTES)
    except httpx.HTTPError as exc:
      raise unreachable from exc
    finally:
      await held.aclose()
    if answer is None:
      log.info("%s sent a session answer over %d bytes", what, SESSION_MAX_BYTES)
      raise HTTPException(502, "The other Möbius sent an answer that is too large.")
    if upstream.status_code == 200:
      answer = own_theme(answer)
    return Response(content=answer, status_code=upstream.status_code, headers=kept)

  cap = None if is_event_stream else max_bytes
  declared = upstream.headers.get("content-length", "")
  if cap is not None and declared.isdigit() and int(declared) > cap:
    await held.aclose()
    raise HTTPException(502, "That file is too large to open here.")
  ends = time.monotonic() + stream_seconds if is_event_stream and stream_seconds else None

  async def relay():
    sent = 0
    try:
      async for chunk in upstream.aiter_raw():
        sent += len(chunk)
        if cap is not None and sent > cap:
          log.info("%s answer cut off at %d bytes", what, cap)
          break
        yield chunk
        if ends is not None and time.monotonic() >= ends:
          break  # The frame reconnects and catches up.
    except httpx.HTTPError as exc:
      # The host went away mid-answer: end it, and the frame reconnects.
      log.info("%s interrupted: %s", what, type(exc).__name__)
    finally:
      await held.aclose()

  return StreamingResponse(relay(), status_code=upstream.status_code, headers=kept)
