"""Narrow deployment-to-account-service bridge for the Identity system app.

The mini-app receives only its ordinary scoped bearer. This route owns the
managed instance credential and forwards a deliberately small profile contract
to the configured account service, which remains authoritative for globally
unique handles, avatar storage, and the cross-deployment inventory.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import math
import re
import secrets
from datetime import timedelta
from typing import Literal
from urllib.parse import quote, urlencode, urlparse

import httpx
from cryptography.fernet import Fernet, InvalidToken
from fastapi import APIRouter, Depends, File, HTTPException, Request, Response, UploadFile
from pydantic import BaseModel
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from starlette.concurrency import run_in_threadpool

from app import models
from app.config import get_settings
from app.database import get_db
from app.local_metrics import collect_local_metrics
from app.deps import (
  Principal,
  get_credits_reader,
  get_current_owner,
  get_handle_directory_reader,
  get_identity_reader,
  get_owner_or_app_with_identity_manage,
  get_owner_or_app_with_railway_manage,
  get_principal,
  require_nondelegated_owner_or_app_control,
  reject_cross_site,
)
from app.provider_usage import bought_credits_unusable, provider_allowance_changed
from app.providers import mobius_account_changed
from app.runtime_identity import (
  broker_async_client,
  broker_request as runtime_identity_broker_request,
)
from app.timeutil import now_naive_utc

log = logging.getLogger(__name__)

router = APIRouter(
  prefix="/api/identity",
  tags=["identity"],
  dependencies=[Depends(reject_cross_site)],
)

_REMOTE_PATH = "/api/instance/v1/identity"
_ACCOUNT_PATH = "/api/account/v1/identity"
_LINK_SCOPES = {
  "deployments:delete",
  "deployments:read",
  "identity:read",
  "identity:write",
  "railway:read",
  "railway:write",
}
_LINK_SCOPE = " ".join(sorted(_LINK_SCOPES))
_LINK_TTL = timedelta(minutes=10)
_AVATAR_MAX_BYTES = 5 * 1024 * 1024
_AVATAR_TYPES = {"image/jpeg", "image/png", "image/webp"}
# Any handle mobius.you may hold: exactly one of the two rules it has issued
# handles under, never a mix of their characters. Older handles are 3–30
# letters, numbers or underscores; current ones follow _NEW_HANDLE_RE.
_HANDLE_RE = re.compile(
  r"^(?:[a-z0-9_]{3,30}|[a-z0-9](?:[a-z0-9-]{1,28}[a-z0-9]))$"
)
# What mobius.you accepts for a new handle: 3–30 letters or numbers, with
# hyphens only between them.
_NEW_HANDLE_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{1,28}[a-z0-9])$")
# Account-service client errors the owner can act on. Any other non-success
# status is an integration failure and surfaces as a 502.
_REMOTE_CLIENT_ERRORS = {
  409: "That handle is already taken.",
  413: "Profile pictures must be 5 MB or smaller.",
  415: "Choose a JPEG, PNG, or WebP image.",
  422: "The Möbius account service rejected that request.",
}


class ProfilePatch(BaseModel):
  handle: str


class LinkStart(BaseModel):
  provider: str


class LinkComplete(BaseModel):
  code: str
  state: str
  attempt: str


class RailwayName(BaseModel):
  name: str


class RailwayUpdates(BaseModel):
  update_policy: Literal["automatic", "manual"]


class RailwayConnectStart(BaseModel):
  replace: bool = False


def _link_fernet() -> Fernet:
  material = f"mobius-identity-link-v1:{get_settings().secret_key}".encode()
  key = base64.urlsafe_b64encode(hashlib.sha256(material).digest())
  return Fernet(key)


def _seal(value: str) -> str:
  return _link_fernet().encrypt(value.encode()).decode()


def _open(value: str) -> str:
  try:
    return _link_fernet().decrypt(value.encode()).decode()
  except (InvalidToken, ValueError) as exc:
    raise HTTPException(409, "Sign in again to reconnect your account.") from exc


def _digest(value: str) -> str:
  return hashlib.sha256(value.encode()).hexdigest()


def _local_payload(
  *, account_mode: str = "signed_out", account_unavailable: bool = False,
) -> dict:
  settings = get_settings()
  current = {
    "id": settings.mobius_sso_instance_id or "local",
    "name": "This Möbius",
    "status": "Active",
    "current": True,
    "url": settings.frontend_origin.rstrip("/"),
  }
  return {
    "account_mode": account_mode,
    "account_unavailable": account_unavailable,
    "instance_id": settings.mobius_sso_instance_id or None,
    # A local owner is not a mobius.you identity. A null profile makes the
    # signed-out privacy boundary explicit instead of encoding it as null
    # fields that clients must infer.
    "profile": None,
    "deployments": [current],
  }


def _account_origin() -> str:
  settings = get_settings()
  return (
    settings.mobius_sso_issuer
    if settings.mobius_sso_enabled
    else settings.mobius_account_origin
  )


def _identity_contract(payload: object) -> dict:
  if not isinstance(payload, dict):
    raise HTTPException(502, "The Möbius account service returned an invalid response.")
  if not isinstance(payload.get("profile"), dict):
    raise HTTPException(502, "The Möbius account service returned an invalid profile.")
  deployments = payload.get("deployments")
  if not isinstance(deployments, list) or not all(
    isinstance(item, dict) for item in deployments
  ):
    raise HTTPException(502, "The Möbius account service returned an invalid deployment list.")
  return payload


def _railway_contract(payload: object) -> dict:
  if not isinstance(payload, dict) or set(payload) != {"connection", "instances"}:
    raise HTTPException(502, "The Möbius account service returned invalid Railway state.")
  connection = payload.get("connection")
  instances = payload.get("instances")
  if connection is not None and not isinstance(connection, dict):
    raise HTTPException(502, "The Möbius account service returned an invalid Railway connection.")
  if (
    not isinstance(instances, list)
    or len(instances) > 100
    or not all(isinstance(item, dict) for item in instances)
  ):
    raise HTTPException(502, "The Möbius account service returned invalid Railway deployments.")
  return payload


def _agent_contract(payload: object) -> dict:
  """Validate the provider-neutral model access contract.

  The account service may add model capabilities over time, but the identity
  app only receives stable aliases, public prices, balance, trial, and the
  non-interactive retention notice. Raw routing fields are deliberately
  outside this interface.
  """
  if not isinstance(payload, dict):
    raise HTTPException(502, "The Möbius account service returned invalid model access.")
  if set(payload) != {"models", "balance", "trial", "retention"}:
    raise HTTPException(502, "The Möbius account service returned invalid model access.")
  models_list = payload.get("models")
  if (
    not isinstance(models_list, list)
    or len(models_list) > 50
    or not all(isinstance(item, dict) for item in models_list)
    or not isinstance(payload.get("balance"), dict)
    or not isinstance(payload.get("trial"), dict)
    or not isinstance(payload.get("retention"), dict)
  ):
    raise HTTPException(502, "The Möbius account service returned invalid model access.")
  projected_models = []
  for item in models_list:
    pricing = item.get("pricing")
    context_window = item.get("context_window")
    if (
      not set(item).issubset({"id", "name", "pricing", "context_window"})
      or not isinstance(item.get("id"), str)
      or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,79}", item["id"])
      or not isinstance(item.get("name"), str)
      or not 1 <= len(item["name"]) <= 80
      or not isinstance(pricing, dict)
      or set(pricing) != {"input", "cached_input", "output"}
      or not all(
        not isinstance(pricing.get(kind), bool)
        and isinstance(pricing.get(kind), (int, float))
        and pricing[kind] >= 0
        and (
          isinstance(pricing[kind], int)
          and pricing[kind] <= 9_007_199_254_740_991
          or isinstance(pricing[kind], float)
          and math.isfinite(pricing[kind])
        )
        for kind in ("input", "cached_input", "output")
      )
      or (context_window is not None and (
        isinstance(context_window, bool)
        or not isinstance(context_window, int)
        or context_window < 1
        or context_window > 9_007_199_254_740_991
      ))
    ):
      raise HTTPException(502, "The Möbius account service returned invalid model prices.")
    projected = {
      "id": item["id"],
      "name": item["name"],
      "pricing": {kind: pricing[kind] for kind in ("input", "cached_input", "output")},
    }
    if context_window is not None:
      projected["context_window"] = context_window
    projected_models.append(projected)
  if len({item["id"] for item in projected_models}) != len(projected_models):
    raise HTTPException(502, "The Möbius account service returned duplicate model aliases.")
  balance = payload["balance"]
  trial = payload["trial"]
  retention = payload["retention"]
  available_units = balance.get("available_units")
  available_usd = balance.get("available_usd")
  if (
    not set(balance).issubset({"available_units", "available_usd"})
    or isinstance(available_units, bool)
    or not isinstance(available_units, int)
    or not 0 <= available_units <= 9_007_199_254_740_991
    or (available_usd is not None and (
      not isinstance(available_usd, str)
      or re.fullmatch(r"\d+(?:\.\d{1,6})?", available_usd) is None
    ))
    or set(trial) != {"state"}
    or trial.get("state") not in {"ready", "active", "expired", "ineligible"}
    or set(retention) != {"policy", "notice"}
    or retention.get("policy") != "local-testing-v1"
    or not isinstance(retention.get("notice"), str)
    or not 20 <= len(retention["notice"]) <= 500
  ):
    raise HTTPException(502, "The Möbius account service returned invalid model access.")
  projected_balance = {"available_units": available_units}
  if available_usd is not None:
    projected_balance["available_usd"] = available_usd
  return {
    "models": projected_models,
    "balance": projected_balance,
    "trial": {"state": trial["state"]},
    "retention": {
      "policy": retention["policy"],
      "notice": retention["notice"],
    },
  }


def _agent_credits(payload: object) -> dict | None:
  """The one credit balance the model gateway reports.

  None when the gateway does not count in credits: an older one, or one whose
  models credits do not pay for. A balance that could not be read is
  ``{"unreadable": True}`` instead, so no screen takes it for an empty one.
  Amounts are micro-credits: ``model_only_micro`` pays for models only (the
  trial), ``bought_micro`` is what the credits service keeps (None while that
  service cannot be read), and ``bought_unusable`` says that none of those can
  pay for models now. ``on_hold`` says that a disputed or refunded payment stops
  them, also when it left none to count.
  """
  unreadable = {"unreadable": True}
  if not isinstance(payload, dict):
    return unreadable
  source = payload.get("credits")
  if source is None:
    return None
  if not isinstance(source, dict):
    return unreadable

  def amount(name: str) -> int | None:
    value = source.get(name)
    if isinstance(value, bool) or not isinstance(value, int):
      return None
    return value if 0 <= value <= 9_007_199_254_740_991 else None

  try:
    usd_per_credit = float(source.get("usd_per_credit"))
  except (TypeError, ValueError):
    return unreadable
  model_only, owed = amount("model_only_micro"), amount("owed_micro")
  if (
    not math.isfinite(usd_per_credit) or usd_per_credit <= 0
    or model_only is None or owed is None
  ):
    return unreadable
  expires_at = source.get("model_only_expires_at")
  return {
    "usd_per_credit": usd_per_credit,
    "model_only_micro": model_only,
    "model_only_expires_at": expires_at if isinstance(expires_at, str) else None,
    "bought_micro": amount("bought_micro"),
    "owed_micro": owed,
    "bought_unusable": bought_credits_unusable(payload),
    "on_hold": bool(source.get("restriction")),
  }


def _may_see_credits(
  principal: Principal = Depends(get_principal), db: Session = Depends(get_db),
) -> bool:
  """Whether model access may include the credit balance: the credits routes'
  own rule, which ``identity_manage`` never implies."""
  try:
    get_credits_reader(principal, db)
  except HTTPException:
    return False
  return True


async def _with_agent_credits(remote: dict, may_see_credits: bool) -> dict:
  """Model access with the owner's credit balance, which only the gateway knows."""
  if not may_see_credits:
    return {"agent_access": "available", **remote, "credits": None}
  try:
    payload = await runtime_identity_broker_request("GET", "/v1/balance", timeout=5.0)
  except Exception as exc:  # the models and prices still show without it
    log.warning("Möbius credit balance unavailable: %s", exc)
    payload = None
  return {"agent_access": "available", **remote, "credits": _agent_credits(payload)}


