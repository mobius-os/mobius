"""Owner-gated registry for provider-neutral remote MCP connections."""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
import secrets
import dataclasses
import json
import weakref
from collections.abc import AsyncIterator, Callable
from contextlib import aclosing
from dataclasses import dataclass
from urllib.parse import urlparse

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import access_signal
from app import connection_files
from app import connection_managers
from app import connector_confirmations as confirmations
from app import connectors as core
from app import connector_oauth as connector_oauth_mod
from app import key_vault
from app import models
from app.database import SessionLocal, get_db
from app.platform_tools import CONNECTOR_TOOLS_ON_DEMAND_PARAM
from app.deps import (
  get_owner_or_app_with_connections_manage,
  require_nondelegated_owner_or_app_control,
  reject_cross_site,
)
from app.response_policy import serves_platform_code
from app.timeutil import now_naive_utc

log = logging.getLogger(__name__)

router = APIRouter(
  prefix="/api/connectors",
  tags=["connectors"],
  dependencies=[Depends(reject_cross_site)],
)

# Two OAuth endpoints are reached cross-origin by design and must NOT carry
# the CSRF guard: the client-metadata document is fetched by an authorization
# server, and the callback lands as the provider's top-level redirect. Both
# are safe without it — the metadata is public, and the callback authorizes
# solely on the unforgeable sealed ``state`` (no ambient credential to abuse).
public_router = APIRouter(prefix="/api/connectors", tags=["connectors"])

_MAX_CONNECTORS = 32
_BROKER_TIMEOUT = httpx.Timeout(connect=10.0, read=None, write=30.0, pool=10.0)
_UPLOAD_CHUNK_BYTES = 64 * 1024
_BROKER_REQUEST_HEADERS = {
  "accept",
  "content-type",
  "last-event-id",
  "mcp-protocol-version",
  "mcp-method",
  "mcp-name",
  "mcp-session-id",
}
_BROKER_RESPONSE_HEADERS = {
  "cache-control",
  "content-type",
  "mcp-protocol-version",
  "mcp-session-id",
}
_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
# Commits in this process wake open exchanges at once; this bounds how long a
# revocation written by another process (an operator script) can go unseen.
_BROKER_OUT_OF_PROCESS_RECHECK_SECONDS = access_signal.OUT_OF_PROCESS_RECHECK_SECONDS
_CREATE_LOCK = asyncio.Lock()


@dataclass(frozen=True)
class _BrokerSnapshot:
  url: str
  auth_header: str | None
  secret: str | None
  connector_id: int | None = None
  # Connector identity authenticated by the broker capability. Passing it to
  # token refresh prevents a deleted/recreated numeric id from refreshing a
  # replacement connection's grant.
  generation: str | None = None
  # Signed capability claims, checked again while a long response streams.
  lineage: dict | None = None
  # Non-secret static headers the provider requires alongside auth — currently
  # only Google Cloud's ``x-goog-user-project`` billing/quota project. A tuple
  # of (name, value) pairs keeps the frozen snapshot cleanly copyable through
  # ``dataclasses.replace`` when the OAuth token is attached.
  extra_headers: tuple[tuple[str, str], ...] = ()
  # The connection's display name, for an owner confirmation prompt.
  name: str = ""
  # For a managed connection's service (connection_managers): the permissions
  # granted, so the tool list marks the tools they do not allow yet and calling
  # one asks the owner for its permission. None for every other connection.
  granted_scopes: tuple[str, ...] | None = None
  # True once an OAuth access token fills auth_header/secret, so a replay
  # after a long owner confirmation re-resolves (and refreshes) it.
  oauth_attached: bool = False
  # Access-change revision captured before this snapshot's lineage was last
  # validated; any later revocation advances past it.
  access_revision: int = 0


class ConnectorCreate(BaseModel):
  url: str = Field(min_length=8, max_length=2048)
  name: str = Field(default="", max_length=128)
  auth_header: str = Field(default="", max_length=64)
  # Validate this write-only value in the route. Pydantic includes rejected
  # field input in its standard 422 body, which would echo an invalid key.
  auth_value: object = ""


class ConnectorPatch(BaseModel):
  enabled: bool | None = None
  name: str | None = Field(default=None, min_length=1, max_length=128)

  @field_validator("name")
  @classmethod
  def nonblank_name(cls, value: str | None) -> str | None:
    if value is None:
      return None
    stripped = value.strip()
    if not stripped:
      raise ValueError("Connection name must not be blank.")
    return stripped


def _public(
  row: models.Connector,
  oauth: "models.ConnectorOAuth | None" = None,
) -> dict:
  tools = row.tools_json if isinstance(row.tools_json, list) else []
  # Legacy rows persisted full tool metadata dicts; present bounded names.
  names = [
    tool.get("name") if isinstance(tool, dict) else tool
    for tool in tools
  ]
  names = [name for name in names if isinstance(name, str) and name]
  return {
    "id": row.id,
    # This generation changes at revocation boundaries. Owner mutations must
    # echo it so a reused SQLite integer key cannot target a later connection.
    "generation": row.capability_id,
    "name": row.name,
    "url": row.url,
    "enabled": row.enabled,
    "has_auth": bool(row.auth_header and row.auth_value_encrypted),
    "tools": names,
    "tool_count": len(tools),
    "est_tokens": row.est_tokens or 0,
    "status": row.status,
    "status_detail": row.status_detail,
    # OAuth surface — tokens NEVER cross this boundary, only these booleans.
    "auth_kind": "oauth" if oauth is not None else (
      "key" if row.auth_header and row.auth_value_encrypted else "none"
    ),
    "signed_in": bool(oauth is not None and oauth.access_token_encrypted),
    "scopes": list(oauth.scopes_granted or []) if oauth is not None else [],
    # Which sign-in the card should offer: "gcloud" for a Google Cloud endpoint
    # (link-and-code, no console app), else "browser" (the standard popup).
    # Only meaningful when auth_kind == "oauth".
    "oauth_flavor": (
      ("gcloud" if connector_oauth_mod.is_google_cloud_mcp_url(str(row.url))
       else "browser")
      if oauth is not None else None
    ),
    # For a gcloud grant, the quota project it will bill to (None until chosen).
    "user_project": (
      oauth.user_project if oauth is not None else None
    ),
    # Set up and owned by a settings area (connection_managers): its sign-in,
    # client, sign-out and removal happen there. None for other connections.
    "managed_by": connection_managers.public(str(row.url)),
  }


def _oauth_row(db: Session, connector_id: int) -> "models.ConnectorOAuth | None":
  return (
    db.query(models.ConnectorOAuth)
    .filter(models.ConnectorOAuth.connector_id == connector_id)
    .first()
  )


def _oauth_state_fingerprint(oauth: models.ConnectorOAuth) -> tuple:
  """Stable snapshot of every mutable field on one OAuth grant row.

  Used only around remote-call gaps where a same-generation sign-in can replace
  the grant. Ciphertexts are safe identity markers here (never returned):
  Fernet produces a new value on every authorization even when the provider
  happens to reissue the same plaintext credential.
  """
  return (
    oauth.resource,
    oauth.issuer,
    oauth.authorization_endpoint,
    oauth.token_endpoint,
    oauth.registration_endpoint,
    oauth.revocation_endpoint,
    tuple(oauth.scopes_advertised or []),
    oauth.access_token_encrypted,
    oauth.refresh_token_encrypted,
    oauth.access_expires_at,
    tuple(oauth.scopes_granted or []),
    oauth.connected_at,
    oauth.auth_mode,
    oauth.client_id,
    oauth.client_secret_encrypted,
    oauth.user_project,
  )


def _oauth_credential_fingerprint(oauth: models.ConnectorOAuth) -> tuple:
  """Identity of the access/refresh pair used for one remote operation."""
  return (oauth.access_token_encrypted, oauth.refresh_token_encrypted)


def _unique_slug(db: Session, base: str) -> str:
  slug = base
  suffix = 2
  while db.query(models.Connector.id).filter(
    models.Connector.slug == slug
  ).first():
    suffix_text = f"_{suffix}"
    slug = f"{base[:64 - len(suffix_text)]}{suffix_text}"
    suffix += 1
  return slug


def _require_generation(
  generation: str | None = Header(
    default=None,
    alias="X-Mobius-Connector-Generation",
  ),
) -> str:
  if not generation or len(generation) > 128:
    raise HTTPException(
      status_code=428,
      detail="Refresh the connection list before changing it.",
    )
  return generation


def _get_row(
  db: Session,
  connector_id: int,
  generation: str,
) -> models.Connector:
  row = db.query(models.Connector).filter(
    models.Connector.id == connector_id,
    models.Connector.capability_id == generation,
  ).first()
  if row is None:
    raise HTTPException(status_code=404, detail="Connection not found.")
  return row


def _require_loopback(request: Request) -> str:
  peer = request.client.host if request.client else ""
  try:
    address = ipaddress.ip_address(peer)
  except ValueError as exc:
    raise HTTPException(status_code=403, detail="MCP broker access denied.") from exc
  if address.version == 6 and address.ipv4_mapped is not None:
    address = address.ipv4_mapped
  if not address.is_loopback:
    raise HTTPException(status_code=403, detail="MCP broker access denied.")

  scheme, _, token = request.headers.get("authorization", "").partition(" ")
  if scheme.lower() != "bearer" or not token:
    raise HTTPException(status_code=401, detail="MCP broker capability required.")
  return token


def _snapshot_broker_row(
  db: Session,
  connector_id: int,
  capability: str,
) -> _BrokerSnapshot:
  row = db.query(models.Connector).filter(
    models.Connector.id == connector_id,
    models.Connector.enabled.is_(True),
    models.Connector.status == "ok",
  ).first()
  if row is None:
    raise HTTPException(status_code=404, detail="MCP connection unavailable.")
  try:
    lineage = core.verify_broker_capability(
      capability,
      connector_id,
      row.capability_id,
      db=db,
    )
  except core.ConnectorError as exc:
    raise HTTPException(
      status_code=401, detail="MCP broker capability rejected."
    ) from exc
  secret = None
  try:
    auth_header = core.validate_auth_header(row.auth_header)
  except core.ConnectorError as exc:
    raise HTTPException(
      status_code=502,
      detail="The connection key configuration is not valid.",
    ) from exc
  if auth_header and row.auth_value_encrypted:
    try:
      secret = core.decrypt_secret(row.auth_value_encrypted)
      core.validate_auth_secret(auth_header, secret)
    except core.ConnectorError as exc:
      raise HTTPException(
        status_code=502, detail="The connection key could not be loaded.",
      ) from exc
  # Google Cloud grants must name a quota/billing project on every call. The
  # value is a project id (not a secret), stored on the grant row; attach it as
  # a static header so it rides alongside the OAuth token resolved in the
  # broker. Absent for every other connection.
  extra_headers: tuple[tuple[str, str], ...] = ()
  oauth = (
    db.query(models.ConnectorOAuth)
    .filter(models.ConnectorOAuth.connector_id == connector_id)
    .first()
  )
  if oauth is not None and oauth.auth_mode == "gcloud" and not oauth.user_project:
    # Invariant: a Google Cloud grant with no billing project cannot satisfy a
    # tool call (the quota header is mandatory). Never broker it — status
    # already withholds it from turns; this is the authoritative backstop.
    raise HTTPException(status_code=404, detail="MCP connection unavailable.")
  if (
    oauth is not None
    and oauth.auth_mode == "gcloud"
    and oauth.user_project
  ):
    extra_headers = (("x-goog-user-project", str(oauth.user_project)),)
  return _BrokerSnapshot(
    url=str(row.url),
    auth_header=auth_header,
    secret=secret,
    connector_id=connector_id,
    generation=str(row.capability_id),
    lineage=lineage,
    extra_headers=extra_headers,
    name=str(row.name),
    granted_scopes=(
      tuple(oauth.scopes_granted or ())
      if oauth is not None and connection_managers.manager_for(str(row.url)) else None
    ),
  )


def _broker_request_headers(
  request: Request,
  snapshot: _BrokerSnapshot,
) -> dict[str, str]:
  headers = {
    name: value for name, value in request.headers.items()
    if (
      name.lower() in _BROKER_REQUEST_HEADERS
      or name.lower().startswith("mcp-param-")
    )
  }
  # The connection's own headers last, so an incoming request (which cannot
  # name these — they are not in the forwarded allowlist) can never displace or
  # forge them.
  headers.update(_service_headers(snapshot))
  return headers


def _service_headers(snapshot: _BrokerSnapshot) -> dict[str, str]:
  """What signs in to the service: the credential, and beside it any static
  headers the provider requires."""
  return {
    **core.auth_headers(snapshot.auth_header, snapshot.secret), **dict(snapshot.extra_headers),
  }


def _broker_secret_echoes(snapshot: _BrokerSnapshot):
  """The key vault's matcher for every echo of the connection credential,
  however the service escaped it (JSON ``\\/`` and ``\\u`` escapes, percent
  encoding, HTML entities, base64), or None when the request sends no secret.
  Slow for a long token: call it off the event loop, once per request."""
  if not snapshot.secret:
    return None
  submitted = snapshot.secret
  values = {
    submitted,
    core.bare_secret(snapshot.auth_header, submitted),
    *core.auth_headers(snapshot.auth_header, submitted).values(),
  }
  return key_vault.secret_echoes(*(value for value in values if value))


