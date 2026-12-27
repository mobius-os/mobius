"""An app's use of the owner's paired devices: what it may see, and the owner's answers.

An app that declares ``permissions.use_devices`` sees the names of the devices
paired through Connect. It can run nothing on one until the owner allows that
device for that app, on the shell's own confirm sheet (owner grant ``device``);
withdrawing needs no confirmation. Only the app's reviewed service may then run
commands, and only its own (``routes/connect.get_command_sender``).

The answer lives on the device's record, under the app's installation id, so
unpairing the device ends it, and so does taking back the app's access or
deleting the app (``connect.forget_app``), even if it is later restored.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app import activity, app_connections, app_consent, models, owner_grants
from app.database import get_db
from app.deps import Principal, get_principal, reject_cross_site
from app.routes import connect
from app.routes.app_consent import _own_app_or_owner

router = APIRouter(prefix="/api/apps", tags=["app-devices"])


class DeviceChoice(BaseModel):
  """One paired device, by its Connect id."""
  model_config = ConfigDict(extra="forbid")
  device: str = Field(pattern=r"^h_[0-9a-f]{16}$")


def declared_app(db: Session, app_id: int) -> models.App:
  """The live app, or the refusal that says why it may not use devices."""
  app = app_connections.live_app(db, app_id)
  if not connect.app_declares_devices(app):
    raise HTTPException(status_code=422, detail={
      "code": "devices_not_declared",
      "message": f"{app.name} does not list permissions.use_devices in its manifest.",
    })
  if app_consent.dormant(app):
    raise HTTPException(status_code=409, detail={
      "code": "consent_required",
      "message": f"Allow {app.name}'s access first, then choose a device.",
    })
  return app


def _paired_device(device: str) -> dict:
  host = connect._load_host(device)
  if host is None or not host.get("token_sha256"):
    raise HTTPException(status_code=404, detail="That device is not paired.")
  return host


def status(app: models.App) -> dict[str, Any]:
  """The owner's paired devices, and which of them this app may use."""
  return {"app_id": app.id, "devices": [
    {
      "device": host["id"],
      "name": host.get("name") or "Machine",
      "platform": host.get("platform"),
      "online": host["id"] in connect._channels,
      "allowed": connect.host_allows_app(host, app.install_id),
    }
    for host in connect._list_hosts() if host.get("token_sha256")
  ]}


def _allow(app: models.App, device: str) -> None:
  def add(host: dict) -> None:
    host["allowed_apps"] = sorted({*(host.get("allowed_apps") or []), app.install_id})

  if connect._update_host(device, add) is None:
    raise HTTPException(status_code=404, detail="That device is not paired.")


def confirm_sheet(db: Session, app_id: int, choice: DeviceChoice) -> tuple[str | None, dict]:
  """(app token nonce, sheet words) for the owner's confirm sheet."""
  app = declared_app(db, app_id)
  host = _paired_device(choice.device)
  name = host.get("name") or "Machine"
  return app.token_nonce, {
    "headline": f"Let {app.name} use {name}",
    # Two devices can share a name, so the sheet says what each one runs.
    "facts": [{"label": "Device", "value": f"{name} ({host.get('platform') or 'unknown system'})"}, {
      "label": "What it allows",
      "value": (f"{app.name} can run commands on {name} with your account there: read and "
                "change files, and control programs. Allow it only if you trust this app. "
                "You can turn it off in the app or by removing the device in Connect."),
    }],
    "verb": "Allow", "tone": "caution",
  }


@router.get("/{app_id}/devices")
def read_devices(
  app_id: int,
  principal: Principal = Depends(get_principal),
  db: Session = Depends(get_db),
):
  """The owner's paired devices and which of them this app may use."""
  _own_app_or_owner(principal, app_id)
  return status(declared_app(db, app_id))


@router.post("/{app_id}/devices", dependencies=[Depends(reject_cross_site)])
def allow_device(
  app_id: int,
  body: DeviceChoice,
  principal: Principal = Depends(get_principal),
  db: Session = Depends(get_db),
):
  """Let the app's service run commands on one device. The app spends the
  owner's tap on the confirm sheet; the owner's own session needs none."""
  _own_app_or_owner(principal, app_id)
  app = declared_app(db, app_id)
  owner_grants.consume_owner_grant(db, principal, app_id, "device", body)
  _allow(app, body.device)
  activity.log_event("app_device", app_id=app.id, slug=app.slug,
                     action="allowed", device=body.device)
  return status(app)


# On the event loop, which owns Connect's live commands.
@router.delete("/{app_id}/devices", dependencies=[Depends(reject_cross_site)])
async def withdraw_device(
  app_id: int,
  body: DeviceChoice,
  principal: Principal = Depends(get_principal),
  db: Session = Depends(get_db),
):
  """Withdraw one device. It narrows, so it needs no confirmation: the next
  command is refused, and what the app still runs there is asked to stop."""
  _own_app_or_owner(principal, app_id)
  app = app_connections.live_app(db, app_id)
  _paired_device(body.device)
  stopped = connect.end_app_access(body.device, app.install_id)
  activity.log_event("app_device", app_id=app.id, slug=app.slug,
                     action="withdrawn", device=body.device)
  if not stopped:
    raise HTTPException(
      status_code=503,
      detail="The device was withdrawn, but what the app runs there did not stop. Try again.",
    )
  return status(app)