def _remote_avatar_url(payload: dict | None) -> str | None:
  """Return one safe HTTPS avatar URL from the trusted account response.

  Mini-app CSP intentionally disallows arbitrary external images. The bridge
  fetches the account host's selected avatar server-side instead, so moving the
  account service does not require weakening every app frame's browser policy.
  """
  profile = payload.get("profile") if isinstance(payload, dict) else None
  value = profile.get("avatar_url") if isinstance(profile, dict) else None
  if not isinstance(value, str) or len(value) > 2048:
    return None
  try:
    parsed = urlparse(value)
    port = parsed.port
  except ValueError:
    return None
  if (
    parsed.scheme != "https"
    or not parsed.hostname
    or parsed.username is not None
    or parsed.password is not None
    or port not in (None, 443)
    or parsed.fragment
  ):
    return None
  origin = f"https://{parsed.hostname}"
  account_origins = {
    str(get_settings().mobius_account_origin).rstrip("/"),
    str(get_settings().mobius_sso_issuer).rstrip("/"),
  }
  google_avatar = parsed.hostname == "googleusercontent.com" or (
    parsed.hostname.endswith(".googleusercontent.com")
  )
  if origin not in account_origins and not google_avatar:
    return None
  return value


async def _avatar_bytes(url: str) -> tuple[bytes, str]:
  try:
    async with httpx.AsyncClient(timeout=15.0, follow_redirects=False) as client:
      async with client.stream(
        "GET", url, headers={"Accept": ", ".join(sorted(_AVATAR_TYPES))},
      ) as response:
        content_type = response.headers.get("content-type", "").split(";", 1)[0].lower()
        if response.status_code != 200 or content_type not in _AVATAR_TYPES:
          raise HTTPException(502, "The Möbius account avatar is unavailable.")
        chunks: list[bytes] = []
        size = 0
        async for chunk in response.aiter_bytes():
          size += len(chunk)
          if size > _AVATAR_MAX_BYTES:
            raise HTTPException(502, "The Möbius account avatar is too large.")
          chunks.append(chunk)
  except HTTPException:
    raise
  except httpx.HTTPError:
    raise HTTPException(502, "The Möbius account avatar could not be reached.")
  if not chunks:
    raise HTTPException(502, "The Möbius account avatar is empty.")
  return b"".join(chunks), content_type


def _remote_error_detail(response: httpx.Response, fallback: str) -> str:
  try:
    detail = response.json().get("detail")
  except (AttributeError, ValueError):
    return fallback
  if not isinstance(detail, str) or not detail.strip() or len(detail) > 500:
    return fallback
  return detail


def _raise_remote_request_error(response: httpx.Response) -> None:
  if response.status_code in (200, 201):
    return
  fallback = _REMOTE_CLIENT_ERRORS.get(response.status_code)
  if fallback is None:
    raise HTTPException(502, "The Möbius account service could not complete that request.")
  raise HTTPException(response.status_code, _remote_error_detail(response, fallback))


async def _managed_response(
  method: str, path: str, *, timeout: float = 15.0, **kwargs,
) -> httpx.Response:
  """Call one managed instance API without exposing its credential to the app."""
  if not get_settings().mobius_sso_enabled:
    raise HTTPException(409, "This Möbius uses a local account.")
  try:
    async with broker_async_client(timeout=timeout) as client:
      return await client.request(method, "/managed" + path, **kwargs)
  except (httpx.HTTPError, OSError):
    raise HTTPException(502, "The Möbius account service could not be reached.")