def _broker_response_headers(
  upstream: httpx.Response,
  echoes,
) -> dict[str, str]:
  """Forward only transport headers whose values cannot reflect a secret."""
  return {
    name: value
    for name, value in upstream.headers.items()
    if name.lower() in _BROKER_RESPONSE_HEADERS
    and not (echoes and echoes.pattern.search(value.encode("utf-8")))
  }


async def _redacted_broker_stream(
  upstream: httpx.Response,
  echoes,
):
  """Stream MCP bytes without leaking a reflected connection credential."""
  if echoes is None:
    async for chunk in upstream.aiter_bytes():
      yield chunk
    return
  redactor = key_vault.stream_redactor(echoes, b"[redacted]")
  async for chunk in upstream.aiter_bytes():
    if out := redactor.feed(chunk):
      yield out
  if out := redactor.finish():
    yield out


async def _in_chunks(body: bytes, wanted: Callable[[], bool] | None = None):
  """``body`` in pieces, so the write timeout limits each piece: sent whole, a
  large file a service reads slowly would have to arrive within one timeout.

  Ends the upload once ``wanted`` says no, or when all of it takes longer than
  ``UPLOAD_SECONDS``: the agent must not be told its call timed out while the
  call still goes through. A service discards a body cut short of its length."""
  deadline = asyncio.get_running_loop().time() + core.UPLOAD_SECONDS
  for start in range(0, len(body), _UPLOAD_CHUNK_BYTES):
    if wanted is not None and not wanted():
      raise HTTPException(status_code=409, detail="This turn ended, so the call was not sent.")
    if asyncio.get_running_loop().time() > deadline:
      raise HTTPException(status_code=504, detail="The MCP service took too long to receive the call.")
    yield body[start:start + _UPLOAD_CHUNK_BYTES]


async def _open_broker_upstream(
  request: Request,
  snapshot: _BrokerSnapshot,
  body: bytes | None = None,
  *,
  stateless_headers: dict[str, str] | None = None,
  rpc_method: str | None = None,
  wanted: Callable[[], bool] | None = None,
) -> tuple[httpx.AsyncClient, httpx.Response]:
  try:
    pinned_url, host_header, sni_host = await asyncio.wait_for(
      asyncio.to_thread(core._safe_endpoint, snapshot.url),
      timeout=10.0,
    )
  except TimeoutError as exc:
    raise HTTPException(
      status_code=504, detail="The MCP connection address did not resolve in time.",
    ) from exc
  except core.ConnectorError as exc:
    raise HTTPException(
      status_code=502, detail="The MCP connection address is no longer safe.",
    ) from exc

  client = httpx.AsyncClient(
    follow_redirects=False,
    timeout=_BROKER_TIMEOUT,
    trust_env=False,
  )
  try:
    declared_length = request.headers.get("content-length")
    has_body = (
      (declared_length is not None and declared_length != "0")
      or "transfer-encoding" in request.headers
    )
    content = (
      _in_chunks(body, wanted) if body is not None else
      request.stream() if has_body else None
    )
    if content is not None and snapshot.connector_id is not None:
      content = _revocable_broker_upload(content, snapshot.connector_id, snapshot)
    headers = _broker_request_headers(request, snapshot)
    if body is not None:
      headers["content-length"] = str(len(body))
    if stateless_headers is not None:
      # This POST is a stateless exchange, even when the agent opened a
      # legacy MCP session with the broker. These routing values belong to
      # the upstream envelope, not to the agent's transport.
      headers.pop("mcp-session-id", None)
      headers.pop("mcp-name", None)
      headers.update(stateless_headers)
    elif rpc_method is not None:
      # The broker's own request, not the agent's: a service that routes by
      # these headers must not see the method and tool of the agent's call.
      headers.pop("mcp-name", None)
      if "mcp-method" in headers:
        headers["mcp-method"] = rpc_method
    upstream_request = client.build_request(
      request.method,
      pinned_url,
      headers=headers,
      content=content,
    )
    upstream_request.headers["host"] = host_header
    upstream_request.extensions["sni_hostname"] = sni_host
    # The last moment before the provider receives anything: access withdrawn
    # while the request was read or the address resolved must stop it here,
    # not only suppress the reply. Work already sent keeps its stream checks.
    if snapshot.connector_id is not None and not await asyncio.to_thread(
      _broker_lineage_active, snapshot.connector_id, snapshot,
    ):
      raise HTTPException(status_code=401, detail="MCP broker capability rejected.")
    upstream = await client.send(upstream_request, stream=True)
    if upstream.status_code in _REDIRECT_STATUSES:
      await upstream.aclose()
      raise HTTPException(
        status_code=502,
        detail="The MCP service redirected; configure its final HTTPS address.",
      )
    return client, upstream
  except HTTPException:
    await client.aclose()
    raise
  except httpx.TimeoutException as exc:
    await client.aclose()
    raise HTTPException(status_code=504, detail="The MCP service timed out.") from exc
  except httpx.HTTPError as exc:
    await client.aclose()
    raise HTTPException(status_code=502, detail="Could not reach the MCP service.") from exc
  except BaseException:
    await client.aclose()
    raise


def _broker_lineage_active(connector_id: int, snapshot: _BrokerSnapshot) -> bool:
  """Fresh broker-side check; a copied provider token is never grant authority.

  Every table read here must be in ``access_signal.ACCESS_TABLES`` so
  that a committed change to it wakes open exchanges for a recheck.
  """
  with SessionLocal() as db:
    row = db.get(models.Connector, connector_id)
    if (row is None or not row.enabled or row.status != "ok"
        or row.capability_id != snapshot.generation):
      return False
    try:
      core.validate_broker_lineage(db, snapshot.lineage or {})
    except core.ConnectorError:
      return False
  return True


_BrokerRevoked = access_signal.AccessRevoked


def _until_broker_revoked(
  iterator, connector_id: int, snapshot: _BrokerSnapshot,
):
  """Forward ``iterator`` items, raising ``_BrokerRevoked`` once access ends."""
  return access_signal.until_revoked(
    iterator, lambda: _broker_lineage_active(connector_id, snapshot),
    checked=snapshot.access_revision,
    recheck_seconds=_BROKER_OUT_OF_PROCESS_RECHECK_SECONDS,
  )


async def _revocable_broker_upload(
  body: AsyncIterator[bytes], connector_id: int, snapshot: _BrokerSnapshot,
):
  """Stop forwarding a long request body as soon as its grant disappears."""
  async with aclosing(
    _until_broker_revoked(body, connector_id, snapshot),
  ) as chunks:
    try:
      async for chunk in chunks:
        yield chunk
    except _BrokerRevoked:
      raise HTTPException(
        status_code=401, detail="MCP broker capability rejected.",
      ) from None


@router.api_route("/{connector_id}/broker", methods=["GET", "POST", "DELETE"])
async def broker_connector(
  connector_id: int,
  request: Request,
  db: Session = Depends(get_db),
):
  """Stream one capability-authenticated MCP exchange to the pinned endpoint.

  Only provider processes in this container can reach this route. The remote
  endpoint and credential are copied out of the database, then the session is
  closed before DNS validation, request upload, or response streaming begins.
  """
  capability = _require_loopback(request)
  try:
    snapshot = _snapshot_broker_row(db, connector_id, capability)
    snapshot = await _attach_oauth_token(db, connector_id, snapshot)
  finally:
    db.close()

  # Capture the revision before validating, so a revocation that commits
  # during or after this check always wakes the exchange for a recheck.
  snapshot = dataclasses.replace(
    snapshot, access_revision=access_signal.current_revision(),
  )
  if not await asyncio.to_thread(_broker_lineage_active, connector_id, snapshot):
    raise HTTPException(status_code=401, detail="MCP broker capability rejected.")
  echoes = await asyncio.to_thread(_broker_secret_echoes, snapshot)
  manager = connection_managers.manager_for(snapshot.url)
  if _tools_on_demand(request):
    return await _broker_on_demand_exchange(request, connector_id, snapshot, echoes, manager)
  if request.method == "POST" and manager is not None:
    return await _broker_managed_exchange(request, connector_id, snapshot, echoes, manager)
  client, upstream = await _open_broker_upstream(request, snapshot)
  return _streamed_broker_response(connector_id, snapshot, echoes, client, upstream)


async def _attach_oauth_token(
  db: Session, connector_id: int, snapshot: _BrokerSnapshot,
) -> _BrokerSnapshot:
  """Attach a usable OAuth access token, refreshing it if near expiry.

  OAuth connections carry no static key: the token is resolved while the
  session is live and before any upstream streaming. Refresh-before-attach
  means the broker never has to retry a non-replayable request body after a
  401. A connection with a static key is returned unchanged.
  """
  from app import connector_oauth

  if snapshot.auth_header is not None and not snapshot.oauth_attached:
    return snapshot  # a static API key
  if _oauth_row(db, connector_id) is None:
    return snapshot  # a keyless service
  try:
    token = await connector_oauth.usable_access_token(
      db, connector_id, generation=snapshot.generation,
    )
  except connector_oauth.ClientBlocked as exc:
    # The owner's client is kept but not given out now (a locked key): say
    # so, so the agent can tell the owner what to unlock.
    raise HTTPException(status_code=503, detail=str(exc)) from exc
  if token is None:
    raise HTTPException(status_code=404, detail="MCP connection unavailable.")
  return dataclasses.replace(
    snapshot, auth_header="Authorization", secret=token, oauth_attached=True,
  )


def _streamed_broker_response(
  connector_id: int,
  snapshot: _BrokerSnapshot,
  echoes,
  client: httpx.AsyncClient,
  upstream: httpx.Response,
) -> StreamingResponse:
  async def stream():
    try:
      async with aclosing(_until_broker_revoked(
        _redacted_broker_stream(upstream, echoes), connector_id, snapshot,
      )) as chunks:
        async for chunk in chunks:
          yield chunk
    except _BrokerRevoked:
      return
    finally:
      await upstream.aclose()
      await client.aclose()

  headers = _broker_response_headers(upstream, echoes)
  return StreamingResponse(
    stream(),
    status_code=upstream.status_code,
    headers=headers,
  )


_CONFIRMING_BODY_LIMIT = 8 * 1024 * 1024


async def _read_broker_body(request: Request) -> bytes:
  body = bytearray()
  async for chunk in request.stream():
    body.extend(chunk)
    if len(body) > _CONFIRMING_BODY_LIMIT:
      raise HTTPException(status_code=413, detail="The MCP request is too large.")
  return bytes(body)


# A managed exchange reads the whole response to inspect it (granted tools,
# held actions). Drive downloads arrive inline as base64, so this is larger
# than the request cap; past it the call fails instead of buffering on.
_MANAGED_RESPONSE_LIMIT = 32 * 1024 * 1024


class _ResponseTooLarge(Exception):
  pass


async def _read_managed_response(
  connector_id: int, snapshot: _BrokerSnapshot,
  client: httpx.AsyncClient, upstream: httpx.Response,
) -> bytes:
  """The whole upstream response, capped, and only while the capability is live.

  The streamed path rechecks revocation as it relays; a read-whole response
  rechecks once it has it, before any of it reaches the agent.
  """
  body = bytearray()
  try:
    async for chunk in upstream.aiter_bytes():
      body.extend(chunk)
      if len(body) > _MANAGED_RESPONSE_LIMIT:
        raise _ResponseTooLarge()
  finally:
    await upstream.aclose()
    await client.aclose()
  if not await asyncio.to_thread(_broker_lineage_active, connector_id, snapshot):
    raise HTTPException(status_code=401, detail="MCP broker capability rejected.")
  return bytes(body)


async def _open_managed_tool_upstream(
  request: Request, snapshot: _BrokerSnapshot,
  message: dict, manager: connection_managers.Manager,
  wanted: Callable[[], bool] | None = None,
) -> tuple[httpx.AsyncClient, httpx.Response]:
  """Translate a managed tool exchange and its routing headers together."""
  if not manager.holds_actions:
    return await _open_broker_upstream(
      request, snapshot, body=json.dumps(message).encode(), wanted=wanted,
    )
  params = confirmations.declare_capability(message.get("params"))
  message["params"] = params
  method = message["method"]
  headers = {
    "mcp-protocol-version": confirmations.PROTOCOL_VERSION,
    "mcp-method": method,
  }
  name = params.get("name")
  # Only mirror a field-value-safe name. Leave malformed tool names to the
  # upstream protocol error rather than inserting them into HTTP headers.
  if (method == "tools/call" and isinstance(name, str) and name
      and name == name.strip() and all(" " <= char <= "~" for char in name)):
    headers["mcp-name"] = name
  return await _open_broker_upstream(
    request, snapshot, body=json.dumps(message).encode(), stateless_headers=headers, wanted=wanted,
  )


