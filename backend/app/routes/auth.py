"""Authentication routes: first-boot setup and login.

Owner-authorized credential minting and provider-link mutations reject delegated
execution bearers; otherwise a child could exchange inherited tool access for a
new unrestricted owner or app credential and bypass its delegation boundary. The
app-frame token is the one exception: it is narrower than the bearer presented
and carries the same delegation lineage, so it stays a delegated credential. A
top-level agent's app token carries the agent's chat (``via_agent_chat``): it still
works wherever an app token does, but a route that wants the owner's own tap
refuses it, so an agent cannot turn its bearer into a clean app credential there.
An app service or tool invocation an agent starts carries the same chat into its
APP_TOKEN (app_services.request_actor), so that hop cannot launder it either.
"""

import asyncio
import hashlib
import hmac
import json
import logging
import os
import secrets
import threading
import time
from base64 import urlsafe_b64decode, urlsafe_b64encode
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.security import OAuth2PasswordRequestForm
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool
from slowapi import Limiter
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app import (
  app_consent, auth, models, owner_provision, platform_channel,
  platform_edit_mode, runtime_identity, schemas, setup_code,
)
from app.broadcast import get_system_broadcast
from app.config import _validated_origin, get_settings
from app.database import get_db
from app.deps import (
  Principal,
  get_principal,
  get_chat_view_principal,
  get_current_owner, get_current_owner_for_lifecycle_control,
  get_current_owner_or_app,
  get_owner_app_or_chat_embed_for_models,
  acts_for_guest, get_owner_or_delegated_owner_for_app_token, reject_cross_site,
  require_account_owner_control,
  require_chat_embed_operation,
  require_installation_owner_control,
)
from app.net_utils import rate_limit_client
from app.timeutil import now_naive_utc
from app.routes.shell_install_pass import router as shell_install_pass_router

router = APIRouter(prefix="/api/auth", tags=["auth"])
router.include_router(shell_install_pass_router)
_limiter = Limiter(key_func=rate_limit_client)
log = logging.getLogger("moebius.auth")

# Login attempt tracking keyed by username and visitor (``_login_key``), so
# one visitor's failures lock out only that visitor: keyed by username alone,
# any stranger who knew the owner's username could keep the owner locked out.
# Per-visitor request rates are limited separately by slowapi.
#
# Both dicts are bounded at _LOGIN_TRACK_CAP entries: a real instance
# never sees more than a handful of distinct usernames, so a much lower
# cap would suffice, but 10k guards against a targeted enumeration
# attack stuffing the maps with random usernames and exhausting the
# process heap (a low-cost attack that would OOM the already-tight host).
# When the cap is hit, oldest entries (sorted by key insertion order,
# which CPython's dict preserves) are evicted first.
_LOGIN_TRACK_CAP = 10_000
_login_failures: dict[str, int] = {}
_login_cooldown_until: dict[str, datetime] = {}


def _ensure_login_tracking_maps() -> None:
  """Normalizes test-reset globals back to the keyed tracking maps."""
  global _login_failures, _login_cooldown_until
  if not isinstance(_login_failures, dict):
    _login_failures = {}
  if not isinstance(_login_cooldown_until, dict):
    _login_cooldown_until = {}


def _login_key(username: str, request: Request) -> str:
  return f"{username}\x00{rate_limit_client(request)}"


def _check_login_cooldown(key: str):
  """Raises 429 if in a cooldown period from too many failed logins."""
  _ensure_login_tracking_maps()
  until = _login_cooldown_until.get(key)
  if until and datetime.now(UTC) < until:
    remaining = int((until - datetime.now(UTC)).total_seconds())
    raise HTTPException(
      status_code=429,
      detail=f"Too many failed attempts. Try again in {remaining}s.",
    )
  if until:
    _login_cooldown_until.pop(key, None)


def _evict_oldest_if_over_cap(d: dict) -> None:
  """Removes the oldest entry when the dict exceeds _LOGIN_TRACK_CAP.

  CPython dicts maintain insertion order, so `next(iter(d))` is the
  oldest key. Evicting one entry per insertion keeps the dict at most
  _LOGIN_TRACK_CAP + 1 briefly, then immediately back to the cap.
  """
  if len(d) > _LOGIN_TRACK_CAP:
    d.pop(next(iter(d)), None)


def _record_login_failure(key: str):
  """Increments failure count and sets cooldown if threshold reached."""
  _ensure_login_tracking_maps()
  failures = _login_failures.get(key, 0) + 1
  _login_failures[key] = failures
  _evict_oldest_if_over_cap(_login_failures)
  if failures >= 30:
    _login_cooldown_until[key] = datetime.now(UTC) + timedelta(minutes=15)
    _evict_oldest_if_over_cap(_login_cooldown_until)
  elif failures >= 20:
    _login_cooldown_until[key] = datetime.now(UTC) + timedelta(minutes=5)
    _evict_oldest_if_over_cap(_login_cooldown_until)
  elif failures >= 10:
    _login_cooldown_until[key] = datetime.now(UTC) + timedelta(minutes=1)
    _evict_oldest_if_over_cap(_login_cooldown_until)


def _reset_login_failures(key: str):
  """Resets the failure counter on successful login."""
  _ensure_login_tracking_maps()
  _login_failures.pop(key, None)
  _login_cooldown_until.pop(key, None)


def _extract_provider_code_and_state(raw_code: str) -> tuple[str, str | None]:
  """Extract the provider code and echoed state from pasted input."""
  raw = raw_code.strip()
  parsed = urlparse(raw)
  values = {}
  if parsed.scheme and (parsed.query or parsed.fragment):
    query = parse_qs(parsed.query)
    fragment = parse_qs(parsed.fragment)
    values = {**query, **fragment}
  elif "=" in raw and ("&" in raw or raw.startswith("code=")):
    values = parse_qs(raw)

  if values:
    code = (values.get("code") or [raw])[0]
    state = (values.get("state") or [None])[0]
    return code, state

  code, _, fragment = raw.partition("#")
  state = None
  if fragment:
    fragment_values = parse_qs(fragment)
    state = (fragment_values.get("state") or [None])[0]
  return code, state


@router.get("/setup/status", response_model=schemas.SetupStatus)
def setup_status(db: Session = Depends(get_db)):
  """Returns whether the owner account has been configured, and its login mode.

  Once configured, ``auth_mode`` comes from the durable owner row. Before an
  owner exists, managed deployment configuration must still close the local
  setup path and present the managed login rather than an attacker-creatable
  password owner.
  """
  settings = get_settings()
  owner = _ensure_managed_owner(db, settings)
  if owner is None and not settings.mobius_sso_enabled:
    # Make sure a code exists (and is in the log) while the setup page is open.
    setup_code.current()
  return schemas.SetupStatus(
    configured=owner is not None,
    auth_mode=(
      owner.auth_mode
      if owner is not None
      else ("mobius" if settings.mobius_sso_enabled else "local")
    ),
  )


def _ensure_managed_owner(db: Session, settings=None):
  """Create or repair the managed owner from the broker's verified link.

  A launcher-managed instance can have a local owner only when an earlier boot
  reached password setup before its managed configuration was active. Once the
  root broker proves the configured instance and account binding, convert that
  same singleton row in place. This preserves the owner's data while revoking
  every credential minted by the obsolete local password mode.
  """
  settings = settings or get_settings()
  owner = db.query(models.Owner).first()
  if not settings.mobius_sso_enabled:
    return owner
  if owner is not None and owner.auth_mode != "local":
    return owner
  try:
    with runtime_identity.broker_client(timeout=2.0) as client:
      response = client.get("/identity")
      response.raise_for_status()
      identity = response.json()
  except (httpx.HTTPError, OSError, ValueError):
    return None
  if not isinstance(identity, dict):
    return None
  subject = identity.get("subject")
  issuer = identity.get("issuer")
  instance_id = identity.get("instance_id")
  if not (
    identity.get("linked") is True
    and isinstance(subject, str)
    and 0 < len(subject) <= 128
    and isinstance(issuer, str)
    and secrets.compare_digest(issuer, settings.mobius_sso_issuer)
    and isinstance(instance_id, str)
    and secrets.compare_digest(instance_id, settings.mobius_sso_instance_id)
  ):
    return owner
  if owner is not None:
    if owner.sso_subject and not secrets.compare_digest(
      owner.sso_subject, subject
    ):
      return owner
    replacement_password = auth.hash_password(secrets.token_urlsafe(32))
    updated = db.query(models.Owner).filter(
      models.Owner.id == owner.id,
      models.Owner.auth_mode == "local",
      (
        models.Owner.sso_subject.is_(None)
        | (models.Owner.sso_subject == "")
        | (models.Owner.sso_subject == subject)
      ),
    ).update(
      {
        models.Owner.auth_mode: "mobius",
        models.Owner.sso_subject: subject,
        models.Owner.hashed_password: replacement_password,
        models.Owner.token_epoch: models.Owner.token_epoch + 1,
      },
      synchronize_session=False,
    )
    if updated != 1:
      db.rollback()
      return db.query(models.Owner).first()
    try:
      db.commit()
    except SQLAlchemyError:
      db.rollback()
      return db.query(models.Owner).first()
    owner = db.query(models.Owner).filter(models.Owner.id == owner.id).first()
    try:
      auth.write_service_token(owner.username, owner.token_epoch)
    except OSError as exc:
      log.warning("Could not write service token: %s", exc)
    return owner
  owner = models.Owner(
    username="owner",
    hashed_password=auth.hash_password(secrets.token_urlsafe(32)),
    auth_mode="mobius",
    sso_subject=subject,
  )
  db.add(owner)
  try:
    db.commit()
  except IntegrityError:
    db.rollback()
    return db.query(models.Owner).first()
  db.refresh(owner)
  # The managed instance's first owner: a new install, so its edit mode
  # starts off and it takes its channel, as owner_provision does for the
  # self-hosted doors.
  platform_edit_mode.mark_new_install()
  platform_channel.start_new_install(platform_edit_mode.platform_root())
  try:
    auth.write_service_token(owner.username, owner.token_epoch)
  except OSError as exc:
    log.warning("Could not write service token: %s", exc)
  return owner