async def _managed_remote(method: str, suffix: str = "", **kwargs) -> dict:
  response = await _managed_response(method, _REMOTE_PATH + suffix, **kwargs)
  _raise_remote_request_error(response)
  try:
    payload = response.json()
  except ValueError:
    raise HTTPException(502, "The Möbius account service returned an invalid response.")
  return _identity_contract(payload)


def _linked_row(db: Session, owner_id: int) -> models.IdentityAccountLink | None:
  return db.query(models.IdentityAccountLink).filter(
    models.IdentityAccountLink.owner_id == owner_id,
  ).one_or_none()


async def _linked_remote(
  db: Session, owner_id: int, method: str, suffix: str = "", **kwargs,
) -> dict | None:
  link = _linked_row(db, owner_id)
  if link is None:
    return None
  try:
    token = _open(link.access_token_encrypted)
  except HTTPException:
    # A rotated SECRET_KEY or damaged ciphertext cannot be recovered and must
    # not strand the owner behind an unlink operation that also cannot decrypt.
    db.delete(link)
    db.commit()
    return None
  try:
    async with httpx.AsyncClient(timeout=15.0, follow_redirects=False) as client:
      response = await client.request(
        method,
        get_settings().mobius_account_origin + _ACCOUNT_PATH + suffix,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        **kwargs,
      )
  except httpx.HTTPError:
    raise HTTPException(502, "The Möbius account service could not be reached.")
  if response.status_code == 401:
    db.delete(link)
    db.commit()
    return None
  _raise_remote_request_error(response)
  try:
    payload = response.json()
  except ValueError:
    raise HTTPException(502, "The Möbius account service returned an invalid response.")
  return _identity_contract(payload)


_VAULT_RECOVERY_PATH = "/vault-recovery"
# How long this server waits for the broker on a vault-recovery call: longer
# than the broker's whole upstream wait (30 s each to connect, send and read),
# so this server never stops waiting while the broker still might hear back.
_VAULT_RECOVERY_TIMEOUT = 100.0


class VaultRecoveryUnavailable(Exception):
  """The owner's account cannot hold the vault's email reset share now.

  ``reason`` is ``managed_only`` (a self-hosted Möbius, linked to an
  account or not: email reset is offered only to deployments mobius.you
  manages, which hold their own instance credential) or ``unavailable``.
  """

  def __init__(self, reason: str) -> None:
    super().__init__(reason)
    self.reason = reason


async def vault_recovery_remote(method: str, suffix: str = "", *, json: dict | None = None) -> httpx.Response:
  """One call to mobius.you's vault-recovery API with the managed instance
  credential (through the identity broker). Returns the account service's
  answer as is, apart from what makes it unusable
  (``VaultRecoveryUnavailable``). Shares and codes travel in the body and
  are never logged here."""
  if not get_settings().mobius_sso_enabled:
    raise VaultRecoveryUnavailable("managed_only")
  kwargs = {"json": json} if json is not None else {}
  try:
    response = await _managed_response(
      method, _REMOTE_PATH + _VAULT_RECOVERY_PATH + suffix, timeout=_VAULT_RECOVERY_TIMEOUT, **kwargs,
    )
  except HTTPException:
    raise VaultRecoveryUnavailable("unavailable") from None
  # A wrong code is a 403: the caller reads that one.
  if response.status_code >= 500 or response.status_code in (401, 405):
    raise VaultRecoveryUnavailable("unavailable")
  return response


async def _agent_remote(
  db: Session, owner_id: int, method: str,
) -> dict | None:
  """Read or activate model access through the owner's account binding."""
  settings = get_settings()
  link = None
  if settings.mobius_sso_enabled:
    path = "/api/instance/v1/agent"
    if method == "POST":
      path += "/trial"
    response = await _managed_response(method, path)
  else:
    link = _linked_row(db, owner_id)
    if link is None:
      return None
    try:
      token = _open(link.access_token_encrypted)
    except HTTPException:
      db.delete(link)
      db.commit()
      return None
    url = settings.mobius_account_origin + "/api/account/v1/agent"
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    if method == "POST":
      url += "/trial"
    try:
      async with httpx.AsyncClient(timeout=15.0, follow_redirects=False) as client:
        response = await client.request(method, url, headers=headers)
    except httpx.HTTPError as exc:
      raise HTTPException(502, "The Möbius account service could not be reached.") from exc
  if response.status_code == 401 and link is not None:
    db.delete(link)
    db.commit()
    return None
  try:
    payload = response.json()
  except ValueError as exc:
    raise HTTPException(502, "The Möbius account service returned invalid model access.") from exc
  if response.status_code != 200:
    error = payload.get("error") if isinstance(payload, dict) else None
    code = error.get("code") if isinstance(error, dict) else None
    message = error.get("message") if isinstance(error, dict) else None
    if not isinstance(code, str) or not isinstance(message, str):
      code = "model_access_unavailable"
      message = "Möbius model access is temporarily unavailable."
    status = response.status_code if response.status_code in {403, 409, 422} else 502
    raise HTTPException(status, {"code": code, "message": message})
  return _agent_contract(payload)


async def resolve_handle_hosts(
  db: Session, owner_id: int, handle: str,
) -> list[str] | None:
  """Resolve one mobius.you handle for a linked instance.

  ``None`` means this deployment has no mobius.you credential and callers may
  fall back to another directory. An empty list is a valid account record with
  no routable deployment; a missing handle remains a 404.
  """
  normalized = str(handle or "").strip().lower().lstrip("@")
  if not _HANDLE_RE.fullmatch(normalized):
    raise HTTPException(400, "That handle is not valid.")

  settings = get_settings()
  link = None
  if settings.mobius_sso_enabled:
    response = await _managed_response(
      "GET", _REMOTE_PATH + "/handles/" + quote(normalized, safe="")
    )
  else:
    link = _linked_row(db, owner_id)
    if link is None:
      return None
    try:
      token = _open(link.access_token_encrypted)
    except HTTPException:
      db.delete(link)
      db.commit()
      return None
    url = (
      settings.mobius_account_origin
      + _ACCOUNT_PATH
      + "/handles/"
      + quote(normalized, safe="")
    )
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    try:
      async with httpx.AsyncClient(timeout=15.0, follow_redirects=False) as client:
        response = await client.get(url, headers=headers)
    except httpx.HTTPError as exc:
      raise HTTPException(502, "The Möbius account service could not be reached.") from exc
  if response.status_code == 401 and link is not None:
    db.delete(link)
    db.commit()
    return None
  if response.status_code == 404:
    try:
      detail = response.json().get("detail")
    except (ValueError, AttributeError):
      # The account host may not have rolled out the resolver route yet. Let
      # the calling app use its own discovery data during that external rollout;
      # the new route's explicit 404 below remains authoritative once present.
      return None
    if detail != "No one has claimed that mobius.you handle.":
      return None
    raise HTTPException(404, detail)
  if response.status_code != 200:
    detail = "The Möbius account service could not resolve that handle."
    try:
      detail = response.json().get("detail") or detail
    except (ValueError, AttributeError):
      pass
    status = response.status_code if response.status_code in (400, 409) else 502
    raise HTTPException(status, detail)
  try:
    payload = response.json()
  except ValueError as exc:
    raise HTTPException(502, "The Möbius account service returned an invalid response.") from exc
  hosts = payload.get("hosts") if isinstance(payload, dict) else None
  if (
    not isinstance(payload, dict)
    or payload.get("handle") != normalized
    or not isinstance(hosts, list)
    or len(hosts) > 100
    or not all(isinstance(host, str) and len(host) <= 253 for host in hosts)
  ):
    raise HTTPException(502, "The Möbius account service returned an invalid handle result.")
  return hosts


@router.get("/handles/{handle}")
async def read_handle_hosts(
  handle: str,
  owner: models.Owner = Depends(get_handle_directory_reader),
  db: Session = Depends(get_db),
):
  """Resolve an account handle for a reviewed app without exposing credentials."""
  normalized = str(handle or "").strip().lower().lstrip("@")
  hosts = await resolve_handle_hosts(db, owner.id, normalized)
  return {
    "handle": normalized,
    "linked": hosts is not None,
    "hosts": hosts or [],
  }