def _redacted_body(body: bytes, echoes) -> bytes:
  if echoes is None:
    return body
  redactor = key_vault.stream_redactor(echoes, b"[redacted]")
  return redactor.feed(body) + redactor.finish()


async def _granted_tool_list(
  request: Request, connector_id: int, snapshot: _BrokerSnapshot, echoes, message: dict,
  manager: connection_managers.Manager,
):
  """List a managed service's tools, each saying whether its permission is granted.

  A tool whose permission the owner has not granted stays listed with a note,
  so the agent can still call it: the call asks the owner for that permission
  (step-up). Only a tool no offered permission allows is left out.
  """
  from fastapi.responses import Response

  client, upstream = await _open_managed_tool_upstream(request, snapshot, message, manager)
  try:
    body = await _read_managed_response(connector_id, snapshot, client, upstream)
  except _ResponseTooLarge:
    raise HTTPException(status_code=502, detail="The MCP response is too large.") from None
  headers = _broker_response_headers(upstream, echoes)
  rpc = confirmations.rpc_from_response(body, upstream.headers.get("content-type", ""), message.get("id"))
  result = rpc.get("result") if rpc else None
  if isinstance(result, dict) and isinstance(result.get("tools"), list):
    result["tools"] = [
      _with_note(tool, note)
      for tool, note in _granted_tool_views(result["tools"], snapshot, manager)
    ]
    body = json.dumps(rpc).encode()
    headers = {**headers, "content-type": "application/json"}
  return Response(content=_redacted_body(body, echoes), status_code=upstream.status_code, headers=headers)


def _granted_tool_views(
  tools: list, snapshot: _BrokerSnapshot, manager: connection_managers.Manager,
) -> list[tuple[dict, str | None]]:
  """Each tool a managed service may list, with a note when its permission is
  not granted yet; a tool no offered permission allows is left out. A tool
  that takes a file also offers it by path (``connection_files``), and the
  service's adapter describes what it adds."""
  service = manager.service(snapshot.url)
  views: list[tuple[dict, str | None]] = []
  for tool in tools:
    if not isinstance(tool, dict):
      continue
    name = str(tool.get("name"))
    if (takes := service.files.get(name)) is not None:
      tool = connection_files.describe(tool, takes)
    if service.adapter is not None:
      tool = service.adapter.describe(name, tool, app_chat=_from_app_chat(snapshot))
    if service.allows_tool(name, snapshot.granted_scopes):
      views.append((tool, None))
    elif (permission := service.permission_for(name)) is not None:
      views.append((tool, (
        f"Needs the owner's {service.name} permission “{permission.label}”, not granted yet. "
        f"Calling it asks the owner to grant it on {manager.connection}'s consent screen, then runs."
      )))
  return views


def _from_app_chat(snapshot: _BrokerSnapshot) -> bool:
  """Whether an app started the chat this credential belongs to, or the chat
  whose helper holds it (``connectors.build_turn_plan``)."""
  return "app_chat_id" in (snapshot.lineage or {})


def _with_note(tool: dict, note: str | None) -> dict:
  if note is None:
    return tool
  description = str(tool.get("description") or "").strip()
  return {**tool, "description": f"{note}\n\n{description}" if description else note}


# ── Tools on demand (connectors.summarize_tool) ──────────────────────────


def _tools_on_demand(request: Request) -> bool:
  name, value = CONNECTOR_TOOLS_ON_DEMAND_PARAM
  return request.method == "POST" and request.query_params.get(name) == value


async def _tool_list_page(
  request: Request, connector_id: int, snapshot: _BrokerSnapshot, echoes,
  manager: connection_managers.Manager | None, message: dict,
) -> tuple[dict | None, list[tuple[dict, str | None]] | None, bytes, int, dict[str, str]]:
  """One upstream ``tools/list`` page, read whole and redacted.

  Returns the JSON-RPC reply, its tools with any permission note (None when
  the reply holds no tool list), and the raw body, status and headers to
  relay when it does not. It travels the same path as a direct listing:
  the same pinning, credential, lineage checks and capability declaration.
  """
  message = json.loads(json.dumps(message))
  if manager is not None:
    client, upstream = await _open_managed_tool_upstream(request, snapshot, message, manager)
  else:
    client, upstream = await _open_broker_upstream(
      request, snapshot, body=json.dumps(message).encode(), rpc_method="tools/list",
    )
  try:
    body = await _read_managed_response(connector_id, snapshot, client, upstream)
  except _ResponseTooLarge:
    raise HTTPException(status_code=502, detail="The MCP response is too large.") from None
  body = _redacted_body(body, echoes)
  headers = _broker_response_headers(upstream, echoes)
  rpc = confirmations.rpc_from_response(body, upstream.headers.get("content-type", ""), message.get("id"))
  result = rpc.get("result") if rpc else None
  if not isinstance(result, dict) or not isinstance(result.get("tools"), list):
    return rpc, None, body, upstream.status_code, headers
  if manager is not None and snapshot.granted_scopes is not None:
    views = _granted_tool_views(result["tools"], snapshot, manager)
  else:
    views = [(tool, None) for tool in result["tools"] if isinstance(tool, dict)]
  return rpc, views, body, upstream.status_code, headers


async def _all_tool_views(
  request: Request, connector_id: int, snapshot: _BrokerSnapshot, echoes,
  manager: connection_managers.Manager | None,
) -> list[tuple[dict, str | None]] | None:
  """Every tool the service lists, following its pages; None if unreadable."""
  views: list[tuple[dict, str | None]] = []
  cursor = None
  for page in range(core._MAX_TOOL_PAGES):
    message = {
      "jsonrpc": "2.0", "id": f"mobius-tools-{page}", "method": "tools/list",
      "params": {"cursor": cursor} if cursor else {},
    }
    rpc, listed, *_ = await _tool_list_page(
      request, connector_id, snapshot, echoes, manager, message,
    )
    if listed is None:
      return None
    views.extend(listed)
    cursor = rpc["result"].get("nextCursor")
    if not cursor:
      return views
  return views


def _json_reply(payload: dict, headers: dict[str, str] | None = None):
  from fastapi.responses import Response

  return Response(
    content=json.dumps(payload).encode(),
    status_code=200,
    headers={**(headers or {}), "content-type": "application/json"},
  )


def _tool_result(rpc_id: object, value: object, *, is_error: bool = False):
  return _json_reply({
    "jsonrpc": "2.0", "id": rpc_id,
    "result": {
      "content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}],
      "isError": is_error,
    },
  })


async def _broker_on_demand_exchange(
  request: Request,
  connector_id: int,
  snapshot: _BrokerSnapshot,
  echoes,
  manager: connection_managers.Manager | None,
):
  """One exchange for an engine that reads tools on demand.

  ``tools/list`` answers each tool as a summary plus ``tool_instructions``;
  ``tool_instructions`` and a ``{}`` call to a tool that needs inputs are
  answered with full definitions read from the service. Everything else,
  including every call that runs a tool, goes the direct way unchanged.
  """
  from fastapi.responses import Response

  declared = request.headers.get("content-length", "")
  if manager is None and declared.isdigit() and int(declared) > _CONFIRMING_BODY_LIMIT:
    # Only a call that runs a tool is this large, and that goes on unchanged.
    client, upstream = await _open_broker_upstream(request, snapshot)
    return _streamed_broker_response(connector_id, snapshot, echoes, client, upstream)
  raw = await _read_broker_body(request)
  try:
    message = json.loads(raw) if raw else None
  except ValueError:
    message = None
  method = message.get("method") if isinstance(message, dict) else None
  params = message.get("params") if isinstance(message, dict) else None
  params = params if isinstance(params, dict) else {}

  if method == "tools/list":
    rpc, views, body, status, headers = await _tool_list_page(
      request, connector_id, snapshot, echoes, manager, message,
    )
    if views is None:
      return Response(content=body, status_code=status, headers=headers)
    tools = [core.summarize_tool(tool, note) for tool, note in views]
    names = {tool.get("name") for tool, _ in views}
    if not params.get("cursor") and core.TOOL_INSTRUCTIONS_TOOL not in names:
      tools.append(core.tool_instructions_definition())
    rpc["result"]["tools"] = tools
    return _json_reply(rpc, headers)

  if method == "tools/call":
    name = str(params.get("name"))
    arguments = params.get("arguments")
    # Only these two kinds of call need the service's full list; reading it
    # runs nothing, and a call that runs a tool is forwarded below as is.
    if name == core.TOOL_INSTRUCTIONS_TOOL or arguments in (None, {}):
      views = await _all_tool_views(request, connector_id, snapshot, echoes, manager)
      if views is None:
        # Unread, an empty call could be one that would change something.
        return _tool_error(message.get("id"), f"{snapshot.name or 'The service'} did not list its tools; try again.")
      listed = {tool.get("name"): _with_note(tool, note) for tool, note in views}
      if name == core.TOOL_INSTRUCTIONS_TOOL and name not in listed:
        wanted = arguments.get("tools") if isinstance(arguments, dict) else None
        if isinstance(wanted, str):
          wanted = [wanted]
        if not isinstance(wanted, list) or not wanted or not all(isinstance(item, str) for item in wanted):
          return _tool_result(message.get("id"), {
            "message": 'Pass tools: the names to read, e.g. {"tools": ["name"]}.',
            "available": sorted(str(key) for key in listed),
          })
        unknown = [item for item in wanted if item not in listed]
        if unknown:
          return _tool_result(message.get("id"), {
            "error": f"No tool named {', '.join(unknown)} on this connection.",
            "available": sorted(str(key) for key in listed),
          }, is_error=True)
        return _tool_result(message.get("id"), {
          "tools": [core.tool_instructions(listed[item]) for item in wanted],
        })
      tool = listed.get(name)
      if tool is None:
        # Without its definition, nothing says an empty call is harmless.
        return _tool_result(message.get("id"), {
          "error": f"No tool named {name} on this connection.",
          "available": sorted(str(key) for key in listed),
        }, is_error=True)
      if core.needs_instructions(tool, arguments):
        return _tool_result(message.get("id"), {
          "message": f"{name} was called without inputs, so it did not run. Call it again with at least one input. Its instructions:",
          **core.tool_instructions(tool),
        })

  if manager is not None:
    return await _broker_managed_exchange(request, connector_id, snapshot, echoes, manager, raw=raw)
  client, upstream = await _open_broker_upstream(request, snapshot, body=raw)
  return _streamed_broker_response(connector_id, snapshot, echoes, client, upstream)


# A permission sign-in: the owner's answer, then Google's consent screen.
_STEP_UP_SECONDS = confirmations.CONFIRMATION_TIMEOUT_SECONDS + 120
_STEP_UP_POLL_SECONDS = 1.0


def _grant_state(connector_id: int) -> tuple[tuple[str, ...], object]:
  with SessionLocal() as db:
    oauth = _oauth_row(db, connector_id)
    if oauth is None:
      return (), None
    return tuple(oauth.scopes_granted or ()), oauth.connected_at


async def _step_up(
  connector_id: int,
  snapshot: _BrokerSnapshot,
  manager: connection_managers.Manager,
  service: connection_managers.Service,
  tool: str,
  permission: connection_managers.Permission,
  chat_id: str | None,
  turn: object | None,
) -> str | None:
  """Ask the owner for ``permission`` and wait for the provider's sign-in to add it.

  None once it is granted; otherwise why the call cannot run, for the agent.
  The wait belongs to the turn that made the call: when that turn ends (Stop,
  say) the call ends with it, even if the owner later finishes the sign-in.
  """
  scope = permission.scope
  _, signed_in_before = await asyncio.to_thread(_grant_state, connector_id)
  deadline = asyncio.get_running_loop().time() + _STEP_UP_SECONDS

  async def start_sign_in() -> str:
    with SessionLocal() as db:
      return await manager.add_permission(db, scope)

  allowed = await confirmations.ask_owner_to_grant(
    permission.label,
    chat_id=chat_id,
    service=service.name,
    provider=manager.connection,
    tool=tool,
    start_sign_in=start_sign_in,
  )
  refused = (
    f"{tool} needs the {service.name} permission “{permission.label}”, and the owner did not "
    "grant it. Do not retry; tell the owner what you wanted to do and that it needs this permission."
  )
  if not allowed:
    return refused
  closed = confirmations.sign_in_closed(allowed)
  try:
    while asyncio.get_running_loop().time() < deadline:
      if not confirmations.turn_still_running(chat_id, turn):
        return _turn_ended(tool)
      window_closed = closed is not None and closed.is_set()
      granted, signed_in = await asyncio.to_thread(_grant_state, connector_id)
      if scope in granted:
        return None
      if signed_in != signed_in_before or window_closed:
        # Signed in but left the permission unticked, or closed the sign-in
        # window without finishing: either way it was not granted.
        return refused
      try:
        await asyncio.wait_for(closed.wait(), _STEP_UP_POLL_SECONDS) if closed else (
          await asyncio.sleep(_STEP_UP_POLL_SECONDS))
      except TimeoutError:
        pass
  finally:
    confirmations.end_sign_in(allowed)
  return (
    f"The owner allowed the {service.name} permission “{permission.label}” but did not finish "
    f"the {manager.connection} sign-in in time, so {tool} did not run. Ask them before trying again."
  )