# Self-hosted ownership contract: without managed SSO, the first owner must
# present the one-time setup code from the server log (setup_code.py), so
# reaching the URL first is not enough to claim the instance. A Railway-managed
# instance never reaches this path: injected SSO configuration closes local
# setup and the root broker's one-use enrollment receipt binds the managed
# owner.
@router.post("/setup", response_model=schemas.TokenResponse,
             dependencies=[Depends(reject_cross_site)])
@_limiter.limit("3/minute")
def setup(
  request: Request,
  body: schemas.SetupRequest, db: Session = Depends(get_db)
):
  """Creates the owner account on first boot and returns a JWT."""
  if get_settings().mobius_sso_enabled:
    raise HTTPException(
      status_code=403,
      detail="Managed sign-in is enabled for this deployment.",
    )
  if db.query(models.Owner).first():
    raise HTTPException(status_code=400, detail="Already configured.")
  if not setup_code.matches(body.setup_code):
    raise HTTPException(
      status_code=403,
      detail=(
        "Enter the setup code from the server log. It is also saved in "
        "the setup-code file in the data folder."
      ),
    )
  try:
    owner = owner_provision.provision_owner(db, body.username, body.password)
  except owner_provision.OwnerAlreadyConfigured:
    raise HTTPException(status_code=400, detail="Already configured.")
  token = auth.create_access_token(
    {"sub": owner.username}, token_epoch=owner.token_epoch
  )
  return schemas.TokenResponse(access_token=token)


# One-time install passes. iOS seals every Home Screen web app inside its own
# storage container, so an app installed from a signed-in Safari session
# launches signed out. The URL carries only a random opaque reference; no JWT
# or owner bearer can be extracted from it. The durable row owns expiry,
# app-binding, revocation, and atomic one-use consumption across restarts.
_INSTALL_PASS_TTL = timedelta(minutes=30)
# The URL-carried pass is short-lived; the credential minted after it is spent
# is an ordinary owner session. Giving an installed app another 30-minute
# credential would merely defer the same per-app login until half an hour after
# installation, with no security benefit once the pass has left the URL.
_INSTALL_SESSION_TTL = timedelta(days=30)
def _install_pass_hash(secret: str) -> str:
  return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def _invalid_install_pass() -> None:
  raise HTTPException(
    status_code=401, detail="This sign-in pass is invalid or has expired."
  )


@router.post(
  "/install-pass",
  response_model=schemas.InstallPassResponse,
  dependencies=[Depends(reject_cross_site)],
)
def mint_install_pass(
  body: schemas.InstallPassRequest,
  owner: models.Owner = Depends(get_current_owner_for_lifecycle_control),
  db: Session = Depends(get_db),
):
  """Mints a one-time pass for installing one app to the home screen.

  Owner-authenticated: the caller must already hold the session the pass will
  carry, so this never widens who can obtain one.
  """
  app_row = (
    db.query(models.App)
    .filter(models.App.slug == body.slug, models.App.deleted_at.is_(None))
    .first()
  )
  if not app_row:
    raise HTTPException(status_code=404, detail="App not found.")
  now = now_naive_utc()
  # Expired references carry no value and need not accumulate forever. This
  # cleanup is inside the ordinary mint transaction, so no background job or
  # second lifecycle mechanism is needed.
  db.query(models.InstallPassGrant).filter(
    models.InstallPassGrant.expires_at <= now,
  ).delete(synchronize_session=False)

  # A collision is cryptographically implausible, but the unique constraint is
  # the authority. Retry rather than turning it into a 500 if it ever happens.
  secret = ""
  for _attempt in range(3):
    secret = secrets.token_urlsafe(32)
    db.add(models.InstallPassGrant(
      token_hash=_install_pass_hash(secret),
      app_id=app_row.id,
      owner_epoch=owner.token_epoch,
      expires_at=now + _INSTALL_PASS_TTL,
    ))
    try:
      db.commit()
      break
    except IntegrityError:
      db.rollback()
  else:
    raise HTTPException(status_code=503, detail="Could not create a sign-in pass.")

  return JSONResponse(
    {"install_pass": secret},
    headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
  )


@router.post(
  "/install-pass/redeem",
  response_model=schemas.TokenResponse,
  dependencies=[Depends(reject_cross_site)],
)
def redeem_install_pass(
  body: schemas.InstallPassRedeemRequest,
  db: Session = Depends(get_db),
):
  """Atomically spends an opaque pass and mints a fresh short session."""
  now = now_naive_utc()
  grant = db.query(models.InstallPassGrant).filter(
    models.InstallPassGrant.token_hash == _install_pass_hash(body.install_pass),
  ).first()
  if grant is None or grant.consumed_at is not None or grant.expires_at <= now:
    _invalid_install_pass()

  app_row = db.query(models.App).filter(
    models.App.id == grant.app_id,
    models.App.slug == body.slug,
    models.App.deleted_at.is_(None),
  ).first()
  owner = db.query(models.Owner).first()
  if app_row is None or owner is None or owner.token_epoch != grant.owner_epoch:
    _invalid_install_pass()

  # The conditional UPDATE is the one-use boundary. Two workers may both read
  # the row above, but only one can transition consumed_at from NULL.
  consumed = db.query(models.InstallPassGrant).filter(
    models.InstallPassGrant.id == grant.id,
    models.InstallPassGrant.consumed_at.is_(None),
    models.InstallPassGrant.expires_at > now,
  ).update({models.InstallPassGrant.consumed_at: now}, synchronize_session=False)
  if consumed != 1:
    db.rollback()
    _invalid_install_pass()
  db.commit()

  access_token = auth.create_access_token(
    {"sub": owner.username},
    token_epoch=owner.token_epoch,
    expires_delta=_INSTALL_SESSION_TTL,
  )
  return JSONResponse(
    {"access_token": access_token, "token_type": "bearer"},
    headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
  )


# Bcrypt-verifying against a dummy hash when the username is unknown makes the
# missing-user path cost the same as a wrong-password path (anti-enumeration —
# the old short-circuit skipped bcrypt entirely for unknown users, leaking
# existence by timing). It is hashed with the real hasher so the cost factor
# matches stored hashes, but on first use rather than at import: hashing costs
# about 0.2 s, and a restart imports this module twice. `login` asks for it
# before it looks at the username, so the first login attempt after a restart
# pays that cost whether or not the user exists: no unknown name ever answers
# more slowly than a known one.
_dummy_password_hash_lock = threading.Lock()
_dummy_password_hash: str | None = None


def _login_timing_equalizer_hash() -> str:
  global _dummy_password_hash
  with _dummy_password_hash_lock:
    if _dummy_password_hash is None:
      _dummy_password_hash = auth.hash_password(
        "login-timing-equalizer-not-a-real-credential"
      )
    return _dummy_password_hash


