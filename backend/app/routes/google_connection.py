"""Settings › Google: connect Gmail, Calendar and Drive with one personal-mode Google client and one sign-in.

The owner creates a single-user ("Personal mode") OAuth client in the Google
Cloud console and pastes its id and secret here; they are kept in the key
vault as the key ``Google`` (Settings › Keys), and the issuer registration
points at it (``vault:Google``). Möbius then opens one Google consent screen
for every service in ``google_workspace``. Each service is an ordinary MCP
connection sharing that sign-in (``begin_sign_in`` members), and the agent
reaches the tools through the normal connection broker. Actions Google holds for the
owner's confirmation are answered through ``connector_confirmations``, and so
is a permission an agent needs but the owner has not granted yet: allowing it
opens Google's consent screen for that one permission (``permission_sign_in_url``),
added to the existing grant.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app import connector_oauth
from app import connectors as core
from app import key_vault
from app import models
from app.database import get_db
from app.deps import (
  get_owner_or_app_with_connections_manage,
  reject_cross_site,
  require_nondelegated_owner_or_app_control,
)
from app.google_workspace import IDENTITY_SCOPES, SERVICES, Service, consent_scopes
from app.routes.connectors import (
  SignInMember,
  _oauth_row,
  add_probed_connection,
  begin_sign_in,
  delete_connection_rows,
)

log = logging.getLogger(__name__)

router = APIRouter(
  prefix="/api/google-connection",
  tags=["google-connection"],
  dependencies=[Depends(reject_cross_site)],
)

GOOGLE_ISSUER = "https://accounts.google.com"
# Google's personal-mode onboarding, preset to a web client flagged as an AI
# agent with the Workspace APIs and MCP services enabled. Google documents no
# parameter for the redirect URI, so the owner copies that one value.
PERSONAL_SETUP_URL = (
  "https://console.cloud.google.com/auth/overview/personal"
  "?apis=ws,wsmcp&clientType=web&isAgent=true"
)
_USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"
VAULT_KEY = "Google"
CLIENT_MODE = connector_oauth.VAULT_MODE_PREFIX + VAULT_KEY
# The client authenticates to Google's token endpoint with HTTP Basic, the
# standard OAuth client authentication; agents never need to read it.
_VAULT_RECIPE = {"type": "basic", "username": "client_id", "password": connector_oauth.VAULT_SECRET_PART}
_VAULT_GRANTS = {
  "agents": False,
  "sites": [{"host": "oauth2.googleapis.com", "methods": ["POST"], "paths": ["/token", "/revoke"]}],
}
# Account email per grant (keyed by connection and sign-in time), so Settings
# asks Google once per sign-in rather than on every read.
_account_emails: dict[str, str] = {}


class ConnectBody(BaseModel):
  client_id: str = Field(default="", max_length=512)
  # Optional when the same client is already saved, so signing in again or
  # granting a missing service needs no secret.
  client_secret: str = Field(default="", max_length=4096)


def _connection(db: Session, service: Service) -> models.Connector | None:
  return (
    db.query(models.Connector)
    .filter(models.Connector.url == service.url)
    .order_by(models.Connector.id)
    .first()
  )


def _registration(db: Session) -> models.OAuthClientRegistration | None:
  return (
    db.query(models.OAuthClientRegistration)
    .filter(models.OAuthClientRegistration.issuer == GOOGLE_ISSUER)
    .first()
  )


async def _account_email(db: Session, row: models.Connector, oauth: models.ConnectorOAuth) -> str:
  key = f"{row.id}:{oauth.connected_at}"
  if key not in _account_emails:
    try:
      token = await connector_oauth.usable_access_token(db, row.id, generation=str(row.capability_id))
      status, body, _ = await connector_oauth.oauth_json_request(
        "GET", _USERINFO_URL, headers={"Authorization": f"Bearer {token}"}, timeout_seconds=8.0,
      ) if token else (0, {}, {})
    except core.ConnectorError:
      return ""
    if status != 200 or not body.get("email"):
      return ""
    _account_emails[key] = str(body["email"])
  return _account_emails[key]


@dataclass(frozen=True)
class _Client:
  kept: bool = False    # the registration points at the vault key, still there
  locked: bool = False  # sealed to the vault password (Settings › Keys)
  open: bool = True     # usable now: not locked, or unlocked for the hour


async def _client(reg: models.OAuthClientRegistration | None) -> _Client:
  if reg is None or reg.mode != CLIENT_MODE:
    return _Client()
  try:
    keys = (await key_vault.vault_call("GET", "/keys"))["keys"]
  except (key_vault.VaultUnavailable, key_vault.VaultTimeout, key_vault.VaultRefused):
    return _Client(kept=True)  # Unknown: keep showing the saved client rather than asking again.
  record = next((key for key in keys if key.get("name") == VAULT_KEY), None)
  if record is None:
    return _Client()
  locked = bool(record.get("locked"))
  return _Client(kept=True, locked=locked, open=not locked or bool(record.get("unlocked_until")))


async def _require_open_client(reg: models.OAuthClientRegistration | None) -> None:
  """A sign-in reads the client when Google answers: refuse one now that would
  fail then, with what the owner can do about it."""
  if not (await _client(reg)).open:
    raise HTTPException(
      status_code=409,
      detail=f"“{VAULT_KEY}” is locked in Settings › Keys. Unlock it there, then try again.",
    )


async def _status(db: Session) -> dict:
  reg = _registration(db)
  client = await _client(reg)
  kept = client.kept
  services, account = {}, ""
  for service in SERVICES:
    row = _connection(db, service)
    oauth = _oauth_row(db, row.id) if row is not None else None
    connected = bool(oauth is not None and oauth.access_token_encrypted)
    granted = service.granted(list(oauth.scopes_granted or [])) if connected else []
    labels = [permission.label for permission in granted]
    services[service.key] = {
      "name": service.name,
      "connected": connected,
      # What was allowed on Google's consent screen, e.g. ["Read", "Drafts and sending"].
      "access": labels,
      # What could still be added on Google's screen (Settings offers "Add access").
      "not_granted": [p.label for p in service.permissions if p.label not in labels],
      # Why a set-up service is not connected: unticked on Google's consent
      # screen, or its sign-in expired. None while connected or never set up.
      "detail": row.status_detail if row is not None and not connected else None,
      # Lets Settings tell a fresh sign-in from the grant it replaces.
      "signed_in_at": oauth.connected_at.isoformat() if connected and oauth.connected_at else None,
    }
    if connected and not account:
      account = await _account_email(db, row, oauth)
  return {
    "redirect_uri": connector_oauth.redirect_uri(),
    "setup_url": PERSONAL_SETUP_URL,
    "client_id": reg.client_id if kept else "",
    "client_key": VAULT_KEY if kept else "",
    "vault_key": VAULT_KEY,
    # With a vault password, the client key is locked: Google works only while
    # it is unlocked, so Settings asks the owner to unlock it for good.
    "client_locked": client.locked,
    "client_open": client.open,
    "account": account,
    "services": services,
  }


@router.get("")
async def google_connection_status(
  _owner: models.Owner = Depends(get_owner_or_app_with_connections_manage),
  db: Session = Depends(get_db),
):
  return await _status(db)


async def _save_client(client_id: str, secret: str) -> None:
  """Keep the client in the key vault, where the owner sees and manages it."""
  try:
    await key_vault.vault_call("PUT", f"/keys/{VAULT_KEY}", {
      "parts": [
        {"name": "client_id", "label": "Client ID", "value": client_id, "secret": False},
        {"name": connector_oauth.VAULT_SECRET_PART, "label": "Client secret", "value": secret, "secret": True},
      ],
      "inject": _VAULT_RECIPE,
      "grants": _VAULT_GRANTS,
    }, caller="owner")
  except (key_vault.VaultUnavailable, key_vault.VaultTimeout) as exc:
    raise HTTPException(status_code=503, detail="The key vault is unavailable. Try again shortly.") from exc
  except key_vault.VaultRefused as exc:
    raise HTTPException(status_code=exc.status, detail=exc.reason) from exc


@router.post("", dependencies=[Depends(require_nondelegated_owner_or_app_control)])
async def connect_google(
  body: ConnectBody,
  _owner: models.Owner = Depends(get_owner_or_app_with_connections_manage),
  db: Session = Depends(get_db),
):
  """Save the client and start one sign-in for every Google service.

  Returns the Google authorization URL: one consent screen listing Gmail,
  Calendar and Drive. The same call connects, grants a service that was
  unticked, and signs in again.
  """
  client_id = body.client_id.strip()
  secret = body.client_secret.strip()
  if not client_id:
    raise HTTPException(status_code=400, detail="Enter the client ID.")
  reg = _registration(db)
  if secret:
    await _save_client(client_id, secret)
    reg = reg or models.OAuthClientRegistration(issuer=GOOGLE_ISSUER, client_id=client_id)
    reg.mode, reg.client_id, reg.client_secret_encrypted = CLIENT_MODE, client_id, None
    db.add(reg)
    db.commit()
    log.info("Google client saved to the key vault")
  elif reg is None or reg.client_id != client_id or not (await _client(reg)).kept:
    raise HTTPException(status_code=400, detail="Enter the client secret.")
  await _require_open_client(reg)

  members: list[SignInMember] = []
  for service in SERVICES:
    row = _connection(db, service) or await add_probed_connection(
      db, url=service.url, name=service.name, auth_header=None, auth_secret=None,
    )
    oauth = _oauth_row(db, row.id)
    if oauth is None or connector_oauth._normalize_issuer(str(oauth.issuer)) != GOOGLE_ISSUER:
      raise HTTPException(status_code=502, detail=f"{service.name} did not offer Google sign-in. Try again later.")
    members.append(SignInMember(row.id, str(row.capability_id), service.scopes))

  try:
    authorize_url = await begin_sign_in(
      db, members[0].connector_id, members[0].generation,
      scopes=consent_scopes(), members=tuple(members),
    )
  except connector_oauth.ClientSetupRequired as exc:
    raise HTTPException(status_code=409, detail="Save the Google client first.") from exc
  return {"authorize_url": authorize_url, **(await _status(db))}


async def permission_sign_in_url(db: Session, scope: str) -> str:
  """Google's consent screen for one more permission, added to the existing grant."""
  members = tuple(
    SignInMember(row.id, str(row.capability_id), service.scopes)
    for service in SERVICES if (row := _connection(db, service)) is not None
  )
  if not members:
    raise HTTPException(status_code=409, detail="Google is not connected.")
  await _require_open_client(_registration(db))
  try:
    return await begin_sign_in(
      db, members[0].connector_id, members[0].generation,
      scopes=[*IDENTITY_SCOPES, scope], members=members, incremental=True,
    )
  except connector_oauth.ClientSetupRequired as exc:
    raise HTTPException(status_code=409, detail="The Google client is missing. Set it up again in Settings.") from exc