def _is_helper(chat_id: str) -> bool:
  """Whether ``chat_id`` is a helper's chat. Helpers of one chat share a
  process and its capability, minted for the first of them (``helper_hosts``),
  so a call's chat may be a sibling's, whose turn says nothing about this one."""
  with SessionLocal() as db:
    return db.query(models.Delegation.id).filter(
      models.Delegation.child_chat_id == chat_id,
    ).first() is not None


def _turn_ended(tool: str) -> str:
  return f"This turn ended while {tool} waited for the owner, so it did not run."


def _tool_error(rpc_id: object, text: str):
  from fastapi.responses import JSONResponse

  return JSONResponse({
    "jsonrpc": "2.0", "id": rpc_id,
    "result": {"content": [{"type": "text", "text": text}], "isError": True},
  })


async def _broker_managed_exchange(
  request: Request,
  connector_id: int,
  snapshot: _BrokerSnapshot,
  echoes,
  manager: connection_managers.Manager,
  *,
  raw: bytes | None = None,
):
  """Relay one exchange with a managed connection (``connection_managers``).

  ``tools/list`` marks the tools a permission not granted yet would allow, and
  a ``tools/call`` needing one first asks the owner for it (step-up). When the
  manager's servers hold actions for the owner's OK, every ``tools/list`` and
  ``tools/call`` declares the form-elicitation capability, and a call answered
  with ``input_required`` is asked of the owner (``connector_confirmations``),
  then replayed with the service's state and the owner's answer; the provider
  only ever sees the final reply. Anything else is forwarded unchanged.
  ``raw`` is the request body when a caller has already read it.
  """
  if raw is None:
    raw = await _read_broker_body(request)
  try:
    message = json.loads(raw) if raw else None
  except ValueError:
    message = None
  if raw and not isinstance(message, dict):
    # One at a time: a list of calls, or a body only the service can read,
    # would go past every check below.
    raise HTTPException(status_code=400, detail="Send one JSON-RPC message at a time.")
  method = message.get("method") if message else None
  if method not in ("tools/list", "tools/call"):
    # Written out again, so the service reads the message that was checked.
    client, upstream = await _open_broker_upstream(request, snapshot, body=json.dumps(message).encode() if raw else raw)
    return _streamed_broker_response(connector_id, snapshot, echoes, client, upstream)
  if method == "tools/list" and snapshot.granted_scopes is None:
    client, upstream = await _open_managed_tool_upstream(request, snapshot, message, manager)
    return _streamed_broker_response(connector_id, snapshot, echoes, client, upstream)

  if method == "tools/list":
    return await _granted_tool_list(request, connector_id, snapshot, echoes, message, manager)

  lineage = snapshot.lineage or {}
  chat_id = lineage.get("chat_id") if isinstance(lineage.get("chat_id"), str) else None
  params = message.get("params")
  tool = str(params.get("name") or "") if isinstance(params, dict) else ""
  original_id = message.get("id")
  try:
    return await _managed_call(
      request, connector_id, snapshot, echoes, manager, message,
      chat_id=chat_id, tool=tool, original_id=original_id,
      # The turn that made this call; a call that waited on the owner runs
      # only while it is still that chat's live turn.
      turn=confirmations.running_turn(chat_id),
    )
  except confirmations.OwnerBusy:
    return _tool_error(original_id, confirmations.OwnerBusy.message)
  except _ResponseTooLarge:
    return _tool_error(
      original_id,
      f"{snapshot.name or 'The service'} answered with more than "
      f"{_MANAGED_RESPONSE_LIMIT // (1024 * 1024)} MB, too much to relay.",
    )


async def _after_owner(connector_id: int, snapshot: _BrokerSnapshot, echoes):
  """The connection once the owner answered. They may have disconnected it
  while deciding, and the access token may have aged past its refresh margin:
  both are checked again before the call goes out."""
  if not await asyncio.to_thread(_broker_lineage_active, connector_id, snapshot):
    raise HTTPException(status_code=401, detail="MCP broker capability rejected.")
  previous_secret = snapshot.secret
  with SessionLocal() as db:
    snapshot = await _attach_oauth_token(db, connector_id, snapshot)
  if snapshot.secret != previous_secret:
    echoes = await asyncio.to_thread(_broker_secret_echoes, snapshot)
  return snapshot, echoes


async def _managed_call(
  request: Request,
  connector_id: int,
  snapshot: _BrokerSnapshot,
  echoes,
  manager: connection_managers.Manager,
  message: dict,
  *,
  chat_id: str | None,
  tool: str,
  original_id: object,
  turn: object | None,
):
  """One managed ``tools/call``: files given by path put in, step-up if
  needed, then held-action rounds (``_send_prepared``)."""
  waited = False  # on the owner: a permission card, or a held action's card
  stoppable = turn is not None and not await asyncio.to_thread(_is_helper, chat_id)
  service = manager.service(snapshot.url)
  app_chat = _from_app_chat(snapshot)
  if service is not None and service.adapter is not None:
    try:
      if app_chat and service.adapter.ASKS_BEFORE_APP_SENDS and not service.knows_tool(tool):
        raise connection_managers.CallRefused(
          f"Möbius does not know this {service.name} tool, so it cannot tell whether it sends anything, "
          "and an app's chat cannot use it.",
        )
      params = message.get("params")
      service.adapter.refuse(tool, params.get("arguments") if isinstance(params, dict) else None, app_chat=app_chat)
    except connection_managers.CallRefused as exc:
      return _tool_error(original_id, f"{exc} Nothing was sent; {tool} did not run.")
  # Read once, before the owner is asked anything: a bad path costs them no
  # card, and what they approve below is what every replay sends.
  files: list[connection_files.SentFile] = []
  if service is not None and (takes := service.files.get(tool)) is not None:
    params = message["params"]
    try:
      arguments, files = await asyncio.to_thread(
        connection_files.insert_files, params.get("arguments"), takes, chat_id,
      )
    except connection_managers.CallRefused as exc:
      return _tool_error(original_id, f"{exc} Nothing was sent; {tool} did not run.")
    if "arguments" in params:
      message["params"] = {**params, "arguments": arguments}
  if (
    service is not None and snapshot.granted_scopes is not None
    and not service.allows_tool(tool, snapshot.granted_scopes)
    and (permission := service.permission_for(tool)) is not None
  ):
    refusal = await _step_up(
      connector_id, snapshot, manager, service, tool, permission, chat_id, turn,
    )
    if refusal is not None:
      return _tool_error(original_id, refusal)
    waited = True
    # The new grant carries a new access token.
    if not await asyncio.to_thread(_broker_lineage_active, connector_id, snapshot):
      raise HTTPException(status_code=401, detail="MCP broker capability rejected.")
    with SessionLocal() as db:
      snapshot = await _attach_oauth_token(db, connector_id, snapshot)
    echoes = await asyncio.to_thread(_broker_secret_echoes, snapshot)
  prepared = connection_managers.PreparedCall(None)
  if service is not None and service.adapter is not None and isinstance(message.get("params"), dict):
    try:
      prepared = await service.adapter.prepare(
        tool, message["params"].get("arguments"), _service_headers(snapshot),
        app_chat=app_chat,
      )
    except connection_managers.CallRefused as exc:
      return _tool_error(original_id, f"{exc} Nothing was sent; {tool} did not run.")
    if "arguments" in message["params"]:
      message["params"] = {**message["params"], "arguments": prepared.arguments}
  approved = False  # by the owner, on the card Möbius asks itself
  if prepared.ask:
    own_request = confirmations.own_request(prepared.ask, prepared.card)
    answer = await confirmations.ask_owner(
      own_request, chat_id=chat_id, service=snapshot.name or "This connection", provider="Möbius",
    )
    if not own_request.allowed_by(answer):
      return _tool_error(original_id, (
        "The owner did not answer." if answer["action"] == "cancel" else "The owner did not allow it."
      ) + f" Nothing was sent; {tool} did not run.")
    approved = waited = True
  async with contextlib.AsyncExitStack() as held:
    if prepared.alone:
      lock = _alone(connector_id)
      try:
        async with asyncio.timeout(core.ALONE_WAIT_SECONDS):
          await lock.acquire()
      except TimeoutError:
        return _tool_error(original_id, (
          ("The owner allowed it, but another" if approved else "Another")
          + f" call on this connection is still running, so {tool} did not run and nothing was sent. Try again"
          + ("; it asks them again." if approved else ".")
        ))
      held.callback(lock.release)
    return await _send_prepared(
      request, connector_id, snapshot, echoes, manager, message, prepared,
      chat_id=chat_id, tool=tool, original_id=original_id, turn=turn, files=files,
      stoppable=stoppable, waited=waited, approved=approved,
    )


# Per connection: its calls that run alone (``PreparedCall.alone``).
_alone_locks: weakref.WeakValueDictionary[int, asyncio.Lock] = weakref.WeakValueDictionary()


def _alone(connector_id: int) -> asyncio.Lock:
  lock = _alone_locks.get(connector_id)
  if lock is None:
    lock = _alone_locks[connector_id] = asyncio.Lock()
  return lock


async def _send_prepared(
  request: Request,
  connector_id: int,
  snapshot: _BrokerSnapshot,
  echoes,
  manager: connection_managers.Manager,
  message: dict,
  prepared: connection_managers.PreparedCall,
  *,
  chat_id: str | None,
  tool: str,
  original_id: object,
  turn: object | None,
  files: list[connection_files.SentFile],
  stoppable: bool,
  waited: bool,
  approved: bool,
):
  """Send a prepared call, asking the owner about it as often as the service
  does. ``approved``: they allowed it on the card Möbius asks itself."""
  from fastapi.responses import Response

  service = manager.service(snapshot.url)
  if approved:
    snapshot, echoes = await _after_owner(connector_id, snapshot, echoes)
    try:
      if prepared.recheck is not None:
        await prepared.recheck(_service_headers(snapshot))
    except connection_managers.CallRefused as exc:
      return _tool_error(original_id, f"{exc} Nothing was sent.")
  for round_number in range(confirmations.MAX_CONFIRMATION_ROUNDS + 1):
    # After any wait on the owner, the call goes out only if its turn is
    # still the chat's live one, checked last, just before it is sent.
    if waited and not confirmations.turn_still_running(chat_id, turn):
      return _tool_error(original_id, _turn_ended(tool))
    client, upstream = await _open_managed_tool_upstream(
      request, snapshot, message, manager,
      # A large file takes minutes to send: Stop ends the upload too.
      wanted=(lambda: confirmations.turn_still_running(chat_id, turn)) if stoppable else None,
    )
    body = await _read_managed_response(connector_id, snapshot, client, upstream)
    headers = _broker_response_headers(upstream, echoes)
    rpc = confirmations.rpc_from_response(
      body, upstream.headers.get("content-type", ""), message.get("id"),
    )
    held = confirmations.parse_input_required(rpc.get("result")) if rpc else None
    if held is None or round_number == confirmations.MAX_CONFIRMATION_ROUNDS:
      finished = prepared.finish is not None and rpc is not None and isinstance(rpc.get("result"), dict)
      if finished:
        # Sending a large file may have used up the access token.
        try:
          with SessionLocal() as db:
            snapshot = await _attach_oauth_token(db, connector_id, snapshot)
        except HTTPException:
          return _tool_error(original_id, (
            f"{tool} ran, but {service.name} was disconnected before Möbius could finish it. "
            "Do not run it again without checking what it saved."
          ))
        echoes = await asyncio.to_thread(_broker_secret_echoes, snapshot)
        rpc["result"] = await prepared.finish(rpc["result"], _service_headers(snapshot))
      if rpc is not None and (round_number or finished):
        # A replay carried its own JSON-RPC id; answer under the provider's.
        rpc["id"] = original_id
        body = json.dumps(rpc).encode()
        headers = {**headers, "content-type": "application/json"}
      return Response(
        content=_redacted_body(body, echoes),
        status_code=upstream.status_code,
        headers=headers,
      )
    held_request, state = held
    # The owner already approved this exact call: the service's own question
    # about it is answered for this one time, not asked again.
    answer = held_request.allow_once() if approved else None
    approved = False
    if answer is None:
      answer = await confirmations.ask_owner(
        held_request,
        chat_id=chat_id,
        service=snapshot.name or "This connection",
        provider=manager.connection,
        details=connection_files.owner_summary(files) + prepared.card,
      )
    waited = True
    snapshot, echoes = await _after_owner(connector_id, snapshot, echoes)
    if prepared.recheck is not None and held_request.allowed_by(answer):
      try:
        await prepared.recheck(_service_headers(snapshot))
      except connection_managers.CallRefused as exc:
        return _tool_error(original_id, f"{exc} Nothing was sent.")
    message["params"] = confirmations.replay_params(
      message["params"], state, held_request.field, answer,
    )
    # MCP's multi round-trip requests: the retry is a new request with its own id.
    message["id"] = f"mobius-confirmed-{secrets.token_hex(6)}"
  raise AssertionError("unreachable")


