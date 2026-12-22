"""Owner-managed remote MCP connections shared by both agent providers.

This module owns the provider-neutral connection boundary:

* a bounded Streamable HTTP handshake used by Settings before saving a row;
* write-only secret encryption compatible with the original connector preview;
* one detached, plain-data turn plan built while the request DB session is live;
* provider-specific projections that never query the database during a turn.

Provider-native plugins/apps remain provider-owned.  These rows are the smaller
cross-provider primitive for an owner-supplied remote MCP endpoint.
"""

from __future__ import annotations

import asyncio
import base64
import codecs
import hashlib
import itertools
import json
import logging
import os
import re
import socket
import tempfile
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from typing import AsyncIterator, Awaitable, BinaryIO, Callable, Iterator
from urllib.parse import urlparse

import httpx
from cryptography.fernet import Fernet, InvalidToken
from fastapi import HTTPException

from app import connection_managers
from app import models
from app.config import get_settings
from app.net_utils import validate_url_safe

log = logging.getLogger(__name__)

# The shared registry targets the newest protocol understood by both bundled
# providers. Codex may move ahead independently, but a saved connection must
# remain usable by Claude as well.
MCP_PROTOCOL_VERSION = "2025-11-25"
# MCP protocol revisions are ISO dates, so ordering is lexicographic. Accept
# anything at or above the floor: the probe only uses initialize,
# notifications/initialized, and tools/list (stable across revisions) and it
# echoes the negotiated version afterwards, while each provider negotiates its
# own session through the broker at turn time. A closed allowlist here would
# turn a routine upstream version bump into an outage that only a code edit
# could clear.
_MIN_PROTOCOL_VERSION = "2025-03-26"
_PROTOCOL_VERSION_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_HANDSHAKE_TIMEOUT = httpx.Timeout(15.0, connect=8.0)
_HANDSHAKE_DEADLINE_SECONDS = 22.0
_MAX_RPC_BYTES = 2 * 1024 * 1024
_MAX_TOOLS = 128
_MAX_TOOL_PAGES = 10
_MIN_AUTH_SECRET_CHARS = 8
_MAX_AUTH_SECRET_CHARS = 4096
# A provider turn can legitimately remain alive for hours, but a copied child
# environment must not retain broker access for days. Cap one turn credential
# at 24 hours; disabling or deleting the connector revokes it immediately
# because every broker request still re-reads the enabled row.
_BROKER_CAPABILITY_TTL_SECONDS = 24 * 60 * 60
_SLUG_RE = re.compile(r"[^a-z0-9_]+")
_HEADER_RE = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")
_RESERVED_AUTH_HEADERS = {
  "accept",
  "connection",
  "content-length",
  "content-type",
  "expect",
  "host",
  "keep-alive",
  "last-event-id",
  "mcp-method",
  "mcp-name",
  "mcp-protocol-version",
  "mcp-session-id",
  "origin",
  "proxy-authenticate",
  "proxy-authorization",
  "proxy-connection",
  "te",
  "trailer",
  "transfer-encoding",
  "upgrade",
}


class ConnectorError(Exception):
  """A connection failure safe to present in the owner-facing Settings UI.

  ``transient`` marks transport-level failures (a timeout, an unreachable
  host) that say nothing definitive about the saved configuration, so a
  health re-check may keep the last known status instead of latching the
  connection out of agent turns.
  """

  def __init__(
    self,
    message: str,
    *,
    transient: bool = False,
    auth_rejected: bool = False,
  ):
    super().__init__(message)
    self.transient = transient
    # A 401/403 with a credential SUPPLIED. For a static key that is a bad
    # key; for an OAuth row it means the grant no longer works and the right
    # latch is signed-out (oauth_required), never a dead-end "error".
    self.auth_rejected = auth_rejected


class OAuthSignInRequired(ConnectorError):
  """The endpoint is a live MCP server gated by OAuth (spec 2026-07-28).

  Raised by ``handshake`` after a 401 whose challenge (or well-known
  fallback) yields usable authorization discovery. Not a failure: callers
  record the row as signed-out with ``discovery`` cached for the sign-in
  flow. ``discovery`` carries: resource, resource_metadata_url, issuer,
  authorization_endpoint, token_endpoint, registration_endpoint,
  revocation_endpoint, scopes, cimd_supported, token_auth_methods.
  """

  def __init__(self, discovery: dict):
    super().__init__("The service requires an OAuth sign-in.")
    self.discovery = discovery


class _AuthRejected(Exception):
  """Internal: initialize answered 401/403; carries the auth challenge."""

  def __init__(self, www_authenticate: str):
    super().__init__("unauthorized")
    self.www_authenticate = www_authenticate


@dataclass(frozen=True)
class ConnectorTurnPlan:
  """Detached provider configuration built before the turn releases its DB.

  The values contain turn-lifetime (at most 24-hour) broker capabilities, so
  their repr is deliberately empty of fields and callers must never log or
  persist it.
  """

  claude_servers: dict[str, dict] = field(default_factory=dict, repr=False)
  codex_config: dict | None = field(default=None, repr=False)
  codex_env: dict[str, str] = field(default_factory=dict, repr=False)
  # The run lineage the capabilities are bound to (owner epoch, browser
  # grant): non-secret ids, so a process kept across turns can compare them.
  lineage: tuple = field(default=(), repr=False)
  # Per server key, the connection generation and app grant its capability
  # was minted for. The broker rejects a capability once either moves on
  # (disabling a connection rotates its generation), so a process that kept
  # an earlier turn's capability compares these instead of the fresh bearer.
  generations: dict[str, tuple] = field(default_factory=dict, repr=False)