@router.post("/token", response_model=schemas.TokenResponse)
@_limiter.limit("5/minute")
def login(
  request: Request,
  form: OAuth2PasswordRequestForm = Depends(),
  db: Session = Depends(get_db),
):
  """Authenticates the owner and returns a JWT access token."""
  # Either/or gate: when the singleton owner is in mobius.you mode, local
  # password login is disabled entirely. Checked before any username lookup,
  # bcrypt work, or cooldown bookkeeping so no password-login side effect (a
  # timing signal, a failure count, a rehash) runs while the mode forbids it.
  singleton_owner = db.query(models.Owner).first()
  if (
    get_settings().mobius_sso_enabled
    or singleton_owner is not None and singleton_owner.auth_mode != "local"
  ):
    raise HTTPException(
      status_code=403,
      detail="Local password login is disabled; sign in with mobius.you.",
    )
  login_key = _login_key(form.username, request)
  _check_login_cooldown(login_key)
  owner = (
    db.query(models.Owner)
    .filter(models.Owner.username == form.username)
    .first()
  )
  # Constant-time: always run bcrypt so a missing username can't be told from a
  # wrong password by response timing. Verifying against a dummy hash when the
  # owner is absent keeps the cost identical; the boolean is then discarded. A
  # desktop-bootstrapped owner with no browser password yet carries an unusable
  # marker that bcrypt would reject without any work, so it goes through the
  # dummy too: that login is always rejected (a no-password owner can never sign
  # in with a password) and the no-password state stays invisible to timing.
  equalizer_hash = _login_timing_equalizer_hash()
  owner_has_password = owner is not None and auth.password_is_set(owner.hashed_password)
  password_ok = auth.verify_password(
    form.password, owner.hashed_password if owner_has_password else equalizer_hash
  )
  if not owner_has_password or not password_ok:
    _record_login_failure(login_key)
    raise HTTPException(
      status_code=401,
      detail="Incorrect username or password.",
      headers={"WWW-Authenticate": "Bearer"},
    )
  # Existing installations may carry the legacy raw-bcrypt format, where only
  # the first 72 password bytes mattered. Upgrade it only after a successful
  # verification, keeping login compatible without a one-shot DB migration or
  # forced password reset. A failed best-effort write must not lock the owner
  # out after their credential already proved valid.
  owner_username = owner.username
  if auth.password_needs_rehash(owner.hashed_password):
    try:
      owner.hashed_password = auth.hash_password(form.password)
      db.commit()
    except SQLAlchemyError as exc:
      db.rollback()
      log.warning("Could not upgrade legacy owner password hash: %s", exc)
  _reset_login_failures(login_key)
  # TOCTOU guard: re-check the mode immediately before minting. A host-side flip
  # to mobius after the gate but before the credential verified must not still
  # issue a local session.
  db.refresh(owner)
  if owner.auth_mode != "local":
    raise HTTPException(
      status_code=403,
      detail="Local password login is disabled; sign in with mobius.you.",
    )
  token = auth.create_access_token(
    {"sub": owner_username}, token_epoch=owner.token_epoch
  )
  return schemas.TokenResponse(access_token=token)


@router.post("/app-token", dependencies=[Depends(reject_cross_site)])
def create_app_token_endpoint(
  body: schemas.AppTokenRequest,
  principal: Principal = Depends(get_owner_or_delegated_owner_for_app_token),
  db: Session = Depends(get_db),
):
  """Returns a short-lived JWT scoped to a specific mini-app.

  Admits a delegated helper (an owner-scoped bearer that carries a delegation
  id) so its shell can mount an owner app it can already read — the returned
  app token is strictly NARROWER than the bearer it presents. The delegation
  lineage is forwarded into the minted token so it stays a delegated bearer and
  cannot be laundered into a clean app credential that would bypass the
  delegation boundary (see get_owner_or_delegated_owner_for_app_token and
  require_nondelegated_owner_or_app_control).
  """
  # A tombstoned (soft-deleted) app must not be granted fresh authority — no new
  # token for an uninstalled app. Revive (reinstall/recover) makes it mintable
  # again. See feature 110.
  app = (
    db.query(models.App)
    .filter(models.App.id == body.app_id, models.App.deleted_at.is_(None))
    .first()
  )
  if not app:
    raise HTTPException(status_code=404, detail="App not found.")
  # A Store-installed app is dormant until the owner accepts what it asks for
  # (app_consent.py). The shell answers this with its first-open popup.
  if app_consent.dormant(app):
    raise HTTPException(status_code=409, detail={
      "code": "consent_required",
      "message": "This app requires your approval before it opens.",
    })
  owner = principal.owner
  # Restrictive lineage is separate from chat/run execution identity. Preserve
  # the signed provenance, never reconstruct it from the current caller chat.
  delegation_id = principal.delegation_id
  delegation_chat = principal.delegation_chat
  token = auth.create_app_token(
    body.app_id,
    owner.username,
    owner.token_epoch,
    app_nonce=app.token_nonce,
    consent=app_consent.session_id(app),
    delegation_id=delegation_id,
    delegation_chat=delegation_chat,
    browser=principal.browser,
    via_agent_chat=principal.chat_id,
  )
  return {"token": token}


@router.post("/app-job-token", dependencies=[Depends(reject_cross_site)])
async def create_app_job_token_endpoint(
  body: schemas.AppTokenRequest,
  owner: models.Owner = Depends(get_current_owner_for_lifecycle_control),
  principal: Principal = Depends(get_principal),
  db: Session = Depends(get_db),
):
  """Mint a narrower-lifetime app token for one supervised job run."""
  from datetime import timedelta

  from app import fs_locks

  # A data wipe stops the app's jobs and erases its storage under this lock.
  # A run minting meanwhile waits, then gets the new nonce, so it can never
  # write into the tree while it is being erased.
  async with fs_locks.app_storage_lock(body.app_id):
    app = (
      db.query(models.App)
      .filter(models.App.id == body.app_id, models.App.deleted_at.is_(None))
      .first()
    )
    if not app:
      raise HTTPException(status_code=404, detail="App not found.")
    # Nothing of a Store app runs before the owner accepts what it asks for.
    if app_consent.dormant(app):
      raise HTTPException(status_code=409, detail={
        "code": "consent_required",
        "message": "This app has not been accepted yet.",
      })
    return {
      "token": auth.create_app_token(
        body.app_id,
        owner.username,
        owner.token_epoch,
        app_nonce=app.token_nonce,
        consent=app_consent.session_id(app),
        expires_delta=timedelta(hours=2),
        via_agent_chat=principal.chat_id,
      )
    }


# -- Provider discovery ---------------------------------------------------

@router.get("/providers")
def list_providers():
  """Returns which AI providers are available (CLI installed)."""
  from app.providers import PROVIDERS, detect_available, sync_app_model_providers
  sync_app_model_providers(get_settings().data_dir)
  available = detect_available()
  return [
    {"id": pid, "name": p.name, "available": pid in available}
    for pid, p in PROVIDERS.items()
  ]


class ModelConnectionPatch(BaseModel):
  enabled: bool


def _app_model_connection(provider_id: str, principal: Principal, db: Session):
  """The switchable model connection this caller may use, never a CLI provider.

  The Möbius subscription is platform-owned: the owner switches it in
  Settings, and an app with the reviewed identity-management grant (installed
  Möbius · You copies) may too. An app connection belongs to its declaring app.
  """
  from app.deps import get_owner_or_app_with_identity_manage
  from app.providers import AppModelProvider, MobiusProvider, PROVIDERS, sync_app_model_providers
  sync_app_model_providers(get_settings().data_dir)
  provider = PROVIDERS.get(provider_id)
  if isinstance(provider, MobiusProvider):
    get_owner_or_app_with_identity_manage(principal, db)
    return provider
  if not isinstance(provider, AppModelProvider):
    raise HTTPException(404, "This app model connection is not installed.")
  if principal.app_id is not None and principal.app_id != provider.app_id:
    raise HTTPException(403, "Only the declaring app can change this model connection.")
  return provider


@router.get("/providers/{provider_id}/enabled")
def model_connection_enabled(
  provider_id: str,
  principal: Principal = Depends(get_principal),
  db: Session = Depends(get_db),
):
  from app.providers import provider_enabled
  _app_model_connection(provider_id, principal, db)
  return {"enabled": provider_enabled(get_settings().data_dir, provider_id)}


@router.patch("/providers/{provider_id}/enabled")
def set_model_connection_enabled(
  provider_id: str,
  body: ModelConnectionPatch,
  principal: Principal = Depends(get_principal),
  db: Session = Depends(get_db),
):
  from app.providers import update_agent_settings
  require_installation_owner_control(principal)
  _app_model_connection(provider_id, principal, db)
  data_dir = get_settings().data_dir
  if not update_agent_settings(data_dir, lambda current: {
    **current,
    "model_providers_enabled": {
      **(current.get("model_providers_enabled") if isinstance(current.get("model_providers_enabled"), dict) else {}),
      provider_id: body.enabled,
    },
  }):
    raise HTTPException(500, "Could not save model connection preference.")
  # Named: a switched-off connection has no allowance reading to show.
  get_system_broadcast().publish({"type": "model_providers_changed", "provider": provider_id})
  return {"enabled": body.enabled}