@router.get("")
async def list_connectors(
  _owner: models.Owner = Depends(get_owner_or_app_with_connections_manage),
  db: Session = Depends(get_db),
):
  rows = db.query(models.Connector).order_by(models.Connector.id).all()
  # One batched lookup instead of N: the OAuth rows for exactly these ids.
  oauth_by_id = {
    o.connector_id: o
    for o in db.query(models.ConnectorOAuth).filter(
      models.ConnectorOAuth.connector_id.in_([r.id for r in rows] or [0])
    )
  }
  return {
    "connectors": [_public(row, oauth_by_id.get(row.id)) for row in rows]
  }


@router.post(
  "",
  status_code=201,
  dependencies=[Depends(require_nondelegated_owner_or_app_control)],
)
async def add_connector(
  body: ConnectorCreate,
  _owner: models.Owner = Depends(get_owner_or_app_with_connections_manage),
  db: Session = Depends(get_db),
):
  url = body.url.strip()
  if not isinstance(body.auth_value, str):
    raise HTTPException(status_code=400, detail="The API key must be text.")
  auth_value = body.auth_value.strip()
  auth_header = body.auth_header.strip()
  if auth_value and not auth_header:
    auth_header = "Authorization"
  if auth_header and not auth_value:
    raise HTTPException(
      status_code=400,
      detail="Enter an API key or remove the header name.",
  )
  try:
    normalized_header = core.validate_auth_header(auth_header or None)
    normalized_secret = core.validate_auth_secret(
      normalized_header,
      auth_value or None,
    )
  except core.ConnectorError as exc:
    raise HTTPException(status_code=422, detail=str(exc)) from exc
  row = await add_probed_connection(
    db, url=url, name=body.name.strip(),
    auth_header=normalized_header, auth_secret=normalized_secret,
  )
  return _public(row, _oauth_row(db, row.id))


async def add_probed_connection(
  db: Session,
  *,
  url: str,
  name: str,
  auth_header: str | None,
  auth_secret: str | None,
) -> models.Connector:
  """Probe ``url`` and save it as a connection; raises HTTPException on refusal.

  Shared by the Integrations add form and Settings › Google, so both apply the
  same handshake, sign-in gate discovery, connection limit and slug rules.
  An OAuth-gated service is saved signed out with its discovery cached.
  """
  normalized_header, normalized_secret = auth_header, auth_secret
  try:
    # The probe can consume the complete handshake deadline. Release the
    # checked-out connection first; this Session reacquires only after the
    # network result is back in hand.
    db.close()
    probe = await core.handshake(url, normalized_header, normalized_secret)
    discovery = None
    if normalized_secret is None:
      # A server may answer the whole anonymous handshake yet gate the actual
      # tool calls behind sign-in — Google's MCP servers list tools openly and
      # 401 only at call time. The published protected-resource metadata is
      # the authoritative declaration of that gate, so consult it once here
      # at add time; a service with no such document stays a plain keyless
      # add, and rechecks never repeat this walk.
      from app import connector_oauth
      try:
        anon_gate = await connector_oauth.discover(url, "")
      except connector_oauth.OAuthError:
        pass
      else:
        probe = None
        discovery = anon_gate.as_row_fields()
  except core.OAuthSignInRequired as needs_oauth:
    # An OAuth-gated MCP server. This is a successful add of a signed-out
    # connection, not a failure: save the discovery so the owner can sign in.
    probe = None
    discovery = needs_oauth.discovery
  except core.ConnectorError as exc:
    raise HTTPException(status_code=422, detail=str(exc)) from exc

  parsed = urlparse(url)
  name = (
    name
    or (probe["name"] if probe else "")
    or (parsed.hostname or "MCP server")
  )
  # The supported deployment has one API worker. Serialize the short commit
  # window so two Settings tabs cannot both pass the limit check or allocate
  # the same slug. The database uniqueness constraint remains the final guard.
  async with _CREATE_LOCK:
    if db.query(models.Connector.id).count() >= _MAX_CONNECTORS:
      raise HTTPException(status_code=400, detail="Connection limit reached.")
    row = models.Connector(
      slug=_unique_slug(db, core.slugify(name)),
      name=name[:128],
      url=url,
      auth_header=normalized_header,
      auth_value_encrypted=(
        core.encrypt_secret(normalized_secret)
        if normalized_header and normalized_secret else None
      ),
      enabled=True,
      tools_json=probe["tools"] if probe else [],
      est_tokens=probe["est_tokens"] if probe else 0,
      status="ok" if probe else "oauth_required",
      status_detail=None if probe else "Sign in to finish connecting.",
      last_checked_at=now_naive_utc(),
    )
    db.add(row)
    try:
      db.flush()
      if discovery is not None:
        db.add(models.ConnectorOAuth(
          connector_id=row.id, **discovery,
        ))
      db.commit()
    except IntegrityError as exc:
      db.rollback()
      raise HTTPException(
        status_code=409,
        detail="The connection list changed; try adding it again.",
      ) from exc
    db.refresh(row)
  log.info(
    "MCP connection added: %s (%s)",
    row.slug,
    "oauth sign-in required" if discovery else f"{len(probe['tools'])} tools",
  )
  return row


@router.patch(
  "/{connector_id}",
  dependencies=[Depends(require_nondelegated_owner_or_app_control)],
)
async def patch_connector(
  connector_id: int,
  body: ConnectorPatch,
  generation: str = Depends(_require_generation),
  _owner: models.Owner = Depends(get_owner_or_app_with_connections_manage),
  db: Session = Depends(get_db),
):
  row = _get_row(db, connector_id, generation)
  values: dict[str, object] = {}
  if body.enabled is not None:
    if row.enabled and not body.enabled:
      # Disabling is a revocation boundary. Give a later re-enable a fresh
      # identity so a capability minted before the disable cannot revive.
      values["capability_id"] = secrets.token_hex(32)
    values["enabled"] = body.enabled
  if body.name is not None:
    values["name"] = body.name
  if not values:
    return _public(row, _oauth_row(db, connector_id))
  # The conditional UPDATE is the single enforcement point: filters express
  # every precondition, so the miss branch below is the real (and only)
  # rejection path rather than a dead backstop behind a pre-check.
  target = db.query(models.Connector).filter(
    models.Connector.id == connector_id,
    models.Connector.capability_id == generation,
  )
  if body.enabled:
    target = target.filter(models.Connector.status == "ok")
  updated = target.update(values, synchronize_session=False)
  if updated != 1:
    db.rollback()
    if body.enabled and row.status != "ok":
      raise HTTPException(
        status_code=409,
        detail="Re-check this connection successfully before enabling it.",
      )
    raise HTTPException(
      status_code=404,
      detail="The connection changed before the update completed.",
    )
  db.commit()
  current_generation = str(values.get("capability_id", generation))
  current = _get_row(db, connector_id, current_generation)
  return _public(current, _oauth_row(db, connector_id))


def _refresh_token_shared(
  db: Session, connector_id: int, refresh_plaintext: str,
) -> bool:
  """True if another connection still holds this exact refresh token.

  Several connections can share one grant: a reused Google Cloud credential,
  or one sign-in for several services at the same provider (``begin_sign_in``
  members). Revoking it would end access for all of them, at any provider
  that revokes the whole grant. Fernet ciphertext is non-deterministic, so equality is decided on the
  decrypted value. Used so sign-out revokes upstream only when it is safe —
  i.e. no sibling would be signed out by Google killing the shared token.
  """
  rows = (
    db.query(models.ConnectorOAuth)
    .filter(
      models.ConnectorOAuth.connector_id != connector_id,
      models.ConnectorOAuth.refresh_token_encrypted.isnot(None),
    )
    .all()
  )
  for other in rows:
    try:
      if core.decrypt_oauth(other.refresh_token_encrypted) == refresh_plaintext:
        return True
    except core.ConnectorError:
      continue
  return False


async def _probe_signed_in(
  url: str, connector_id: int, generation: str, token: str, prior_status: str,
) -> None:
  """Probe an OAuth row WITH its access token and record the outcome.

  The 2026-08-05 morning bug: the auto-probe ran unauthenticated against a
  signed-in row, took the provider's routine 401 as a failure, and latched a
  working connection to "error". Signed-in rows are only ever probed with
  their token, and an auth rejection latches to signed-out — a recoverable
  state whose fix (sign in) is one tap — never to "error".
  """
  # Bind the remote result to the exact grant that supplied ``token``. OAuth
  # re-authorization does not rotate the connector capability, so generation
  # alone cannot stop an older in-flight probe from overwriting a newer sign-in.
  snapshot = _reopen()
  try:
    current = snapshot.query(models.Connector).filter(
      models.Connector.id == connector_id,
      models.Connector.capability_id == generation,
    ).first()
    oauth = _oauth_row(snapshot, connector_id) if current is not None else None
    if (
      oauth is None
      or not oauth.access_token_encrypted
      or core.decrypt_oauth(oauth.access_token_encrypted) != token
    ):
      return
    grant_state = _oauth_state_fingerprint(oauth)
    needs_project = bool(
      oauth.auth_mode == "gcloud" and not oauth.user_project
    )
  finally:
    snapshot.close()

  clear_grant = False
  try:
    probe = await core.handshake(url, "Authorization", token)
    values = {
      "tools_json": probe["tools"],
      "est_tokens": probe["est_tokens"],
      "status": "ok",
      "status_detail": None,
    }
    # Single enforcement point for "a project-less Google grant is not ready":
    # the handshake succeeds without a project, so without this any Recheck
    # would flip it to "ok" and turns would advertise a tool that 404s on
    # every call. Sign-in and reuse rely on this instead of a separate patch.
    if needs_project:
      values["status"] = "oauth_required"
      values["status_detail"] = "Choose a billing project to run queries."
  except core.ConnectorError as exc:
    if exc.auth_rejected:
      # The grant no longer works. Latch signed-out AND clear the dead tokens
      # so status and signed_in stay consistent (a still-unexpired but
      # revoked token would otherwise read as signed-in-yet-unavailable).
      values = {
        "status": "oauth_required",
        "status_detail": "Sign in again to reconnect.",
      }
      clear_grant = True
    elif exc.transient:
      values = {"status_detail": str(exc)} if prior_status == "ok" else {}
    else:
      values = {"status": "error", "status_detail": str(exc)}
  # Reopen after the handshake and apply health + any definitive token clear in
  # one transaction only if the full OAuth row is still the captured grant.
  session = _reopen()
  try:
    current = session.query(models.Connector).filter(
      models.Connector.id == connector_id,
      models.Connector.capability_id == generation,
    ).first()
    oauth = _oauth_row(session, connector_id) if current is not None else None
    if oauth is None or _oauth_state_fingerprint(oauth) != grant_state:
      return
    for field_name, value in {
      **values, "last_checked_at": now_naive_utc(),
    }.items():
      setattr(current, field_name, value)
    if clear_grant:
      oauth.access_token_encrypted = None
      oauth.refresh_token_encrypted = None
      oauth.access_expires_at = None
      oauth.scopes_granted = []
    session.commit()
  finally:
    session.close()


