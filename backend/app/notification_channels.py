"""Outside channels Möbius posts to: Slack, Discord, ntfy, any webhook.

Two feeds reach a channel. A notification copy is one more delivery beside
browser and phone push, selected in ``push._prepare_owner_notification`` under
the same rules (not while the owner watches the source, never for quiet
maintenance notices), so "notify me" means the same thing everywhere; its text
is opt-in per channel, so by default only the title and a link back leave this
installation. A post is something the owner, their agent, or the Channels app
sends on purpose (a release note, say) to a channel that accepts posts.

This module owns everything channel-specific: recognising a link, keeping it
encrypted, shaping each service's message, the SSRF-safe send, and the record
of recent sends. The webhook link is a credential (anyone holding it can
post), so it is stored encrypted and never returned.
"""

import asyncio
import base64
import hashlib
import logging
import re
import threading
import uuid
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from urllib.parse import quote, urlparse, urlunparse

import httpx
from cryptography.fernet import Fernet, InvalidToken
from fastapi import HTTPException
from sqlalchemy import insert, literal, select
from sqlalchemy.orm import Session

from app import models
from app.config import get_settings
from app.database import SessionLocal
from app.net_utils import pinned_client, validate_url_safe
from app.timeutil import now_naive_utc

logger = logging.getLogger(__name__)

KIND_NAMES = {
  "slack": "Slack", "discord": "Discord", "ntfy": "ntfy", "webhook": "Webhook",
}
_TIMEOUT = httpx.Timeout(10.0)
# The whole HTTP exchange. Per-step timeouts restart on every byte, so a server
# that answers a byte at a time could otherwise hold a send worker for minutes.
_SEND_DEADLINE = 15.0
_BODY_MAX = 500
# A post is written on purpose, so it may say more than a notification copy.
POST_TEXT_MAX = 3000
# Discord refuses a message over this, so the whole rendered message must fit.
_DISCORD_CONTENT_MAX = 2000
# Recent sends kept per channel for its activity list.
ACTIVITY_KEPT = 20
# Settings refuses more channels than this; the send pool has a worker for each.
MAX_CHANNELS = 10
# Notification copies a channel keeps waiting; later ones are only counted.
_WAITING_PER_CHANNEL = 10
_SENDS = ThreadPoolExecutor(max_workers=MAX_CHANNELS, thread_name_prefix="notify-channel")


@dataclass(frozen=True)
class Message:
  """One send. ``kind`` is ``notification``, ``post`` or ``test``.

  A notification's title and text may come from anyone who can message the
  owner, so its formatting is escaped. A post is the owner's own words (or
  their agent's), so its Slack or Discord formatting is kept; neither can
  mention anyone.
  """
  title: str
  body: str | None
  url: str | None
  notification_id: str
  source_type: str
  source_id: str | None
  kind: str = "notification"
  link_text: str = "Open in Möbius"

  @property
  def formatted(self) -> bool:
    return self.kind != "notification"


@dataclass(frozen=True)
class Target:
  """What a worker thread needs to deliver one channel; no ORM objects."""
  id: str
  kind: str
  url_encrypted: str
  include_body: bool

  @classmethod
  def of(cls, row: models.NotificationChannel, *, include_body: bool | None = None) -> "Target":
    return cls(
      id=row.id, kind=row.kind, url_encrypted=row.url_encrypted,
      include_body=bool(row.include_body) if include_body is None else include_body,
    )


# ── the stored link ─────────────────────────────────────────────────────────

def _fernet() -> Fernet:
  material = f"mobius-notification-channel-v1:{get_settings().secret_key}".encode()
  return Fernet(base64.urlsafe_b64encode(hashlib.sha256(material).digest()))


def encrypt_url(url: str) -> str:
  return _fernet().encrypt(url.encode()).decode()


def decrypt_url(token: str) -> str:
  return _fernet().decrypt(token.encode()).decode()


def detect_kind(url: str) -> str:
  host = (urlparse(url).hostname or "").lower()
  if host == "hooks.slack.com":
    return "slack"
  if host in ("discord.com", "discordapp.com", "ptb.discord.com", "canary.discord.com") \
      and "/api/webhooks/" in urlparse(url).path:
    return "discord"
  if host == "ntfy.sh":
    return "ntfy"
  return "webhook"


def url_hint(url: str) -> str:
  """Enough to recognise a link in Settings without revealing a usable one."""
  parsed = urlparse(url)
  tail = parsed.path.rstrip("/")[-4:]
  return f"{parsed.hostname}/…{tail}" if tail else (parsed.hostname or "")