class RuntimeModelsReplace(BaseModel):
  # Rows are checked by the manifest's own row rules, not by this schema.
  models: list[Any]


class RuntimeModelsChange(BaseModel):
  upsert: list[Any] = []
  remove: list[str] = []


def _runtime_models_app(provider_id: str, principal: Principal) -> int:
  """The app whose added models this caller may read and change.

  Only that app's own credentials (frame, service or job) and the owner's own
  session: never another app, an app's confined agent, a guest, or an agent
  or helper, including through an app token it minted (``via_agent_chat``)
  or one carrying its delegation.
  """
  from app.deps import is_owner_input_principal, refuse_app_agent
  app_id = provider_id.removeprefix("app-")
  if not provider_id.startswith("app-") or not app_id.isdigit() or app_id.startswith("0"):
    raise HTTPException(404, "This app model connection is not installed.")
  refuse_app_agent(principal, "change an app's models")
  require_installation_owner_control(principal)
  own_app = principal.app_id == int(app_id) and principal.via_agent_chat is None
  owner = principal.scope == "owner" and is_owner_input_principal(principal)
  if not (own_app or owner):
    raise HTTPException(403, "Only the declaring app or the owner can change its models.")
  return int(app_id)


def _runtime_models_response(provider_id: str, rows: list[dict]) -> dict:
  from app.app_runtime_models import RUNTIME_MODELS_MAX
  return {"provider": provider_id, "models": rows, "limit": RUNTIME_MODELS_MAX}


@router.get("/providers/{provider_id}/runtime-models")
def list_runtime_models(
  provider_id: str,
  principal: Principal = Depends(get_principal),
  db: Session = Depends(get_db),
):
  """The models the app added to its provider, as stored (declared ones not
  included); see ``app_runtime_models.read_runtime_models``."""
  from app.app_runtime_models import RuntimeModelsRefused, read_runtime_models
  app_id = _runtime_models_app(provider_id, principal)
  try:
    return _runtime_models_response(provider_id, read_runtime_models(db, app_id))
  except RuntimeModelsRefused as refused:
    raise HTTPException(refused.status, refused.message) from refused


def _change_runtime_models(provider_id: str, principal: Principal, db: Session, change) -> dict:
  from app.app_runtime_models import RuntimeModelsRefused, change_runtime_models
  app_id = _runtime_models_app(provider_id, principal)
  try:
    rows = change_runtime_models(db, app_id, change, principal)
  except RuntimeModelsRefused as refused:
    raise HTTPException(refused.status, refused.message) from refused
  # Without a provider id: the connection's sign-in and allowance are unchanged.
  get_system_broadcast().publish({"type": "model_providers_changed"})
  return _runtime_models_response(provider_id, rows)


@router.put("/providers/{provider_id}/runtime-models")
def replace_runtime_models(
  provider_id: str,
  body: RuntimeModelsReplace,
  principal: Principal = Depends(get_principal),
  db: Session = Depends(get_db),
):
  """Make the app's added models exactly ``models`` (``[]`` removes them all)."""
  return _change_runtime_models(provider_id, principal, db, lambda _current: body.models)


@router.patch("/providers/{provider_id}/runtime-models")
def patch_runtime_models(
  provider_id: str,
  body: RuntimeModelsChange,
  principal: Principal = Depends(get_principal),
  db: Session = Depends(get_db),
):
  """Remove the ``remove`` ids, then add each ``upsert`` row or replace the
  added row with its id in place. Removing an id the app did not add is a
  no-op: declared models change only with an update."""
  def apply(current: list[dict]) -> list:
    # The merge needs a key before the resulting rows reach manifest validation.
    if any(not isinstance(row, dict) or not isinstance(row.get("id"), str) for row in body.upsert):
      raise HTTPException(422, "Each model update must be an object with a string id.")
    gone = set(body.remove)
    rows = {row["id"]: row for row in current if row["id"] not in gone}
    rows.update((row["id"], row) for row in body.upsert)
    return list(rows.values())
  return _change_runtime_models(provider_id, principal, db, apply)


# -- Provider auth (self-managed PKCE OAuth) -------------------------------
#
# Generates PKCE params server-side, returns an OAuth URL to the frontend.
# After the user authorizes and pastes the code, the server exchanges it
# for tokens via httpx (no CLI subprocess).  This avoids the CLI's broken
# headless stdin handling that caused auth to hang on every provider.
#
# Credentials are written in the CLI's expected format so `claude` can
# use them for chat sessions and auto-refresh them.

# Claude CLI OAuth constants
_CLAUDE_CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"
_AUTHORIZE_URL = "https://claude.com/cai/oauth/authorize"
_TOKEN_URL = "https://platform.claude.com/v1/oauth/token"
_REDIRECT_URI = "https://platform.claude.com/oauth/code/callback"
_SCOPES = (
  "org:create_api_key user:profile user:inference "
  "user:sessions:claude_code user:mcp_servers user:file_upload"
)
_PKCE_TIMEOUT = 300  # 5 minutes

# In-flight PKCE state — only one auth flow at a time (single-owner app).
_active_pkce: dict | None = None
# Serialize login/exchange/disconnect so an older sign-in cannot finish after
# the owner's disconnect and silently restore the connection.
_provider_login_locks = {"claude": asyncio.Lock(), "codex": asyncio.Lock(), "gemini": asyncio.Lock()}


async def _provider_signin_changed(provider_id: str) -> None:
  """Show open pickers the models and allowance of the current sign-in.

  Every sign-in and sign-out ends here, so no picker keeps the offline fallback
  cached before connecting (or live models cached before disconnecting).
  """
  from app.providers import forget_provider_models
  from app.provider_usage import forget_provider_usage
  forget_provider_usage(provider_id, get_settings().data_dir)
  await forget_provider_models(provider_id)
  get_system_broadcast().publish({
    "type": "model_providers_changed", "provider": provider_id,
  })


def _cli_env() -> tuple[dict, str]:
  """Returns (env dict, cli_home path) for CLI subprocess calls."""
  settings = get_settings()
  cli_home = os.path.join(settings.data_dir, "cli-auth", "claude")
  os.makedirs(cli_home, exist_ok=True)
  env = dict(os.environ)
  env["CLAUDE_CONFIG_DIR"] = cli_home
  return env, cli_home


def _generate_pkce() -> tuple[str, str]:
  """Returns (code_verifier, code_challenge) for PKCE S256."""
  verifier = secrets.token_urlsafe(43)
  digest = hashlib.sha256(verifier.encode()).digest()
  challenge = urlsafe_b64encode(digest).rstrip(b"=").decode()
  return verifier, challenge


def _write_credentials(token_data: dict) -> None:
  """Stores a new Claude sign-in from the token endpoint response
  (providers.write_claude_sign_in), creating the CLI home if needed."""
  from app.providers import write_claude_sign_in

  _, cli_home = _cli_env()
  email = write_claude_sign_in(Path(cli_home) / ".credentials.json", token_data)
  log.info("Credentials written for %s", email or "(unknown)")


@router.post("/provider/login", dependencies=[Depends(reject_cross_site)])
@_limiter.limit("3/minute")
async def provider_login(
  request: Request,
  _: models.Owner = Depends(get_current_owner_for_lifecycle_control),
):
  """Generates PKCE params and returns the OAuth URL."""
  async with _provider_login_locks["claude"]:
    return _start_claude_login()


def _start_claude_login():
  global _active_pkce
  verifier, challenge = _generate_pkce()
  state = secrets.token_urlsafe(32)
  _active_pkce = {"verifier": verifier, "state": state, "ts": time.time()}

  auth_url = (
    f"{_AUTHORIZE_URL}?code=true"
    f"&client_id={_CLAUDE_CLIENT_ID}"
    f"&response_type=code"
    f"&redirect_uri={_REDIRECT_URI.replace(':', '%3A').replace('/', '%2F')}"
    f"&scope={_SCOPES.replace(':', '%3A').replace(' ', '+')}"
    f"&code_challenge={challenge}"
    f"&code_challenge_method=S256"
    f"&state={state}"
  )
  return {"auth_url": auth_url}


@router.post("/provider/code", dependencies=[Depends(reject_cross_site)])
@_limiter.limit("5/minute")
async def provider_code(
  request: Request,
  body: schemas.ProviderCodeRequest,
  _: models.Owner = Depends(get_current_owner_for_lifecycle_control),
):
  """Exchanges the authorization code for tokens via the token endpoint."""
  async with _provider_login_locks["claude"]:
    return await _exchange_claude_code(body)