@router.delete("", dependencies=[Depends(require_nondelegated_owner_or_app_control)])
async def disconnect_google(
  _owner: models.Owner = Depends(get_owner_or_app_with_connections_manage),
  db: Session = Depends(get_db),
):
  """Remove every Google connection, revoke the grant, and forget the client."""
  refresh_tokens: set[str] = set()
  revocation_endpoint = None
  for service in SERVICES:
    row = _connection(db, service)
    if row is None:
      continue
    oauth = _oauth_row(db, row.id)
    if oauth is not None and oauth.refresh_token_encrypted:
      refresh_tokens.add(core.decrypt_oauth(oauth.refresh_token_encrypted))
      revocation_endpoint = revocation_endpoint or oauth.revocation_endpoint
    delete_connection_rows(db, row.id, str(row.capability_id))
  # Another Google connection added through Integrations may still sign in
  # with this client; keep it then.
  still_used = (
    db.query(models.ConnectorOAuth)
    .filter(models.ConnectorOAuth.issuer == GOOGLE_ISSUER)
    .filter(models.ConnectorOAuth.auth_mode == "browser")
    .first()
  )
  reg = _registration(db)
  if reg is not None and reg.mode == CLIENT_MODE and still_used is None:
    db.delete(reg)
    db.commit()
    try:
      await key_vault.vault_call("DELETE", f"/keys/{VAULT_KEY}", caller="owner")
    except (key_vault.VaultUnavailable, key_vault.VaultTimeout, key_vault.VaultRefused):
      log.warning("Google client key could not be removed from the vault")
  # Best-effort, after the local rows are gone. One sign-in is one grant:
  # revoking its refresh token ends access for every service.
  for token in refresh_tokens if revocation_endpoint else ():
    try:
      await connector_oauth.oauth_json_request(
        "POST", str(revocation_endpoint),
        form={"token": token, "token_type_hint": "refresh_token"}, timeout_seconds=8.0,
      )
    except core.ConnectorError:
      pass
  log.info("Google disconnected")
  return await _status(db)
