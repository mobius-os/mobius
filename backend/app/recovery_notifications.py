"""Transaction-bound notification receipts for reversible deletion."""

import hashlib
import logging
import uuid
from datetime import UTC, datetime
from typing import Literal

from fastapi import HTTPException
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from app import models
from app.broadcast import get_system_broadcast
from app.schemas import NotificationAction
from app.timeutil import now_naive_utc


RecoveryResource = Literal["chat", "app", "project"]
logger = logging.getLogger(__name__)


def _as_utc(value: datetime) -> datetime:
  return (
    value.replace(tzinfo=UTC)
    if value.tzinfo is None
    else value.astimezone(UTC)
  )


def recovery_resource_generation(
  resource_type: RecoveryResource,
  witness: str | datetime,
) -> str:
  """Return a non-secret identity for one persisted resource generation.

  The witness stays owned by the resource lifecycle. Apps use their random
  token nonce so a recycled integer id cannot inherit an old receipt; UUID
  resources use their immutable creation timestamp. Hashing keeps credentials
  and incidental persistence details out of notification history.
  """
  normalized = (
    _as_utc(witness).isoformat()
    if isinstance(witness, datetime)
    else witness
  )
  if not normalized:
    raise ValueError("Recovery resource generation requires a witness.")
  return hashlib.sha256(
    f"mobius-recovery-v1\0{resource_type}\0{normalized}".encode("utf-8")
  ).hexdigest()


def stage_recovery_notification(
  db: Session,
  *,
  owner_id: int,
  resource_type: RecoveryResource,
  resource_id: str,
  resource_generation: str,
  deleted_at: datetime,
  expires_at: datetime,
  resource_name: str,
) -> str:
  """Stage the Undo receipt in the caller's deletion transaction."""
  notification_id = str(uuid.uuid4())
  db.add(models.Notification(
    id=notification_id,
    owner_id=owner_id,
    source_type="shell",
    source_id=None,
    title=f"{resource_type.capitalize()} deleted",
    body=resource_name,
    actions=[{
      "action": f"recover_{resource_type}",
      "title": "Undo",
      "resource_type": resource_type,
      "resource_id": resource_id,
      "resource_generation": resource_generation,
      "deleted_at": _as_utc(deleted_at).isoformat(),
      "expires_at": _as_utc(expires_at).isoformat(),
    }],
    sent_at=datetime.now(UTC),
  ))
  return notification_id


def publish_recovery_notification(notification_id: str) -> None:
  """Wake live shells after commit; reconnect also refetches the durable row."""
  try:
    get_system_broadcast().publish({
      "type": "notification_created",
      "notificationId": notification_id,
    })
  except Exception:
    # The row is already durable. A delivery failure must not turn a committed
    # deletion into an ambiguous HTTP failure; reconnect will refetch history.
    logger.exception(
      "Recovery notification %s committed but could not be broadcast",
      notification_id,
    )


def _find_recovery_action(
  db: Session,
  *,
  owner_id: int,
  notification_id: str,
  resource_type: RecoveryResource,
  resource_id: str,
  resource_generation: str,
) -> tuple[models.Notification, int, NotificationAction]:
  notification = db.query(models.Notification).filter(
    models.Notification.id == notification_id,
    models.Notification.owner_id == owner_id,
  ).populate_existing().one_or_none()
  if notification is None:
    raise HTTPException(status_code=404, detail="Recovery receipt not found.")

  expected_action = f"recover_{resource_type}"
  for index, raw in enumerate(notification.actions or []):
    try:
      action = NotificationAction.model_validate(raw)
    except ValueError:
      continue
    if (
      action.action == expected_action
      and action.resource_type == resource_type
      and action.resource_id == resource_id
    ):
      if action.resource_generation != resource_generation:
        raise HTTPException(409, detail={
          "code": "recovery_superseded",
          "message": "This Undo belongs to an earlier item with the same identity.",
        })
      return notification, index, action
  raise HTTPException(status_code=404, detail="Recovery receipt not found.")


def validate_recovery_action(
  db: Session,
  *,
  owner_id: int,
  notification_id: str,
  resource_type: RecoveryResource,
  resource_id: str,
  resource_generation: str,
  deleted_at: datetime | None,
  link_access: str | None = None,
) -> datetime | None:
  """Validate a receipt against the current tombstone under its lifecycle lock.

  A resource id can be deleted, purged, and reused. The row generation rejects
  that successor before completion retries can run any post-commit cleanup;
  the tombstone timestamp then selects one deletion of the matching row.

  ``link_access`` is the choice this request makes about people who joined a
  project by link. A receipt completed with another choice refuses it (the
  same question may be open in two tabs) and says which one was applied; the
  same choice again is a retry.
  """
  _, _, action = _find_recovery_action(
    db,
    owner_id=owner_id,
    notification_id=notification_id,
    resource_type=resource_type,
    resource_id=resource_id,
    resource_generation=resource_generation,
  )
  receipt_deleted_at = action.deleted_at.astimezone(UTC).replace(tzinfo=None)
  if deleted_at is not None and receipt_deleted_at != deleted_at:
    raise HTTPException(409, detail={
      "code": "recovery_superseded",
      "message": "This Undo belongs to an earlier deletion. Use the latest receipt.",
    })
  if action.completed_at is not None:
    if link_access is not None and link_access != action.link_access:
      applied = {
        "keep": "with the people who joined by link",
        "end": "without the people who joined by link",
      }.get(action.link_access)
      raise HTTPException(409, detail={
        "code": "link_access_settled",
        "message": f"Already restored, {applied}." if applied else "Already restored.",
        "link_access": action.link_access,
      })
    return action.completed_at
  if now_naive_utc() >= action.expires_at.astimezone(UTC).replace(tzinfo=None):
    raise HTTPException(410, detail="Recovery window has expired.")
  if deleted_at is None:
    raise HTTPException(409, detail={
      "code": "recovery_already_restored",
      "message": "This item has already been restored.",
    })
  return None


def complete_recovery_action(
  db: Session,
  *,
  owner_id: int,
  notification_id: str,
  resource_type: RecoveryResource,
  resource_id: str,
  resource_generation: str,
  link_access: str | None = None,
) -> datetime:
  """Stage completion of the exact receipt in the restore transaction, with
  the choice it applied (``validate_recovery_action``)."""
  notification, index, action = _find_recovery_action(
    db,
    owner_id=owner_id,
    notification_id=notification_id,
    resource_type=resource_type,
    resource_id=resource_id,
    resource_generation=resource_generation,
  )
  completed_at = action.completed_at or datetime.now(UTC)
  actions = list(notification.actions or [])
  actions[index] = {
    **action.model_dump(mode="json", exclude_none=True),
    "completed_at": completed_at.isoformat(),
    **({"link_access": link_access} if link_access is not None else {}),
  }
  notification.actions = actions
  flag_modified(notification, "actions")
  return completed_at