async def _exchange_claude_code(body: schemas.ProviderCodeRequest):
  global _active_pkce
  if not _active_pkce:
    raise HTTPException(
      status_code=400,
      detail="No auth flow in progress. Start one first.",
    )
  if time.time() - _active_pkce["ts"] > _PKCE_TIMEOUT:
    _active_pkce = None
    raise HTTPException(
      status_code=400,
      detail="Auth flow expired. Please start again.",
    )

  pkce = _active_pkce
  _active_pkce = None

  code, returned_state = _extract_provider_code_and_state(body.code)
  # State is verified only when the user pasted the full callback
  # URL (which contains `#state=...`). Bare-code pastes are still
  # accepted — the original flow worked that way and breaking it
  # would lock out anyone whose provider redirect doesn't surface
  # the state fragment in a copy-pasteable shape. PKCE's
  # code-verifier check below is the load-bearing CSRF defense; the
  # state check is belt-and-suspenders only when state is present.
  if returned_state is not None and returned_state != pkce["state"]:
    raise HTTPException(
      status_code=403,
      detail="OAuth state mismatch. Start the auth flow again.",
    )

  try:
    async with httpx.AsyncClient(timeout=30.0) as client:
      r = await client.post(
        _TOKEN_URL,
        json={
          "grant_type": "authorization_code",
          "code": code,
          "client_id": _CLAUDE_CLIENT_ID,
          "redirect_uri": _REDIRECT_URI,
          "code_verifier": pkce["verifier"],
          "state": pkce["state"],
        },
        headers={"Content-Type": "application/json"},
      )
    if r.status_code != 200:
      log.error("Token exchange failed (%d): %s", r.status_code, r.text[:500])
      raise HTTPException(
        status_code=502,
        detail="Token exchange failed. Try starting the auth flow again.",
      )

    from app.providers import _claude_refresh_lock
    async with _claude_refresh_lock:
      _write_credentials(r.json())
  except httpx.TimeoutException:
    raise HTTPException(
      status_code=504, detail="Token exchange timed out.",
    )
  except HTTPException:
    raise
  except Exception as exc:
    log.error("Token exchange error: %s", exc)
    raise HTTPException(status_code=500, detail=str(exc))
  # Outside the refresh lock: a registry fetch may hold its own lock while
  # waiting for that one.
  await _provider_signin_changed("claude")
  return {"ok": True}


@router.get("/providers/status")
async def providers_status(
  principal: Principal = Depends(get_chat_view_principal),
  db: Session = Depends(get_db),
):
  """Returns local credential status for ALL registered providers.

  Mini-app setup screens need the full provider map, using app tokens, so their
  model pickers can disable disconnected providers instead of guessing.

  Availability is safe to share across the app/embed boundary; the owner's
  Möbius trial balance and Claude sign-in expiry are not. `trial` (mobius)
  and `login_expires_at` (claude: ISO 8601 UTC, or null when unknown or the
  read failed) are therefore attached only for a true owner caller, so an app,
  chat-embed principal, or shared-browser guest (or work it started) sees the
  same availability fields without them.
  `login_expires_at` is an upper bound: the CLI treats the stored end as a
  window, so the sign-in can end up to three days before it.
  """
  require_chat_embed_operation(principal, "models:read")
  return await provider_statuses(for_owner=(
    principal.app_id is None and principal.scope == "owner"
    and not acts_for_guest(principal)
  ))


async def provider_statuses(*, for_owner: bool) -> dict:
  """Each provider's availability here, as ``providers_status`` answers it.
  ``for_owner`` adds what only this Möbius's owner sees."""
  from app.providers import PROVIDERS, provider_selectable
  data_dir = get_settings().data_dir
  from app.providers import refresh_app_model_providers
  await refresh_app_model_providers(data_dir)
  out = {}
  for pid, provider in PROVIDERS.items():
    enabled = provider_selectable(data_dir, pid)
    error = await run_in_threadpool(provider.check_auth, data_dir)
    out[pid] = {
      "name": provider.name,
      "configured": error is None,
      # Released first-party apps still consume this response field. Keep it
      # until their stacked migrations have shipped; the singular retired
      # status endpoint is not restored.
      "authenticated": error is None,
      "error": error,
      "available": enabled,
    }
    if pid == "mobius" and error is None and for_owner:
      try:
        out[pid]["trial"] = await run_in_threadpool(provider.trial_status)
      except Exception:
        out[pid]["trial"] = None
    if pid == "claude" and error is None and for_owner:
      from app.providers import claude_login_expires_at
      out[pid]["login_expires_at"] = await run_in_threadpool(
        claude_login_expires_at, data_dir,
      )
  return out


def _claude_tier(model_id: str) -> str | None:
  """Derives the marketing tier (opus / sonnet / haiku) from a Claude
  model id. Used by `/providers/models` so mini-app pickers don't need
  to parse model ids themselves to group rows by tier. Returns None
  for ids that don't match a known tier substring — the caller leaves
  the field out rather than fabricating a label."""
  lowered = model_id.lower()
  for tier in ("opus", "sonnet", "haiku"):
    if tier in lowered:
      return tier
  return None


@router.get("/providers/models")
async def providers_models(
  owner: models.Owner = Depends(get_owner_app_or_chat_embed_for_models),
):
  """Per-provider model list for mini-app pickers.

  Mini-apps (news, future siblings) can't import the shell's JS
  constants, so they ask the backend for the same list the shell
  shows. Data flows through `providers.list_models()` — the SDK-
  aware path that hits Anthropic's `/v1/models` for Claude and
  `AsyncCodex.models()` for Codex, with a 5-minute cache and a
  KNOWN_MODELS fallback per provider so a transient upstream blip
  still returns a usable list.

  Response shape is tighter than `/api/models` (which the shell uses):
  no `available` flag, no `provider` key inside each row (the outer
  key already says it), and a derived `tier` for Claude models so
  pickers can group by Opus/Sonnet/Haiku without parsing ids. The
  shell keeps its own endpoint because its picker depends on the
  richer fields; mini-apps get a stable, narrow surface. Hidden-model
  preferences are still honored so app pickers match the chat picker.

  Accepts owner OR app-scoped tokens — mini-app Settings tabs (news
  picker and Reflection Settings) need this list to
  render real choices. Rejecting app tokens here was the silent reason
  those pickers fell back to FALLBACK_GROUPS (one model per provider).
  This is a read; no state changes and no cross-app concerns — the
  CLI runtime already exposes the same list to every running app.
  """
  from app.providers import list_models
  data_dir = get_settings().data_dir
  registry = await list_models(data_dir)
  from app.providers import hidden_model_ids
  hidden_ids = set(hidden_model_ids(owner.model_prefs_json))
  out: dict[str, list[dict[str, str]]] = {}
  for provider_id, entries in registry.items():
    rows: list[dict[str, str]] = []
    for entry in entries:
      if entry["id"] in hidden_ids:
        continue
      row: dict[str, str] = {
        "id": entry["id"],
        "name": entry["label"],
      }
      if provider_id == "claude":
        tier = _claude_tier(entry["id"])
        if tier:
          row["tier"] = tier
      rows.append(row)
    out[provider_id] = rows
  return out


# -- Codex device-auth flow -------------------------------------------------
#
# Uses `codex login --device-auth` subprocess. The backend starts the
# process, parses the URL and one-time code from stdout, returns them
# to the frontend, then a background watcher awaits completion.

from pathlib import Path

from app.codex_login_parse import banner_has_code, parse_login_banner
from app.runtime_identity import broker_request as _mobius_broker_request
from app.providers import mobius_account_changed

_codex_login_procs: dict[str, asyncio.subprocess.Process] = {}
_codex_login_status: dict[str, str] = {}  # "complete" | "failed"
_MOBIUS_IDENTITY_ISSUER = "https://www.mobius.you"
_MOBIUS_RECEIPT_AUDIENCE = "mobius-runtime-enroll"
_MOBIUS_CALLBACK_PATH = "/api/auth/provider/mobius/callback"
_MOBIUS_SESSION_PATH = "/api/auth/mobius/login/session"
_MOBIUS_OAUTH_TTL_SECONDS = 600
_MOBIUS_HANDOFF_TTL_SECONDS = 60