@router.get("/handles/{handle}/picture")
async def read_handle_picture(handle: str, owner: models.Owner = Depends(get_current_owner)):
  """The picture this person publishes (``people_pictures``), for the
  sidebar's shared chats."""
  from app.people_pictures import picture_response
  return await picture_response(owner.id, handle)


def _merge_local_deployment(payload: dict) -> dict:
  local = _local_payload()
  remote_deployments = payload.get("deployments")
  deployments = list(remote_deployments) if isinstance(remote_deployments, list) else []
  deployments = [item for item in deployments if isinstance(item, dict)]
  local_deployment = local["deployments"][0]
  local_url = local_deployment["url"].rstrip("/")
  deployments = [
    item for item in deployments
    if str(item.get("url") or "").rstrip("/") != local_url
  ]
  deployments.append(local_deployment)
  return {
    "account_mode": "linked",
    "account_unavailable": False,
    "instance_id": None,
    "profile": (
      payload.get("profile") if isinstance(payload.get("profile"), dict) else None
    ),
    "deployments": deployments,
  }


def _managed_payload(payload: dict, owner: models.Owner) -> dict:
  # The local SSO binding is authoritative for the user and instance. Copy the
  # remote profile before adding those fields so response objects are never
  # mutated in place and can be reused safely by tests/adapters.
  profile = dict(payload["profile"])
  profile["user_id"] = owner.sso_subject
  profile["email"] = owner.sso_email
  return {
    "account_mode": "managed",
    "account_unavailable": False,
    "instance_id": get_settings().mobius_sso_instance_id,
    "profile": profile,
    "deployments": list(payload["deployments"]),
  }


def _with_member_since(payload: dict, owner: models.Owner) -> dict:
  """Add the installation owner's stable, public membership date."""
  return {
    **payload,
    "member_since": (
      owner.created_at.date().isoformat()
      if owner.created_at is not None else None
    ),
  }


@router.get("")
async def read_identity(
  owner: models.Owner = Depends(get_identity_reader),
  db: Session = Depends(get_db),
):
  local = _local_payload()
  if not get_settings().mobius_sso_enabled:
    had_link = _linked_row(db, owner.id) is not None
    try:
      linked = await _linked_remote(db, owner.id, "GET")
    except HTTPException as exc:
      if exc.status_code == 502 and had_link:
        degraded = _local_payload(
          account_mode="linked", account_unavailable=True,
        )
        return _with_member_since(degraded, owner)
      raise
    if linked is None:
      return _with_member_since(local, owner)
    return _with_member_since(_merge_local_deployment(linked), owner)
  try:
    remote = await _managed_remote("GET")
  except HTTPException as exc:
    if exc.status_code != 502:
      raise
    degraded = _local_payload(
      account_mode="managed", account_unavailable=True,
    )
    degraded["profile"] = {
      "user_id": owner.sso_subject,
      "email": owner.sso_email,
      "display_name": None,
      "handle": None,
      "avatar_url": None,
    }
    return _with_member_since(degraded, owner)
  return _with_member_since(_managed_payload(remote, owner), owner)


async def owner_handle(db: Session, owner: models.Owner) -> str | None:
  """This owner's own mobius.you handle, or None when they have none."""
  payload = await read_identity(owner=owner, db=db)
  if payload.get("account_unavailable"):
    raise HTTPException(503, "Your Möbius account can’t be reached right now. Try again in a moment.")
  handle = (payload.get("profile") or {}).get("handle")
  return handle if isinstance(handle, str) and _HANDLE_RE.fullmatch(handle) else None


@router.get("/agent")
async def read_agent_access(
  owner: models.Owner = Depends(get_owner_or_app_with_identity_manage),
  may_see_credits: bool = Depends(_may_see_credits),
  db: Session = Depends(get_db),
):
  try:
    remote = await _agent_remote(db, owner.id, "GET")
  except HTTPException as exc:
    if exc.status_code == 502:
      return {
        "agent_access": "unavailable",
        "models": [],
        "balance": {},
        "trial": {},
        "retention": {},
      }
    raise
  if remote is None:
    return {
      "agent_access": "signed_out",
      "models": [],
      "balance": {},
      "trial": {},
      "retention": {},
    }
  return await _with_agent_credits(remote, may_see_credits)


@router.post(
  "/agent/trial",
  dependencies=[Depends(require_nondelegated_owner_or_app_control)],
)
async def activate_agent_trial(
  owner: models.Owner = Depends(get_owner_or_app_with_identity_manage),
  may_see_credits: bool = Depends(_may_see_credits),
  db: Session = Depends(get_db),
):
  try:
    remote = await _agent_remote(db, owner.id, "POST")
  finally:
    # Activation may have granted credit even when its response is lost.
    mobius_account_changed()
    provider_allowance_changed("mobius", get_settings().data_dir)
  if remote is None:
    raise HTTPException(409, "Sign in to activate Möbius model access.")
  return await _with_agent_credits(remote, may_see_credits)


@router.patch(
  "/profile",
  dependencies=[Depends(require_nondelegated_owner_or_app_control)],
)
async def update_profile(
  body: ProfilePatch,
  owner: models.Owner = Depends(get_owner_or_app_with_identity_manage),
  db: Session = Depends(get_db),
):
  handle = body.handle.strip().lower()
  if not _NEW_HANDLE_RE.fullmatch(handle):
    raise HTTPException(
      422, "Use 3–30 letters or numbers, with hyphens only between them.",
    )
  if get_settings().mobius_sso_enabled:
    remote = await _managed_remote("PATCH", "/profile", json={"handle": handle})
    return _with_member_since(_managed_payload(remote, owner), owner)
  remote = await _linked_remote(
    db, owner.id, "PATCH", "/profile", json={"handle": handle},
  )
  if remote is None:
    raise HTTPException(409, "Sign in to edit your Möbius profile.")
  return _with_member_since(_merge_local_deployment(remote), owner)


@router.post(
  "/avatar",
  dependencies=[Depends(require_nondelegated_owner_or_app_control)],
)
async def update_avatar(
  avatar: UploadFile = File(...),
  owner: models.Owner = Depends(get_owner_or_app_with_identity_manage),
  db: Session = Depends(get_db),
):
  content_type = (avatar.content_type or "").lower()
  if content_type not in _AVATAR_TYPES:
    raise HTTPException(415, _REMOTE_CLIENT_ERRORS[415])
  content = await avatar.read(_AVATAR_MAX_BYTES + 1)
  if not content or len(content) > _AVATAR_MAX_BYTES:
    raise HTTPException(413, _REMOTE_CLIENT_ERRORS[413])
  files = {"avatar": (avatar.filename or "avatar", content, content_type)}
  if get_settings().mobius_sso_enabled:
    remote = await _managed_remote("POST", "/avatar", files=files)
    return _with_member_since(_managed_payload(remote, owner), owner)
  remote = await _linked_remote(db, owner.id, "POST", "/avatar", files=files)
  if remote is None:
    raise HTTPException(409, "Sign in to edit your Möbius profile.")
  return _with_member_since(_merge_local_deployment(remote), owner)


@router.get("/avatar")
async def read_avatar(
  owner: models.Owner = Depends(get_owner_or_app_with_identity_manage),
  db: Session = Depends(get_db),
):
  if get_settings().mobius_sso_enabled:
    remote = await _managed_remote("GET")
  else:
    remote = await _linked_remote(db, owner.id, "GET")
  url = _remote_avatar_url(remote)
  if url is None:
    raise HTTPException(404, "This Möbius account has no profile picture.")
  content, content_type = await _avatar_bytes(url)
  return Response(
    content=content,
    media_type=content_type,
    headers={
      "Cache-Control": "private, max-age=300",
      "X-Content-Type-Options": "nosniff",
    },
  )