# A Slack or Discord link copied by hand is easily cut short, and the service
# then only refuses it at the first send. Their shapes are fixed, so check them
# when the link is saved.
_COMPLETE_PATH = {
  "slack": re.compile(r"/services/T[A-Z0-9]+/B[A-Z0-9]+/[A-Za-z0-9]{8,}/?"),
  "discord": re.compile(r"/api/webhooks/\d+/[A-Za-z0-9_-]{8,}/?"),
}
_INCOMPLETE = {
  "slack": "This Slack link looks cut off. In Slack, use the Copy button next to your channel's webhook.",
  "discord": "This Discord link looks cut off. In Discord, use Copy Webhook URL.",
}


def check_url(url: str, kind: str) -> str:
  """Normalise and validate a link before it is saved; raises HTTPException 400."""
  url = url.strip()
  parsed = urlparse(url)
  if parsed.scheme != "https" or not parsed.hostname:
    raise HTTPException(400, "Use the full https:// link the service gave you.")
  if kind in _COMPLETE_PATH and not _COMPLETE_PATH[kind].fullmatch(parsed.path):
    raise HTTPException(400, _INCOMPLETE[kind])
  if kind == "ntfy" and not parsed.path.strip("/"):
    raise HTTPException(400, "Add the topic to the ntfy link, like https://ntfy.sh/your-topic.")
  validate_url_safe(url)
  return url


# ── per-service messages ────────────────────────────────────────────────────

def _clip(text: str | None, limit: int) -> str:
  text = (text or "").strip()
  return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


# The link back sits inside Slack's <url|text> and Discord's [text](<url>), so
# characters that close or split that markup must not survive in it. Encoding
# them keeps the address while a crafted target can't add a mention or link.
_LINK_SAFE = "/:?#=&%;@+,$!~*'()"


def _markup_url(url: str) -> str:
  return quote(url, safe=_LINK_SAFE)


def _slack_escape(text: str) -> str:
  # Slack's only control characters. Escaping them also defuses <!channel>.
  return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


_DISCORD_MARKDOWN = re.compile(r"([\\*_~`|>\[\]()#-])")


def _discord_escape(text: str) -> str:
  return _DISCORD_MARKDOWN.sub(r"\\\1", text)


def build_request(kind: str, url: str, message: Message, include_body: bool) -> tuple[str, dict]:
  """Return ``(post_url, json_body)`` for one service's webhook."""
  title = _clip(message.title, 200)
  limit = _BODY_MAX if message.kind == "notification" else POST_TEXT_MAX
  body = _clip(message.body, limit) if include_body else ""
  if kind == "slack":
    lines = [f"*{_slack_escape(title)}*"]
    if body:
      # Escaping &, < and > keeps a post's *bold* and lists but still defuses
      # <!channel> and hand-written links.
      lines.append(_slack_escape(body))
    if message.url:
      lines.append(f"<{_markup_url(message.url)}|{message.link_text}>")
    return url, {"text": "\n".join(lines), "unfurl_links": False, "unfurl_media": False}
  if kind == "discord":
    escape = (lambda text: text) if message.formatted else _discord_escape
    lines = [f"**{escape(title)}**"]
    if body:
      lines.append(escape(body))
    if message.url:
      # Angle brackets keep Discord from unfurling a preview of the shell.
      lines.append(f"[{message.link_text}](<{_markup_url(message.url)}>)")
    content = "\n".join(lines)
    if len(content) > _DISCORD_CONTENT_MAX:
      if message.formatted:
        # A post is written on purpose: cutting it could drop its last lines
        # and its link while the send still reports success.
        raise HTTPException(400, (
          f"This post is {len(content) - _DISCORD_CONTENT_MAX} characters too long "
          f"for Discord, which takes {_DISCORD_CONTENT_MAX} including the title "
          "and link. Shorten it or split it into two posts."
        ))
      content = content[:_DISCORD_CONTENT_MAX]
    return url, {
      "content": content,
      "username": "Möbius",
      # Remote senders choose titles and text: never let them ping anyone.
      "allowed_mentions": {"parse": []},
    }
  if kind == "ntfy":
    # JSON publishing goes to the server root with the topic in the body;
    # that keeps non-ASCII titles out of HTTP headers.
    parsed = urlparse(url)
    path = parsed.path.rstrip("/")
    root, _, topic = path.rpartition("/")
    post_url = urlunparse(parsed._replace(path=(root or "") + "/"))
    payload = {"topic": topic, "title": title, "message": body or title}
    if message.url:
      payload["click"] = message.url
    if message.formatted:
      payload["markdown"] = True
    return post_url, payload
  return url, {
    "id": message.notification_id,
    "title": title,
    "body": body or None,
    "url": message.url,
    "kind": message.kind,
    "source": {"type": message.source_type, "id": message.source_id},
    "sent_at": datetime.now(UTC).isoformat(),
  }