async def _begin_mobius_pkce(
  identity: dict, owner_username: str, *, select_account: bool = False,
) -> tuple[str, str]:
  """Register a broker PKCE pending for `identity`; return (authorization_url, state)."""
  state = secrets.token_urlsafe(32)
  verifier = secrets.token_urlsafe(48)
  challenge = urlsafe_b64encode(
    hashlib.sha256(verifier.encode("ascii")).digest()
  ).decode("ascii").rstrip("=")
  redirect_uri = (
    get_settings().frontend_origin.rstrip("/") + _MOBIUS_CALLBACK_PATH
  )
  pending = {
    "state": state,
    "owner": owner_username,
    "verifier": verifier,
    "instance_id": identity["instance_id"],
    "public_key_jwk": identity["public_key_jwk"],
    "redirect_uri": redirect_uri,
    # Preserve whether this is the one automatic recovery attempt after the
    # launcher returned a valid receipt for a different cached account. The
    # callback uses it to prevent an account-selection loop.
    "select_account": select_account,
    "expires_at": time.time() + _MOBIUS_OAUTH_TTL_SECONDS,
  }
  await _mobius_broker_request("POST", "/identity/oauth/start", pending)
  authorization_params = {
    "instance_id": identity["instance_id"],
    "state": state,
    "redirect_uri": redirect_uri,
    "code_challenge": challenge,
    "key_thumbprint": identity["key_thumbprint"],
  }
  if select_account:
    authorization_params["prompt"] = "select_account"
  authorization_url = (
    _mobius_authorization_issuer()
    + "/identity/authorize?"
    + urlencode(authorization_params)
  )
  return authorization_url, state


async def _consume_mobius_pending(state: str) -> dict:
  """Consume one broker pending and reject missing or expired state."""
  consumed = await _mobius_broker_request(
    "POST", "/identity/oauth/consume", {"state": state}
  )
  pending = consumed.get("pending") if isinstance(consumed, dict) else None
  if not isinstance(pending, dict):
    raise ValueError("OAuth state is missing or expired")
  try:
    expired = pending["expires_at"] <= time.time()
  except (KeyError, TypeError) as exc:
    raise ValueError("OAuth state is missing or expired") from exc
  if expired:
    raise ValueError("OAuth state is missing or expired")
  return pending


@router.post(
  "/provider/mobius/login",
  # Linking the owner's Möbius account is theirs alone, whatever workspace
  # access a guest holds.
  dependencies=[Depends(reject_cross_site), Depends(require_account_owner_control)],
)
@_limiter.limit("3/minute")
async def mobius_login_start(
  request: Request,
  owner: models.Owner = Depends(get_current_owner_for_lifecycle_control),
):
  """Start public-client PKCE linking; no central secret enters the runtime."""
  identity = await _mobius_broker_request("GET", "/identity")
  if identity.get("linked") is True:
    return {"linked": True}
  url, state = await _begin_mobius_pkce(identity, owner.username)
  return {
    "linked": False,
    "authorization_url": url,
  }


@router.get(
  _MOBIUS_CALLBACK_PATH.removeprefix(router.prefix),
  name="mobius_login_callback",
)
@_limiter.limit("5/minute")
async def mobius_login_callback(
  request: Request,
  code: str = "",
  state: str = "",
  db: Session = Depends(get_db),
):
  # A web login (unauthenticated owner sign-in) rides this same callback
  # because mobius.you accepts only this redirect path; the one-use
  # browser-binding cookie, set solely by /mobius/login/start, tells the
  # two apart before the state is consumed.
  bound = request.cookies.get("mobius_login_state", "")
  is_login = bool(
    # Bytes, not str: compare_digest raises on non-ASCII text, and both values
    # arrive from the browser.
    bound and state
    and hmac.compare_digest(bound.encode("utf-8"), state.encode("utf-8"))
  )
  complete = (
    _complete_mobius_web_login
    if is_login
    else _complete_mobius_enrollment
  )
  on_error = (
    _mobius_login_error_redirect
    if is_login
    else _mobius_enroll_error_redirect
  )
  try:
    pending = await _consume_mobius_pending(state)
    return await complete(db, pending, code)
  except Exception:
    try:
      db.rollback()
    except Exception:
      pass
    log.warning("mobius callback failed", exc_info=True)
    return on_error()


# -- mobius.you OAuth completion and owner login (either/or with local) -----
#
# When the singleton owner is in ``auth_mode == "mobius"``, the shell sends a
# signed-out visitor straight to ``/mobius/login/start`` (after an explicit
# sign-out, or when that redirect just happened, the login screen offers one
# "Sign in with mobius.you" button to the same address). Trust comes entirely
# from the TLS + PKCE receipt the callback fetches itself from mobius.you
# ``/identity/token`` (mirroring the account-link callback above): the app holds
# no SaaS secret and verifies no signature. This is login only — the owner row
# and its bound ``sso_subject`` already exist; the setup-status reconciliation
# created them from the root broker's verified first-boot identity.


def _mobius_pinned_issuer() -> str:
  """Return the only issuer that may receive a verifier or mint a receipt.

  The environment cannot move this off the canonical issuer, with one
  exception: an instance deployed by a launcher may be pointed at that same
  launcher, whose validated origin already receives its managed credential.
  """
  settings = get_settings()
  configured = os.environ.get("MOBIUS_IDENTITY_ISSUER", "").strip()
  if settings.mobius_sso_enabled and secrets.compare_digest(configured.rstrip("/"), settings.mobius_sso_issuer):
    return settings.mobius_sso_issuer
  if configured:
    try:
      configured = _validated_origin(configured, "MOBIUS_IDENTITY_ISSUER")
    except ValueError:
      return _MOBIUS_IDENTITY_ISSUER
  if (
    settings.mobius_sso_enabled
    and configured
    and secrets.compare_digest(configured, settings.mobius_sso_issuer)
  ):
    return settings.mobius_sso_issuer
  return _MOBIUS_IDENTITY_ISSUER


def _mobius_authorization_issuer() -> str:
  """Return the browser-facing issuer, with an override for test redirects."""
  return os.environ.get(
    "MOBIUS_IDENTITY_ISSUER", _MOBIUS_IDENTITY_ISSUER
  ).rstrip("/")


def _browser_cookie_secure() -> bool:
  """Mark browser handoff cookies Secure whenever this instance uses TLS."""
  return get_settings().frontend_origin.startswith("https://")


def _mobius_login_error_redirect() -> RedirectResponse:
  """Fail closed to the shell with no detail and drop the browser binding."""
  response = RedirectResponse(url="/shell/?mobius_login_error=1", status_code=303)
  response.headers["Cache-Control"] = "no-store"
  response.headers["Referrer-Policy"] = "no-referrer"
  response.delete_cookie(
    "mobius_login_state", path=_MOBIUS_CALLBACK_PATH
  )
  return response


def _mobius_account_selection_redirect() -> RedirectResponse:
  """Retry once through the launcher's explicit account-selection flow."""
  response = RedirectResponse(
    url="/api/auth/mobius/login/start?select_account=true", status_code=303,
  )
  response.headers["Cache-Control"] = "no-store"
  response.headers["Referrer-Policy"] = "no-referrer"
  response.delete_cookie(
    "mobius_login_state", path=_MOBIUS_CALLBACK_PATH
  )
  return response


def _mobius_account_mismatch_redirect() -> RedirectResponse:
  """Explain a mismatch after the explicit account chooser was already used."""
  response = RedirectResponse(
    url="/shell/?mobius_login_account_mismatch=1", status_code=303,
  )
  response.headers["Cache-Control"] = "no-store"
  response.headers["Referrer-Policy"] = "no-referrer"
  response.delete_cookie(
    "mobius_login_state", path=_MOBIUS_CALLBACK_PATH
  )
  return response


def _mobius_subject_fingerprint(subject: object) -> str:
  """Return a log-safe correlation key for an opaque account subject."""
  return hashlib.sha256(str(subject or "").encode("utf-8")).hexdigest()[:16]


def _mobius_enroll_error_redirect() -> RedirectResponse:
  """Fail closed to provider settings without exposing failure details."""
  response = RedirectResponse(
    url="/settings?section=ai-providers&mobius_enroll_error=1",
    status_code=303,
  )
  response.headers["Cache-Control"] = "no-store"
  response.headers["Referrer-Policy"] = "no-referrer"
  return response


def _decode_receipt_claims(receipt) -> dict:
  """Read the claims of an ``a.b.c`` enrollment receipt.

  The signature is deliberately NOT verified: trust already comes from the TLS +
  PKCE exchange that produced the receipt, which arrived over TLS from
  mobius.you in direct response to this flow's one-use code and code_verifier.
  This only base64url-decodes the middle segment as JSON claims.
  """
  if not isinstance(receipt, str):
    raise ValueError("receipt is not a string")
  segments = receipt.split(".")
  if len(segments) != 3:
    raise ValueError("receipt is not a three-segment token")
  middle = segments[1]
  padded = middle + "=" * (-len(middle) % 4)
  claims = json.loads(urlsafe_b64decode(padded.encode("ascii")))
  if not isinstance(claims, dict):
    raise ValueError("receipt claims are not an object")
  return claims