def _railway_inventory_query(
  *, include_region_options: bool, include_workspace_ids: bool,
) -> str:
  """The opt-in extensions an app asked for; older account services ignore them."""
  flags = [
    name for name, wanted in (
      ("region_options", include_region_options),
      ("workspace_ids", include_workspace_ids),
    ) if wanted
  ]
  return "?" + "&".join(f"{name}=1" for name in flags) if flags else ""


async def _managed_railway_remote(
  *, include_region_options: bool = False, include_workspace_ids: bool = False,
) -> dict:
  suffix = _railway_inventory_query(
    include_region_options=include_region_options,
    include_workspace_ids=include_workspace_ids,
  )
  response = await _managed_response("GET", "/api/instance/v1/railway" + suffix)
  if response.status_code != 200:
    raise HTTPException(502, "The Möbius account service could not read Railway state.")
  try:
    return _railway_contract(response.json())
  except ValueError:
    raise HTTPException(502, "The Möbius account service returned invalid Railway state.")


async def _linked_railway_remote(
  db: Session, owner_id: int, *, include_region_options: bool = False,
  include_workspace_ids: bool = False,
) -> tuple[str, dict | None]:
  link = _linked_row(db, owner_id)
  if link is None:
    return "signed_out", None
  if not _LINK_SCOPES.issubset(set(link.scopes_json or [])):
    return "reconnect", None
  try:
    token = _open(link.access_token_encrypted)
  except HTTPException:
    db.delete(link)
    db.commit()
    return "signed_out", None
  try:
    async with httpx.AsyncClient(timeout=15.0, follow_redirects=False) as client:
      suffix = _railway_inventory_query(
        include_region_options=include_region_options,
        include_workspace_ids=include_workspace_ids,
      )
      response = await client.get(
        get_settings().mobius_account_origin + "/api/account/v1/railway" + suffix,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
      )
  except httpx.HTTPError:
    return "unavailable", None
  if response.status_code == 401:
    db.delete(link)
    db.commit()
    return "signed_out", None
  if response.status_code == 403:
    return "reconnect", None
  if response.status_code != 200:
    return "unavailable", None
  try:
    return "available", _railway_contract(response.json())
  except ValueError:
    raise HTTPException(502, "The Möbius account service returned invalid Railway state.")


@router.get("/railway")
async def read_railway(
  request: Request,
  owner: models.Owner = Depends(get_owner_or_app_with_railway_manage),
  db: Session = Depends(get_db),
):
  include_region_options = request.query_params.get("region_options") == "1"
  include_workspace_ids = request.query_params.get("workspace_ids") == "1"
  # Settings validates the account origin; never use request or upstream URLs.
  navigation = (
    {"dashboard_url": _account_origin() + "/dashboard"}
    if request.query_params.get("dashboard") == "1" else {}
  )
  if get_settings().mobius_sso_enabled:
    try:
      payload = await _managed_railway_remote(
        include_region_options=include_region_options,
        include_workspace_ids=include_workspace_ids,
      )
    except HTTPException as exc:
      if exc.status_code == 502:
        return {
          "railway_access": "unavailable", "connection": None, "instances": [],
          **navigation,
        }
      raise
    return {"railway_access": "available", **payload, **navigation}
  access, payload = await _linked_railway_remote(
    db, owner.id, include_region_options=include_region_options,
    include_workspace_ids=include_workspace_ids,
  )
  return {
    "railway_access": access,
    "connection": payload.get("connection") if payload else None,
    "instances": payload.get("instances", []) if payload else [],
    **navigation,
  }


def _railway_instance_id(value: str) -> str:
  if not re.fullmatch(r"mob_[A-Za-z0-9_-]{3,80}", value):
    raise HTTPException(404, "That deployment was not found.")
  return value


async def _railway_proxy(
  db: Session,
  owner_id: int,
  method: str,
  suffix: str,
  *,
  json: dict | None = None,
) -> dict:
  """Proxy one Railway call to the account/instance host and return its JSON.

  Shared by every Railway mutation and connection-management route so the auth
  routing, scope gate, dropped-link recovery, and error mapping live in one
  place. Callers that expect a specific shape validate the returned dict.
  """
  settings = get_settings()
  if settings.mobius_sso_enabled:
    response = await _managed_response(
      method, "/api/instance/v1/railway" + suffix, timeout=30.0, json=json,
    )
  else:
    link = _linked_row(db, owner_id)
    if link is None:
      raise HTTPException(409, "Sign in to manage Railway deployments.")
    if not _LINK_SCOPES.issubset(set(link.scopes_json or [])):
      raise HTTPException(
        409, "Reconnect this Möbius to approve Railway deployment access."
      )
    try:
      token = _open(link.access_token_encrypted)
    except HTTPException:
      # A link whose token can no longer be decrypted (e.g. SECRET_KEY drift) is
      # unusable; drop it so write paths self-heal like the read/401 paths do.
      db.delete(link)
      db.commit()
      raise HTTPException(409, "Sign in again to manage Railway deployments.")
    url = settings.mobius_account_origin + "/api/account/v1/railway" + suffix
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    try:
      async with httpx.AsyncClient(timeout=30.0, follow_redirects=False) as client:
        response = await client.request(method, url, headers=headers, json=json)
    except httpx.HTTPError:
      raise HTTPException(502, "The Möbius account service could not be reached.")
  if response.status_code == 401 and not settings.mobius_sso_enabled:
    link = _linked_row(db, owner_id)
    if link is not None:
      db.delete(link)
      db.commit()
    raise HTTPException(409, "Sign in again to manage Railway deployments.")
  detail = "The Möbius account service could not complete that Railway action."
  try:
    payload = response.json()
    if isinstance(payload, dict) and isinstance(payload.get("detail"), str):
      detail = payload["detail"]
  except ValueError:
    payload = None
  if response.status_code not in (200, 202):
    status = response.status_code if response.status_code in {404, 409, 422} else 502
    raise HTTPException(status, detail)
  if not isinstance(payload, dict):
    raise HTTPException(502, "The Möbius account service returned invalid Railway state.")
  return payload


async def _railway_mutation(
  db: Session,
  owner_id: int,
  method: str,
  suffix: str,
  *,
  json: dict | None = None,
) -> dict:
  payload = await _railway_proxy(db, owner_id, method, suffix, json=json)
  instance = payload.get("instance")
  if not isinstance(instance, dict):
    raise HTTPException(502, "The Möbius account service returned invalid Railway state.")
  return {"instance": instance}


_RAILWAY_PLANS = {"trial", "free", "hobby", "pro", "enterprise", "unknown"}
_RAILWAY_PLAN_LIMIT_LISTS = ("cpu_choices", "memory_options_mb", "volume_options_mb")
_RAILWAY_PLAN_LIMIT_INTS = (
  "max_cpu", "default_cpu", "max_memory_mb", "default_memory_mb", "default_volume_mb",
)
_RAILWAY_WORKSPACE_PLAN_KEYS = ("id", "name", "plan", "deploy_blocked", "plan_limits")


def _is_positive_int(value: object) -> bool:
  return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _railway_plan_limits_projection(limits: object) -> dict | None:
  """The known plan-limit fields, or None when any is missing or malformed.

  A newer account service may add fields; they are dropped here rather than
  rejected, so an older platform keeps the per-workspace flow working.
  """
  keys = (*_RAILWAY_PLAN_LIMIT_LISTS, *_RAILWAY_PLAN_LIMIT_INTS, "included_usd")
  if not isinstance(limits, dict) or not set(keys) <= set(limits):
    return None
  included = limits["included_usd"]
  if not (
    all(
      isinstance(limits[key], list)
      and len(limits[key]) <= 50
      and all(_is_positive_int(item) for item in limits[key])
      for key in _RAILWAY_PLAN_LIMIT_LISTS
    )
    and all(_is_positive_int(limits[key]) for key in _RAILWAY_PLAN_LIMIT_INTS)
    and (
      included is None
      or (isinstance(included, (int, float)) and not isinstance(included, bool)
          and 0 <= included <= 100000)
    )
  ):
    return None
  return {key: limits[key] for key in keys}


