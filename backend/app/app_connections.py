"""An app's optional owner connections: what it may ask for, and the owner's answers.

An Admin app names connections its agents may use only once the owner allows
each one (``agent.optional_connections``), typically when the owner switches
on the feature that needs it. The app reads where each stands, asks the shell
to confirm one (the owner-grant sheet, action ``connection``), then repeats its
normal request; withdrawing one needs no confirmation. The answers live on the
app's acceptance record (``app_consent.granted_connections``).
"""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app import app_consent, connection_managers, models


class ConnectionChoice(BaseModel):
  """One optional connection, by its stable name, e.g. ``google/gmail``."""
  model_config = ConfigDict(extra="forbid")
  connection: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]*/[a-z0-9][a-z0-9_-]*$", max_length=128)


class BoundChoice(ConnectionChoice):
  """What the owner's confirmation is bound to: the connection, and the state
  of the app's access and of that connection when the owner tapped
  (``app_consent.connection_generation``). Any change since makes it unusable."""
  generation: str


def bound_choice(app: models.App, choice: ConnectionChoice) -> BoundChoice:
  return BoundChoice(connection=choice.connection,
                     generation=app_consent.connection_generation(app, choice.connection))


def live_app(db: Session, app_id: int) -> models.App:
  app = db.query(models.App).filter(
    models.App.id == app_id, models.App.deleted_at.is_(None)).first()
  if app is None:
    raise HTTPException(status_code=404, detail="App not found.")
  return app


def require_optional(app: models.App, name: str) -> connection_managers.Service:
  """The service an app may ask for, or the refusal that says why it may not."""
  service = connection_managers.service_named(name)
  if service is None or name not in app_consent.optional_connections(app):
    raise HTTPException(status_code=422, detail={
      "code": "connection_not_declared",
      "message": f"{app.name} does not list {name} in agent.optional_connections.",
    })
  if app_consent.dormant(app):
    raise HTTPException(status_code=409, detail={
      "code": "consent_required",
      "message": f"Allow {app.name}'s access first, then turn this on.",
    })
  return service


def _connected(db: Session, service: Any) -> bool:
  """Whether the owner has this connection set up and signed in."""
  row = db.query(models.Connector).filter(
    models.Connector.url == service.url, models.Connector.enabled.is_(True)).first()
  if row is None:
    return False
  if row.auth_value_encrypted:
    return True
  oauth = db.get(models.ConnectorOAuth, row.id)
  return bool(oauth is not None and oauth.access_token_encrypted)


def _asks_before_sending(service: Any) -> bool:
  return service.adapter is not None and service.adapter.ASKS_BEFORE_APP_SENDS


def status(db: Session, app: models.App) -> dict[str, Any]:
  """Where each optional connection stands, for the app's own screens.

  ``allowed`` is the owner's answer; ``connected`` whether the owner has set
  the connection up in Möbius at all, and ``settings_section`` where to.
  ``asks_before_sending``: whether the owner approves each message the app's
  agents send with it, as it is; a Möbius that does not say so may not ask."""
  granted = set(app_consent.granted_connections(app))
  connections = []
  for name in app_consent.optional_connections(app):
    service = connection_managers.service_named(name)
    if service is None:
      continue
    manager = connection_managers.manager_for(service.url)
    connections.append({
      "connection": name,
      "name": service.name,
      "allowed": name in granted,
      "connected": _connected(db, service),
      "asks_before_sending": _asks_before_sending(service),
      "managed_in": manager.name if manager else None,
      "settings_section": manager.settings_section if manager else None,
    })
  return {"app_id": app.id, "connections": connections}


def confirm_sheet(db: Session, app_id: int, choice: ConnectionChoice) -> tuple[str | None, dict]:
  """(app token nonce, sheet words) for the owner's confirm sheet."""
  app = live_app(db, app_id)
  service = require_optional(app, choice.connection)
  manager = connection_managers.manager_for(service.url)
  facts = [{
    "label": "What it allows",
    "value": (f"{app.name}'s agents can use your {service.name} connection as you, "
              "with the permissions you gave Möbius. You can turn it off in the app."),
  }]
  if _asks_before_sending(service):
    facts.append({
      "label": "Before it sends",
      "value": "Möbius shows you each email, says when to check something in Gmail, and sends it only if you allow it.",
    })
  if not _connected(db, service) and manager is not None:
    facts.append({
      "label": "Not connected yet",
      "value": f"Connect {service.name} in {manager.name} before it can be used.",
    })
  return app.token_nonce, {
    "headline": f"Let {app.name} use your {service.name}",
    "facts": facts, "verb": "Allow", "tone": "caution",
  }