@dataclass
class ClaudeMcpConfigHandle:
  """Anonymous startup config whose proc fd stays safely reserved for a turn."""

  path: str
  _file: BinaryIO = field(repr=False)
  _retired: bool = field(default=False, init=False, repr=False)

  def retire(self) -> None:
    """Destroy the config while keeping its argv-visible fd bound harmlessly."""
    if self._retired:
      return
    with open(os.devnull, "rb") as harmless:
      os.dup2(harmless.fileno(), self._file.fileno())
    self._retired = True


# ── Secrets ──────────────────────────────────────────────────────────────


def _fernet() -> Fernet:
  # Keep the original salt: an owner who briefly ran PR #431 may still have
  # dormant connector rows after the source removal, and those keys must remain
  # decryptable when the feature returns.
  material = f"mobius-connector-secret-v1:{get_settings().secret_key}".encode()
  key = base64.urlsafe_b64encode(hashlib.sha256(material).digest())
  return Fernet(key)


def encrypt_secret(value: str) -> str:
  return _fernet().encrypt(value.encode()).decode()


def decrypt_secret(token: str) -> str:
  try:
    return _fernet().decrypt(token.encode()).decode()
  except (InvalidToken, ValueError) as exc:
    raise ConnectorError(
      "The stored key can no longer be decrypted. Remove and re-add this connection."
    ) from exc


def _oauth_fernet() -> Fernet:
  material = f"mobius-connector-oauth-v1:{get_settings().secret_key}".encode()
  key = base64.urlsafe_b64encode(hashlib.sha256(material).digest())
  return Fernet(key)


def encrypt_oauth(value: str) -> str:
  return _oauth_fernet().encrypt(value.encode()).decode()


def decrypt_oauth(token: str) -> str:
  try:
    return _oauth_fernet().decrypt(token.encode()).decode()
  except (InvalidToken, ValueError) as exc:
    raise ConnectorError(
      "The stored sign-in can no longer be decrypted. Sign in again."
    ) from exc


def _broker_fernet() -> Fernet:
  material = f"mobius-connector-broker-v1:{get_settings().secret_key}".encode()
  key = base64.urlsafe_b64encode(hashlib.sha256(material).digest())
  return Fernet(key)


def mint_broker_capability(
  connector_id: int, capability_id: str, *,
  owner_id: int | None = None, owner_epoch: int | None = None,
  browser_grant_id: str | None = None,
  chat_id: str | None = None,
  app_chat_id: str | None = None,
  app_grant: str | None = None,
) -> str:
  """Mint one short-lived, connector-scoped credential for a provider turn.

  ``chat_id`` is informational, not authority: it names the chat an owner
  confirmation came from. ``app_chat_id`` binds the credential to an app's
  grant: the app chat whose connections the turn was given
  (``agent_roles.connection_origin``), and ``app_grant`` the state of that
  grant when it was minted (``app_grant_state``). The broker checks on every
  use that the app still gives that chat this connection in that same state,
  so a credential withdrawn once never comes back with a later grant.
  """
  if not isinstance(capability_id, str) or len(capability_id) < 32:
    raise ConnectorError("The MCP connection has no broker identity.")
  if (owner_id is None) != (owner_epoch is None):
    raise ConnectorError("Incomplete broker owner lineage.")
  if browser_grant_id is not None and owner_id is None:
    raise ConnectorError("A browser broker capability needs an owner lineage.")
  payload_dict = {"connector_id": connector_id, "capability_id": capability_id}
  if owner_id is not None:
    if type(owner_id) is not int or type(owner_epoch) is not int:
      raise ConnectorError("Invalid broker owner lineage.")
    payload_dict.update(owner_id=owner_id, owner_epoch=owner_epoch)
  if browser_grant_id is not None:
    if not isinstance(browser_grant_id, str) or not browser_grant_id:
      raise ConnectorError("Invalid broker browser lineage.")
    payload_dict.update(browser_grant_id=browser_grant_id)
  if isinstance(chat_id, str) and chat_id:
    payload_dict.update(chat_id=chat_id[:128])
  if (app_chat_id is None) != (app_grant is None):
    raise ConnectorError("Incomplete broker app grant.")
  if app_chat_id is not None:
    if (not isinstance(app_chat_id, str) or not app_chat_id
        or not isinstance(app_grant, str) or not app_grant):
      raise ConnectorError("Invalid broker app grant.")
    payload_dict.update(app_chat_id=app_chat_id, app_grant=app_grant)
  payload = json.dumps(payload_dict, separators=(",", ":")).encode()
  return _broker_fernet().encrypt(payload).decode()


def verify_broker_capability(
  token: str,
  connector_id: int,
  capability_id: str,
  *, db=None,
) -> dict:
  """Fail closed unless ``token`` is live and scoped to this connection."""
  try:
    payload = json.loads(
      _broker_fernet().decrypt(
        token.encode(), ttl=_BROKER_CAPABILITY_TTL_SECONDS,
      )
    )
  except (InvalidToken, UnicodeError, ValueError, TypeError, json.JSONDecodeError) as exc:
    raise ConnectorError("The MCP broker capability is not valid.") from exc
  if (
    not isinstance(payload, dict)
    or payload.get("connector_id") != connector_id
    or payload.get("capability_id") != capability_id
  ):
    raise ConnectorError("The MCP broker capability is not valid for this connection.")
  validate_broker_lineage(db, payload)
  return payload