@router.post("/{connector_id}/refresh")
async def refresh_connector(
  connector_id: int,
  generation: str = Depends(_require_generation),
  _owner: models.Owner = Depends(get_owner_or_app_with_connections_manage),
  db: Session = Depends(get_db),
):
  stored = _get_row(db, connector_id, generation)
  oauth = _oauth_row(db, connector_id)
  if oauth is not None:
    from app import connector_oauth

    url = str(stored.url)
    prior_status = str(stored.status)
    grant_state = _oauth_state_fingerprint(oauth)
    # May refresh the token. The helper releases this request Session before
    # waiting on its single-flight lock or the provider.
    try:
      token = await connector_oauth.usable_access_token(
        db, connector_id, generation=generation,
      )
    except connector_oauth.ClientBlocked as exc:
      raise HTTPException(status_code=409, detail=str(exc)) from exc
    db.close()
    if token is None:
      # ``None`` can also mean a newer same-generation sign-in superseded an
      # in-flight refresh. Only latch signed-out when the original grant is
      # still current; otherwise preserve the replacement's tokens and health.
      check = _reopen()
      try:
        current = check.query(models.Connector).filter(
          models.Connector.id == connector_id,
          models.Connector.capability_id == generation,
        ).first()
        current_oauth = (
          _oauth_row(check, connector_id) if current is not None else None
        )
        if (
          current_oauth is not None
          and _oauth_state_fingerprint(current_oauth) == grant_state
        ):
          current.status = "oauth_required"
          current.status_detail = "Sign in to finish connecting."
          current.last_checked_at = now_naive_utc()
          check.commit()
      finally:
        check.close()
    else:
      await _probe_signed_in(url, connector_id, generation, token, prior_status)
    session = _reopen()
    try:
      row = session.query(models.Connector).filter(
        models.Connector.id == connector_id,
        models.Connector.capability_id == generation,
      ).first()
      if row is None:
        raise HTTPException(
          status_code=404,
          detail="The connection changed while it was being refreshed.",
        )
      return _public(row, _oauth_row(session, connector_id))
    finally:
      session.close()
  secret = None
  try:
    auth_header = core.validate_auth_header(stored.auth_header)
  except core.ConnectorError as exc:
    raise HTTPException(
      status_code=409,
      detail="The connection key configuration is not valid.",
    ) from exc
  if auth_header and stored.auth_value_encrypted:
    try:
      secret = core.decrypt_secret(stored.auth_value_encrypted)
      core.validate_auth_secret(auth_header, secret)
    except core.ConnectorError as exc:
      raise HTTPException(status_code=409, detail=str(exc)) from exc
  url = str(stored.url)
  prior_status = str(stored.status)
  # Do not lease a DB connection while waiting on DNS or a remote service.
  # Re-fetch after the probe so a concurrent disable/delete remains decisive.
  db.close()
  try:
    probe = await core.handshake(url, auth_header, secret)
    values = {
      "tools_json": probe["tools"],
      "est_tokens": probe["est_tokens"],
      "status": "ok",
      "status_detail": None,
    }
  except core.ConnectorError as exc:
    if exc.transient:
      # A transport blip says nothing definitive about the configuration.
      # Keep the last known health so one flaky moment cannot silently
      # remove the connection from later agent turns. Annotate only healthy
      # rows: an already-latched row keeps its definitive diagnosis instead
      # of having it overwritten by a generic transport message.
      values = {"status_detail": str(exc)} if prior_status == "ok" else {}
    else:
      values = {
        "status": "error",
        "status_detail": str(exc),
      }
  values["last_checked_at"] = now_naive_utc()
  identity = db.query(models.Connector).filter(
    models.Connector.id == connector_id,
    models.Connector.capability_id == generation,
  )
  updated = identity.update(values, synchronize_session=False)
  if updated != 1:
    db.rollback()
    raise HTTPException(
      status_code=404,
      detail="The connection changed while it was being refreshed.",
    )
  db.commit()
  row = db.query(models.Connector).filter(
    models.Connector.id == connector_id,
    models.Connector.capability_id == generation,
  ).first()
  if row is None:
    raise HTTPException(
      status_code=404,
      detail="The connection changed while it was being refreshed.",
    )
  return _public(row)


@router.delete(
  "/{connector_id}",
  dependencies=[Depends(require_nondelegated_owner_or_app_control)],
)
async def delete_connector(
  connector_id: int,
  generation: str = Depends(_require_generation),
  _owner: models.Owner = Depends(get_owner_or_app_with_connections_manage),
  db: Session = Depends(get_db),
):
  _refuse_if_managed(db, connector_id, generation)
  if not delete_connection_rows(db, connector_id, generation):
    raise HTTPException(status_code=404, detail="Connection not found.")
  return {"ok": True}


def _refuse_if_managed(db: Session, connector_id: int, generation: str) -> None:
  """The per-connection actions a managing settings area owns (connection_managers)."""
  connection_managers.refuse_if_managed(str(_get_row(db, connector_id, generation).url))


def delete_connection_rows(db: Session, connector_id: int, generation: str) -> bool:
  """Delete one connection and its sign-in grant at this exact generation.

  Returns False (and changes nothing) when the generation no longer matches.
  """
  deleted = db.query(models.Connector).filter(
    models.Connector.id == connector_id,
    models.Connector.capability_id == generation,
  ).delete(synchronize_session=False)
  if deleted != 1:
    db.rollback()
    return False
  # Delete the paired OAuth grant in the same transaction. SQLite FK cascade
  # is not enforced here, and SQLite reuses INTEGER primary keys after a
  # delete — an orphaned grant row would let a later connection that reused
  # this id inherit the previous provider's sealed tokens (a cross-provider
  # credential leak through the broker). Gated on deleted==1 so a
  # generation-mismatch (already rolled back) never touches a live grant.
  db.query(models.ConnectorOAuth).filter(
    models.ConnectorOAuth.connector_id == connector_id,
  ).delete(synchronize_session=False)
  db.commit()
  return True


# ── OAuth sign-in ──────────────────────────────────────────────────────────


@public_router.get("/oauth/client-metadata.json")
async def oauth_client_metadata():
  """This instance's OAuth Client ID Metadata Document (public, unauthed).

  An authorization server fetches this by URL during sign-in; the URL IS the
  client_id. No owner data here — only this instance's public client identity.
  """
  from app import connector_oauth

  return connector_oauth.client_metadata_document()


@router.post(
  "/{connector_id}/oauth/start",
  dependencies=[Depends(require_nondelegated_owner_or_app_control)],
)
async def oauth_start(
  connector_id: int,
  generation: str = Depends(_require_generation),
  _owner: models.Owner = Depends(get_owner_or_app_with_connections_manage),
  db: Session = Depends(get_db),
):
  """Begin sign-in: return the provider authorization URL for a popup.

  The PKCE verifier + connector binding travel in a sealed ``state`` value,
  so there is no cookie or server-side record to lose across the popup.
  """
  from app import connector_oauth

  _refuse_if_managed(db, connector_id, generation)
  try:
    authorize_url = await begin_sign_in(db, connector_id, generation)
  except connector_oauth.ClientSetupRequired as needs:
    # The provider can't self-register and the owner hasn't supplied a client
    # yet. Not an error — tell the app to collect credentials. The redirect
    # URI comes from the server's authoritative value so the owner pastes the
    # exact string the callback validates.
    return {
      "needs_client_setup": True,
      "issuer": needs.issuer,
      "redirect_uri": connector_oauth.redirect_uri(),
    }
  return {"authorize_url": authorize_url}


@dataclass(frozen=True)
class SignInMember:
  """A connection that shares one sign-in's grant (several MCP servers of one
  provider, one consent screen). It receives the grant when the owner granted
  at least one permission in ``accepts`` (its access levels); otherwise it
  stays signed out."""

  connector_id: int
  generation: str
  accepts: tuple[str, ...] = ()

  def sealed(self) -> dict:
    return {
      "connector_id": self.connector_id,
      "generation": self.generation,
      "accepts": list(self.accepts),
    }

  @classmethod
  def from_sealed(cls, item: object) -> "SignInMember | None":
    if not isinstance(item, dict):
      return None
    try:
      accepts = item.get("accepts")
      return cls(
        connector_id=int(item["connector_id"]),
        generation=str(item["generation"]),
        accepts=tuple(str(s) for s in accepts) if isinstance(accepts, list) else (),
      )
    except (KeyError, TypeError, ValueError):
      return None


async def begin_sign_in(
  db: Session,
  connector_id: int,
  generation: str,
  *,
  scopes: list[str] | None = None,
  members: tuple[SignInMember, ...] = (),
  incremental: bool = False,
) -> str:
  """Return the provider authorization URL for one connection's sign-in.

  ``scopes`` requests exactly that access instead of everything the resource
  advertises; ``incremental`` adds it to the existing grant. ``members`` makes it one shared sign-in for several connections
  at the same provider (this connection among them): one consent screen, and
  the callback stores the grant on each member whose permissions were granted.
  Raises ``ClientSetupRequired`` when the owner must supply an OAuth client.
  """
  from app import connector_oauth

  stored = _get_row(db, connector_id, generation)
  oauth = _oauth_row(db, connector_id)
  if oauth is None:
    raise HTTPException(
      status_code=409, detail="This connection does not use sign-in.",
    )
  try:
    # Sign-in is rare and owner-present: re-run live discovery so the client
    # identity decision sees the AS's CURRENT capabilities (the cached row
    # keeps only endpoints for the refresh hot path) and stale endpoints
    # self-heal. The refreshed values are written back to the cache.
    discovery = await connector_oauth.discover(str(stored.url), "")
    for field_name, value in discovery.as_row_fields().items():
      setattr(oauth, field_name, value)
    db.commit()
    # Client registration may reach the authorization server (network), but it
    # is a rare one-time-per-issuer step and needs the session for its cache;
    # repeat sign-ins reuse the cached registration and touch no network here.
    client_id, _secret = await connector_oauth.ensure_client(db, discovery)
    verifier, challenge = connector_oauth.generate_pkce()
    state = connector_oauth.seal_flow({
      "connector_id": connector_id,
      "generation": generation,
      "verifier": verifier,
      "client_id": client_id,
      "issuer": discovery.issuer,
      "members": [member.sealed() for member in members],
    })
    resources = [
      str(member_oauth.resource) for member in members
      if (member_oauth := _oauth_row(db, member.connector_id)) is not None
    ]
    return connector_oauth.authorization_url(
      discovery, client_id, challenge, state, scopes, resources or None,
      incremental=incremental,
    )
  except connector_oauth.ClientSetupRequired:
    raise
  except core.ConnectorError as exc:
    raise HTTPException(status_code=422, detail=str(exc)) from exc


# ── Google-account sign-in (link + pasted code, no console app) ─────────────


def _require_gcloud_oauth(
  db: Session, connector_id: int, generation: str,
) -> tuple[models.Connector, models.ConnectorOAuth]:
  """Load a Google Cloud connector and its grant row, or raise 4xx.

  Shared precondition for the gcloud routes: the connection must exist at this
  generation, carry a sign-in (OAuth) row, and point at a Google Cloud MCP
  endpoint — the only place the link-and-code path applies.
  """
  stored = _get_row(db, connector_id, generation)
  oauth = _oauth_row(db, connector_id)
  if oauth is None:
    raise HTTPException(
      status_code=409, detail="This connection does not use sign-in.",
    )
  if not connector_oauth_mod.is_google_cloud_mcp_url(str(stored.url)):
    raise HTTPException(
      status_code=409,
      detail="Google sign-in applies only to Google Cloud connections.",
    )
  return stored, oauth


async def _resolve_gcloud_project(
  access_token: str, requested: str,
) -> tuple[str, list[dict]]:
  """Validate/auto-select a billing project against the owner's live list.

  Returns (chosen_or_empty, projects). A malformed id is a 400; a well-formed
  id that isn't in the account is a 422 (skipped when the list is unavailable,
  where the shape check is the only guard). Auto-selects the sole project when
  the caller named none. Shared by the sign-in and reuse paths so both behave
  identically.
  """
  chosen = (requested or "").strip()
  if chosen and not connector_oauth_mod.valid_gcloud_project_id(chosen):
    raise HTTPException(status_code=400, detail="That is not a valid project id.")
  projects = await connector_oauth_mod.list_google_projects(access_token)
  project_ids = [p["project_id"] for p in projects]
  if chosen and project_ids and chosen not in project_ids:
    raise HTTPException(
      status_code=422, detail="That project isn't in your Google account.",
    )
  if not chosen and len(project_ids) == 1:
    chosen = project_ids[0]
  return chosen, projects


@router.post(
  "/{connector_id}/oauth/gcloud/start",
  dependencies=[Depends(require_nondelegated_owner_or_app_control)],
)
async def oauth_gcloud_start(
  connector_id: int,
  generation: str = Depends(_require_generation),
  _owner: models.Owner = Depends(get_owner_or_app_with_connections_manage),
  db: Session = Depends(get_db),
):
  """Begin Google-account sign-in: return the consent link and sealed state.

  Unlike the browser flow there is no redirect back to this instance — Google
  shows the owner a code to copy. The PKCE verifier and connection binding
  travel in the sealed ``state`` the app hands back to ``complete``, so nothing
  is held server-side between the two calls (restart-safe).
  """
  _require_gcloud_oauth(db, connector_id, generation)
  client_id, _secret = connector_oauth_mod.gcloud_client_identity()
  verifier, challenge = connector_oauth_mod.generate_pkce()
  state = connector_oauth_mod.seal_flow({
    "connector_id": connector_id,
    "generation": generation,
    "verifier": verifier,
    "client_id": client_id,
    "mode": "gcloud",
  })
  authorize_url = connector_oauth_mod.gcloud_authorization_url(
    client_id, challenge, state,
  )
  return {"authorize_url": authorize_url, "state": state}


class GcloudCompleteBody(BaseModel):
  state: str = Field(min_length=1, max_length=8192)
  # Write-only like other credential inputs: typed object, validated in-route
  # so a pydantic 422 can never echo the authorization code back.
  code: object = ""
  project_id: str = Field(default="", max_length=256)


