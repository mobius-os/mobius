"""VAPID key management and Web Push delivery."""

import asyncio
import base64
import hashlib
import json
import logging
import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from py_vapid import Vapid
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError

from app import models, notification_channels, presence
from app.config import get_settings

logger = logging.getLogger(__name__)

_vapid: Vapid | None = None

_QUIET_PUSH_SOURCE_TYPES = frozenset({
  "platform_conflict",
  "platform_update",
  "shell",
  "shell_rebuild",
  "shell_rebuilding",
  "shell_rebuilt",
  "shell_rebuild_failed",
})


def _is_quiet_maintenance_push(*, source_type: str | None) -> bool:
  """Return True for shell/platform maintenance notices.

  These remain in notification history but should not become OS/browser
  popups. User-facing agent/app notifications still use the normal push path.

  Suppression is decided PURELY by `source_type` membership, never by the
  free text of the title/body. The invariant: a push's copy must never change
  whether it pops. An earlier version substring-matched "platform update" in
  the text, which meant a legitimate resume push ("Your turn was paused for an
  update — tap to resume.", source_type="system") survived only by an accident
  of wording — rephrasing it toward "platform update" would have silently
  swallowed a recovery notification the owner needs. Any push that must stay
  quiet declares a maintenance source_type; everything else is delivered.
  """
  source = (source_type or "").strip().lower()
  return source in _QUIET_PUSH_SOURCE_TYPES


def _key_dir() -> Path:
  settings = get_settings()
  return Path(settings.data_dir) / "push"