def _validate_mobius_receipt_claims(receipt: str, pending: dict) -> dict:
  """Decode a receipt and enforce the claims shared by both OAuth flows."""
  claims = _decode_receipt_claims(receipt)
  # A receipt is usable only for the canonical authority, runtime-enrollment
  # audience, and exact instance that owns the pending PKCE verifier.
  try:
    subject = claims["sub"]
    instance_id = claims["instance_id"]
    valid = (
      isinstance(subject, str)
      and bool(subject)
      and isinstance(instance_id, str)
      and isinstance(pending["instance_id"], str)
      and secrets.compare_digest(instance_id, pending["instance_id"])
      and isinstance(claims["iss"], str)
      and secrets.compare_digest(claims["iss"], _mobius_pinned_issuer())
      and claims["aud"] == _MOBIUS_RECEIPT_AUDIENCE
      and float(claims["exp"]) > time.time()
    )
  except (KeyError, TypeError, ValueError):
    valid = False
  if not valid:
    raise ValueError("receipt claims are invalid")
  return claims


async def _exchange_mobius_receipt(
  pending: dict, code: str,
) -> tuple[str, dict]:
  """Exchange a one-use code at the pinned issuer and validate its receipt."""
  if not code:
    raise ValueError("authorization code is missing")
  # The verifier is sent only to the pinned issuer, so an environment
  # mistake cannot redirect this bearer-equivalent secret to another origin.
  async with httpx.AsyncClient(timeout=15.0, follow_redirects=False) as client:
    exchange = await client.post(
      _mobius_pinned_issuer() + "/identity/token",
      json={
        "instance_id": pending["instance_id"],
        "code": code,
        "code_verifier": pending["verifier"],
        "redirect_uri": pending["redirect_uri"],
        "public_key_jwk": pending["public_key_jwk"],
      },
    )
    exchange.raise_for_status()
  body = exchange.json()
  receipt = body.get("enrollment_receipt") if isinstance(body, dict) else None
  if not isinstance(receipt, str):
    raise ValueError("enrollment receipt is missing")
  return receipt, _validate_mobius_receipt_claims(receipt, pending)


async def _complete_mobius_enrollment(
  db: Session, pending: dict, code: str,
) -> RedirectResponse:
  """Complete owner-initiated linking and persist its immutable subject."""
  receipt, claims = await _exchange_mobius_receipt(pending, code)
  subject = claims["sub"]
  owner = db.query(models.Owner).filter(
    models.Owner.username == pending["owner"]
  ).first()
  if owner is None:
    raise ValueError("OAuth owner does not exist")
  # An enrollment may initialize or confirm the binding, but this
  # unauthenticated callback can never rebind an owner to another account.
  if owner.sso_subject and not secrets.compare_digest(
    owner.sso_subject, subject
  ):
    return _mobius_enroll_error_redirect()

  try:
    await _mobius_broker_request(
      "POST", "/identity/enroll", {"receipt": receipt}
    )
  finally:
    # Even an uncertain enroll outcome may have linked the runtime.
    mobius_account_changed()
  # The conditional update preserves the same no-rebind invariant if the
  # owner row changes while the external enrollment request is in flight.
  updated = db.query(models.Owner).filter(
    models.Owner.id == owner.id,
    (
      models.Owner.sso_subject.is_(None)
      | (models.Owner.sso_subject == "")
      | (models.Owner.sso_subject == subject)
    ),
  ).update(
    {models.Owner.sso_subject: subject}, synchronize_session=False
  )
  if updated != 1:
    db.rollback()
    return _mobius_enroll_error_redirect()
  db.commit()
  return RedirectResponse(
    url="/settings?section=ai-providers&mobius_enroll_return=1",
    status_code=303,
  )


@router.get("/mobius/login/start")
@_limiter.limit("5/minute")
async def mobius_web_login_start(
  request: Request,
  select_account: bool = False,
  db: Session = Depends(get_db),
):
  """Begin the owner's mobius.you login as a plain top-level navigation.

  Unauthenticated by design: a browser navigation carries no bearer, and the
  flow only completes for the browser that also proves possession of the
  owner's mobius.you account — the PKCE receipt whose subject must equal the
  stored ``sso_subject``. A 303 to the authorization URL keeps the login button
  a plain link.
  """
  owner = db.query(models.Owner).first()
  if owner is None or owner.auth_mode != "mobius" or not owner.sso_subject:
    raise HTTPException(
      status_code=404, detail="mobius.you sign-in is not enabled."
    )
  # The shell navigates here automatically for a signed-out visitor, so a
  # broker or launcher failure must land on the retryable error screen rather
  # than a bare JSON page with no way back.
  try:
    identity = await _mobius_broker_request("GET", "/identity")
    # mobius.you only accepts the account-link callback path as the
    # redirect_uri (_valid_identity_redirect hardcodes it), so the login
    # rides the shared /provider/mobius/callback and is told apart there by
    # the browser-binding cookie.
    url, state = await _begin_mobius_pkce(
      identity, owner.username, select_account=select_account,
    )
  except Exception:
    log.warning("mobius login start failed", exc_info=True)
    return _mobius_login_error_redirect()
  response = RedirectResponse(url=url, status_code=303)
  # One-use browser binding: the callback requires this cookie to equal the
  # echoed state, so a callback link opened in a different browser cannot
  # complete the owner's login. Path-scoped to the callback and short-lived.
  response.set_cookie(
    "mobius_login_state",
    state,
    httponly=True,
    secure=_browser_cookie_secure(),
    samesite="lax",
    max_age=_MOBIUS_OAUTH_TTL_SECONDS,
    path=_MOBIUS_CALLBACK_PATH,
  )
  response.headers["Cache-Control"] = "no-store"
  response.headers["Referrer-Policy"] = "no-referrer"
  return response


async def _complete_mobius_web_login(
  db: Session,
  pending: dict,
  code: str,
):
  """Complete the owner's mobius.you login and hand a session to the browser.

  Reached from the shared /provider/mobius/callback once the browser-binding
  cookie proved this is the initiating browser. Trust comes from the TLS +
  PKCE exchange at mobius.you ``/identity/token``: the receipt binds this
  exact ``instance_id`` and the owner's mobius.you ``subject``. No token,
  code, or receipt is placed in a URL; every failure fails closed to
  ``/shell/?mobius_login_error=1`` with no detail.
  """
  owner = db.query(models.Owner).first()
  if owner is None or owner.auth_mode != "mobius" or not owner.sso_subject:
    return _mobius_login_error_redirect()

  receipt, claims = await _exchange_mobius_receipt(pending, code)
  same_subject = secrets.compare_digest(
    claims["sub"], owner.sso_subject
  )
  # Common receipt validation binds the issuer, audience, instance, and expiry;
  # this load-bearing check additionally binds login to the stored owner.
  if not same_subject:
    # Subjects are credentials-adjacent opaque identifiers, so log only stable
    # fingerprints. This makes an account migration distinguishable from a
    # connectivity failure without disclosing either identifier.
    log.warning(
      "mobius login subject mismatch stored=%s authenticated=%s",
      _mobius_subject_fingerprint(owner.sso_subject),
      _mobius_subject_fingerprint(claims["sub"]),
    )
    if not pending.get("select_account"):
      return _mobius_account_selection_redirect()
    return _mobius_account_mismatch_redirect()

  # Re-load and re-check the current row before minting any credential: a
  # host-side flip back to local (or a subject change) between the first check
  # and here must abort rather than issue a session.
  db.expire_all()
  owner = db.query(models.Owner).first()
  if (
    owner is None
    or owner.auth_mode != "mobius"
    or not owner.sso_subject
    or not secrets.compare_digest(str(claims["sub"]), owner.sso_subject)
  ):
    return _mobius_login_error_redirect()

  runtime_identity = await _mobius_broker_request("GET", "/identity")
  if runtime_identity.get("linked") is True:
    if not secrets.compare_digest(
      str(runtime_identity.get("subject") or ""), str(claims["sub"]),
    ):
      return _mobius_login_error_redirect()
  else:
    try:
      enrolled = await _mobius_broker_request(
        "POST", "/identity/enroll", {"receipt": receipt}
      )
    finally:
      mobius_account_changed()
    if (
      enrolled.get("linked") is not True
      or not secrets.compare_digest(
        str(enrolled.get("subject") or ""), str(claims["sub"]),
      )
    ):
      return _mobius_login_error_redirect()

  # The handoff PROVES a completed mobius.you login for this owner; it does not
  # carry the session token. A signed JWT is integrity-protected, not encrypted,
  # so an embedded token would be readable by anyone who captured the cookie.
  # /session mints the token fresh after a one-use check, so a captured or
  # replayed handoff cannot yield a durable session and a mode flip is honored.
  jti = secrets.token_urlsafe(24)
  now = now_naive_utc()
  db.query(models.MobiusLoginHandoffGrant).filter(
    models.MobiusLoginHandoffGrant.expires_at <= now,
  ).delete(synchronize_session=False)
  db.add(models.MobiusLoginHandoffGrant(
    token_hash=hashlib.sha256(jti.encode("utf-8")).hexdigest(),
    owner_id=owner.id,
    owner_epoch=owner.token_epoch,
    expires_at=now + timedelta(seconds=_MOBIUS_HANDOFF_TTL_SECONDS),
  ))
  db.commit()

  handoff = auth.create_access_token(
    {
      "scope": "mobius_login_handoff",
      "sub": owner.username,
      "jti": jti,
    },
    expires_delta=timedelta(seconds=_MOBIUS_HANDOFF_TTL_SECONDS),
  )
  response = RedirectResponse(url="/shell/?mobius_login=1", status_code=303)
  response.set_cookie(
    "mobius_login_handoff",
    handoff,
    httponly=True,
    secure=_browser_cookie_secure(),
    samesite="lax",
    max_age=_MOBIUS_HANDOFF_TTL_SECONDS,
    path=_MOBIUS_SESSION_PATH,
  )
  response.delete_cookie(
    "mobius_login_state", path=_MOBIUS_CALLBACK_PATH
  )
  response.headers["Cache-Control"] = "no-store"
  response.headers["Referrer-Policy"] = "no-referrer"
  return response


