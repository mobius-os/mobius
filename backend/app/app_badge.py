"""App-reported unread counts shown as a pill on the app's sidebar row.

The app owns the number; the platform stores and displays it. Reports carry an
optional ``revision``: the app's own state revision, captured together with the
count. A report whose revision is not newer than the stored one is stale and
ignored, so concurrent reports that land out of order cannot regress the
count. An unrevisioned report always applies and resets the ordering; an app
whose revisions restart lower (for example after restoring its data from a
backup) sends one to recover. Wiping the app's data forgets its badge.

A report also names what the count means (``kind``): ``"unread"`` (the
default) or ``"updates"``. The shell announces the count accordingly and, for
updates, keeps the app's new-activity dot beside it, because a count of
available updates says nothing about what else is new in the app. The kind is
part of the report, so a stale report changes neither the count nor its kind.

Every mutation runs under ``fs_locks.app_storage_lock(app_id)`` — the boundary
that data wipes and uninstalls already hold — after the caller rechecks the
installation identity there. Within that lock the read, the stale check, the
change decision, and the write form one serialized transition.
"""

from dataclasses import dataclass
from typing import Literal

from sqlalchemy.orm import Session

from app import models

# SQLite INTEGER is a signed 64-bit value; counts and revisions use its range.
# The pill itself shows "99+" past 99 (frontend appBadge.js).
MAX_BADGE_INTEGER = 2**63 - 1

BadgeKind = Literal["unread", "updates"]


@dataclass(frozen=True)
class BadgeReport:
  """The stored badge after a report, and what the report did."""

  count: int
  revision: int | None
  kind: BadgeKind
  applied: bool
  changed: bool


def apply_report(
  db: Session, app_id: int, count: int, revision: int | None, kind: BadgeKind,
) -> BadgeReport:
  """Apply one report; the caller holds the app's storage lock and commits."""
  row = (
    db.query(models.AppBadgeState)
    .populate_existing()
    .filter(models.AppBadgeState.app_id == app_id)
    .first()
  )
  if (
    row is not None and revision is not None and row.revision is not None
    and revision <= row.revision
  ):
    return BadgeReport(
      row.count, row.revision, row.kind, applied=False, changed=False,
    )
  previous = (row.count, row.kind) if row is not None else (0, "unread")
  if row is None:
    row = models.AppBadgeState(app_id=app_id)
    db.add(row)
  row.count = count
  row.revision = revision
  row.kind = kind
  return BadgeReport(
    count, revision, kind, applied=True, changed=previous != (count, kind),
  )


def clear(db: Session, app_id: int) -> None:
  """Forget the app's badge, e.g. when its data is wiped or it is removed."""
  db.query(models.AppBadgeState).filter(
    models.AppBadgeState.app_id == app_id,
  ).delete(synchronize_session=False)


def annotate_apps(db: Session, apps: list[models.App]) -> list[models.App]:
  """Attach the response-only ``badge_count`` and ``badge_kind`` to app rows."""
  ids = [app.id for app in apps]
  badges = {}
  if ids:
    badges = {
      app_id: (count, kind)
      for app_id, count, kind in db.query(
        models.AppBadgeState.app_id, models.AppBadgeState.count,
        models.AppBadgeState.kind,
      ).filter(models.AppBadgeState.app_id.in_(ids))
    }
  for app in apps:
    app.badge_count, app.badge_kind = badges.get(app.id, (0, "unread"))
  return apps
