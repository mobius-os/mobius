"""The version check for installed apps' agent tools.

Möbius's own tools are one checked-in, revisioned contract
(``tool_contract.py``, TOOL_CONTRACT.md). An app's tools come from its
accepted capability contract (``agent.tools``, app_capabilities.py), which
every apply, install and update rewrites, so they could change silently.
This module gives them the same check without a second approval step:

- Whenever an app's accepted contract is written, its agent-visible tool
  surface (each tool's agent-facing name, description, input schema and
  ``always_load``) is compared with the app's last recorded one. A
  difference is recorded as the app's next tool revision
  (``models.AppToolRevision``) with what changed and the app version it came
  from. Nothing is refused or held: owner applies and Store updates go
  through exactly as before, and the record is what makes the change
  deliberate and visible.
- ``app_tool_set`` names the exact set live runs are offered: one digest
  over every live app's recorded revision, beside the platform contract's
  revision, so a run or a training example can say which tools it saw.

The comparison runs from a session hook, so no writer of a contract can skip
it, and once at boot for contracts written outside the ORM (migrations) or
before this check existed.
"""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Any

from sqlalchemy import event
from sqlalchemy.orm import Session

from app import models

log = logging.getLogger(__name__)

# Session.info key: revisions recorded by this session, for the request that
# caused them (apply_app reports them back).
RECORDED = "app_tool_revisions_recorded"
_PENDING = "app_tool_revisions_pending"
_SURFACE_FIELDS = ("description", "input_schema", "always_load")


def tool_surface(app: models.App) -> list[dict[str, Any]]:
  """What agents are shown of this app's accepted tools, in listing order."""
  from app.app_capabilities import agent_tools_from_contract
  from app.app_tools import exposed_tool_name

  return [
    {
      "name": exposed_tool_name(app.slug, declaration.get("name", "")),
      "description": declaration.get("description"),
      "input_schema": declaration.get("input_schema"),
      "always_load": declaration.get("always_load") is True,
    }
    for declaration in agent_tools_from_contract(app.capability_contract)
  ]