# ── delivery ────────────────────────────────────────────────────────────────

class _DeliveryError(Exception):
  pass


def _post(url: str, payload: dict) -> None:
  """POST JSON to a public address, pinned to the address that was checked.

  Runs on a worker or route thread, never on an event loop. Name resolution
  (in ``validate_url_safe``) happens first and is not under ``_SEND_DEADLINE``;
  only the HTTP exchange is.
  """
  pinned_url, host_header, sni_host = validate_url_safe(url)
  status = asyncio.run(_post_status(pinned_url, host_header, sni_host, payload))
  if status >= 300:
    raise _DeliveryError(f"The service answered {status}.")


async def _post_status(pinned_url: str, host_header: str, sni_host: str, payload: dict) -> int:
  async with asyncio.timeout(_SEND_DEADLINE):
    async with pinned_client(timeout=_TIMEOUT) as client:
      # Only the status is used. Never read the body: a remote server could
      # stream it without end and hold the worker or grow memory.
      async with client.stream(
        "POST", pinned_url, json=payload,
        headers={"Host": host_header, "User-Agent": "Mobius-Notifications/1"},
        extensions={"sni_hostname": sni_host},
      ) as response:
        return response.status_code


def deliver(target: Target, message: Message) -> str | None:
  """Send one message; returns None on success or a short owner-facing error."""
  try:
    url = decrypt_url(target.url_encrypted)
    post_url, payload = build_request(target.kind, url, message, target.include_body)
    _post(post_url, payload)
    return None
  except InvalidToken:
    return "This link can't be read any more. Remove it and add it again."
  except HTTPException as exc:
    return str(exc.detail)[:300]
  except _DeliveryError as exc:
    return str(exc)
  except (httpx.TimeoutException, TimeoutError):
    return "The service didn't answer in time."
  except httpx.RequestError:
    return "The service couldn't be reached."
  except Exception:
    logger.exception("notification channel %s delivery failed", target.id[:8])
    return "Sending failed."


def record_outcome(target: Target, message: Message, error: str | None) -> None:
  """Record how a send went, unless the channel's link was replaced meanwhile.

  Only the title is kept, and only the latest ``ACTIVITY_KEPT`` sends.
  """
  with SessionLocal() as db:
    current = db.query(models.NotificationChannel).filter(
      models.NotificationChannel.id == target.id,
      models.NotificationChannel.url_encrypted == target.url_encrypted,
    ).update({
      "last_sent_at": now_naive_utc(),
      "last_error": error,
    }, synchronize_session=False)
    if current:
      _add_activity(db, target, message.kind, message.title, error)
    db.commit()


def _add_activity(db: Session, target: Target, source: str, title: str, error: str | None) -> bool:
  """Add one activity entry if the channel still has this link; keep the latest ``ACTIVITY_KEPT``.

  The link check is part of the INSERT itself, so a replacement committed
  after the caller read the channel can never get the old link's entry. When
  nothing is added, nothing is pruned: the replacement's history stays whole.
  """
  Delivery, Channel = models.ChannelDelivery, models.NotificationChannel
  added = db.execute(insert(Delivery).from_select(
    ["channel_id", "sent_at", "source", "title", "error"],
    select(
      Channel.id, literal(now_naive_utc(), Delivery.sent_at.type),
      literal(source, Delivery.source.type),
      literal(_clip(title, 200) or "(untitled)", Delivery.title.type),
      literal(error, Delivery.error.type),
    ).where(Channel.id == target.id, Channel.url_encrypted == target.url_encrypted),
  )).rowcount
  if not added:
    return False
  stale = [row_id for (row_id,) in db.query(Delivery.id).filter(
    Delivery.channel_id == target.id,
  ).order_by(Delivery.id.desc()).offset(ACTIVITY_KEPT)]
  if stale:
    db.query(models.ChannelDelivery).filter(
      Delivery.id.in_(stale),
    ).delete(synchronize_session=False)
  return True


def send_now(target: Target, message: Message) -> str | None:
  """Deliver one message on this thread and record it; returns the error, if any."""
  error = deliver(target, message)
  record_outcome(target, message, error)
  return error