def validate_broker_lineage(db, payload: dict) -> None:
  """Recheck a bound capability's owner epoch, browser grant and app grant at broker use."""
  if "app_chat_id" in payload and not _app_grant_allows(db, payload):
    raise ConnectorError("The app no longer gives this chat that connection.")
  has_owner = "owner_id" in payload or "owner_epoch" in payload
  has_guest = "browser_grant_id" in payload or "browser_grant_epoch" in payload
  if not has_owner and not has_guest:
    return  # Previously issued owner capabilities remain valid for their TTL.
  owner_id = payload.get("owner_id")
  owner_epoch = payload.get("owner_epoch")
  if (type(owner_id) is not int or type(owner_epoch) is not int
      or owner_id <= 0 or owner_epoch < 0 or db is None):
    raise ConnectorError("The MCP broker capability owner is unavailable.")
  owner = db.get(models.Owner, owner_id)
  if owner is None or owner.token_epoch != owner_epoch:
    raise ConnectorError("The MCP broker capability owner is unavailable.")
  if has_guest:
    # Capabilities minted before the grant epoch retired also carry
    # browser_grant_epoch; it is ignored (revocation is terminal).
    from app.browser_access import BrowserLineage, is_live
    try:
      browser = BrowserLineage(payload.get("browser_grant_id"))
    except ValueError as exc:
      raise ConnectorError("The MCP broker browser grant is unavailable.") from exc
    if not is_live(db, browser, owner_id):
      raise ConnectorError("The MCP broker browser grant is unavailable.")


def app_grant_state(db, app_chat_id: str, url: str) -> str | None:
  """The state of an app's grant of the connection at ``url`` to one of its
  chats, or None when the app does not give that chat the connection.

  The same answer a turn's plan comes from (``agent_roles.connections_for_chat``),
  named by ``app_consent.connection_generation``: it changes when the owner
  withdraws or allows the connection again, and when the app's access is
  revoked and accepted again."""
  from app import app_consent
  from app.agent_roles import connections_for_chat

  chat = db.get(models.Chat, app_chat_id)
  if chat is None or chat.created_by_app_id is None:
    return None
  app = db.get(models.App, chat.created_by_app_id)
  for name in connections_for_chat(app, chat):
    service = connection_managers.service_named(name)
    if service is not None and service.url == url:
      return app_consent.connection_generation(app, name)
  return None


def _app_grant_allows(db, payload: dict) -> bool:
  """Whether the app chat the capability is bound to may still use its
  connection, under the grant it was minted for: an app's withdrawn
  connection, revoked access or deletion ends a turn's use of it here, whether
  or not that turn was stopped, and a later grant does not revive it."""
  chat_id = payload.get("app_chat_id")
  if db is None or not isinstance(chat_id, str):
    return False
  row = db.get(models.Connector, payload.get("connector_id"))
  if row is None:
    return False
  state = app_grant_state(db, chat_id, str(row.url))
  return state is not None and state == payload.get("app_grant")


# ── Pure naming/auth helpers ─────────────────────────────────────


def slugify(name: str) -> str:
  slug = _SLUG_RE.sub("_", name.strip().lower()).strip("_")
  return slug[:48] or "connector"