def init_vapid():
  """Load or generate VAPID keys. Call once at startup."""
  global _vapid
  d = _key_dir()
  d.mkdir(parents=True, exist_ok=True)
  priv = d / "private_key.pem"
  pub = d / "public_key.pem"
  v = Vapid()
  if priv.exists():
    # Best-effort tighten perms; if the key was created by a previous
    # boot under a different uid (or by an entrypoint root step), the
    # chmod can EPERM. Don't crash startup over a perm hygiene step —
    # the key is still readable, which is what matters for boot.
    try:
      priv.chmod(0o600)
    except PermissionError:
      logger.warning(
        "Could not chmod 0o600 on existing VAPID private key at %s "
        "(owned by another uid?). Proceeding with existing perms.",
        priv,
      )
    v = Vapid.from_pem(priv.read_bytes())
  else:
    v.generate_keys()
    fd = os.open(priv, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
      f.write(v.private_pem())
    pub.write_bytes(v.public_pem())
    logger.info("Generated new VAPID keys in %s", d)
  _vapid = v


def get_public_key_base64url() -> str:
  """Return the VAPID public key as a base64url-encoded string."""
  if _vapid is None:
    raise RuntimeError("VAPID not initialized — call init_vapid() first")
  raw = _vapid.public_key.public_bytes(
    encoding=__import__("cryptography").hazmat.primitives.serialization.Encoding.X962,
    format=__import__("cryptography").hazmat.primitives.serialization.PublicFormat.UncompressedPoint,
  )
  return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def get_vapid_claims() -> dict:
  """Return VAPID claims dict for pywebpush."""
  settings = get_settings()
  return {"sub": f"mailto:admin@{settings.domain}"}


_DELIVERY_TIMEOUT_SECONDS = 10
# Push services refuse an encrypted request over 4096 bytes. aes128gcm adds an
# 86-byte header, a padding delimiter and a 16-byte tag around the plaintext.
_WEB_PUSH_MAX_PLAINTEXT_BYTES = 4096 - 86 - 1 - 16


def _web_push_data(payload: dict) -> str:
  """Serialize compactly, shortening body then title so the request fits."""
  from app.push_relay import fit_text

  def encode(title: str, body: str) -> str:
    fitted = dict(payload)
    if "title" in payload:
      fitted["title"] = title
    if payload.get("body") is not None:
      fitted["body"] = body
    return json.dumps(fitted, ensure_ascii=False, separators=(",", ":"))

  title, body = fit_text(
    str(payload.get("title") or ""), str(payload.get("body") or ""),
    lambda t, b: len(encode(t, b).encode()), _WEB_PUSH_MAX_PLAINTEXT_BYTES,
  )
  return encode(title, body)


def send_push(subscription_info: dict, payload: dict) -> bool:
  """Send a Web Push notification. Returns True on success, False on gone.

  Push services report an expired subscription as 410 Gone or 404 Not Found
  (FCM's answer for stale subscriptions); both mean the subscription is dead.
  """
  if _vapid is None:
    raise RuntimeError("VAPID not initialized — call init_vapid() first")
  # Startup and suppressed notifications do not need the delivery stack.
  # Import it only once a push is actually ready to be sent.
  from pywebpush import WebPushException, webpush

  try:
    # Pass the Vapid instance directly — pywebpush accepts it and
    # avoids the PEM-vs-raw-key parsing ambiguity in from_string().
    webpush(
      subscription_info=subscription_info,
      data=_web_push_data(payload),
      vapid_private_key=_vapid,
      vapid_claims=get_vapid_claims(),
      content_encoding="aes128gcm",
      # pywebpush defaults to no timeout; one unresponsive push service
      # would otherwise hold a worker thread indefinitely.
      timeout=_DELIVERY_TIMEOUT_SECONDS,
    )
    return True
  except WebPushException as e:
    if e.response is not None and e.response.status_code in (404, 410):
      return False
    logger.error("Web Push failed: %s", e)
    raise


class NotificationNotSaved(Exception):
  """The notification's history row was not saved, so nothing was pushed."""


@dataclass(frozen=True)
class _PreparedPush:
  notification_id: str
  payload: dict
  subscriptions: tuple[dict, ...]
  # Native push devices (Möbius mobile app): {"id", "token", "registered_at"}.
  devices: tuple[dict, ...] = ()
  # Outside channels (Slack, Discord, …) and the message they receive.
  channels: tuple[notification_channels.Selected, ...] = ()
  channel_message: notification_channels.Message | None = None


# APNs caps a collapse id at 64 bytes; FCM accepts the same key.
_COLLAPSE_KEY_MAX_BYTES = 64
_RELAY_BATCH = 100


def _collapse_key(tag: str | None, notification_id: str) -> str:
  key = tag or notification_id
  if len(key.encode()) <= _COLLAPSE_KEY_MAX_BYTES:
    return key
  return "c:" + hashlib.sha256(key.encode()).hexdigest()[:_COLLAPSE_KEY_MAX_BYTES - 2]


# The relay accepts data values up to 2048 characters and the whole message up
# to 4 KB. Measuring the URL as encoded JSON bytes keeps room for the title even
# when the target is multibyte or needs escaping.
_TAP_URL_MAX_BYTES = 2048


def tap_url(target: str | None) -> str:
  """The phone opens this on tap: always a page of this installation."""
  origin = get_settings().frontend_origin.rstrip("/")
  if (
    not isinstance(target, str) or not target.startswith("/") or target.startswith("//")
    or len(json.dumps(origin + target, ensure_ascii=False).encode()) > _TAP_URL_MAX_BYTES
  ):
    target = "/shell/"
  return origin + target


def _running_notification(
  db: Session, owner_id: int, source_type: str, source_id: str | None, tag: str,
) -> models.Notification | None:
  """The source's row under this tag whose work has not ended yet."""
  return db.query(models.Notification).filter(
    models.Notification.owner_id == owner_id,
    models.Notification.source_type == source_type,
    models.Notification.source_id == source_id,
    models.Notification.tag == tag,
    models.Notification.progress.is_not(None),
  ).order_by(models.Notification.sent_at.desc()).first()


def _prepare_owner_notification(
  db: Session,
  owner_id: int,
  *,
  title: str,
  body: str | None,
  source_type: str = "system",
  source_id: str | None = None,
  icon: str | None = None,
  target: str | None = None,
  actions: list[dict] | None = None,
  tag: str | None = None,
  progress: dict | None = None,
  notification_id: str | None = None,
  raise_unsaved: bool = False,
) -> tuple[str, _PreparedPush | None]:
  """Persist and announce one notification, returning optional push work.

  This loop-owned half performs database work and publishes live system-bus
  events. Remote Web Push is returned as inert scalar data so async callers can
  move only that blocking I/O to a worker thread without touching asyncio
  queues or a SQLAlchemy Session from the wrong thread.

  THE producer seam for owner notifications — any subsystem that wants a
  row in the notification preview calls this and nothing else. One call =
  one history row + a `notification_created` badge nudge on the system
  bus + a (possibly suppressed) Web Push. Callers never touch the
  broadcast or push machinery directly; a transient system-bus event
  that should ALSO persist in the bell gets a one-line call here at its
  publish site. Contract:
    - source_type (<=16 chars): 'system' (platform), 'agent' (chat
      agents; the /send default), 'app' + source_id=str(app_id) (also
      lights the drawer activity dot). New subsystems add a short
      stable slug.
    - target: in-scope deep-link only — '/shell/?app=<id>',
      '/shell/?chat=<id>' or '/shell/?settings=<section>'.
      Clients treat it as UNTRUSTED and fail closed on anything else.
    - tag: optional grouping key for the OS notification. It is namespaced as
      '<source_type>:<source_id>:<tag>' so a producer can replace only its own
      earlier pushes. History keeps one row per call, except below.
    - progress: {"steps": [...], "current": n} for work that is still running,
      with a tag. The next call with that tag, from the same source, updates
      the row in place; one without progress is the result and ends it.
  """
  requested_id = notification_id
  if requested_id and db.query(models.Notification.id).filter(
    models.Notification.id == requested_id,
  ).first() is not None:
    return requested_id, None
  running = _running_notification(
    db, owner_id, source_type, source_id, tag,
  ) if tag else None
  if running and running.id == requested_id:
    # The first try of this send was saved since the check above.
    return requested_id, None
  # A send that names its id gives it to the running row too, so its retry
  # finds that id above whether it started the row or updated it.
  notification_id = requested_id or (running.id if running else str(uuid.uuid4()))
  notif = running or models.Notification(
    owner_id=owner_id, source_type=source_type, source_id=source_id,
  )
  notif.id = notification_id
  notif.title, notif.body, notif.icon = title, body, icon
  notif.target, notif.actions = target, actions
  notif.tag, notif.progress = tag, progress
  notif.sent_at = datetime.now(UTC)
  # News again, however the owner left the previous step.
  notif.read_at = notif.seen_at = notif.clicked_at = None
  db.add(notif)
  from app.app_activity import mark_from_notification
  try:
    # Sessions do not autoflush: flush the insert here so a concurrent
    # duplicate surfaces as the IntegrityError below.
    db.flush()
    # App background jobs already attribute their success/failure notification
    # to the app. Make that canonical completion edge own the drawer dot too,
    # rather than requiring every cron script to remember a parallel signal.
    activity = mark_from_notification(
      db, source_type=source_type, source_id=source_id,
    )
    db.commit()
  except StaleDataError:
    # The running row went after it was read: the owner dismissed it, or a
    # retry of this send gave it this id first. Look again and decide anew.
    db.rollback()
    return _prepare_owner_notification(
      db, owner_id, title=title, body=body, source_type=source_type,
      source_id=source_id, icon=icon, target=target, actions=actions,
      tag=tag, progress=progress, notification_id=requested_id,
      raise_unsaved=raise_unsaved,
    )
  except IntegrityError:
    # A deterministic producer may be repaired concurrently (for example by
    # startup and a status read), or a sender may retry with its idempotency
    # key. The primary key is the authority: losing that insert race is
    # ordinary idempotent attach, not a failed push. The winning transaction
    # owns the live bus nudge and remote delivery.
    db.rollback()
    if db.query(models.Notification.id).filter(
      models.Notification.id == notification_id,
    ).first() is not None:
      return notification_id, None
    raise
  except Exception as exc:
    # Persist failure → SKIP push delivery. Sending a push for a
    # notification that has no history row creates a state-mismatch
    # the user can't reason about (the push exists in their OS but
    # no in-app record). Consistency wins over loud-over-silent here.
    #
    # Log loudly so the agent can find it in chat.log and react
    # (e.g. re-emit a question via the chat surface, or surface a
    # banner). The caller's path (chat-turn loop) is not broken —
    # the function still returns an id and the runner continues, unless
    # the caller asked with ``raise_unsaved`` to tell its sender to retry.
    logger.error(
      "notify_owner: persist FAILED — push SKIPPED for consistency "
      "(owner=%s source_type=%s source_id=%s title=%r). "
      "Agent should consider re-emitting via the chat surface.",
      owner_id, source_type, source_id, title,
    )
    try:
      db.rollback()
    except Exception:
      pass
    if raise_unsaved:
      raise NotificationNotSaved() from exc
    return notification_id, None

  if activity is not None:
    # The row above is durable. The replay-free event carries the marker
    # version written in that transaction so a live shell marks that one app
    # instead of re-downloading every app row; a reconnect/boot refetch
    # recovers a missed event.
    from app.broadcast import get_system_broadcast
    get_system_broadcast().publish({
      "type": "app_activity", "appId": str(activity.app_id),
      "unseenActivityVersion": activity.version,
      "appCreatedAt": activity.app_created_at,
    })

  # Replay-free nudge so a live shell's bell badge refetches immediately;
  # an SSE-reconnect refetch recovers any missed event. Deliberately BEFORE
  # the push-suppression early returns below: the bell is the in-app surface
  # those suppressions defer to, so a quiet-maintenance or watched-source
  # notification must still update the badge. Payload carries no title/body —
  # the bus is not a content channel. NOT in SYSTEM_EVENT_TYPES: agents must
  # not be able to spoof badge nudges via POST /api/notify.
  from app.broadcast import get_system_broadcast
  get_system_broadcast().publish({
    "type": "notification_created", "id": notification_id,
  })

  # Skip push when a live SSE subscriber is already watching the
  # source — the in-tab UX surfaces the event there. presence owns this
  # contract so we don't have to reach across modules into broadcast
  # internals. An app source's id names an app, not a chat, so it is
  # watched through the shell's reported visible apps instead.
  watched = (
    presence.has_app_watchers(source_id) if source_type == "app"
    else presence.has_watchers(source_id)
  )
  if watched:
    return notification_id, None

  if _is_quiet_maintenance_push(source_type=source_type):
    return notification_id, None

  payload = {
    "id": notification_id,
    "title": title,
    "body": body,
    "icon": icon,
    "target": target,
    "actions": actions,
    "tag": f"{source_type}:{source_id or ''}:{tag}" if tag else None,
  }

  subscriptions = [
    {
      "id": sub.id,
      "endpoint": sub.endpoint,
      "p256dh": sub.p256dh,
      "auth": sub.auth,
    }
    for sub in (
      db.query(models.PushSubscription)
      .filter(models.PushSubscription.owner_id == owner_id)
      .all()
    )
  ]
  devices = [
    {"id": device_id, "token": token, "registered_at": registered_at}
    for device_id, token, registered_at in (
      db.query(
        models.PushDevice.id, models.PushDevice.token,
        models.PushDevice.registered_at,
      )
      .filter(models.PushDevice.owner_id == owner_id)
      .all()
    )
  ]
  channels = notification_channels.channels_for(db, owner_id, source_type, source_id)
  channel_message = notification_channels.Message(
    title=title, body=body, url=tap_url(target), notification_id=notification_id,
    source_type=source_type, source_id=source_id,
  ) if channels else None
  # Web Push is remote I/O and may wait on several endpoints. Copy the four
  # scalar fields we need, then release the checkout before delivery. If stale
  # subscriptions are found, delivery opens a fresh short cleanup transaction.
  db.close()
  return notification_id, _PreparedPush(
    notification_id=notification_id,
    payload=payload,
    subscriptions=tuple(subscriptions),
    devices=tuple(devices),
    channels=channels,
    channel_message=channel_message,
  )


# Phone sends go through the identity broker and the mobius.you relay and can
# take tens of seconds when either is slow. They run here, off the caller's
# thread, so no notification producer (sync or async) waits on the relay.
_NATIVE_SENDS = ThreadPoolExecutor(max_workers=2, thread_name_prefix="native-push")


def _send_native_later(prepared: _PreparedPush) -> None:
  _NATIVE_SENDS.submit(_deliver_native_and_clean, prepared)


# Web Push for a caller whose answer must not wait for it (``notify_owner``'s
# ``later``): one subscription's service can take seconds, one after another.
_LATER_SENDS = ThreadPoolExecutor(max_workers=2, thread_name_prefix="web-push")


def _deliver_prepared_push(prepared: _PreparedPush) -> None:
  """Perform remote delivery from scalar data; safe to call in a worker.

  Web Push is delivered before this returns; phone sends are handed to the
  native-push workers.
  """
  stale_ids = []
  for sub in prepared.subscriptions:
    sub_info = {
      "endpoint": sub["endpoint"],
      "keys": {"p256dh": sub["p256dh"], "auth": sub["auth"]},
    }
    try:
      alive = send_push(sub_info, prepared.payload)
      if not alive:
        stale_ids.append(sub["id"])
    except Exception:
      logger.exception("push delivery failed for sub %s", sub["id"][:8])

  if prepared.devices:
    _send_native_later(prepared)

  if prepared.channels:
    notification_channels.send_later(prepared.channels, prepared.channel_message)

  if stale_ids:
    from app.database import SessionLocal
    with SessionLocal() as cleanup_db:
      cleanup_db.query(models.PushSubscription).filter(
        models.PushSubscription.id.in_(stale_ids)
      ).delete(synchronize_session=False)
      cleanup_db.commit()


def _deliver_native_and_clean(prepared: _PreparedPush) -> None:
  """Send to the owner's phones, then forget the ones the relay reports dead."""
  try:
    stale_devices = _deliver_native(prepared)
    if not stale_devices:
      return
    from app.database import SessionLocal
    with SessionLocal() as cleanup_db:
      for device in stale_devices:
        # A phone that registered again while the send was in flight has a
        # fresh relay binding; keep it.
        cleanup_db.query(models.PushDevice).filter(
          models.PushDevice.id == device["id"],
          models.PushDevice.registered_at == device["registered_at"],
        ).delete(synchronize_session=False)
      cleanup_db.commit()
  except Exception:
    logger.exception("native push delivery failed for notification %s", prepared.notification_id[:8])


def _deliver_native(prepared: _PreparedPush) -> list[dict]:
  """Send to the owner's phones through the relay; returns the dead devices.

  Like Web Push there is no retry: a failed send leaves the notification in
  the owner's history. Logs name device ids only, never tokens or content.
  """
  devices = prepared.devices
  if not devices:
    return []
  from app import push_relay

  payload = prepared.payload
  stale = []
  for start in range(0, len(devices), _RELAY_BATCH):
    batch = devices[start:start + _RELAY_BATCH]
    try:
      statuses = push_relay.send(
        [device["token"] for device in batch],
        title=payload["title"],
        body=payload["body"] or "",
        data={"url": tap_url(payload["target"]), "notificationId": prepared.notification_id},
        collapse_key=_collapse_key(payload["tag"], prepared.notification_id),
      )
    except push_relay.RelayError as exc:
      logger.warning(
        "native push to %d device(s) failed: %s", len(batch), exc.code,
      )
      continue
    for device, status in zip(batch, statuses):
      if status == "invalid_token":
        stale.append(device)
      elif status != "ok":
        logger.warning("native push to device %s: %s", device["id"][:8], status)
  return stale


def notify_owner(
  db: Session,
  owner_id: int,
  *,
  title: str,
  body: str | None,
  source_type: str = "system",
  source_id: str | None = None,
  icon: str | None = None,
  target: str | None = None,
  actions: list[dict] | None = None,
  tag: str | None = None,
  progress: dict | None = None,
  notification_id: str | None = None,
  later: bool = False,
  raise_unsaved: bool = False,
) -> str:
  """Save a notification and synchronously deliver its optional Web Push.
  With ``later`` the delivery goes to a worker: for a request whose answer
  matters to someone else, such as a guest joining the owner's project.
  With ``raise_unsaved`` a failed save raises ``NotificationNotSaved`` after
  its rollback instead of returning an id that has no row."""
  notification_id, prepared = _prepare_owner_notification(
    db,
    owner_id,
    title=title,
    body=body,
    source_type=source_type,
    source_id=source_id,
    icon=icon,
    target=target,
    actions=actions,
    tag=tag,
    progress=progress,
    notification_id=notification_id,
    raise_unsaved=raise_unsaved,
  )
  if prepared is not None:
    if later:
      _LATER_SENDS.submit(_deliver_prepared_push, prepared)
    else:
      _deliver_prepared_push(prepared)
  return notification_id


async def notify_owner_async(
  db: Session,
  owner_id: int,
  *,
  title: str,
  body: str | None,
  source_type: str = "system",
  source_id: str | None = None,
  icon: str | None = None,
  target: str | None = None,
  actions: list[dict] | None = None,
  tag: str | None = None,
  progress: dict | None = None,
  notification_id: str | None = None,
) -> str:
  """Save a notification, then deliver Web Push without blocking the loop."""
  notification_id, prepared = _prepare_owner_notification(
    db,
    owner_id,
    title=title,
    body=body,
    source_type=source_type,
    source_id=source_id,
    icon=icon,
    target=target,
    actions=actions,
    tag=tag,
    progress=progress,
    notification_id=notification_id,
  )
  if prepared is not None:
    await asyncio.to_thread(_deliver_prepared_push, prepared)

  return notification_id