# ── notification copies, one queue per channel ─────────────────────────────
#
# Each channel with copies to send has a small queue: up to
# ``_WAITING_PER_CHANNEL`` copies, then only a count. A count goes out as one
# "N more notifications are in Möbius" message; the bell holds every
# notification, so nothing is lost from Möbius itself.
#
# A queue is in ``_QUEUES`` exactly while one pool job for it is waiting or
# running, and each job makes one send, then puts the channel back at the end
# of the pool's line if it has more. So a channel has at most one send in
# flight, channels take turns, and the pool never holds more than one job per
# channel. A slow service delays only its own channel's copies.
#
# Copies are best-effort and in memory, like phone push: no retry, and a
# stopped process loses what was still waiting.

# A channel's app choice: None for every notification, else its app ids.
AppFilter = tuple[str, ...] | None


@dataclass(frozen=True)
class Selected:
  """A channel chosen for one notification, under the app choice it had then."""
  channel_id: str
  apps: AppFilter


@dataclass(eq=False)
class _ChannelQueue:
  waiting: deque[Message] = field(default_factory=deque)
  # Copies that did not fit, all chosen under one app choice (``count_apps``).
  count: int = 0
  count_apps: AppFilter = None
  # Counted copies whose app choice has since changed: no number is sent.
  unattributable: int = 0
  # The last send was a count, so the next one is a waiting copy.
  counted_last: bool = False

  def has_work(self) -> bool:
    return bool(self.waiting or self.count or self.unattributable)


_QUEUES: dict[str, _ChannelQueue] = {}
_LOCK = threading.Lock()
# The database limits *current* channels to MAX_CHANNELS, but deleted channels
# can still have jobs in flight and old push selections can arrive later. Bound
# admitted identities here too. At capacity, prefer already-admitted channels
# (and their ordered waiting copies); a new identity's copy is best-effort
# dropped without a secondary counter or work item. Capacity returns when its
# old queue drains. An old selection may briefly take a free slot, but the
# send-time database check prevents delivery to a deleted destination.
_MAX_QUEUED_CHANNELS = MAX_CHANNELS


def _filter_of(row: models.NotificationChannel) -> AppFilter:
  return None if row.app_ids is None else tuple(sorted({str(app_id) for app_id in row.app_ids}))


def _deliver_copy(channel_id: str, message: Message) -> bool:
  """Send one waiting copy; False once the channel is gone.

  Copies can wait behind a slow service. Use the channel's settings at send
  time, so a removed, replaced, or narrowed channel gets nothing it no longer
  wants.
  """
  with SessionLocal() as db:
    row = db.get(models.NotificationChannel, channel_id)
    if row is None:
      return False
    if not _follows(row, message.source_type, message.source_id):
      return True
    target = Target.of(row)
  _record(target, message, deliver(target, message))
  return True


def _record(target: Target, message: Message, error: str | None) -> None:
  if error:
    # Channel ids only: links and message text stay out of logs.
    logger.warning("notification channel %s: %s", target.id[:8], error)
  try:
    record_outcome(target, message, error)
  except Exception as exc:
    # No traceback: its frames and SQL parameters hold the message text.
    logger.warning("notification channel %s: outcome not recorded (%s)", target.id[:8], type(exc).__name__)


def _uncopied(count: int) -> str:
  return "1 notification wasn't" if count == 1 else f"{count} notifications weren't"


def _deliver_count(channel_id: str, count: int, apps: AppFilter, unattributable: int) -> bool:
  """Send one "N more" message; False once the channel is gone.

  A count is true only for the app choice its notifications were chosen
  under. If that choice has changed, no number is sent; the channel's activity
  says how many weren't copied instead.
  """
  with SessionLocal() as db:
    row = db.get(models.NotificationChannel, channel_id)
    if row is None:
      return False
    target, current_apps = Target.of(row), _filter_of(row)
    wants_copies = bool(row.copy_notifications)
  if count and (current_apps != apps or not wants_copies):
    unattributable += count
    count = 0
  if count:
    # Send straight after reading the channel, before any other write, so
    # the count goes to the link and app choice it was just checked against.
    noun = "notification is" if count == 1 else "notifications are"
    summary = Message(
      title=f"{count} more {noun} in Möbius",
      body="They arrived while this channel was busy, so they weren't copied one by one.",
      url=get_settings().frontend_origin.rstrip("/") + "/shell/",
      notification_id=f"summary-{uuid.uuid4()}", source_type="system", source_id=None,
    )
    error = deliver(target, summary)
    if error:
      error = _clip(f"{_uncopied(count)} copied here. {error}", 300)
    _record(target, summary, error)
  if unattributable:
    # Copies left out are an activity note, separate from whether a send worked.
    _record_omission(target, unattributable, (
      f"{_uncopied(unattributable)} copied here because the channel's settings "
      "changed while they waited; they are in Möbius."
    ))
  return True