def surface_digest(surface: Any) -> str:
  canonical = json.dumps(surface, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
  return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _changes(before: list[dict], after: list[dict]) -> dict[str, Any]:
  old = {tool["name"]: tool for tool in before}
  new = {tool["name"]: tool for tool in after}
  return {
    "added": [name for name in new if name not in old],
    "removed": [name for name in old if name not in new],
    "changed": {
      name: [field for field in _SURFACE_FIELDS if old[name].get(field) != tool.get(field)]
      for name, tool in new.items()
      if name in old and any(old[name].get(field) != tool.get(field) for field in _SURFACE_FIELDS)
    },
    # Same tools, new order: the listing a model sees still changed.
    "reordered": [n for n in new if n in old] != [n for n in old if n in new],
  }


def latest_revision(db: Session, app_id: int) -> models.AppToolRevision | None:
  return (
    db.query(models.AppToolRevision)
    .filter(models.AppToolRevision.app_id == app_id)
    .order_by(models.AppToolRevision.revision.desc())
    .first()
  )


def record_tool_surface(db: Session, app: models.App) -> models.AppToolRevision | None:
  """Record ``app``'s tool surface as a new revision when it changed.

  An app that has never offered a tool records nothing; one that drops its
  last tool records an empty revision.
  """
  with db.no_autoflush:
    surface = tool_surface(app)
    digest = surface_digest(surface)
    latest = latest_revision(db, app.id)
    # Pending rows of this same flush count as recorded.
    pending = [row for row in db.new if isinstance(row, models.AppToolRevision)
               and row.app_id == app.id]
    if pending:
      latest = max(pending, key=lambda row: row.revision)
  if (latest is None and not surface) or (latest is not None and latest.digest == digest):
    return None
  changes = _changes(latest.tools if latest is not None else [], surface)
  changes["from_version"] = latest.app_version if latest is not None else None
  row = models.AppToolRevision(
    app_id=app.id,
    revision=(latest.revision + 1) if latest is not None else 1,
    digest=digest,
    app_slug=app.slug,
    app_version=app.version,
    source_commit=app.source_commit,
    tools=surface,
    changes=changes,
  )
  db.add(row)
  db.info.setdefault(RECORDED, []).append(row)
  log.info(
    "app %s (id=%s) tool revision %s from version %s to %s: added %s, removed %s, changed %s",
    app.slug, app.id, row.revision, changes["from_version"], app.version,
    changes["added"], changes["removed"], sorted(changes["changed"]),
  )
  return row


def describe(row: models.AppToolRevision) -> str:
  """One line an agent or owner reads about a recorded revision."""
  changes = row.changes or {}
  parts = [
    *([f"added {', '.join(changes['added'])}"] if changes.get("added") else []),
    *([f"removed {', '.join(changes['removed'])}"] if changes.get("removed") else []),
    *(f"changed {name} ({', '.join(fields)})" for name, fields in (changes.get("changed") or {}).items()),
    *(["reordered"] if changes.get("reordered") else []),
  ]
  versions = f"version {changes.get('from_version') or 'unknown'} to {row.app_version or 'unknown'}"
  return (f"{row.app_slug}'s agent tools are now tool revision {row.revision} "
          f"({versions}): {'; '.join(parts) or 'first record'}.")


def recorded_for(db: Session, app_id: int) -> list[models.AppToolRevision]:
  """Revisions this session recorded for one app, taken once."""
  rows = db.info.get(RECORDED) or []
  mine = [row for row in rows if row.app_id == app_id]
  db.info[RECORDED] = [row for row in rows if row.app_id != app_id]
  return mine


def app_tool_set(db: Session) -> dict[str, Any]:
  """The exact app tool set live runs are offered, named by one digest.

  Each live app contributes its recorded revision; the digest covers the
  surfaces actually offered (live_app_tools), so an app whose contract
  changed without a record shows ``recorded: false`` instead of borrowing
  an older revision's name.
  """
  from app.app_tools import live_app_tools
  from app import tool_contract

  offered: dict[int, list[str]] = {}
  for tool in live_app_tools(db):
    offered.setdefault(tool.app_id, []).append(tool.exposed_name)
  apps = []
  for app_id, names in offered.items():
    app = db.get(models.App, app_id)
    latest = latest_revision(db, app_id)
    surface = [tool for tool in tool_surface(app) if tool["name"] in names]
    digest = surface_digest(surface)
    apps.append({
      "app_id": app_id, "slug": app.slug, "version": app.version,
      "tool_revision": latest.revision if latest is not None else None,
      "recorded": latest is not None and latest.digest == surface_digest(tool_surface(app)),
      "digest": digest, "tools": names,
    })
  return {
    "platform_contract_revision": tool_contract.CONTRACT_REVISION,
    "platform_contract_digest": tool_contract.REVISION_DIGESTS[tool_contract.CONTRACT_REVISION],
    "digest": surface_digest([[entry["slug"], entry["digest"]] for entry in apps]),
    "apps": apps,
  }


def reconcile_all(db: Session) -> int:
  """Record every app whose accepted contract differs from its last record.

  Boot runs this for contracts written outside the ORM and for apps
  installed before the check existed (their first record).
  """
  recorded = 0
  apps = db.query(models.App).filter(models.App.capability_contract.isnot(None)).all()
  for app in apps:
    if record_tool_surface(db, app) is not None:
      recorded += 1
  db.commit()
  db.info.pop(RECORDED, None)
  return recorded


@event.listens_for(Session, "after_flush")
def _note_contract_writes(session: Session, _context: Any) -> None:
  """Note each app whose accepted contract this flush wrote."""
  from sqlalchemy import inspect

  for obj in (*session.new, *session.dirty):
    if isinstance(obj, models.App) and (
      obj in session.new or inspect(obj).attrs.capability_contract.history.has_changes()
    ):
      session.info.setdefault(_PENDING, set()).add(obj.id)


@event.listens_for(Session, "after_flush_postexec")
def _record_contract_writes(session: Session, _context: Any) -> None:
  """Compare each noted app's tools with its record; the commit flushes any new row."""
  for app_id in session.info.pop(_PENDING, ()):
    app = session.get(models.App, app_id)
    if app is not None:
      try:
        record_tool_surface(session, app)
      except Exception:  # A record must never fail an apply or update.
        log.exception("could not record the tool surface of app id=%s", app_id)