def _railway_workspace_plan_projection(item: object) -> dict | None:
  if (
    not isinstance(item, dict)
    or not set(_RAILWAY_WORKSPACE_PLAN_KEYS) <= set(item)
    or not isinstance(item["id"], str) or not 0 < len(item["id"]) <= 128
    or not isinstance(item["name"], str) or not 0 < len(item["name"]) <= 128
    or not isinstance(item["plan"], str) or item["plan"] not in _RAILWAY_PLANS
    or not isinstance(item["deploy_blocked"], str) or len(item["deploy_blocked"]) > 1000
  ):
    return None
  limits = _railway_plan_limits_projection(item["plan_limits"])
  if limits is None:
    return None
  return {**{key: item[key] for key in _RAILWAY_WORKSPACE_PLAN_KEYS[:4]}, "plan_limits": limits}


def _railway_workspace_plans_contract(payload: object) -> dict:
  invalid = HTTPException(502, "The Möbius account service returned invalid workspace plans.")
  if not isinstance(payload, dict) or "workspaces" not in payload:
    raise invalid
  raw_workspaces = payload["workspaces"]
  if not isinstance(raw_workspaces, list) or len(raw_workspaces) > 100:
    raise invalid
  workspaces = [_railway_workspace_plan_projection(item) for item in raw_workspaces]
  if (
    any(item is None for item in workspaces)
    or len({item["id"] for item in workspaces}) != len(workspaces)
  ):
    raise invalid
  return {"workspaces": workspaces}


def _railway_metrics_contract(payload: object, *, include_cost: bool = False) -> dict:
  invalid = HTTPException(502, "The Möbius account service returned invalid Railway metrics.")
  keys = {"runtime", "cpu", "memory", "volume", "network"}
  if (
    not isinstance(payload, dict)
    or not keys.issubset(payload)
    or not set(payload).issubset(keys | ({"cost"} if include_cost else set()))
  ):
    raise invalid

  def _strings(source: object, keys: set[str], limit: int) -> None:
    if (
      not isinstance(source, dict)
      or set(source) != keys
      or any(not isinstance(source[key], str) or len(source[key]) > limit for key in keys)
    ):
      raise invalid

  _strings(
    payload["runtime"],
    {"status_label", "region_label", "latest_deployment_at", "data_status"},
    200,
  )
  _strings(payload["cpu"], {"label", "limit_label", "percent"}, 40)
  _strings(payload["memory"], {"label", "limit_label", "percent"}, 40)
  _strings(payload["volume"], {"used_label", "allocated_label", "percent"}, 40)
  _strings(payload["network"], {"rx_label", "tx_label", "percent"}, 40)
  projected = {key: value for key, value in payload.items() if key != "cost"}
  # Older account services omit cost. Absence is not a zero-dollar estimate.
  if include_cost and "cost" in payload:
    cost = payload["cost"]
    limits = {"heading": 200, "note": 360, "percent": 40}
    if not isinstance(cost, dict) or any(
      not isinstance(cost.get(key), str) or len(cost[key]) > limit
      for key, limit in limits.items()
    ):
      raise invalid
    projected["cost"] = {key: cost[key] for key in limits}
  return projected


def _railway_deletion_contract(payload: object) -> dict:
  invalid = HTTPException(502, "The Möbius account service returned invalid deletion state.")
  if not isinstance(payload, dict) or set(payload) != {
    "state", "message", "can_confirm_absent"
  }:
    raise invalid
  if (
    payload.get("state") not in {
      "present", "missing", "missing_unconfirmed", "authorization", "unknown"
    }
    or not isinstance(payload.get("message"), str)
    or not 1 <= len(payload["message"]) <= 360
    or not isinstance(payload.get("can_confirm_absent"), bool)
  ):
    raise invalid
  return payload


def _railway_recovery_status_contract(payload: object) -> dict:
  invalid = HTTPException(502, "The Möbius account service returned invalid Recovery state.")
  if not isinstance(payload, dict) or set(payload) - {"state", "message", "error", "open_url"}:
    raise invalid
  state = payload.get("state")
  message = payload.get("message")
  error = payload.get("error")
  if (
    not isinstance(state, str) or len(state) > 32
    or not isinstance(message, str) or len(message) > 200
    or not isinstance(error, str) or len(error) > 360
  ):
    raise invalid
  open_url = payload.get("open_url")
  if open_url is not None:
    # The app opens this in a popup, so pin it to the account origin's exact
    # recovery-open path — never let the account host redirect us elsewhere.
    if not isinstance(open_url, str) or len(open_url) > 2048:
      raise invalid
    parsed = urlparse(open_url)
    if (
      parsed.scheme != "https"
      or parsed.fragment
      or f"{parsed.scheme}://{parsed.netloc}" != _account_origin()
      or not parsed.path.endswith("/account/recovery/open")
    ):
      raise invalid
  return payload


async def _railway_connect_start(
  db: Session, owner_id: int, *, replace: bool = False
) -> dict:
  settings = get_settings()
  if settings.mobius_sso_enabled:
    response = await _managed_response(
      "POST", "/api/instance/v1/railway/connect/start", json={"replace": replace},
    )
  else:
    link = _linked_row(db, owner_id)
    if link is None or not _LINK_SCOPES.issubset(set(link.scopes_json or [])):
      raise HTTPException(
        409, "Reconnect this Möbius to approve Railway deployment access."
      )
    try:
      token = _open(link.access_token_encrypted)
    except HTTPException:
      db.delete(link)
      db.commit()
      raise HTTPException(409, "Sign in again to reconnect Railway.")
    url = settings.mobius_account_origin + "/api/account/v1/railway/connect/start"
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    try:
      async with httpx.AsyncClient(timeout=15.0, follow_redirects=False) as client:
        response = await client.post(url, headers=headers, json={"replace": replace})
    except httpx.HTTPError:
      raise HTTPException(502, "The Möbius account service could not be reached.")
  if response.status_code != 200:
    raise HTTPException(502, "The Möbius account service could not start Railway sign-in.")
  try:
    authorization_url = response.json().get("authorization_url")
    parsed = urlparse(authorization_url)
  except (AttributeError, TypeError, ValueError):
    raise HTTPException(502, "The Möbius account service returned an invalid Railway address.")
  if (
    parsed.scheme != "https"
    or parsed.fragment
    or f"{parsed.scheme}://{parsed.netloc}" != _account_origin()
    or not parsed.path.endswith("/railway/connect")
  ):
    raise HTTPException(502, "The Möbius account service returned an invalid Railway address.")
  return {"authorization_url": authorization_url}


ACCOUNT_CONFIRMED_CODE = "confirm_on_account"


def _confirm_on_account() -> None:
  """Refuse a deployment action that only the owner's account session may take.

  Creating, retrying, deleting, resizing, recovering and disconnecting can
  spend money, destroy a deployment's data, or open a root session, and they
  reach every deployment the owner has. Anything running inside Möbius — the
  chat agent, an app, or code with root that copies this instance's
  credential — can call these routes, so Möbius never performs them. The owner
  does them on the account website, behind their own sign-in. The response
  names that place so the identity app can send the owner there.
  """
  raise HTTPException(409, detail={
    "code": ACCOUNT_CONFIRMED_CODE,
    "message": (
      "Finish this on your mobius.you dashboard. For safety, Möbius can't "
      "create, delete, resize or recover deployments, or change the Railway "
      "connection, by itself."
    ),
    "confirm_url": _account_origin() + "/dashboard",
  })


@router.post(
  "/railway/deployments",
  status_code=202,
  dependencies=[Depends(require_nondelegated_owner_or_app_control)],
)
async def create_railway_deployment(
  owner: models.Owner = Depends(get_owner_or_app_with_railway_manage),
):
  _confirm_on_account()