@router.post(
  "/{connector_id}/oauth/gcloud/complete",
  dependencies=[Depends(require_nondelegated_owner_or_app_control)],
)
async def oauth_gcloud_complete(
  connector_id: int,
  body: GcloudCompleteBody,
  generation: str = Depends(_require_generation),
  _owner: models.Owner = Depends(get_owner_or_app_with_connections_manage),
  db: Session = Depends(get_db),
):
  """Finish Google-account sign-in from the pasted code.

  Exchanges the code with the Cloud SDK client, seals the tokens onto the grant
  through the same storage every connection uses, records the per-connection
  client so refresh needs no console app, and selects the billing project when
  it is unambiguous (or the caller named one). Returns the updated card plus
  the project list so the app can prompt when a choice is needed.
  """
  stored, oauth = _require_gcloud_oauth(db, connector_id, generation)
  flow = connector_oauth_mod.open_flow(body.state)
  if (
    flow is None
    or flow.get("mode") != "gcloud"
    or int(flow.get("connector_id") or 0) != connector_id
    or str(flow.get("generation") or "") != generation
  ):
    raise HTTPException(
      status_code=400, detail="This sign-in expired. Start it again.",
    )
  code = body.code
  if not isinstance(code, str) or not code.strip():
    raise HTTPException(status_code=400, detail="Paste the code from Google.")

  client_id = str(flow["client_id"])
  _cid, client_secret = connector_oauth_mod.gcloud_client_identity()
  url = str(stored.url)
  db.close()
  try:
    tokens = await connector_oauth_mod.gcloud_exchange_code(
      client_id, client_secret, code, str(flow["verifier"]),
    )
  except core.ConnectorError as exc:
    raise HTTPException(status_code=422, detail=str(exc)) from exc

  access_token = str(tokens["access_token"])
  # Resolve the billing project: an explicit choice wins; otherwise pick the
  # sole active project automatically, else leave it for the app to ask.
  chosen, projects = await _resolve_gcloud_project(access_token, body.project_id)

  discovery = connector_oauth_mod.gcloud_discovery(url)
  db = _reopen()
  try:
    row = db.query(models.Connector).filter(
      models.Connector.id == connector_id,
      models.Connector.capability_id == generation,
    ).first()
    oauth = _oauth_row(db, connector_id)
    if row is None or oauth is None:
      raise HTTPException(
        status_code=404,
        detail="The connection changed during sign-in.",
      )
    # Stamp the Google endpoints so refresh runs against them, then seal the
    # per-connection client and tokens through the shared writer.
    for field_name, value in discovery.as_row_fields().items():
      setattr(oauth, field_name, value)
    oauth.auth_mode = "gcloud"
    oauth.client_id = client_id
    oauth.client_secret_encrypted = core.encrypt_oauth(client_secret)
    # `or None` clears any project a prior sign-in left, so re-signing this
    # connection into a DIFFERENT account can never keep the old project (which
    # would bypass the project-less withholding and mis-bill the new account).
    oauth.user_project = chosen or None
    connector_oauth_mod._store_authorization_tokens(oauth, tokens)
    oauth.connected_at = now_naive_utc()
    row.status = "ok"
    row.status_detail = None
    row_generation = str(row.capability_id)
    db.commit()
  finally:
    db.close()

  # Populate tools + cost with the fresh grant, and let the probe decide the
  # final status: a project-less gcloud grant is withheld there (a single
  # enforcement point that also survives a later Recheck).
  await _probe_signed_in(url, connector_id, row_generation, access_token, "ok")

  session = _reopen()
  try:
    row = session.query(models.Connector).filter(
      models.Connector.id == connector_id,
      models.Connector.capability_id == row_generation,
    ).first()
    public = _public(row, _oauth_row(session, connector_id)) if row else None
  finally:
    session.close()
  if public is None:
    raise HTTPException(status_code=404, detail="Connection not found.")
  return {
    "connection": public,
    "projects": projects,
    "needs_project": not chosen,
  }


@router.get("/{connector_id}/oauth/gcloud/projects")
async def oauth_gcloud_list_projects(
  connector_id: int,
  generation: str = Depends(_require_generation),
  _owner: models.Owner = Depends(get_owner_or_app_with_connections_manage),
  db: Session = Depends(get_db),
):
  """List the owner's Google Cloud projects for a signed-in connection.

  Read-only: uses the stored token (refreshing if needed) to fetch the live
  project list so the app can offer a picker when changing the billing project,
  instead of asking the owner to type an id. Returns {projects, current}; an
  empty list means the lookup was unavailable and the app falls back to entry.
  """
  _stored, oauth = _require_gcloud_oauth(db, connector_id, generation)
  if not oauth.access_token_encrypted:
    raise HTTPException(status_code=409, detail="Sign in with Google first.")
  current = oauth.user_project
  token = await connector_oauth_mod.usable_access_token(
    db, connector_id, generation=generation,
  )
  if token is None:
    raise HTTPException(status_code=409, detail="Sign in with Google again.")
  # Project lookup is a remote call. Release the request's checked-out DB
  # connection first; no database state is needed to build this read-only
  # response, and the generation was already authenticated above.
  db.close()
  projects = await connector_oauth_mod.list_google_projects(token)
  return {"projects": projects, "current": current}


class GcloudProjectBody(BaseModel):
  project_id: str = Field(min_length=1, max_length=256)


@router.post(
  "/{connector_id}/oauth/gcloud/project",
  dependencies=[Depends(require_nondelegated_owner_or_app_control)],
)
async def oauth_gcloud_set_project(
  connector_id: int,
  body: GcloudProjectBody,
  generation: str = Depends(_require_generation),
  _owner: models.Owner = Depends(get_owner_or_app_with_connections_manage),
  db: Session = Depends(get_db),
):
  """Set (or change) the billing project for a signed-in Google connection.

  Validated against the owner's live project list using the stored token, so a
  typo can't silently break every later query. Usable before first use (when
  sign-in found several projects) or to move an existing connection later.
  """
  _stored, oauth = _require_gcloud_oauth(db, connector_id, generation)
  if not oauth.access_token_encrypted:
    raise HTTPException(status_code=409, detail="Sign in with Google first.")
  chosen = body.project_id.strip()
  if not connector_oauth_mod.valid_gcloud_project_id(chosen):
    raise HTTPException(status_code=400, detail="That is not a valid project id.")
  token = await connector_oauth_mod.usable_access_token(
    db, connector_id, generation=generation,
  )
  if token is None:
    raise HTTPException(status_code=409, detail="Sign in with Google again.")
  # Tie the returned plaintext to the currently stored grant before releasing
  # the Session. A same-generation re-sign between token resolution and this
  # snapshot must not let account A's project list update account B.
  db.expire_all()
  row = db.query(models.Connector).filter(
    models.Connector.id == connector_id,
    models.Connector.capability_id == generation,
  ).first()
  oauth = _oauth_row(db, connector_id) if row is not None else None
  if (
    oauth is None
    or not oauth.access_token_encrypted
    or core.decrypt_oauth(oauth.access_token_encrypted) != token
  ):
    raise HTTPException(
      status_code=409,
      detail="The Google sign-in changed before the project could be set.",
    )
  credential_fingerprint = _oauth_credential_fingerprint(oauth)
  # Do not hold the request Session across Cloud Resource Manager, then open a
  # second Session for the write. That pattern can exhaust Postgres's bounded
  # pool with concurrent requests. The fresh session below generation-guards
  # the only mutation after the network result is in hand.
  db.close()
  projects = await connector_oauth_mod.list_google_projects(token)
  project_ids = [p["project_id"] for p in projects]
  if project_ids and chosen not in project_ids:
    raise HTTPException(
      status_code=422, detail="That project isn't in your Google account.",
    )
  session = _reopen()
  try:
    row = session.query(models.Connector).filter(
      models.Connector.id == connector_id,
      models.Connector.capability_id == generation,
    ).first()
    oauth = _oauth_row(session, connector_id) if row is not None else None
    if oauth is None or row is None:
      raise HTTPException(status_code=404, detail="Connection not found.")
    if _oauth_credential_fingerprint(oauth) != credential_fingerprint:
      raise HTTPException(
        status_code=409,
        detail="The Google sign-in changed before the project could be set.",
      )
    oauth.user_project = chosen
    # A verified token plus a valid project makes the connection usable again:
    # clear the "choose a project" withholding so it rejoins turns. (The token
    # was just confirmed live via usable_access_token above.)
    if row.status == "oauth_required":
      row.status = "ok"
    row.status_detail = None
    session.commit()
    public = _public(row, _oauth_row(session, connector_id))
  finally:
    session.close()
  return {"connection": public, "projects": projects}


@router.get("/{connector_id}/oauth/gcloud/reusable")
async def oauth_gcloud_reusable(
  connector_id: int,
  generation: str = Depends(_require_generation),
  _owner: models.Owner = Depends(get_owner_or_app_with_connections_manage),
  db: Session = Depends(get_db),
):
  """List the owner's other signed-in Google connections this one can reuse.

  One Google sign-in already grants cloud-platform access to every Google Cloud
  service, so a second Google Cloud connection needs no fresh consent — only a
  source to adopt the credential from. The source generation is part of the
  choice so a stale tab cannot silently target a deleted/reused SQLite id.
  """
  _require_gcloud_oauth(db, connector_id, generation)
  rows = (
    db.query(models.ConnectorOAuth)
    .filter(
      models.ConnectorOAuth.auth_mode == "gcloud",
      models.ConnectorOAuth.connector_id != connector_id,
      models.ConnectorOAuth.access_token_encrypted.isnot(None),
    )
    .all()
  )
  sources = []
  for source_oauth in rows:
    source = (
      db.query(models.Connector)
      .filter(models.Connector.id == source_oauth.connector_id)
      .first()
    )
    if source is not None:
      sources.append({
        "connector_id": source.id,
        "generation": source.capability_id,
        "name": source.name,
      })
  return {"sources": sources}


class GcloudReuseBody(BaseModel):
  source_connector_id: int
  source_generation: str = Field(min_length=1, max_length=128)
  project_id: str = Field(default="", max_length=256)


@router.post(
  "/{connector_id}/oauth/gcloud/reuse",
  dependencies=[Depends(require_nondelegated_owner_or_app_control)],
)
async def oauth_gcloud_reuse(
  connector_id: int,
  body: GcloudReuseBody,
  generation: str = Depends(_require_generation),
  _owner: models.Owner = Depends(get_owner_or_app_with_connections_manage),
  db: Session = Depends(get_db),
):
  """Adopt an existing Google sign-in for this connection — no re-approval.

  Copies the sealed Google credential from another of the owner's signed-in
  Google Cloud connections (same account, same cloud-platform scope) onto this
  one, then resolves the billing project. Google does not rotate installed-app
  refresh tokens on use, so the shared credential keeps working for both
  connections independently; each refreshes its own access token. The billing
  project stays per-connection.
  """
  stored, target_oauth = _require_gcloud_oauth(db, connector_id, generation)
  target_state = _oauth_state_fingerprint(target_oauth)
  if body.source_connector_id == connector_id:
    raise HTTPException(status_code=400, detail="Pick a different connection.")
  source_row = db.query(models.Connector).filter(
    models.Connector.id == body.source_connector_id,
    models.Connector.capability_id == body.source_generation,
  ).first()
  source = (
    _oauth_row(db, body.source_connector_id)
    if source_row is not None else None
  )
  if (
    source is None
    or source.auth_mode != "gcloud"
    or not source.access_token_encrypted
  ):
    raise HTTPException(
      status_code=409, detail="That Google sign-in isn't available to reuse.",
    )
  # Freshen the source token (if near expiry) so the adopted access token is
  # live, then snapshot the credential fields as plain values before releasing
  # the session for the network calls.
  fresh = await connector_oauth_mod.usable_access_token(
    db,
    body.source_connector_id,
    generation=body.source_generation,
  )
  # Re-query BOTH identities after token resolution. The helper may await a
  # refresh; during that gap the source can be disconnected/recreated or the
  # target can complete a fresh same-generation sign-in.
  db.expire_all()
  source_row = db.query(models.Connector).filter(
    models.Connector.id == body.source_connector_id,
    models.Connector.capability_id == body.source_generation,
  ).first()
  source = (
    _oauth_row(db, body.source_connector_id)
    if source_row is not None else None
  )
  target_row = db.query(models.Connector).filter(
    models.Connector.id == connector_id,
    models.Connector.capability_id == generation,
  ).first()
  live_target = _oauth_row(db, connector_id) if target_row is not None else None
  if (
    live_target is None
    or _oauth_state_fingerprint(live_target) != target_state
  ):
    raise HTTPException(
      status_code=409,
      detail="This connection changed before the sign-in could be reused.",
    )
  if (
    fresh is None
    or source is None
    or not source.access_token_encrypted
    or core.decrypt_oauth(source.access_token_encrypted) != fresh
  ):
    raise HTTPException(
      status_code=409, detail="That Google sign-in isn't available to reuse.",
    )
  cred = {
    "client_id": source.client_id,
    "client_secret_encrypted": source.client_secret_encrypted,
    "access_token_encrypted": source.access_token_encrypted,
    "refresh_token_encrypted": source.refresh_token_encrypted,
    "access_expires_at": source.access_expires_at,
    "scopes_granted": list(source.scopes_granted or []),
  }
  # Compare both sealed credentials byte-for-byte after the network gap. A
  # disconnect, re-sign, or concurrent refresh replaces at least one of them;
  # copying only the exact pair used for project lookup keeps the snapshot
  # internally consistent.
  credential_fingerprint = _oauth_credential_fingerprint(source)
  access_token = fresh
  url = str(stored.url)
  db.close()

  chosen, projects = await _resolve_gcloud_project(access_token, body.project_id)
  discovery = connector_oauth_mod.gcloud_discovery(url)

  session = _reopen()
  try:
    # Revalidate the SOURCE after the project-list network gap as well as the
    # target. Without this, a concurrent source disconnect can revoke the sole
    # token and reuse will still copy its stale snapshot; a deleted/reused id can
    # likewise resolve to a different Google account in a stale tab.
    live_source_row = session.query(models.Connector).filter(
      models.Connector.id == body.source_connector_id,
      models.Connector.capability_id == body.source_generation,
    ).first()
    live_source = (
      _oauth_row(session, body.source_connector_id)
      if live_source_row is not None else None
    )
    if (
      live_source is None
      or live_source.auth_mode != "gcloud"
      or not live_source.access_token_encrypted
      or _oauth_credential_fingerprint(live_source) != credential_fingerprint
    ):
      raise HTTPException(
        status_code=409,
        detail="That Google sign-in changed before it could be reused.",
      )
    row = session.query(models.Connector).filter(
      models.Connector.id == connector_id,
      models.Connector.capability_id == generation,
    ).first()
    target = _oauth_row(session, connector_id) if row is not None else None
    if row is None or target is None:
      raise HTTPException(status_code=404, detail="Connection not found.")
    if _oauth_state_fingerprint(target) != target_state:
      raise HTTPException(
        status_code=409,
        detail="This connection changed before the sign-in could be reused.",
      )
    for field_name, value in discovery.as_row_fields().items():
      setattr(target, field_name, value)
    target.auth_mode = "gcloud"
    target.client_id = cred["client_id"]
    target.client_secret_encrypted = cred["client_secret_encrypted"]
    target.access_token_encrypted = cred["access_token_encrypted"]
    target.refresh_token_encrypted = cred["refresh_token_encrypted"]
    target.access_expires_at = cred["access_expires_at"]
    target.scopes_granted = cred["scopes_granted"]
    # `or None` clears a project left by a prior sign-in, so adopting a
    # different account can't keep the old project and bypass the withhold.
    target.user_project = chosen or None
    target.connected_at = now_naive_utc()
    row.status = "ok"
    row.status_detail = None
    row_generation = str(row.capability_id)
    session.commit()
  finally:
    session.close()

  # The probe decides the final status; a project-less grant is withheld there.
  await _probe_signed_in(url, connector_id, row_generation, access_token, "ok")

  final = _reopen()
  try:
    row = final.query(models.Connector).filter(
      models.Connector.id == connector_id,
      models.Connector.capability_id == row_generation,
    ).first()
    public = _public(row, _oauth_row(final, connector_id)) if row else None
  finally:
    final.close()
  if public is None:
    raise HTTPException(status_code=404, detail="Connection not found.")
  return {"connection": public, "projects": projects, "needs_project": not chosen}