def estimate_tokens(tools: list) -> int:
  """Conservative chars/4 estimate over the full tool definitions.

  Codex pays this schema cost on every message while Claude defers tool
  loading, and same-count catalogs differ severalfold in size, so the count
  alone is a misleading cost signal. Computed at handshake time because only
  bounded tool names are persisted afterwards.
  """
  try:
    return max(0, len(json.dumps(tools, separators=(",", ":"))) // 4)
  except (TypeError, ValueError):
    return 0


def validate_auth_header(name: str | None) -> str | None:
  value = (name or "").strip()
  if not value:
    return None
  if not _HEADER_RE.fullmatch(value):
    raise ConnectorError("The API-key header name is not valid.")
  lower = value.lower()
  if lower in _RESERVED_AUTH_HEADERS or lower.startswith("mcp-param-"):
    raise ConnectorError(f"{value} is reserved by the MCP transport.")
  return value


def auth_headers(header_name: str | None, secret: str | None) -> dict[str, str]:
  """Build one static auth header without changing a pasted Bearer value."""
  if not header_name or not secret:
    return {}
  if header_name.lower() == "authorization" and not re.match(
    r"(?i)^bearer\s+", secret,
  ):
    return {header_name: f"Bearer {secret}"}
  return {header_name: secret}


def bare_secret(header_name: str | None, secret: str) -> str:
  """Return the token form Codex expects for Authorization credentials."""
  if header_name and header_name.lower() == "authorization":
    return re.sub(r"(?i)^bearer\s+", "", secret, count=1)
  return secret


def validate_auth_secret(
  header_name: str | None,
  secret: str | None,
) -> str | None:
  """Keep static keys safely bounded and specific enough to redact."""
  if secret and len(secret) > _MAX_AUTH_SECRET_CHARS:
    raise ConnectorError("The API key is too long.")
  effective = bare_secret(header_name, secret) if secret else None
  if effective and len(effective) < _MIN_AUTH_SECRET_CHARS:
    raise ConnectorError("API keys must be at least 8 characters.")
  return secret


# ── MCP handshake ────────────────────────────────────────────────────────


def _safe_endpoint(url: str) -> tuple[str, str, str]:
  try:
    parsed = urlparse(url)
    # Force validation of these lazy urlparse properties here so malformed
    # IPv6 authorities and non-numeric/out-of-range ports become domain errors.
    _ = parsed.hostname, parsed.port
    if parsed.scheme != "https":
      raise ConnectorError("Custom MCP endpoints must use public HTTPS.")
    if parsed.fragment:
      raise ConnectorError("The MCP endpoint must not contain a URL fragment.")
    return validate_url_safe(url)
  except ConnectorError:
    raise
  except ValueError as exc:
    raise ConnectorError("The MCP endpoint URL or port is not valid.") from exc
  except HTTPException as exc:
    # DNS happens here, not in httpx: the SSRF validator pins the URL to a
    # resolved IP first. A temporary resolver failure (EAI_AGAIN) says
    # nothing definitive about the saved endpoint, unlike NXDOMAIN or an
    # SSRF rejection, so carry the transient marker through.
    cause = exc.__cause__ or exc.__context__
    raise ConnectorError(
      str(exc.detail),
      transient=(
        isinstance(cause, socket.gaierror)
        and cause.errno == socket.EAI_AGAIN
      ),
    ) from exc


def _matching_payload(payload: object, rpc_id: int) -> dict | None:
  candidates = payload if isinstance(payload, list) else [payload]
  for item in candidates:
    if isinstance(item, dict) and item.get("id") == rpc_id:
      return item
  return None


def _decode_rpc_json(data: str, rpc_id: int) -> dict | None:
  try:
    return _matching_payload(json.loads(data), rpc_id)
  except (ValueError, json.JSONDecodeError, RecursionError) as exc:
    raise ConnectorError("The service did not answer with valid MCP JSON.") from exc


async def _matching_rpc(response: httpx.Response, rpc_id: int) -> dict:
  """Incrementally read one bounded response, stopping at the matching id."""
  content_type = response.headers.get("content-type", "").lower()
  total = 0
  if "text/event-stream" not in content_type:
    chunks: list[bytes] = []
    async for chunk in response.aiter_bytes():
      total += len(chunk)
      if total > _MAX_RPC_BYTES:
        raise ConnectorError("The service returned an MCP response that is too large.")
      chunks.append(chunk)
    try:
      text = b"".join(chunks).decode("utf-8")
    except UnicodeError as exc:
      raise ConnectorError("The service did not answer with valid MCP JSON.") from exc
    payload = _decode_rpc_json(text, rpc_id)
    if payload is not None:
      return payload
    raise ConnectorError("The service did not answer the MCP request.")

  decoder = codecs.getincrementaldecoder("utf-8")()
  buffered = ""
  data_lines: list[str] = []

  def finish_event() -> dict | None:
    if not data_lines:
      return None
    data = "\n".join(data_lines)
    data_lines.clear()
    # An empty-data event is an SSE keep-alive/ping, not a JSON-RPC message.
    # Some MCP servers (e.g. Firecrawl) emit one before the real reply; skip
    # it and keep reading rather than fatally failing to parse "".
    if not data.strip():
      return None
    return _decode_rpc_json(data, rpc_id)

  try:
    async for chunk in response.aiter_bytes():
      total += len(chunk)
      if total > _MAX_RPC_BYTES:
        raise ConnectorError("The service returned an MCP response that is too large.")
      buffered += decoder.decode(chunk)
      while "\n" in buffered:
        line, buffered = buffered.split("\n", 1)
        line = line.removesuffix("\r")
        if not line:
          payload = finish_event()
          if payload is not None:
            return payload
        elif line.startswith("data:"):
          value = line[5:]
          data_lines.append(value[1:] if value.startswith(" ") else value)
    buffered += decoder.decode(b"", final=True)
  except UnicodeError as exc:
    raise ConnectorError("The service did not answer with valid MCP JSON.") from exc

  if buffered:
    line = buffered.removesuffix("\r")
    if line.startswith("data:"):
      value = line[5:]
      data_lines.append(value[1:] if value.startswith(" ") else value)
  payload = finish_event()
  if payload is not None:
    return payload
  raise ConnectorError("The service did not answer the MCP request.")


def _redact_text(value: object, secrets: tuple[str, ...], limit: int) -> str:
  """Normalize, redact, and bound the remote text that may be persisted."""
  text = " ".join(str(value or "").split())
  for secret in secrets:
    text = text.replace(secret, "[redacted]")
  return text[:limit]


def _tool_names(
  tools: list[dict],
  secrets: tuple[str, ...],
) -> list[str]:
  """Keep only bounded names so the registry can present a tool count."""
  names = [
    _redact_text(tool.get("name"), secrets, 128) for tool in tools
  ]
  return [name for name in names if name]


async def _post_rpc(
  client: httpx.AsyncClient,
  endpoint: tuple[str, str, str],
  headers: dict[str, str],
  method: str,
  params: dict | None,
  rpc_id: int | None,
) -> dict | None:
  pinned_url, host_header, sni_host = endpoint
  body: dict = {"jsonrpc": "2.0", "method": method}
  if params is not None:
    body["params"] = params
  if rpc_id is not None:
    body["id"] = rpc_id
  request = client.build_request("POST", pinned_url, json=body, headers=headers)
  request.headers["host"] = host_header
  request.extensions["sni_hostname"] = sni_host
  response = await client.send(request, stream=True)
  try:
    if response.status_code in (301, 302, 303, 307, 308):
      raise ConnectorError(
        "The endpoint redirected. Add the final HTTPS MCP address instead."
      )
    if response.status_code in (401, 403):
      raise ConnectorError(
        "The service rejected the key or requires an OAuth sign-in flow."
      )
    if response.status_code >= 400:
      raise ConnectorError(
        f"The service answered HTTP {response.status_code} to {method}."
      )
    if rpc_id is None:
      return None
    payload = await _matching_rpc(response, rpc_id)
    if "error" in payload:
      raise ConnectorError(f"The service reported an MCP error during {method}.")
    result = payload.get("result")
    return result if isinstance(result, dict) else {}
  finally:
    await response.aclose()


async def _close_session(
  client: httpx.AsyncClient,
  endpoint: tuple[str, str, str],
  headers: dict[str, str],
) -> None:
  pinned_url, host_header, sni_host = endpoint
  request = client.build_request("DELETE", pinned_url, headers=headers)
  request.headers["host"] = host_header
  request.extensions["sni_hostname"] = sni_host
  try:
    response = await client.send(request, stream=True)
    await response.aclose()
  except httpx.HTTPError:
    # Session teardown is advisory and must not turn a successful catalog read
    # into an add/refresh failure.
    pass


async def _initialize_rpc(
  client: httpx.AsyncClient,
  endpoint: tuple[str, str, str],
  headers: dict[str, str],
) -> tuple[dict, str | None]:
  """Initialize while retaining the transport-level session header."""
  pinned_url, host_header, sni_host = endpoint
  request = client.build_request(
    "POST",
    pinned_url,
    json={
      "jsonrpc": "2.0",
      "id": 1,
      "method": "initialize",
      "params": {
        "protocolVersion": MCP_PROTOCOL_VERSION,
        "capabilities": {},
        "clientInfo": {"name": "mobius", "version": "1.0"},
      },
    },
    headers=headers,
  )
  request.headers["host"] = host_header
  request.extensions["sni_hostname"] = sni_host
  response = await client.send(request, stream=True)
  try:
    if response.status_code in (301, 302, 303, 307, 308):
      raise ConnectorError(
        "The endpoint redirected. Add the final HTTPS MCP address instead."
      )
    if response.status_code in (401, 403):
      # Not yet a verdict: an OAuth-gated MCP server answers exactly like a
      # bad key. handshake() runs authorization discovery on this challenge
      # and only rejects when discovery finds nothing to sign in to.
      raise _AuthRejected(response.headers.get("www-authenticate") or "")
    if response.status_code >= 400:
      raise ConnectorError(
        f"The service answered HTTP {response.status_code}; check the MCP address."
      )
    payload = await _matching_rpc(response, 1)
    if "error" in payload:
      raise ConnectorError("The service refused the MCP handshake.")
    result = payload.get("result")
    if not isinstance(result, dict):
      raise ConnectorError("The service returned an invalid initialize result.")
    return result, response.headers.get("mcp-session-id")
  finally:
    await response.aclose()


async def pinned_json_request(
  method: str,
  url: str,
  *,
  headers: dict[str, str] | None = None,
  form: dict[str, str] | None = None,
  json_body: dict | None = None,
  timeout_seconds: float = 15.0,
) -> tuple[int, dict, dict[str, str]]:
  """One SSRF-pinned HTTPS JSON request; returns (status, body, headers).

  The single transport primitive for every OAuth fetch (metadata, dynamic
  registration, token exchange, revocation): same DNS-pinning validator and
  redirect refusal as the MCP probe, bounded read, JSON-or-empty body.
  """
  async with asyncio.timeout(timeout_seconds + 7.0):
    pinned_url, host_header, sni_host = await asyncio.to_thread(
      _safe_endpoint, url,
    )
    async with httpx.AsyncClient(
      timeout=httpx.Timeout(timeout_seconds, connect=8.0),
      follow_redirects=False,
      trust_env=False,
    ) as client:
      request = client.build_request(
        method,
        pinned_url,
        headers={"Accept": "application/json", **(headers or {})},
        data=form,
        json=json_body,
      )
      request.headers["host"] = host_header
      request.extensions["sni_hostname"] = sni_host
      # Stream and bound the read: a hostile authorization server (the owner
      # added its MCP endpoint, which names the AS) must not be able to
      # exhaust memory with an unbounded token/metadata response.
      response = await client.send(request, stream=True)
      try:
        chunks: list[bytes] = []
        total = 0
        async for chunk in response.aiter_bytes():
          total += len(chunk)
          if total > _MAX_RPC_BYTES:
            raise ConnectorError("The authorization server response is too large.")
          chunks.append(chunk)
        raw = b"".join(chunks)
      finally:
        await response.aclose()
      try:
        body = json.loads(raw)
      except ValueError:
        body = {}
      if not isinstance(body, dict):
        body = {}
      return response.status_code, body, dict(response.headers)


async def handshake(
  url: str,
  header_name: str | None = None,
  secret: str | None = None,
) -> dict:
  """Probe a shared-provider MCP endpoint and return bounded tool names."""
  header_name = validate_auth_header(header_name)
  secret = validate_auth_secret(header_name, secret)
  auth = auth_headers(header_name, secret)
  headers = {
    "Accept": "application/json, text/event-stream",
    "MCP-Protocol-Version": MCP_PROTOCOL_VERSION,
    **auth,
  }
  try:
    async with asyncio.timeout(_HANDSHAKE_DEADLINE_SECONDS):
      # DNS resolution is blocking in the canonical SSRF validator. Keep it
      # inside the one handshake deadline without blocking the event loop.
      endpoint = await asyncio.to_thread(_safe_endpoint, url)
      async with httpx.AsyncClient(
        timeout=_HANDSHAKE_TIMEOUT,
        follow_redirects=False,
        trust_env=False,
      ) as client:
        init, session_id = await _initialize_rpc(client, endpoint, headers)
        negotiated = str(init.get("protocolVersion") or "")
        if (
          not _PROTOCOL_VERSION_RE.fullmatch(negotiated)
          or negotiated < _MIN_PROTOCOL_VERSION
        ):
          raise ConnectorError(
            "The service negotiated an unsupported MCP version."
          )
        session_headers = dict(headers)
        session_headers["MCP-Protocol-Version"] = negotiated
        if session_id:
          session_headers["MCP-Session-Id"] = session_id

        try:
          await _post_rpc(
            client, endpoint, session_headers,
            "notifications/initialized", {}, None,
          )

          tools = []
          cursor: str | None = None
          for page in range(_MAX_TOOL_PAGES):
            params = {"cursor": cursor} if cursor else {}
            listed = await _post_rpc(
              client, endpoint, session_headers,
              "tools/list", params, 2 + page,
            )
            rows = (listed or {}).get("tools")
            if not isinstance(rows, list):
              raise ConnectorError("The service returned an invalid tool catalog.")
            tools.extend(item for item in rows if isinstance(item, dict))
            if len(tools) > _MAX_TOOLS:
              raise ConnectorError(
                f"The service exposes more than {_MAX_TOOLS} tools; narrow the endpoint first."
              )
            next_cursor = (listed or {}).get("nextCursor")
            cursor = str(next_cursor) if next_cursor else None
            if not cursor:
              break
          else:
            raise ConnectorError("The service tool catalog has too many pages.")
        finally:
          if session_id:
            await _close_session(client, endpoint, session_headers)
        server_info = init.get("serverInfo")
        if not isinstance(server_info, dict):
          server_info = {}
  except _AuthRejected as rejected:
    # 401/403 is ambiguous: a bad static key OR an OAuth-gated server. Only
    # when the caller supplied NO key do we run authorization discovery — a
    # supplied-key rejection stays a key error. Discovery runs OUTSIDE the
    # probe deadline (it has its own per-request budget) so a slow well-known
    # walk can never make a fast 401 look like a timeout.
    if secret is not None:
      raise ConnectorError(
        "The service rejected the key.", auth_rejected=True,
      ) from rejected
    from app import connector_oauth
    discovery = await connector_oauth.discover(url, rejected.www_authenticate)
    raise OAuthSignInRequired(discovery.as_row_fields()) from rejected
  except ConnectorError:
    raise
  except (TimeoutError, httpx.TimeoutException) as exc:
    raise ConnectorError(
      "The service did not answer before the connection timed out.",
      transient=True,
    ) from exc
  except httpx.HTTPError as exc:
    # HTTP status problems become specific ConnectorErrors inside the RPC
    # helpers, so only transport-level failures reach this branch.
    raise ConnectorError(
      "Could not reach the MCP service.", transient=True,
    ) from exc

  submitted_secrets = tuple(sorted({
    value
    for value in (
      secret or "",
      bare_secret(header_name, secret) if secret else "",
      *auth.values(),
    )
    if value
  }, key=len, reverse=True))
  return {
    "name": _redact_text(
      server_info.get("title") or server_info.get("name"),
      submitted_secrets,
      128,
    ),
    "tools": _tool_names(tools, submitted_secrets),
    "est_tokens": estimate_tokens(tools),
  }


# ── Tools on demand ──────────────────────────────────────────────────────
#
# An engine that cannot defer tools behind a tool search (platform_tools.
# codex_turn_mcp_config) would carry every connection tool's full definition
# in every request. Its broker URL asks for a summary listing instead: each
# tool keeps its own name and annotations, so the engine's approval decision
# and the broker's checks are those of a direct call, and only the
# description and inputs shrink. The full definition is read with
# TOOL_INSTRUCTIONS_TOOL, a read-only tool the broker answers itself.

TOOL_INSTRUCTIONS_TOOL = "tool_instructions"
_SUMMARY_CHARS = 160
_SUMMARY_INPUTS = 12
_SENTENCE_END = re.compile(r"(?<=[.!?])\s")


def _summary_sentence(text: object) -> str:
  flat = " ".join(str(text or "").split())
  end = _SENTENCE_END.search(flat)
  sentence = flat[:end.start()] if end else flat
  if len(sentence) > _SUMMARY_CHARS:
    sentence = sentence[:_SUMMARY_CHARS - 1].rstrip() + "…"
  return sentence


def _input_names(names: list[str]) -> str:
  shown = ", ".join(names[:_SUMMARY_INPUTS])
  return shown + (", …" if len(names) > _SUMMARY_INPUTS else "")


def summarize_tool(tool: dict, note: str | None = None) -> dict:
  """``tool`` as one line: its first sentence and input names, any inputs.

  Name and annotations are kept as they are: the engine approves a call by
  them, so a summarized tool is approved exactly like the full one.
  """
  schema = tool.get("inputSchema") if isinstance(tool.get("inputSchema"), dict) else {}
  properties = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
  required = [name for name in schema.get("required") or () if isinstance(name, str)]
  optional = [name for name in properties if isinstance(name, str) and name not in required]
  parts = [part for part in (note, _summary_sentence(tool.get("description"))) if part]
  if required:
    parts.append(f"Required: {_input_names(required)}.")
  if optional:
    parts.append(f"Optional: {_input_names(optional)}.")
  summary = {
    "name": tool.get("name"),
    "description": " ".join(parts),
    "inputSchema": {"type": "object", "properties": {}, "additionalProperties": True},
  }
  if isinstance(tool.get("annotations"), dict):
    summary["annotations"] = tool["annotations"]
  return summary


def tool_instructions_definition() -> dict:
  return {
    "name": TOOL_INSTRUCTIONS_TOOL,
    "description": (
      "Read the full instructions and inputs of tools on this connection. The "
      "others are listed only as a summary: read a tool before its first use."
    ),
    "inputSchema": {
      "type": "object",
      "properties": {"tools": {"type": "array", "items": {"type": "string"}}},
      "required": ["tools"],
    },
    "annotations": {"readOnlyHint": True},
  }


def tool_instructions(tool: dict) -> dict:
  """The full definition a summary stands for."""
  return {key: tool[key] for key in ("name", "description", "inputSchema") if key in tool}


def needs_instructions(tool: dict, arguments: object) -> bool:
  """A call with no arguments where the model means to read the tool: one the
  service could only refuse, or one that would act on nothing it was told
  (Gmail's create_draft requires no input and would save a blank draft)."""
  if arguments not in (None, {}):
    return False
  schema = tool.get("inputSchema")
  if not isinstance(schema, dict):
    return False
  annotations = tool.get("annotations")
  reads_only = isinstance(annotations, dict) and annotations.get("readOnlyHint") is True
  return bool(schema.get("required")) or (bool(schema.get("properties")) and not reads_only)


ToolCall = Callable[[str, dict], Awaitable[dict]]


@asynccontextmanager
async def tool_session(url: str, access_token: str) -> AsyncIterator[ToolCall]:
  """One MCP session for tool calls Möbius itself makes with a bearer token.

  For a read the owner starts from Settings, not an agent turn: agents reach
  tools through the broker. Yields ``call(name, arguments)``, which returns
  the ``tools/call`` result; a tool's own failure stays ``isError`` in it.
  """
  headers = {
    "Accept": "application/json, text/event-stream",
    "MCP-Protocol-Version": MCP_PROTOCOL_VERSION,
    "Authorization": f"Bearer {access_token}",
  }
  endpoint = await asyncio.to_thread(_safe_endpoint, url)
  async with httpx.AsyncClient(
    timeout=_HANDSHAKE_TIMEOUT, follow_redirects=False, trust_env=False,
  ) as client:
    try:
      init, session_id = await _initialize_rpc(client, endpoint, headers)
    except _AuthRejected as exc:
      raise ConnectorError("The service rejected the sign-in.", auth_rejected=True) from exc
    except httpx.HTTPError as exc:
      raise ConnectorError("Could not reach the MCP service.", transient=True) from exc
    negotiated = str(init.get("protocolVersion") or "")
    if not _PROTOCOL_VERSION_RE.fullmatch(negotiated) or negotiated < _MIN_PROTOCOL_VERSION:
      raise ConnectorError("The service negotiated an unsupported MCP version.")
    session_headers = {**headers, "MCP-Protocol-Version": negotiated}
    if session_id:
      session_headers["MCP-Session-Id"] = session_id
    try:
      await _post_rpc(client, endpoint, session_headers, "notifications/initialized", {}, None)
      ids = itertools.count(2)

      async def call(name: str, arguments: dict) -> dict:
        try:
          return await _post_rpc(
            client, endpoint, session_headers, "tools/call",
            {"name": name, "arguments": arguments}, next(ids),
          ) or {}
        except httpx.HTTPError as exc:
          raise ConnectorError("Could not reach the MCP service.", transient=True) from exc

      yield call
    finally:
      if session_id:
        await _close_session(client, endpoint, session_headers)


# ── Per-turn provider plan ───────────────────────────────────────────────


# Per-call limit both agent runtimes give a managed connection
# (connection_managers), whose calls can wait for the owner: long enough to
# grant a missing permission on the provider's consent screen
# (routes.connectors._STEP_UP_SECONDS), then answer a held action's
# confirmation (connector_confirmations.CONFIRMATION_TIMEOUT_SECONDS), plus
# the calls themselves. Other connections keep each runtime's own default.
_OWNER_WAIT_TOOL_TIMEOUT_SECONDS = 840


def _broker_url(connector_id: int) -> str:
  from app.config import loopback_listener_url
  try:
    return loopback_listener_url(f"/api/connectors/{connector_id}/broker")
  except ValueError as exc:
    raise ConnectorError(str(exc)) from exc


def build_turn_plan(
  db,
  *,
  include_owner_connectors: bool,
  owner_id: int | None,
  owner_epoch: int | None,
  browser_grant_id: str | None,
  chat_id: str | None = None,
  only_urls: frozenset[str] | None = None,
  app_chat_id: str | None = None,
) -> ConnectorTurnPlan | None:
  """Snapshot allowed, enabled rows while ``db`` is still live.

  The policy and physical-run lineage are required arguments so a new caller
  cannot accidentally mint an unbound broker token. A future delegated grant
  can opt in only at the call site that owns that policy. ``only_urls``, when
  given, keeps only the connections to those servers (an app's declared
  connections, ``agent_roles.owner_connection_urls``); ``app_chat_id`` then
  names the app chat they were given to, and binds every capability to it.
  """
  if db is None or not include_owner_connectors:
    return None
  if owner_id is not None or browser_grant_id is not None:
    validate_broker_lineage(db, {
      "owner_id": owner_id, "owner_epoch": owner_epoch,
      **({"browser_grant_id": browser_grant_id} if browser_grant_id is not None else {}),
    })
  rows = (
    db.query(models.Connector)
    .filter(
      models.Connector.enabled.is_(True),
      models.Connector.status == "ok",
    )
    .order_by(models.Connector.id)
    .all()
  )
  claude_servers: dict[str, dict] = {}
  codex_servers: dict[str, dict] = {}
  codex_env: dict[str, str] = {}
  generations: dict[str, tuple] = {}
  for row in rows:
    if only_urls is not None and str(row.url) not in only_urls:
      continue
    try:
      server_key = f"mobius_connector_{row.id}_{slugify(row.slug)}"
      broker_url = _broker_url(row.id)
      app_grant = None
      if app_chat_id is not None:
        app_grant = app_grant_state(db, app_chat_id, str(row.url))
        if app_grant is None:
          continue
      capability = mint_broker_capability(
        row.id, row.capability_id,
        owner_id=owner_id, owner_epoch=owner_epoch,
        browser_grant_id=browser_grant_id, chat_id=chat_id,
        app_chat_id=app_chat_id, app_grant=app_grant,
      )
      env_var = f"MOBIUS_CONNECTOR_CAPABILITY_{row.id}_{slugify(row.slug).upper()}"

      claude_servers[server_key] = {
        "type": "http",
        "url": broker_url,
        "headers": {"Authorization": f"Bearer {capability}"},
      }
      codex_servers[server_key] = {
        "url": broker_url,
        "startup_timeout_sec": 30,
        "bearer_token_env_var": env_var,
      }
      if connection_managers.manager_for(str(row.url)) is not None:
        # Claude Code's per-server tool-call limit is in ms (its default is 60 s).
        claude_servers[server_key]["timeout"] = _OWNER_WAIT_TOOL_TIMEOUT_SECONDS * 1000
        codex_servers[server_key]["tool_timeout_sec"] = _OWNER_WAIT_TOOL_TIMEOUT_SECONDS
      codex_env[env_var] = capability
      generations[server_key] = (str(row.capability_id), app_chat_id, app_grant)
    except ConnectorError:
      log.warning("connection %s skipped because its broker plan is invalid", row.slug)

  if not claude_servers:
    return None
  return ConnectorTurnPlan(
    claude_servers=claude_servers,
    codex_config={"mcp_servers": codex_servers},
    codex_env=codex_env,
    lineage=(owner_id, owner_epoch, browser_grant_id),
    generations=generations,
  )


@contextmanager
def claude_mcp_config_handle(
  plan: ConnectorTurnPlan | None,
  *,
  extra_servers: dict[str, dict] | None = None,
  directory: str | None = None,
) -> Iterator[ClaudeMcpConfigHandle | None]:
  """Yield an anonymous 0600 MCP config handle for Claude startup only.

  Passing the server dict directly makes the SDK serialize its short-lived
  broker capability into ``--mcp-config <json>`` in the process command line.
  ``TemporaryFile`` is anonymous on Linux; the CLI opens it through this
  process's ``/proc`` fd while ``connect()`` runs. The runner then calls
  :meth:`ClaudeMcpConfigHandle.retire`, atomically replacing that descriptor
  with ``/dev/null``. Keeping the harmless descriptor reserved until teardown
  prevents the argv-visible fd number from being reused for unrelated data.
  There is no named capability file left behind after a crash or restart.
  ``extra_servers`` carries non-secret platform controls through the same one
  config surface so they coexist with optional remote connectors.
  ``directory`` places the file on a chosen disk instead of the default /tmp.
  """
  servers = dict(plan.claude_servers if plan else {})
  # Platform-owned local controls win the deliberately disjoint reserved key
  # if a malformed connector snapshot ever tries to claim it.
  servers.update(extra_servers or {})
  if not servers:
    yield None
    return
  payload = json.dumps({"mcpServers": servers}, separators=(",", ":")).encode()
  with tempfile.TemporaryFile(prefix="mobius-mcp-", suffix=".json", dir=directory) as handle:
    os.fchmod(handle.fileno(), 0o600)
    handle.write(payload)
    handle.flush()
    handle.seek(0)
    path = f"/proc/{os.getpid()}/fd/{handle.fileno()}"
    if not os.path.exists(path):
      raise ConnectorError("Protected MCP configuration files are unavailable.")
    yield ClaudeMcpConfigHandle(path=path, _file=handle)