@router.post(
  "/railway/connect/start",
  dependencies=[Depends(require_nondelegated_owner_or_app_control)],
)
async def start_railway_connection(
  body: RailwayConnectStart | None = None,
  owner: models.Owner = Depends(get_owner_or_app_with_railway_manage),
  db: Session = Depends(get_db),
):
  return await _railway_connect_start(
    db, owner.id, replace=bool(body and body.replace)
  )


@router.get("/railway/workspace-plans")
async def read_railway_workspace_plans(
  owner: models.Owner = Depends(get_owner_or_app_with_railway_manage),
  db: Session = Depends(get_db),
):
  return _railway_workspace_plans_contract(
    await _railway_proxy(db, owner.id, "GET", "/workspace-plans")
  )


@router.post(
  "/railway/plan/refresh",
  dependencies=[Depends(require_nondelegated_owner_or_app_control)],
)
async def refresh_railway_plan(
  owner: models.Owner = Depends(get_owner_or_app_with_railway_manage),
  db: Session = Depends(get_db),
):
  await _railway_proxy(db, owner.id, "POST", "/plan/refresh")
  return {"ok": True}


@router.post(
  "/railway/disconnect",
  dependencies=[Depends(require_nondelegated_owner_or_app_control)],
)
async def disconnect_railway(
  owner: models.Owner = Depends(get_owner_or_app_with_railway_manage),
):
  _confirm_on_account()


@router.get("/local/metrics")
async def read_local_metrics(
  owner: models.Owner = Depends(get_identity_reader),
):
  """Live CPU, memory, storage and network for this self-hosted container.

  The current "This Möbius" card has no Railway instance to proxy, so its
  meters read the local container directly, shaped like the managed metrics.
  """
  return _railway_metrics_contract(await run_in_threadpool(collect_local_metrics))


@router.get("/railway/deployments/{instance_id}/metrics")
async def read_railway_metrics(
  instance_id: str,
  request: Request,
  owner: models.Owner = Depends(get_owner_or_app_with_railway_manage),
  db: Session = Depends(get_db),
):
  include_cost = request.query_params.get("cost") == "1"
  suffix = f"/instances/{_railway_instance_id(instance_id)}/metrics"
  if include_cost:
    suffix += "?cost=1"
  return _railway_metrics_contract(
    await _railway_proxy(db, owner.id, "GET", suffix),
    include_cost=include_cost,
  )


@router.patch(
  "/railway/deployments/{instance_id}",
  dependencies=[Depends(require_nondelegated_owner_or_app_control)],
)
async def rename_railway_deployment(
  instance_id: str,
  body: RailwayName,
  owner: models.Owner = Depends(get_owner_or_app_with_railway_manage),
  db: Session = Depends(get_db),
):
  name = body.name.strip()
  if not 1 <= len(name) <= 80:
    raise HTTPException(422, "Choose a deployment name between 1 and 80 characters.")
  return await _railway_mutation(
    db,
    owner.id,
    "PATCH",
    f"/instances/{_railway_instance_id(instance_id)}",
    json={"name": name},
  )


@router.get("/railway/deployments/{instance_id}/deletion")
async def read_railway_deletion_state(
  instance_id: str,
  owner: models.Owner = Depends(get_owner_or_app_with_railway_manage),
  db: Session = Depends(get_db),
):
  return _railway_deletion_contract(
    await _railway_proxy(
      db, owner.id, "GET", f"/instances/{_railway_instance_id(instance_id)}/deletion"
    )
  )


@router.post(
  "/railway/deployments/{instance_id}/confirm-absent",
  dependencies=[Depends(require_nondelegated_owner_or_app_control)],
)
async def confirm_railway_deletion_absent(
  instance_id: str,
  owner: models.Owner = Depends(get_owner_or_app_with_railway_manage),
):
  _confirm_on_account()


@router.post(
  "/railway/deployments/{instance_id}/recovery", status_code=202,
  dependencies=[Depends(require_nondelegated_owner_or_app_control)],
)
async def open_railway_recovery(
  instance_id: str,
  owner: models.Owner = Depends(get_owner_or_app_with_railway_manage),
):
  _confirm_on_account()


@router.get("/railway/deployments/{instance_id}/recovery/status")
async def read_railway_recovery_status(
  instance_id: str,
  owner: models.Owner = Depends(get_owner_or_app_with_railway_manage),
  db: Session = Depends(get_db),
):
  return _railway_recovery_status_contract(
    await _railway_proxy(
      db, owner.id, "GET", f"/instances/{_railway_instance_id(instance_id)}/recovery/status"
    )
  )


@router.post(
  "/railway/deployments/{instance_id}/retry",
  status_code=202,
  dependencies=[Depends(require_nondelegated_owner_or_app_control)],
)
async def retry_railway_deployment(
  instance_id: str,
  owner: models.Owner = Depends(get_owner_or_app_with_railway_manage),
):
  _confirm_on_account()


@router.patch(
  "/railway/deployments/{instance_id}/compute",
  dependencies=[Depends(require_nondelegated_owner_or_app_control)],
)
async def update_railway_compute(
  instance_id: str,
  owner: models.Owner = Depends(get_owner_or_app_with_railway_manage),
):
  _confirm_on_account()


@router.patch(
  "/railway/deployments/{instance_id}/storage",
  dependencies=[Depends(require_nondelegated_owner_or_app_control)],
)
async def update_railway_storage(
  instance_id: str,
  owner: models.Owner = Depends(get_owner_or_app_with_railway_manage),
):
  _confirm_on_account()


@router.patch(
  "/railway/deployments/{instance_id}/updates",
  status_code=202,
  dependencies=[Depends(require_nondelegated_owner_or_app_control)],
)
async def update_railway_image_policy(
  instance_id: str,
  body: RailwayUpdates,
  owner: models.Owner = Depends(get_owner_or_app_with_railway_manage),
  db: Session = Depends(get_db),
):
  return await _railway_mutation(
    db,
    owner.id,
    "PATCH",
    f"/instances/{_railway_instance_id(instance_id)}/updates",
    json={"update_policy": body.update_policy},
  )


@router.delete(
  "/railway/deployments/{instance_id}",
  status_code=202,
  dependencies=[Depends(require_nondelegated_owner_or_app_control)],
)
async def delete_railway_deployment(
  instance_id: str,
  owner: models.Owner = Depends(get_owner_or_app_with_railway_manage),
):
  _confirm_on_account()


@router.post(
  "/link/start",
  dependencies=[Depends(require_nondelegated_owner_or_app_control)],
)
async def start_link(
  body: LinkStart,
  owner: models.Owner = Depends(get_owner_or_app_with_identity_manage),
  db: Session = Depends(get_db),
):
  if get_settings().mobius_sso_enabled:
    raise HTTPException(409, "This Möbius is already connected.")
  if _linked_row(db, owner.id) is not None:
    raise HTTPException(409, "Disconnect the current account before linking another.")
  client_origin = get_settings().mobius_account_client_origin
  if not client_origin:
    raise HTTPException(
      409,
      "Set MOBIUS_ACCOUNT_CLIENT_ORIGIN to this Möbius's public HTTPS origin.",
    )
  provider = body.provider.strip().lower()
  if provider not in {"google", "apple"}:
    raise HTTPException(422, "Choose Google or Apple.")
  attempt_id = secrets.token_urlsafe(24)
  state = secrets.token_urlsafe(32)
  verifier = secrets.token_urlsafe(64)
  challenge = base64.urlsafe_b64encode(
    hashlib.sha256(verifier.encode()).digest(),
  ).rstrip(b"=").decode()
  expires_at = now_naive_utc() + _LINK_TTL
  query = urlencode({
    "state": state,
    "code_challenge": challenge,
    "code_challenge_method": "S256",
    "provider": provider,
    "client_origin": client_origin,
  })
  authorization_url = f"{get_settings().mobius_account_origin}/connect/mobius?{query}"
  verifier_encrypted = _seal(verifier)
  created_at = now_naive_utc()
  statement = sqlite_insert(models.IdentityLinkAttempt).values(
    owner_id=owner.id,
    attempt_id=attempt_id,
    state_digest=_digest(state),
    verifier_encrypted=verifier_encrypted,
    expires_at=expires_at,
    created_at=created_at,
  ).on_conflict_do_update(
    index_elements=[models.IdentityLinkAttempt.owner_id],
    set_={
      "attempt_id": attempt_id,
      "state_digest": _digest(state),
      "verifier_encrypted": verifier_encrypted,
      "expires_at": expires_at,
      "created_at": created_at,
    },
  )
  db.execute(statement)
  db.commit()
  return {
    "authorization_url": authorization_url,
    "attempt": attempt_id,
    "state": state,
    "expires_at": expires_at.isoformat() + "Z",
  }