class OAuthClientBody(BaseModel):
  client_id: str = Field(min_length=1, max_length=512)
  # Write-only, like ConnectorCreate.auth_value: typed `object` and validated
  # in-route so a pydantic 422 can never echo the secret in its error body.
  client_secret: object = ""


@router.post(
  "/{connector_id}/oauth/client",
  dependencies=[Depends(require_nondelegated_owner_or_app_control)],
)
async def oauth_set_client(
  connector_id: int,
  body: OAuthClientBody,
  generation: str = Depends(_require_generation),
  _owner: models.Owner = Depends(get_owner_or_app_with_connections_manage),
  db: Session = Depends(get_db),
):
  """Store the owner's own OAuth client for this connection's issuer.

  The issuer is taken from the connection's discovered row, never from the
  request, so one connector cannot name an issuer to borrow another's
  credentials. Keyed by issuer (shared across connections on the same
  provider) via an upsert, so re-saving a rotated secret updates rather than
  conflicts. The secret is sealed and never returned or logged.
  """
  _get_row(db, connector_id, generation)
  _refuse_if_managed(db, connector_id, generation)
  oauth = _oauth_row(db, connector_id)
  if oauth is None:
    raise HTTPException(
      status_code=409, detail="This connection does not use sign-in.",
    )
  client_id = body.client_id.strip()
  if not client_id:
    raise HTTPException(status_code=400, detail="Enter the client ID.")
  secret = body.client_secret
  if not isinstance(secret, str):
    raise HTTPException(status_code=400, detail="The client secret must be text.")
  secret = secret.strip()
  if len(secret) > 4096:
    raise HTTPException(status_code=400, detail="The client secret is too long.")

  issuer = str(oauth.issuer)
  reg = (
    db.query(models.OAuthClientRegistration)
    .filter(models.OAuthClientRegistration.issuer == issuer)
    .first()
  )
  if reg is None:
    reg = models.OAuthClientRegistration(issuer=issuer, mode="byo", client_id=client_id)
    db.add(reg)
  reg.mode = "byo"
  reg.client_id = client_id
  reg.client_secret_encrypted = core.encrypt_oauth(secret) if secret else None
  db.commit()
  log.info(
    "OAuth client set (issuer=%s) for connection %s", issuer, oauth.connector_id,
  )
  return _public(_get_row(db, connector_id, generation), _oauth_row(db, connector_id))


@router.delete(
  "/{connector_id}/oauth/client",
  dependencies=[Depends(require_nondelegated_owner_or_app_control)],
)
async def oauth_clear_client(
  connector_id: int,
  generation: str = Depends(_require_generation),
  _owner: models.Owner = Depends(get_owner_or_app_with_connections_manage),
  db: Session = Depends(get_db),
):
  """Remove the owner-supplied client for this connection's issuer.

  Issuer-scoped: this removes the shared client setup for every connection on
  the same provider. Existing grants keep working until expiry or sign-out;
  the next refresh then needs a re-setup. Automatically registered clients are
  not owner-supplied and cannot be removed here.
  """
  _refuse_if_managed(db, connector_id, generation)
  oauth = _oauth_row(db, connector_id)
  if oauth is None:
    raise HTTPException(
      status_code=409, detail="This connection does not use sign-in.",
    )
  removed = (
    db.query(models.OAuthClientRegistration)
    .filter(
      models.OAuthClientRegistration.issuer == str(oauth.issuer),
      models.OAuthClientRegistration.mode == "byo",
    )
    .delete(synchronize_session=False)
  )
  db.commit()
  return {"ok": True, "removed": bool(removed)}


# The completion page posts its result to the opener and closes itself.
@public_router.get("/oauth/callback", dependencies=[Depends(serves_platform_code)])
async def oauth_callback(
  code: str = "",
  state: str = "",
  error: str = "",
  iss: str = "",
):
  """Provider redirect target. Exchanges the code and seals the tokens.

  Lands as a top-level navigation with no Bearer token; authorization is the
  unforgeable sealed ``state`` (bound to this instance's key). Returns a tiny
  self-closing page so the popup disappears and the app refreshes.
  """
  from app import connector_oauth

  flow = connector_oauth.open_flow(state) if state else None
  if error or not code or flow is None:
    return _oauth_result_page(ok=False)

  db = _reopen()
  try:
    oauth = _oauth_row(db, int(flow["connector_id"]))
    row = db.query(models.Connector).filter(
      models.Connector.id == int(flow["connector_id"]),
    ).first()
    if oauth is None or row is None:
      return _oauth_result_page(ok=False)
    # RFC 9207: if the AS returned an issuer, it MUST match the one we started
    # with, compared as exact strings.
    if iss and iss != str(flow.get("issuer") or ""):
      return _oauth_result_page(ok=False)

    discovery = connector_oauth.Discovery.from_row(oauth)
    client = connector_oauth._client_for_refresh(db, oauth)
    db.close()
    try:
      tokens = await connector_oauth.exchange_code(
        discovery, str(flow["client_id"]), await client.secret(),
        code, str(flow["verifier"]),
      )
    except core.ConnectorError:
      return _oauth_result_page(ok=False)

    members = [SignInMember.from_sealed(item) for item in flow.get("members") or []]
    members = [member for member in members if member is not None] or [
      SignInMember(int(flow["connector_id"]), str(flow.get("generation") or "")),
    ]
    granted = set(str(tokens.get("scope") or "").split())
    signed_in: list[tuple[int, str, str]] = []
    db = _reopen()
    for member in members:
      oauth = _oauth_row(db, member.connector_id)
      row = db.query(models.Connector).filter(
        models.Connector.id == member.connector_id,
        # Honor the sealed generation: if the connection was disconnected or
        # deleted-and-reused between start and callback, its capability_id has
        # rotated, so this write must NOT revive a revoked grant or land tokens
        # on a reused row id. Every other mutation is generation-guarded too.
        models.Connector.capability_id == member.generation,
      ).first()
      if oauth is None or row is None:
        continue
      if granted and member.accepts and not set(member.accepts) & granted:
        # Unticked on the provider's consent screen: hold no grant for it.
        oauth.access_token_encrypted = None
        oauth.refresh_token_encrypted = None
        oauth.access_expires_at = None
        oauth.scopes_granted = []
        row.status = "oauth_required"
        row.status_detail = "Not granted on the sign-in screen."
        continue
      connector_oauth._store_authorization_tokens(oauth, tokens)
      oauth.connected_at = now_naive_utc()
      row.status = "ok"
      row.status_detail = None
      signed_in.append((member.connector_id, str(row.url), str(row.capability_id)))
    db.commit()
  finally:
    db.close()
  # Populate tools + cost immediately with the fresh grant. Best-effort: the
  # sign-in already succeeded, and a transient probe failure only leaves the
  # detail note that the card's next auto-check clears.
  for connector_id, row_url, row_generation in signed_in:
    await _probe_signed_in(
      row_url, connector_id, row_generation, str(tokens["access_token"]), "ok",
    )
  return _oauth_result_page(ok=bool(signed_in))


@router.post(
  "/{connector_id}/oauth/disconnect",
  dependencies=[Depends(require_nondelegated_owner_or_app_control)],
)
async def oauth_disconnect(
  connector_id: int,
  generation: str = Depends(_require_generation),
  _owner: models.Owner = Depends(get_owner_or_app_with_connections_manage),
  db: Session = Depends(get_db),
):
  """Sign out: best-effort revoke, clear tokens, and rotate the generation."""
  from app import connector_oauth

  row = _get_row(db, connector_id, generation)
  connection_managers.refuse_if_managed(str(row.url))
  oauth = _oauth_row(db, connector_id)
  if oauth is None:
    raise HTTPException(
      status_code=409, detail="This connection does not use sign-in.",
    )
  refresh_encrypted = oauth.refresh_token_encrypted
  revocation_endpoint = oauth.revocation_endpoint
  # A grant may be SHARED with sibling connections (a reused Google Cloud
  # credential, or one sign-in for several services), and a provider that
  # revokes the whole grant would sign the siblings out too. Skip the upstream
  # revoke ONLY when a sibling still holds this exact token; an unshared grant
  # revokes normally, so a lone connection's sign-out truly ends access.
  if refresh_encrypted and _refresh_token_shared(
    db, connector_id, core.decrypt_oauth(refresh_encrypted),
  ):
    revocation_endpoint = None
  issuer = oauth.issuer
  # Clear + latch signed-out + rotate the capability (a revocation boundary,
  # exactly like disable) so any minted broker capability cannot revive.
  oauth.access_token_encrypted = None
  oauth.refresh_token_encrypted = None
  oauth.access_expires_at = None
  oauth.scopes_granted = []
  new_generation = secrets.token_hex(32)
  row.capability_id = new_generation
  row.status = "oauth_required"
  row.status_detail = "Signed out. Sign in to reconnect."
  # Leave `enabled` alone: status=oauth_required already withholds the
  # connection from every turn, and preserving the owner's on/off preference
  # means a later re-sign-in restores it without a re-toggle — consistent with
  # the expired-token path, which also never touches `enabled`.
  db.commit()
  refreshed = _get_row(db, connector_id, new_generation)
  public = _public(refreshed, _oauth_row(db, connector_id))
  # Best-effort RFC 7009 revocation after the local state is already safe.
  if revocation_endpoint and refresh_encrypted:
    try:
      token = core.decrypt_oauth(refresh_encrypted)
      await connector_oauth.oauth_json_request(
        "POST", revocation_endpoint,
        form={"token": token, "token_type_hint": "refresh_token"},
        timeout_seconds=8.0,
      )
    except core.ConnectorError:
      pass  # Local sign-out already succeeded; upstream revoke is advisory.
  return public


def _reopen() -> Session:
  """A fresh session for a step that runs after an earlier db.close()."""
  from app.database import SessionLocal

  return SessionLocal()


def _oauth_result_page(*, ok: bool):
  from fastapi.responses import HTMLResponse

  status = "connected" if ok else "failed"
  html = (
    "<!doctype html><html><head><meta charset='utf-8'>"
    f"<title>{connector_oauth_mod.INTEGRATIONS_PRODUCT_NAME} sign-in</title>"
    "</head><body style='font-family:"
    "system-ui;background:#12121a;color:#e8e8f0;display:flex;height:100vh;"
    "align-items:center;justify-content:center;margin:0'>"
    f"<p>Sign-in {status}. You can close this window.</p>"
    "<script>try{if(window.opener)window.opener.postMessage("
    f"{{'type':'mobius-connector-oauth','ok':{str(ok).lower()}}},'*');}}"
    "catch(e){}setTimeout(function(){window.close();},900);</script>"
    "</body></html>"
  )
  return HTMLResponse(content=html)