def _record_omission(target: Target, count: int, note: str | None) -> None:
  """Note copies that were not sent in the channel's activity, unless its link changed.

  Nothing went to the service, so ``last_sent_at`` and ``last_error`` stay
  as they were, and the next successful copy does not erase the note.
  """
  if not note:
    return
  try:
    noun = "notification" if count == 1 else "notifications"
    with SessionLocal() as db:
      _add_activity(db, target, "notification", f"{count} {noun} not copied", _clip(note, 300))
      db.commit()
  except Exception as exc:
    # No traceback: its frames and SQL parameters hold the note text.
    logger.warning("notification channel %s: omission not recorded (%s)", target.id[:8], type(exc).__name__)


def _count_overflow(queue: _ChannelQueue, apps: AppFilter) -> None:
  if queue.count and queue.count_apps != apps:
    # One count describes one app choice. Never merge two into a number that
    # is true for neither.
    queue.unattributable += queue.count
    queue.count = 0
  queue.count_apps = apps
  queue.count += 1


def _take_step(queue: _ChannelQueue):
  # Counts and waiting copies take turns, so a channel that never catches up
  # still hears how many it missed and still gets its older copies.
  if (queue.count or queue.unattributable) and not (queue.counted_last and queue.waiting):
    step = ("count", queue.count, queue.count_apps, queue.unattributable)
    queue.count = queue.unattributable = 0
    queue.counted_last = True
    return step
  queue.counted_last = False
  return ("copy", queue.waiting.popleft())


def _schedule(channel_id: str) -> None:
  try:
    _SENDS.submit(_send_step, channel_id)
  except RuntimeError:
    # The pool refuses work only once the interpreter is shutting down.
    with _LOCK:
      queue = _QUEUES.pop(channel_id, None)
    unsent = (len(queue.waiting) + queue.count + queue.unattributable) if queue else 0
    logger.warning("notification channel %s: %d copies not sent at shutdown", channel_id[:8], unsent)


def _send_step(channel_id: str) -> None:
  """One pool job: one send for this channel, then back in line if it has more."""
  with _LOCK:
    step = _take_step(_QUEUES[channel_id])
  alive = True
  try:
    if step[0] == "copy":
      alive = _deliver_copy(channel_id, step[1])
    else:
      alive = _deliver_count(channel_id, *step[1:])
  except Exception:
    logger.exception("notification channel %s: send failed", channel_id[:8])
  with _LOCK:
    queue = _QUEUES[channel_id]
    if alive and queue.has_work():
      again = True
    else:
      # Done, or the channel was removed: its waiting copies go with it.
      del _QUEUES[channel_id]
      again = False
  if again:
    _schedule(channel_id)


def send_later(selected: tuple[Selected, ...], message: Message) -> None:
  """Queue a copy for each channel; never waits on a service and never retries."""
  # Clip the title and text exactly as every send and activity entry does, so
  # a waiting copy's text is bounded. The link and ids are kept whole.
  message = replace(message, title=_clip(message.title, 200), body=_clip(message.body, _BODY_MAX) or None)
  for item in selected:
    with _LOCK:
      queue = _QUEUES.get(item.channel_id)
      start = queue is None
      if start:
        if len(_QUEUES) >= _MAX_QUEUED_CHANNELS:
          continue
        queue = _QUEUES[item.channel_id] = _ChannelQueue()
      if len(queue.waiting) < _WAITING_PER_CHANNEL:
        queue.waiting.append(message)
      else:
        _count_overflow(queue, item.apps)
    if start:
      _schedule(item.channel_id)


def _follows(row: models.NotificationChannel, source_type: str, source_id: str | None) -> bool:
  """Whether this channel wants a copy of a notification from this source."""
  if not row.copy_notifications:
    return False
  if row.app_ids is None:
    return True
  return source_type == "app" and source_id in {str(app_id) for app_id in row.app_ids}


def channels_for(db: Session, owner_id: int, source_type: str, source_id: str | None) -> tuple[Selected, ...]:
  """The owner's channels that want a notification from this source."""
  rows = db.query(models.NotificationChannel).filter(
    models.NotificationChannel.owner_id == owner_id,
  ).all()
  return tuple(
    Selected(row.id, _filter_of(row)) for row in rows if _follows(row, source_type, source_id)
  )