@router.post(
  "/link/complete",
  dependencies=[Depends(require_nondelegated_owner_or_app_control)],
)
async def complete_link(
  body: LinkComplete,
  owner: models.Owner = Depends(get_owner_or_app_with_identity_manage),
  db: Session = Depends(get_db),
):
  if get_settings().mobius_sso_enabled:
    raise HTTPException(409, "This Möbius is already connected.")
  attempt = db.query(models.IdentityLinkAttempt).filter(
    models.IdentityLinkAttempt.owner_id == owner.id,
    models.IdentityLinkAttempt.attempt_id == body.attempt,
  ).one_or_none()
  valid = bool(
    attempt
    and attempt.expires_at >= now_naive_utc()
    and hmac.compare_digest(attempt.state_digest, _digest(body.state))
  )
  if not valid:
    raise HTTPException(400, "That sign-in attempt expired. Please try again.")
  if _linked_row(db, owner.id) is not None:
    raise HTTPException(409, "Disconnect the current account before linking another.")
  try:
    verifier = _open(attempt.verifier_encrypted)
  except HTTPException:
    db.delete(attempt)
    db.commit()
    raise
  try:
    runtime_identity = await runtime_identity_broker_request("GET", "/identity")
  except (httpx.HTTPError, OSError, ValueError) as exc:
    raise HTTPException(
      502, "This Möbius could not prepare trial activation. Please try again."
    ) from exc
  runtime_linked = runtime_identity.get("linked") is True
  runtime_request = None
  if not runtime_linked:
    runtime_request = {
      "instance_id": runtime_identity.get("instance_id"),
      "public_key_jwk": runtime_identity.get("public_key_jwk"),
      "key_thumbprint": runtime_identity.get("key_thumbprint"),
    }
  try:
    async with httpx.AsyncClient(timeout=15.0, follow_redirects=False) as client:
      response = await client.post(
        get_settings().mobius_account_origin + "/api/account-links/token",
        json={
          "code": body.code,
          "code_verifier": verifier,
          **({"runtime_identity": runtime_request} if runtime_request else {}),
        },
        headers={"Accept": "application/json"},
      )
  except httpx.HTTPError:
    raise HTTPException(
      502, "The Möbius account service could not be reached. Try completion again."
    )
  if response.status_code != 200:
    if response.status_code == 400:
      db.delete(attempt)
      db.commit()
    raise HTTPException(400, "That sign-in could not be completed. Please try again.")
  try:
    grant = response.json()
  except ValueError:
    raise HTTPException(502, "The Möbius account service returned an invalid response.")
  token = grant.get("access_token") if isinstance(grant, dict) else None
  scope = grant.get("scope") if isinstance(grant, dict) else None
  identity = grant.get("identity") if isinstance(grant, dict) else None
  if (
    not isinstance(token, str)
    or len(token) < 32
    or scope != _LINK_SCOPE
  ):
    raise HTTPException(502, "The Möbius account service returned an invalid account grant.")
  identity = _identity_contract(identity)
  identity_subject = str((identity.get("profile") or {}).get("user_id") or "")
  if runtime_linked:
    if runtime_identity.get("subject") != identity_subject:
      raise HTTPException(
        409,
        "This Möbius is linked to a different mobius.you account. Disconnect it before signing in again.",
      )
  else:
    receipt = grant.get("enrollment_receipt") if isinstance(grant, dict) else None
    if not isinstance(receipt, str) or receipt.count(".") != 2:
      raise HTTPException(
        502, "The Möbius account service did not activate this trial. Please try again."
      )
    try:
      enrolled = await runtime_identity_broker_request(
        "POST", "/identity/enroll", {"receipt": receipt}, timeout=30.0,
      )
    except (httpx.HTTPError, OSError, ValueError) as exc:
      raise HTTPException(
        502, "Your account signed in, but trial activation could not finish. Please try again."
      ) from exc
    finally:
      # Even an uncertain enroll outcome may have linked the runtime.
      mobius_account_changed()
    if (
      enrolled.get("linked") is not True
      or enrolled.get("subject") != identity_subject
    ):
      raise HTTPException(
        502, "The local trial identity could not be confirmed. Please try again."
      )
  link = models.IdentityAccountLink(owner_id=owner.id)
  db.add(link)
  link.access_token_encrypted = _seal(token)
  link.scopes_json = scope.split()
  link.linked_at = now_naive_utc()
  db.delete(attempt)
  try:
    db.commit()
  except IntegrityError:
    # A duplicate completion can race after the remote idempotent exchange.
    # It is successful only when the winner stored the exact same grant.
    db.rollback()
    winner = _linked_row(db, owner.id)
    if winner is None or not hmac.compare_digest(
      _open(winner.access_token_encrypted), token,
    ):
      raise HTTPException(409, "Another account link completed first.")
  return _with_member_since(_merge_local_deployment(identity), owner)


@router.delete(
  "/link",
  status_code=204,
  dependencies=[Depends(require_nondelegated_owner_or_app_control)],
)
async def delete_link(
  owner: models.Owner = Depends(get_owner_or_app_with_identity_manage),
  db: Session = Depends(get_db),
):
  try:
    return await _delete_link(owner, db)
  finally:
    # Like enroll, the link may change at the broker even when a later step
    # fails, so held account reads are dropped unconditionally.
    mobius_account_changed()


async def _delete_link(owner: models.Owner, db: Session):
  if get_settings().mobius_sso_enabled:
    raise HTTPException(409, "Managed Möbius accounts cannot be unlinked here.")
  link = _linked_row(db, owner.id)
  if link is None:
    return Response(status_code=204)
  # Unlink is a local sharing-policy event. One local transaction ends every
  # account grant before the remote token is destroyed and before any slower
  # cleanup can fail; legacy link invitations remain untouched.
  from app import browser_access as shared_access
  cleanup_pending = stop_pending = credential_lost = False
  for grant in shared_access.revoke_account_grants(db, owner.id):
    # A rejected link credential cannot clean the directory; stop trying it,
    # but do not strand local unlink forever.
    ended = await shared_access.end_grant(db, grant, contact_directory=not credential_lost)
    stop_pending = stop_pending or ended.stop_pending
    cleanup_pending = cleanup_pending or ended.directory_cleanup_pending
    credential_lost = credential_lost or ended.directory_credential_rejected
  if (cleanup_pending and not credential_lost) or stop_pending:
    raise HTTPException(502, "Shared access ended locally, but cleanup is pending. Retry unlink.")
  if credential_lost:
    db.delete(link)
    db.commit()
    return Response(status_code=204)
  try:
    token = _open(link.access_token_encrypted)
  except HTTPException:
    db.delete(link)
    db.commit()
    return Response(status_code=204)
  try:
    async with httpx.AsyncClient(timeout=15.0, follow_redirects=False) as client:
      response = await client.post(
        get_settings().mobius_account_origin + "/api/account-links/revoke",
        headers={"Authorization": f"Bearer {token}"},
      )
  except httpx.HTTPError:
    raise HTTPException(
      502, "The Möbius account service could not be reached; your link was kept."
    )
  if response.status_code not in (204, 401):
    raise HTTPException(502, "The Möbius account service could not revoke this link.")
  db.delete(link)
  db.commit()
  return Response(status_code=204)