@router.post(
  _MOBIUS_SESSION_PATH.removeprefix(router.prefix),
  dependencies=[Depends(reject_cross_site)],
)
def consume_mobius_web_login_session(
  request: Request,
  db: Session = Depends(get_db),
):
  """Exchange the one-use handoff cookie for the owner session JWT.

  The token never travels in a URL; the SPA reads it from this same-site POST
  after the 303 landed it on ``/shell/?mobius_login=1``. The mode is re-checked
  so a host-side flip back to local between callback and consume denies it.
  """
  handoff = request.cookies.get("mobius_login_handoff", "")
  payload = auth.decode_access_token(handoff) if handoff else None
  jti = payload.get("jti") if payload else None
  if (
    not payload
    or payload.get("scope") != "mobius_login_handoff"
    or not jti
  ):
    raise HTTPException(status_code=401, detail="mobius.you sign-in expired.")
  now = now_naive_utc()
  token_hash = hashlib.sha256(jti.encode("utf-8")).hexdigest()
  grant = db.query(models.MobiusLoginHandoffGrant).filter(
    models.MobiusLoginHandoffGrant.token_hash == token_hash,
  ).first()
  if grant is None or grant.consumed_at is not None or grant.expires_at <= now:
    raise HTTPException(status_code=401, detail="mobius.you sign-in expired.")
  owner = (
    db.query(models.Owner)
    .filter(models.Owner.id == grant.owner_id)
    .first()
  )
  if (
    owner is None
    or owner.auth_mode != "mobius"
    or owner.token_epoch != grant.owner_epoch
    # Bytes, not str: compare_digest raises on a non-ASCII username.
    or not hmac.compare_digest(
      owner.username.encode("utf-8"),
      str(payload.get("sub") or "").encode("utf-8"),
    )
  ):
    raise HTTPException(status_code=401, detail="mobius.you sign-in expired.")
  # The conditional UPDATE is the one-use boundary. Two workers may both read
  # the row above, but only one can transition consumed_at from NULL.
  consumed = db.query(models.MobiusLoginHandoffGrant).filter(
    models.MobiusLoginHandoffGrant.id == grant.id,
    models.MobiusLoginHandoffGrant.consumed_at.is_(None),
    models.MobiusLoginHandoffGrant.expires_at > now,
  ).update(
    {models.MobiusLoginHandoffGrant.consumed_at: now},
    synchronize_session=False,
  )
  if consumed != 1:
    db.rollback()
    raise HTTPException(status_code=401, detail="mobius.you sign-in expired.")
  db.commit()
  access_token = auth.create_access_token(
    {"sub": owner.username}, token_epoch=owner.token_epoch
  )
  response = JSONResponse(
    {"access_token": access_token, "token_type": "bearer"}
  )
  response.delete_cookie(
    "mobius_login_handoff", path=_MOBIUS_SESSION_PATH
  )
  response.headers["Cache-Control"] = "no-store"
  return response


async def _watch_codex_login(proc):
  """Background task that awaits proc.wait() and stores the result."""
  await proc.wait()
  if proc.returncode == 0:
    # The CLI has written its sign-in; refresh pickers before the status poll
    # reports completion so the UI never refetches the pre-sign-in fallback.
    await _provider_signin_changed("codex")
  # Only update if this proc is still the active one -- a newer
  # login may have replaced it.
  if _codex_login_procs.get("active") is proc:
    _codex_login_status["result"] = (
      "complete" if proc.returncode == 0 else "failed"
    )
    _codex_login_procs.pop("active", None)


@router.post(
  "/provider/codex/login", dependencies=[Depends(reject_cross_site)],
)
async def codex_login_start(
  _: models.Owner = Depends(get_current_owner_for_lifecycle_control),
):
  """Starts codex login --device-auth and returns the URL + code."""
  async with _provider_login_locks["codex"]:
    return await _start_codex_login()


async def _start_codex_login():
  # Kill any existing login process before starting a new one.
  old_proc = _codex_login_procs.pop("active", None)
  if old_proc and old_proc.returncode is None:
    old_proc.kill()
    try:
      await asyncio.wait_for(old_proc.wait(), timeout=2.0)
    except asyncio.TimeoutError:
      pass

  settings = get_settings()
  codex_home = str(Path(settings.data_dir) / "cli-auth" / "codex")
  Path(codex_home).mkdir(parents=True, exist_ok=True)

  env = dict(os.environ)
  env["CODEX_HOME"] = codex_home

  proc = await asyncio.create_subprocess_exec(
    "codex", "login", "--device-auth",
    stdin=asyncio.subprocess.DEVNULL,
    stdout=asyncio.subprocess.PIPE,
    stderr=asyncio.subprocess.STDOUT,  # merge stderr into stdout
    env=env,
  )

  # Read until we see the device code or EOF.
  output = ""
  try:
    async with asyncio.timeout(15):
      while True:
        line = await proc.stdout.readline()
        if not line:
          break
        output += line.decode("utf-8", errors="replace")
        if banner_has_code(output):
          break
  except asyncio.TimeoutError:
    proc.kill()
    try:
      await asyncio.wait_for(proc.wait(), timeout=2.0)
    except asyncio.TimeoutError:
      pass
    log.warning("codex login timed out, output: %s", output[:500])
    raise HTTPException(500, "Codex login timed out")

  parsed = parse_login_banner(output)
  if parsed is None:
    proc.kill()
    try:
      await asyncio.wait_for(proc.wait(), timeout=2.0)
    except asyncio.TimeoutError:
      pass
    log.warning(
      "Could not parse device code from codex output: %s",
      output[:500],
    )
    raise HTTPException(500, "Could not parse device code")

  _codex_login_procs["active"] = proc
  _codex_login_status.pop("result", None)
  asyncio.create_task(_watch_codex_login(proc))

  return parsed


@router.get("/provider/codex/status")
async def codex_login_status_view(
  _: models.Owner = Depends(get_current_owner),
):
  """Returns the device-auth login status (for frontend polling)."""
  if "active" not in _codex_login_procs:
    result = _codex_login_status.pop("result", None)
    if result:
      return {"status": result}
    return {"status": "none"}
  return {"status": "pending"}


@router.post(
  "/provider/{provider_id}/disconnect", dependencies=[Depends(reject_cross_site)],
)
async def provider_disconnect(
  provider_id: str,
  _: models.Owner = Depends(get_current_owner_for_lifecycle_control),
):
  """Sign out locally; never remove chats, provider settings, or other accounts."""
  from app.providers import disconnect_provider

  if provider_id not in _provider_login_locks:
    raise HTTPException(400, "Manage this connection in its owning app.")
  async with _provider_login_locks[provider_id]:
    if provider_id == "claude":
      global _active_pkce
      _active_pkce = None
    elif provider_id == "codex":
      proc = _codex_login_procs.get("active")
      if proc and proc.returncode is None:
        proc.kill()
        try:
          await asyncio.wait_for(proc.wait(), timeout=2.0)
        except asyncio.TimeoutError:
          raise HTTPException(409, "Sign-in is still stopping. Try disconnecting again.")
      _codex_login_procs.pop("active", None)
      _codex_login_status.clear()
    try:
      await disconnect_provider(get_settings().data_dir, provider_id)
    except (OSError, ValueError):
      log.exception("Could not remove %s provider sign-in", provider_id)
      raise HTTPException(500, "Could not disconnect. Your connection has not been confirmed removed.")
    await _provider_signin_changed(provider_id)
  return {"ok": True}
