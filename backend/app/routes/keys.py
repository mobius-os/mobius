"""Keys: the owner's vault, the agent's reveal, and the app handshake.

- The owner and the owner's top-level agents manage keys in Settings › Keys.
  Only the owner's own input lets an app use a key, reach more sites or
  switch back on after a pause (approving its request, adding it to a key,
  widening its sites), or lets the owner and agents send a key to more
  sites, so an agent can never widen where a key goes.
- The owner and the owner's top-level agents may read a key's value, unless
  the key's Agents switch is off. Delegated helpers only borrow.
- An app never receives a value. It asks once for a key by name
  (``POST /api/keys/requests``); after the owner approves, it sends requests
  through ``/api/keys/use/<key>/<host>/<path>`` with its own app token, and
  the vault adds the key on the way out. This route attests which app is
  calling from that token (its id and installation), so an app cannot borrow
  another app's grant, nor one given to an earlier app with the same id.
- A key can be locked with the owner's vault password, and once one is set
  every new key starts locked. Anyone who manages keys may lock one; only the
  owner's own session unlocks it (for an hour, or for good, in Settings or on
  an agent's Unlock card) or sets the password, and agents never read a
  locked key.
- On a deployment mobius.you manages, a forgotten vault password can be
  reset with a code the owner's account emails (``/lock/recovery``; a
  self-hosted Möbius reports ``managed_only``): the vault keeps one share of a
  recovery key, the account the other. Email reset is always on there: the
  owner's own session sets it up whenever it gives the vault password, and
  only that session asks for a code or resets with one.
- A top-level agent that needs a key on a new site asks with the
  ``request_key`` control, which saves an owner card in its chat; the owner
  answers there or in Settings › Keys, which lists every waiting request.
- A key sent as a sign-in (``oauth2_refresh``) is signed in and out through
  ``/api/keys/<name>/oauth2``: an app that may use it finishes the provider's
  consent there, and the vault keeps the refresh token.

Validation and storage belong to the vault; this module authenticates callers
and relays.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
from urllib.parse import quote, urlencode, urljoin

from fastapi import APIRouter, BackgroundTasks, Body, Depends, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from app import activity, key_vault, models, push
from app.database import get_db
from app.deps import (
  Principal, get_current_owner, get_principal, is_owner_input_principal,
  refuse_app_agent, reject_cross_site, require_installation_owner_control,
)
from app.resource_access import authorized_app_nonce
from app.response_policy import serves_platform_code
from app.routes import identity as account

log = logging.getLogger(__name__)


def _installation_owner(principal: Principal = Depends(get_principal)) -> None:
  require_installation_owner_control(principal)


router = APIRouter(prefix="/api/keys", tags=["keys"])
# The owner and top-level agents; never an app, a guest or a delegated helper.
owner_only = [Depends(get_current_owner), Depends(_installation_owner)]

MAX_USE_BODY = 10 * 1024 * 1024
# Möbius's own credentials and routing must never travel to a third party.
# Neither may headers some servers read as the real method or path: the vault
# checks the wire method and path (it drops these too).
_DROPPED_REQUEST_HEADERS = frozenset({
  "authorization", "cookie", "host", "content-length", "transfer-encoding",
  "connection", "origin", "referer", "forwarded", "x-real-ip",
  "x-http-method-override", "x-http-method", "x-method-override",
  "x-original-url", "x-rewrite-url", "x-override-url",
})
# A third party's answer is served from this origin, so only headers that
# describe its content pass. Anything else could act on the origin itself
# (cookies, Clear-Site-Data, Refresh, Link preloads, CORS, framing).
_RELAYED_RESPONSE_HEADERS = frozenset({
  "content-type", "content-language", "content-disposition", "etag",
  "last-modified", "expires", "vary", "retry-after",
})
# Rate-limit families, and what the vault itself says (it drops the site's
# own X-Vault-* headers). An app frame is an opaque origin, so of everything
# relayed it reads only the CORS-safelisted headers and those main.py's CORS
# setup exposes (named one by one: CORS has no prefixes); services and jobs
# read them all.
_RELAYED_RESPONSE_PREFIXES = ("ratelimit", "x-ratelimit-", "x-vault-")
_SHARED_BROWSER_REFUSAL = "Shared browser access cannot use keys."
_ASK_FOR_SITES = (
  "Only the owner adds sites a key is sent to. Ask with the request_key tool "
  "(key, reason, sites); the owner answers its card in your chat."
)
# An HTTP header name (RFC 9110 token).
_HEADER_NAME = re.compile(rb"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")


@contextlib.contextmanager
def vault_outcomes_as_http():
  """Answer the vault's outcomes as HTTP: 503 when it is not running or
  closed without an answer, 504 when it (usually the site) was too slow,
  and its own refusals as it gave them (429 busy, 500 when it could not
  write its files or decrypt a key, ...)."""
  try:
    yield
  except key_vault.VaultUnavailable as exc:
    raise HTTPException(503, str(exc)) from exc
  except key_vault.VaultTimeout as exc:
    raise HTTPException(504, str(exc)) from exc
  except key_vault.VaultRefused as exc:
    # A refusal's code, which callers act on (``not_signed_in``), is passed on too.
    detail = {"code": exc.code, "message": exc.reason} if exc.code else exc.reason
    raise HTTPException(exc.status, detail) from exc


async def _relay(method: str, path: str, payload: dict | None = None, *, caller: str | None = None) -> dict:
  with vault_outcomes_as_http():
    return await key_vault.vault_call(method, path, payload, caller=caller)


def _is_agent(principal: Principal) -> bool:
  return principal.chat_id is not None or principal.delegation_id is not None


def _caller(principal: Principal) -> str:
  """The identity the vault acts for, taken from the caller's own token.

  A shared-browser guest never uses keys, nor does anything it started,
  including an app token it minted.
  """
  if principal.browser is not None:
    raise HTTPException(403, _SHARED_BROWSER_REFUSAL)
  if principal.app_id is not None:
    # The installation of the row the token was checked against, never one
    # read afterwards: by then the id may belong to an app that reused it.
    if principal.app_install_id is None:
      raise HTTPException(401, "App token is not bound to an installation.")
    return key_vault.app_caller(principal.app_id, principal.app_install_id)
  if principal.scope != "owner":
    raise HTTPException(403, "This credential cannot use keys.")
  if _is_agent(principal):
    return f"agent:{principal.chat_id}" if principal.chat_id else "agent"
  return "owner" if is_owner_input_principal(principal) else "agent"


def reader_caller(principal: Principal) -> str:
  """The caller a key's value is revealed to: the owner or a top-level agent.

  Apps borrow instead, and so do delegated helpers: the owner keeps values
  out of work an agent hands off.
  """
  if principal.app_id is not None:
    raise HTTPException(403, "Apps cannot read key values. Ask for the key and use it through /api/keys/use.")
  if principal.delegation_id is not None:
    raise HTTPException(
      403, "Delegated helpers cannot read key values. Use the key through /api/keys/use instead.",
    )
  return _caller(principal)


def _agent_changes(existing: dict, body: dict) -> list[str]:
  """What an agent's save changes that could redirect a key's use.

  Agents never widen a key's grants (``put_key`` refuses that), so only the
  value and how it is sent are left to tell the owner about.
  """
  changes = []
  if body.get("value") is not None:
    changes.append("replaced its value")
  items = [item for item in body.get("parts") or [] if isinstance(item, dict)]
  replaced = [item.get("name") for item in items if item.get("value") is not None]
  if replaced:
    changes.append(f"replaced {', '.join(map(str, replaced))}")
  shown = [item.get("name") for item in items if item.get("secret") is False]
  if shown:
    changes.append(f"made {', '.join(map(str, shown))} not secret")
  if body.get("remove_parts"):
    changes.append(f"removed {', '.join(map(str, body['remove_parts']))}")
  if body.get("inject") is not None and key_vault.stored_slot(body["inject"]) != existing["inject"]:
    changes.append("changed how it is sent")
  return changes


# -- the owner's view ---------------------------------------------------------

@router.get("", dependencies=owner_only)
async def list_keys(db: Session = Depends(get_db)) -> dict:
  try:
    keys = (await key_vault.vault_call("GET", "/keys"))["keys"]
    requests = (await key_vault.vault_call("GET", "/requests"))["requests"]
    lock = await key_vault.vault_call("GET", "/lock")
    available = True
  except (key_vault.VaultUnavailable, key_vault.VaultTimeout):
    keys, requests, lock, available = [], [], None, False
  except key_vault.VaultRefused as exc:
    raise HTTPException(exc.status, exc.reason) from exc
  _name_request_chats(db, requests)
  # ``lock``: whether a vault password is set and how long one unlock lasts.
  return {"available": available, "keys": keys, "requests": requests, "lock": lock}


def _name_request_chats(db: Session, requests: list[dict]) -> None:
  """Give each agent request its chat's title (``chat_title``), or None when
  that chat is gone, so Settings › Keys can say where it was asked."""
  chat_ids = {request["chat_id"] for request in requests if request.get("chat_id")}
  titles = dict(db.query(models.Chat.id, models.Chat.title).filter(
    models.Chat.id.in_(chat_ids), models.Chat.deleted_at.is_(None),
  ).all()) if chat_ids else {}
  for request in requests:
    chat_id = request.get("chat_id")
    if chat_id:
      request["chat_title"] = (titles[chat_id] or "Untitled chat") if chat_id in titles else None


@router.get("/usage", dependencies=owner_only)
async def key_usage(
  key: str | None = Query(None, max_length=64),
  limit: int = Query(50, ge=1, le=500),
) -> dict:
  params = {"limit": limit, **({"key": key} if key else {})}
  return await _relay("GET", f"/usage?{urlencode(params)}")


@router.put("/lock/password", dependencies=[*owner_only, Depends(reject_cross_site)])
async def set_lock_password(
  background: BackgroundTasks, body: dict = Body(...), principal: Principal = Depends(get_principal),
) -> dict:
  """Set or change the vault password: the owner's own input only, so the
  password is typed nowhere an agent wrote. A change (with
  ``current_password``) keeps the lock and its email reset; replacing the
  lock (``replace``, only while no key is locked) drops the old email reset,
  so the account's share, which opens nothing then, is removed too. Either
  way the new password then sets email reset up where it isn't
  (``_keep_recovery_on``)."""
  _refuse_unless_owners_own_input(principal, _ONLY_YOU_UNLOCK)
  allowed = {k: body[k] for k in ("password", "current_password", "replace") if k in body}
  caller = _caller(principal)
  async with vault_recovery_changes:
    had_recovery = (await _relay("GET", "/lock")).get("recovery") is True
    lock = await _relay("PUT", "/lock/password", allowed, caller=caller)
    if had_recovery and lock.get("recovery") is not True:
      # Best effort: status removes it later if the account is out of reach.
      with contextlib.suppress(HTTPException):
        await _reconcile(caller)
  background.add_task(_keep_recovery_on, body.get("password"), caller)
  return lock


@router.post("/lock/check", dependencies=[*owner_only, Depends(reject_cross_site)])
async def check_lock_password(
  background: BackgroundTasks, body: dict = Body(...), principal: Principal = Depends(get_principal),
) -> dict:
  """Check the vault password before Settings › Keys opens. A screen lock for
  the owner's own session: agents never use those pages, and locked keys are
  what keeps values from them. The right password also sets email reset up
  where it isn't yet (a lock from before email reset existed)."""
  _refuse_unless_owners_own_input(principal, _ONLY_YOU_UNLOCK)
  caller = _caller(principal)
  checked = await _relay("POST", "/lock/check", {"password": body.get("password")}, caller=caller)
  background.add_task(_keep_recovery_on, body.get("password"), caller)
  return checked


# -- email reset of the vault password -----------------------------------------
#
# The vault splits a random recovery key R = A XOR B: it keeps A and a wrap of
# the lock under R, and hands out B once, which this server gives the owner's
# mobius.you account (by this managed deployment's instance credential). A
# code the account emails gets B back; the vault then sets the new password
# and makes a fresh split, whose B this server hands over again. Codes,
# passwords and shares are never logged.
#
# Each split has a generation, which the account keeps as its share's
# revision. Every write to the account names the revision it replaces or
# removes, and the account makes it only while it still holds that revision,
# so a write this server stopped waiting for can land late without undoing a
# newer one: revisions are never reused. Whenever this server learns which
# revision the account holds it tells the vault (``/lock/recovery/account``),
# which confirms that split; email reset is on while the account holds the
# confirmed split's revision. When the two disagree they are matched again
# (``_reconcile``) by reading, never by overwriting: a share the account holds
# of a split the vault dropped is removed by exactly that revision. Every
# change to either half runs under ``vault_recovery_changes``, one at a time.

_ONLY_YOU_RESET = "Only you can set up or use the vault password's email reset, from Settings › Keys."
# For now email reset is offered only on deployments mobius.you manages: each
# holds its own instance credential, so its share is bound to exactly one
# Möbius. A self-hosted Möbius, linked to an account or not, has none.
_RECOVERY_REASONS = {
  "managed_only": (409, "Email reset is available on Möbius deployments managed by mobius.you."),
  "unavailable": (503, "The Möbius account service can't be reached right now. Try again shortly."),
}
_RECOVERY_CHANGED = "Email reset changed while it was being turned on. Try again."
_UPLOAD_UNCONFIRMED = ("Your Möbius account didn't confirm it took its half in time, so email reset isn't "
                       "confirmed yet. Try again shortly; anything that worked before still does.")
_VAULT_SILENT = ("The vault didn't answer, so your password may or may not have changed. Try the new "
                 "password; if it doesn't open your keys, ask for a new code: email reset still works.")
_SHARE = re.compile(r"[A-Za-z0-9_-]{43}")
_VAULT_ERRORS = (key_vault.VaultUnavailable, key_vault.VaultTimeout, key_vault.VaultRefused)
_MAX_EMAIL_HINT = 320
_MAX_REVISION = 64
# How many times one change reads the account again after a write it named
# a revision for found a newer one (a late write landing meanwhile).
_RECONCILE_READS = 3

# One change to the vault's email reset at a time (turning it on or off, a
# reset, a new lock): each changes the vault's half and then the account's,
# and each names the account revision it read.
vault_recovery_changes = asyncio.Lock()


def _recovery_refusal(reason: str) -> HTTPException:
  status, message = _RECOVERY_REASONS.get(reason, _RECOVERY_REASONS["unavailable"])
  return HTTPException(status, {"code": reason, "message": message})


def _account_json(response) -> dict:
  try:
    payload = response.json()
  except ValueError:
    return {}
  return payload if isinstance(payload, dict) else {}


def _account_detail(response, fallback: str) -> str:
  detail = _account_json(response).get("detail")
  return detail if isinstance(detail, str) and detail.strip() and len(detail) <= 300 else fallback


def _email_hint(payload: dict) -> str | None:
  hint = payload.get("email_hint")
  return hint if isinstance(hint, str) and 0 < len(hint) <= _MAX_EMAIL_HINT else None


def _is_revision(value) -> bool:
  return isinstance(value, str) and 0 < len(value) <= _MAX_REVISION


def _revision_conflict(response) -> bool:
  """Whether the account refused a write because it holds another revision."""
  return response.status_code == 409 and _account_json(response).get("code") == "revision_conflict"


async def _recovery_remote(method: str, suffix: str = "", body=None):
  try:
    return await account.vault_recovery_remote(method, suffix, json=body)
  except account.VaultRecoveryUnavailable as exc:
    raise _recovery_refusal(exc.reason) from None


async def _account_recovery() -> tuple[dict | None, str | None]:
  """The account's answer about its share (``enabled``, ``email_hint``,
  ``revision``), or None and why it can't hold one now."""
  try:
    response = await account.vault_recovery_remote("GET")
  except account.VaultRecoveryUnavailable as exc:
    return None, exc.reason
  if response.status_code != 200:
    # An account service without email reset yet answers 404.
    return None, "unavailable"
  payload = _account_json(response)
  revision = payload.get("revision")
  if "revision" not in payload or not (revision is None or _is_revision(revision)):
    # One from before revisions can't fence a late write.
    return None, "unavailable"
  return payload, None


async def _upload_share(share: str, revision, replaces) -> tuple[str, dict | str | None]:
  """Hand B, as ``revision``, to the owner's account in place of revision
  ``replaces``: ``taken`` with its answer; ``conflict`` (it holds another
  revision now, and wrote nothing); ``refused`` (it wrote nothing) with the
  reason to give; or ``unknown`` (no answer: it may still take it later,
  while it holds ``replaces``)."""
  body = {"share": share, "revision": revision, "replaces": replaces}
  try:
    response = await account.vault_recovery_remote("PUT", "/share", json=body)
  except account.VaultRecoveryUnavailable as exc:
    # ``unavailable`` covers a timeout and a 5xx, which may have written it.
    return ("unknown" if exc.reason == "unavailable" else "refused"), exc.reason
  if response.status_code == 200:
    return "taken", {**_account_json(response), "revision": revision}
  if _revision_conflict(response):
    return "conflict", None
  log.warning("vault email reset: the account service refused the share (%s)", response.status_code)
  return "refused", "unavailable"


async def _confirm(revision, caller: str) -> dict | None:
  """Tell the vault the account took split ``revision``'s B: its lock
  status, or None when the vault is down."""
  try:
    return await key_vault.vault_call(
      "POST", "/lock/recovery/account", {"revision": revision, "held": True}, caller=caller,
    )
  except _VAULT_ERRORS:
    return None


async def _drop_split(share: str, caller: str) -> None:
  """The account wrote split ``share``'s B nowhere: the vault drops that
  split alone, so whatever worked before still does (best effort: a split
  left behind goes once the account is seen holding another)."""
  with contextlib.suppress(*_VAULT_ERRORS):
    await key_vault.vault_call("DELETE", "/lock/recovery", {"share": share}, caller=caller)


async def _reconcile(caller: str) -> tuple[dict, dict | None, str | None, bool]:
  """Match the two halves (with ``vault_recovery_changes`` held): read which
  revision the account holds and tell the vault, which confirms the split
  of that generation and lets go of those whose upload can no longer land.
  A share of a split the vault dropped (turned off or replaced while the
  account was out of reach, or a late upload of one) opens nothing: it is
  removed by exactly that revision, so a newer share never is. Returns the
  vault's lock status, the account's answer (None, and why, when there is
  none), and whether a share that opens nothing may be left at the account."""
  for _ in range(_RECONCILE_READS):
    payload, reason = await _account_recovery()
    if payload is None:
      return await _relay("GET", "/lock"), None, reason, reason == "unavailable"
    lock = await _relay("POST", "/lock/recovery/account",
                        {"revision": payload.get("revision"), "held": payload.get("enabled") is True}, caller=caller)
    forget = lock.get("forget")
    if not isinstance(forget, str):
      return lock, payload, None, False
    try:
      response = await account.vault_recovery_remote("DELETE", "/share", json={"revision": forget})
    except account.VaultRecoveryUnavailable as exc:
      return lock, payload, None, exc.reason == "unavailable"
    if response.status_code in (200, 204, 404):
      return lock, {**payload, "enabled": False}, None, False
    if not _revision_conflict(response):
      log.warning("vault email reset: the account service kept a share that opens nothing (%s)",
                  response.status_code)
      return lock, payload, None, True
    # A late write landed meanwhile: read again rather than remove a share
    # this server didn't mean to.
  return lock, payload, None, True


def _status(lock: dict, payload: dict | None, reason: str | None) -> dict:
  """``configured``: the vault keeps its half (so Turn off works even while
  the account is out of reach); ``enabled``: the account holds the share of
  the split the vault confirmed, by revision, so the two halves match."""
  configured = lock.get("recovery") is True
  if payload is None:
    return {"available": False, "enabled": False, "configured": configured, "email_hint": None,
            "reason": reason}
  confirmed = lock.get("recovery_generation")
  return {
    "available": True,
    "enabled": payload.get("enabled") is True and _is_revision(confirmed) and payload.get("revision") == confirmed,
    "configured": configured,
    "email_hint": _email_hint(payload),
    "reason": None,
  }


async def _recovery_status(caller: str) -> dict:
  # A setup the owner's password just started finishes first, so the page
  # it opened reads what it did.
  async with vault_recovery_changes:
    pass
  lock = await _relay("GET", "/lock")
  payload, reason = await _account_recovery()
  if payload is not None and payload.get("enabled") is True and payload.get("revision") != lock.get(
    "recovery_generation",
  ):
    # The account holds a share the vault hasn't confirmed: a late upload
    # that landed, or one of a split dropped while the account was out of
    # reach (it opens nothing). Match them.
    async with vault_recovery_changes:
      lock, payload, reason, _ = await _reconcile(caller)
  return _status(lock, payload, reason)


async def _turn_on_recovery(password, caller: str) -> dict:
  """Turn email reset on with the vault password (with
  ``vault_recovery_changes`` held): the vault splits, the account keeps B
  in place of the revision it held, and the vault records that it does.
  Answers the status, or raises why it couldn't."""
  lock, payload, reason, _ = await _reconcile(caller)
  if payload is None:
    raise _recovery_refusal(reason)
  # A fresh split only when the account doesn't hold the confirmed one.
  replace = not _status(lock, payload, None)["enabled"]
  split = await _relay("POST", "/lock/recovery", {
    "password": password, "replace": replace, "replaces": payload.get("revision"),
  }, caller=caller)
  share = split.get("share")
  if share is None and split.get("recovery_handed_over") is True:
    return _status(split, payload, None)
  if not isinstance(share, str):
    raise _recovery_refusal("unavailable")
  generation = split.get("generation")
  outcome, answer = await _upload_share(share, generation, payload.get("revision"))
  if outcome in ("refused", "conflict"):
    await _drop_split(share, caller)
  if outcome == "refused":
    raise _recovery_refusal(answer)
  if outcome == "conflict":
    lock, payload, reason, _ = await _reconcile(caller)
    status = _status(lock, payload, reason)
    if status["enabled"]:
      return status
    raise HTTPException(409, _RECOVERY_CHANGED)
  if outcome == "unknown":
    raise HTTPException(503, {"code": "unavailable", "message": _UPLOAD_UNCONFIRMED})
  lock = await _confirm(generation, caller)
  if lock is None:
    # The account took B; the vault keeps the split until it hears so.
    raise HTTPException(409, _RECOVERY_CHANGED)
  return _status(lock, answer, None)


async def _keep_recovery_on(password, caller: str) -> None:
  """Email reset is always on where this Möbius can keep it: whenever the
  owner's own session proves the vault password (setting or changing it,
  opening Settings › Keys, unlocking a key), a lock without a confirmed
  split gets one. It runs after the answer is sent, so a slow or absent
  account never holds up the owner, and it is best effort: a self-hosted
  Möbius has nowhere to keep a share, and an account out of reach is tried
  again at the next password. A lock whose split is confirmed is left as it
  is, without asking the account."""
  if not isinstance(password, str) or not password:
    return
  # Taken first, so a status read the page makes next waits for this setup.
  async with vault_recovery_changes:
    try:
      lock = await _relay("GET", "/lock")
      if lock.get("password_set") and not lock.get("recovery_handed_over"):
        await _turn_on_recovery(password, caller)
    except HTTPException as exc:
      # A self-hosted Möbius (``managed_only``) has nowhere to keep a share.
      if not (isinstance(exc.detail, dict) and exc.detail.get("code") == "managed_only"):
        log.info("vault email reset: not set up this time (%s)", exc.status_code)


@router.get("/lock/recovery", dependencies=[*owner_only, Depends(reject_cross_site)])
async def read_lock_recovery(principal: Principal = Depends(get_principal)) -> dict:
  """Whether the vault password can be reset by an emailed code here, and
  whether it is on (``reason`` says why it is unavailable; ``configured``
  whether the vault keeps its half)."""
  _refuse_unless_owners_own_input(principal, _ONLY_YOU_RESET)
  return await _recovery_status(_caller(principal))


@router.post("/lock/recovery", dependencies=[*owner_only, Depends(reject_cross_site)])
async def turn_on_lock_recovery(
  body: dict = Body(...), principal: Principal = Depends(get_principal),
) -> dict:
  """Turn email reset on with the vault password: the vault splits, the
  account keeps B in place of the revision it held, and the vault records
  that it does. While email reset works already, a repeated or stale Turn
  on changes nothing. If the account refuses B, the vault drops that split
  alone; if it holds a newer revision than the one read, it is read again
  rather than overwritten; if it doesn't answer, the split stays
  unconfirmed (it may still take B), and whatever worked before keeps
  working either way."""
  _refuse_unless_owners_own_input(principal, _ONLY_YOU_RESET)
  caller = _caller(principal)
  async with vault_recovery_changes:
    return await _turn_on_recovery(body.get("password"), caller)


@router.delete("/lock/recovery", dependencies=[*owner_only, Depends(reject_cross_site)])
async def turn_off_lock_recovery(
  body: dict = Body(...), principal: Principal = Depends(get_principal),
) -> dict:
  """Turn email reset off with the vault password: the vault drops its wrap
  (so the account's share opens nothing), then the account forgets B, by
  its exact revision. That works while the account is out of reach too:
  its share, which opens nothing by then, is removed once it answers
  (``account_cleanup_pending``)."""
  _refuse_unless_owners_own_input(principal, _ONLY_YOU_RESET)
  caller = _caller(principal)
  async with vault_recovery_changes:
    lock = await _relay("DELETE", "/lock/recovery", {"password": body.get("password")}, caller=caller)
    try:
      lock, payload, reason, pending = await _reconcile(caller)
    except HTTPException:
      # Off already; the share is removed once both answer again.
      payload, reason, pending = None, "unavailable", True
  return {**_status(lock, payload, reason), "account_cleanup_pending": pending}


@router.post("/lock/recovery/code", dependencies=[*owner_only, Depends(reject_cross_site)])
async def send_lock_recovery_code(principal: Principal = Depends(get_principal)) -> dict:
  """Ask the owner's account to email a reset code, only while its share
  is the one the vault confirmed (by revision), so a code always matches."""
  _refuse_unless_owners_own_input(principal, _ONLY_YOU_RESET)
  lock = await _relay("GET", "/lock")
  if not lock.get("recovery_handed_over"):
    raise HTTPException(409, "Email reset is not turned on for this Möbius.")
  payload, reason = await _account_recovery()
  if payload is None:
    raise _recovery_refusal(reason)
  if not _status(lock, payload, None)["enabled"]:
    raise HTTPException(409, "Email reset is not turned on for this Möbius.")
  response = await _recovery_remote("POST", "/code")
  if response.status_code in (404, 429):
    raise HTTPException(response.status_code, _account_detail(
      response, "Email reset is not turned on for this Möbius." if response.status_code == 404
      else "Too many codes asked for. Try again later."))
  # 202: the account queued the email but its provider hasn't taken it yet;
  # it keeps trying while the code is valid.
  if response.status_code not in (200, 202):
    raise _recovery_refusal("unavailable")
  payload = _account_json(response)
  expires_in = payload.get("expires_in")
  return {"email_hint": _email_hint(payload),
          "expires_in": expires_in if isinstance(expires_in, int) and expires_in > 0 else None,
          "delayed": response.status_code == 202}


def _reset_code(body: dict) -> str:
  """The emailed 8-digit code, spaces and dashes ignored, or a 400."""
  code = re.sub(r"[\s-]", "", body.get("code")) if isinstance(body.get("code"), str) else ""
  if not re.fullmatch(r"[0-9]{8}", code):
    raise HTTPException(400, "Enter the 8-digit code from the email.")
  return code


def _refuse_a_wrong_code(response) -> None:
  """The account's answer to a wrong (403) or burned (429) code, as ours.
  Checking and redeeming spend the same 5 tries a code."""
  if response.status_code == 403:
    attempts = _account_json(response).get("attempts_left")
    raise HTTPException(403, {
      "code": "wrong_code",
      "message": _account_detail(response, "That code is wrong or has expired."),
      "attempts_left": attempts if isinstance(attempts, int) and attempts >= 0 else 0,
    })
  if response.status_code == 429:
    raise HTTPException(429, {"code": "too_many_attempts",
                              "message": _account_detail(response, "Too many attempts. Ask for a new code.")})


@router.post("/lock/recovery/check", dependencies=[*owner_only, Depends(reject_cross_site)])
async def check_lock_recovery_code(
  body: dict = Body(...), principal: Principal = Depends(get_principal),
) -> dict:
  """Check the emailed code before the new password is asked for. The
  account checks it without spending it (a wrong one spends one of the
  code's 5 tries, as a reset's does) and releases nothing; the reset then
  redeems it. ``checked`` is false when the account can't check codes yet
  (an older mobius.you): the reset still checks it."""
  _refuse_unless_owners_own_input(principal, _ONLY_YOU_RESET)
  code = _reset_code(body)
  lock = await _relay("GET", "/lock")
  if not lock.get("recovery_handed_over"):
    raise HTTPException(409, "Email reset is not turned on for this Möbius.")
  response = await _recovery_remote("POST", "/check", {"code": code})
  _refuse_a_wrong_code(response)
  if response.status_code == 404:
    return {"ok": True, "checked": False, "expires_in": None}
  if response.status_code != 200:
    raise _recovery_refusal("unavailable")
  expires_in = _account_json(response).get("expires_in")
  return {"ok": True, "checked": True,
          "expires_in": expires_in if isinstance(expires_in, int) and expires_in >= 0 else None}


@router.post("/lock/recovery/reset", dependencies=[*owner_only, Depends(reject_cross_site)])
async def reset_lock_password(
  body: dict = Body(...), principal: Principal = Depends(get_principal),
) -> dict:
  """Reset the vault password with the emailed 8-digit code: the account
  hands back B and its revision (burning the code), the vault sets the new
  password and splits afresh, and the new B replaces that revision at the
  account. If that last step fails the password is still reset, and the
  used B keeps resetting until a successor reaches the account
  (``recovery_enabled`` says whether a code works). A failure before the
  vault resets costs only the code."""
  _refuse_unless_owners_own_input(principal, _ONLY_YOU_RESET)
  caller = _caller(principal)
  code = _reset_code(body)
  password = body.get("password")
  async with vault_recovery_changes:
    lock = await _relay("GET", "/lock")
    # Checked before the code is spent, so a typo never costs one.
    minimum = lock.get("min_password") or 10
    if not isinstance(password, str) or not minimum <= len(password) <= 1024:
      raise HTTPException(400, f"Use a vault password of {minimum} to 1024 characters.")
    if not lock.get("recovery_handed_over"):
      raise HTTPException(409, "Email reset is not turned on for this Möbius.")

    response = await _recovery_remote("POST", "/redeem", {"code": code})
    _refuse_a_wrong_code(response)
    if response.status_code == 404:
      raise HTTPException(409, _account_detail(response, "Email reset is not turned on for this Möbius."))
    redeemed = _account_json(response) if response.status_code == 200 else {}
    share, revision = redeemed.get("share"), redeemed.get("revision")
    if not isinstance(share, str) or not _SHARE.fullmatch(share) or not _is_revision(revision):
      raise _recovery_refusal("unavailable")

    try:
      reset = await _vault_reset(share, revision, password, caller)
    except key_vault.VaultRefused as exc:
      if exc.status in (403, 409):
        # The vault's half no longer matches the account's.
        raise HTTPException(409, "Email reset no longer matches this vault, so it can't reset the password.") from exc
      with vault_outcomes_as_http():
        raise exc
    except (key_vault.VaultUnavailable, key_vault.VaultTimeout) as exc:
      # Asked twice without an answer. The account still holds B, which
      # opens the vault until a successor is confirmed: a new code retries.
      raise HTTPException(503, _VAULT_SILENT) from exc
    # The vault confirmed the used split (the account held it), so a code
    # works while the account holds it or the fresh one.
    enabled = reset.get("recovery_handed_over") is True
    fresh = reset.get("share")
    if isinstance(fresh, str):
      outcome, _ = await _upload_share(fresh, reset.get("generation"), revision)
      if outcome == "taken":
        enabled = (await _confirm(reset.get("generation"), caller) or reset).get("recovery_handed_over") is True
      elif outcome in ("refused", "conflict"):
        # Nothing written: the account holds the used B (refused), which
        # keeps opening the vault, or a revision a late write left there.
        await _drop_split(fresh, caller)
      if outcome == "conflict":
        try:
          lock, payload, reason, _ = await _reconcile(caller)
          enabled = _status(lock, payload, reason)["enabled"]
        except HTTPException:
          enabled = False
      # Unknown: the account holds the used B or the new one; both open it.
  # The new password is in place; whether a code resets it again is apart.
  return {"ok": True, "recovery_enabled": enabled}


async def _vault_reset(share: str, revision: str, password: str, caller: str) -> dict:
  """Reset the vault password with B (the account's ``revision``). An
  answer lost on the way back does not say whether the reset was written,
  so it is asked once more: the used B opens the vault until its successor
  is confirmed, and a reset made again with it sets the same password and
  answers a fresh successor."""
  body = {"share": share, "revision": revision, "password": password}
  try:
    return await key_vault.vault_call("POST", "/lock/recovery/reset", body, caller=caller)
  except (key_vault.VaultUnavailable, key_vault.VaultTimeout):
    pass
  return await key_vault.vault_call("POST", "/lock/recovery/reset", body, caller=caller)


@router.post("/{name}/unlock", dependencies=[*owner_only, Depends(reject_cross_site)])
async def unlock_key(
  name: str, background: BackgroundTasks, body: dict = Body(...), principal: Principal = Depends(get_principal),
) -> dict:
  """Open a locked key with the vault password, for an hour or ``for_good``
  (and set email reset up where it isn't yet)."""
  _refuse_unless_owners_own_input(principal, _ONLY_YOU_UNLOCK)
  caller = _caller(principal)
  allowed = {k: body[k] for k in ("password", "for_good") if k in body}
  unlocked = await _relay("POST", f"/keys/{quote(name, safe='')}/unlock", allowed, caller=caller)
  background.add_task(_keep_recovery_on, body.get("password"), caller)
  return unlocked


@router.post("/{name}/relock", dependencies=[*owner_only, Depends(reject_cross_site)])
async def relock_key(name: str, principal: Principal = Depends(get_principal)) -> dict:
  """Lock an unlocked key again now; anyone who manages keys may tighten."""
  return await _relay("POST", f"/keys/{quote(name, safe='')}/relock", caller=_caller(principal))


@router.put("/{name}", dependencies=[*owner_only, Depends(reject_cross_site)])
async def put_key(
  name: str, body: dict = Body(...),
  principal: Principal = Depends(get_principal),
  db: Session = Depends(get_db),
) -> dict:
  # Each app grant names the app's installation (``install``, from the apps
  # list), and the vault matches app callers by it, so a page loaded before
  # an app was removed and its id reused can only write a grant no app can use.
  allowed = {
    k: body[k] for k in ("value", "parts", "remove_parts", "inject", "grants", "revision", "create_only",
                         "locked", "password")
    if k in body
  }
  if "password" in allowed:
    # Typed only in the owner's own session, as everywhere the vault password is.
    _refuse_unless_owners_own_input(principal, _ONLY_YOU_UNLOCK)
  caller = _caller(principal)
  existing = next(
    (key for key in (await _relay("GET", "/keys"))["keys"] if key["name"] == name), None,
  )
  # Omitted grants are kept by the vault: no change.
  widening = key_vault.grant_widening(existing["grants"] if existing else None, allowed.get("grants"))
  if not is_owner_input_principal(principal):
    if widening.agents:
      raise HTTPException(403, "Only you can let agents use this key, from Settings › Keys.")
    if widening.apps:
      raise HTTPException(
        403, "Only you can let an app use a key, reach more sites or switch back on, from Settings › Keys.",
      )
    if widening.sites:
      raise HTTPException(403, _ASK_FOR_SITES)
    # Saved only onto the key just checked: a narrowing the owner makes
    # meanwhile is refused here (409), never undone by this save.
    if existing is None:
      allowed["create_only"] = True
    elif allowed.get("revision") is None:
      allowed["revision"] = existing["revision"]
  result = await _relay("PUT", f"/keys/{quote(name, safe='')}", allowed, caller=caller)
  # A new value, or a grant changed, may settle or retire requests (a fresh
  # value asked for in another window, say): every open card re-reads them.
  _key_requests_changed()
  changes = _agent_changes(existing, allowed) if existing and _is_agent(principal) else []
  if changes:
    # Agents may set keys up, but a silent change could point every grantee
    # at another account or another site, so the owner hears about each one.
    activity.log_event("key_changed", key=name, chat_id=principal.chat_id, changes=changes)
    await push.notify_owner_async(
      db, principal.owner.id,
      title="An agent changed a saved key",
      body=f"An agent {' and '.join(changes)} for “{name}”. Review it in Settings › Keys.",
      source_type="system",
      target="/shell/?settings=keys",
      tag=f"key-changed-{name}",
    )
  return result


@router.delete("/{name}", dependencies=[*owner_only, Depends(reject_cross_site)])
async def revoke_key(name: str, principal: Principal = Depends(get_principal)) -> dict:
  answer = await _relay("DELETE", f"/keys/{quote(name, safe='')}", caller=_caller(principal))
  # Its requests may be settled or retired with it.
  _key_requests_changed()
  return answer


@router.get("/{name}/value")
async def reveal_key(
  name: str, principal: Principal = Depends(get_principal),
  part: str | None = Query(None, max_length=64),
) -> dict:
  """One part's value (``value`` unless ``part`` names another), for the
  owner and the owner's top-level agents; never for apps or delegated
  helpers, which use keys through /api/keys/use."""
  query = f"?{urlencode({'part': part})}" if part else ""
  return await _relay("GET", f"/keys/{quote(name, safe='')}/value{query}", caller=reader_caller(principal))


# -- signing a key in (``oauth2_refresh``) ------------------------------------
#
# A sign-in key holds an OAuth client; signing in gives it the refresh token
# the vault renews access tokens with. The owner, the owner's top-level
# agents and an app that may use the key somewhere sign it in or out; the
# vault checks the app's grant. Nobody receives a token: the answers say only
# whether it is signed in.

async def _sign_in_call(method: str, path: str, principal: Principal, payload: dict | None = None) -> dict:
  """Relay a sign-in operation for the attested caller; an app's only while
  the app its token names is still installed, as for a borrow."""
  caller = _caller(principal)
  try:
    if principal.app_id is not None:
      await key_vault.confirm_live_app(principal.app_id, principal.app_instance_id)
  except key_vault.AppGone:
    raise HTTPException(404, "App not found.") from None
  with vault_outcomes_as_http():
    return await key_vault.vault_call(method, path, payload, caller=caller, timeout=key_vault.sign_in_wait_secs())


def _refuse_helpers_signing_in(principal: Principal) -> None:
  """Signing in or out decides which account a key acts as for everyone who
  uses it: the agent that started a helper does it, never the helper (nor
  an app token it minted) or an app's own agent."""
  if principal.delegation_id is not None:
    raise HTTPException(403, "Delegated helpers cannot sign a key in or out; the agent that started you can.")
  refuse_app_agent(principal, "sign a key in or out")


async def _tell_owner_a_key_was_signed(db: Session, principal: Principal, name: str, what: str) -> None:
  """Signing in or out replaces the account a key acts as for the owner and
  the owner's agents, so the owner hears when an agent or an app does it, as
  of any value an agent replaces. Renewals happen inside the vault and never
  come through here."""
  await _tell_owner_a_key_was_signed_by(
    db, principal.owner.id, name, what,
    agent=_is_agent(principal), chat_id=principal.chat_id, app_id=principal.app_id,
  )


async def _tell_owner_a_key_was_signed_by(
  db: Session, owner_id: int, name: str, what: str, *,
  agent: bool, chat_id: str | None, app_id: int | None,
) -> None:
  if agent:
    activity.log_event("key_changed", key=name, chat_id=chat_id, changes=[what])
    title, who = "An agent changed a saved key", "An agent"
  elif app_id is not None:
    app_name = db.query(models.App.name).filter(models.App.id == app_id).scalar()
    activity.log_event("key_changed", key=name, app_id=app_id, changes=[what])
    title, who = "An app changed a saved key", f"The app “{app_name}”" if app_name else "An app"
  else:
    return
  await push.notify_owner_async(
    db, owner_id,
    title=title,
    body=f"{who} {what} for “{name}”. Review it in Settings › Keys.",
    source_type="system",
    target="/shell/?settings=keys",
    tag=f"key-changed-{name}",
  )


@router.get("/{name}/oauth2")
async def sign_in_status(name: str, principal: Principal = Depends(get_principal)) -> dict:
  """``{signed_in, token_host, client_id, signed_in_by}``: whether the key is
  signed in, where the vault renews it, its client id (always plain: an app
  builds the provider's consent address with it), and the provider's id for
  who signed it in (Slack's installing user, an OpenID ``sub``), or null."""
  return await _sign_in_call("GET", f"/keys/{quote(name, safe='')}/oauth2", principal)


@router.post("/{name}/oauth2/exchange", dependencies=[Depends(reject_cross_site)])
async def sign_in(
  name: str, body: dict = Body(...),
  principal: Principal = Depends(get_principal),
  db: Session = Depends(get_db),
) -> dict:
  """Finish a sign-in: the vault exchanges the ``code`` the provider sent to
  ``redirect_uri`` (and the PKCE ``code_verifier``) for a refresh token it
  keeps. Answers ``{signed_in, scope, email, signed_in_by}``, never a token."""
  _refuse_helpers_signing_in(principal)
  payload = {k: body[k] for k in ("code", "code_verifier", "redirect_uri") if k in body}
  answer = await _sign_in_call("POST", f"/keys/{quote(name, safe='')}/oauth2/exchange", principal, payload)
  await _tell_owner_a_key_was_signed(db, principal, name, "signed it in")
  return answer


@router.post("/{name}/oauth2/disconnect", dependencies=[Depends(reject_cross_site)])
async def sign_out(
  name: str, principal: Principal = Depends(get_principal), db: Session = Depends(get_db),
) -> dict:
  """Sign the key out: the vault revokes its refresh token where the recipe
  names a revoke endpoint, then removes it. Answers ``{signed_in, revoked}``."""
  _refuse_helpers_signing_in(principal)
  answer = await _sign_in_call("POST", f"/keys/{quote(name, safe='')}/oauth2/disconnect", principal)
  await _tell_owner_a_key_was_signed(db, principal, name, "signed it out")
  return answer


@router.post("/{name}/give-up", dependencies=[Depends(reject_cross_site)])
async def give_up_key(
  name: str, principal: Principal = Depends(get_principal), db: Session = Depends(get_db),
) -> dict:
  """An app stops using a key, for instance because the account it belongs
  to was deleted. Its grant goes. A key the app saved for itself goes too,
  unless another app shares it; a key you saved stays yours, in Settings ›
  Keys, even when nothing uses it any more. Answers ``{name, deleted}``."""
  if principal.browser is not None:
    raise HTTPException(403, _SHARED_BROWSER_REFUSAL)
  refuse_app_agent(principal, "give up keys; its app does")
  if principal.app_id is None:
    raise HTTPException(403, "Only apps give up keys they use; you delete keys in Settings › Keys.")
  app = db.query(models.App).filter(
    models.App.id == principal.app_id, models.App.deleted_at.is_(None),
  ).first()
  if app is None:
    raise HTTPException(404, "App not found.")
  try:
    async with key_vault.for_live_app(app.id, authorized_app_nonce(principal, app)):
      answer = await _relay("POST", f"/keys/{quote(name, safe='')}/give-up", caller=_caller(principal))
  except key_vault.AppGone:
    raise HTTPException(404, "App not found.") from None
  activity.log_event("key_given_up", app_id=app.id, key=answer["name"], deleted=answer["deleted"])
  # Its ask for a fresh value goes with its grant: an open card closes.
  _key_requests_changed()
  return answer


# -- signing in where Möbius receives the provider's redirect ----------------
#
# An app's frame has no address of its own for a provider to send the browser
# back to, so Möbius lends it one: the caller starts a sign-in here, sends the
# owner to the provider's consent page with the ``state`` and ``redirect_uri``
# it gets, and the provider's redirect lands on ``/api/keys/oauth2/return``,
# which finishes the sign-in in the vault as the caller that started it. The
# code never reaches the caller. ``state`` is sealed with this instance's
# secret (restart-safe, no stored record), bound to the key and the caller,
# fresh for 15 minutes and used once.

_SIGN_IN_FLOW_TTL = 15 * 60
_spent_sign_in_states: dict[str, float] = {}


def _sign_in_fernet():
  import base64
  import hashlib

  from cryptography.fernet import Fernet

  from app.config import get_settings

  material = f"mobius-key-sign-in-flow-v1:{get_settings().secret_key}".encode()
  return Fernet(base64.urlsafe_b64encode(hashlib.sha256(material).digest()))


def sign_in_redirect_uri() -> str | None:
  """Where a provider sends the browser back after consent: this Möbius's
  own HTTPS address, or None without one (providers require HTTPS)."""
  from app.config import get_settings

  origin = get_settings().frontend_origin.rstrip("/")
  return f"{origin}/api/keys/oauth2/return" if origin.startswith("https://") else None


def _spend_sign_in_state(state: str) -> dict | None:
  """The flow ``state`` seals, once: a second use, a forged or a stale state is None."""
  import json
  import time

  from cryptography.fernet import InvalidToken

  now = time.monotonic()
  for seen, at in list(_spent_sign_in_states.items()):
    if now - at > _SIGN_IN_FLOW_TTL:
      _spent_sign_in_states.pop(seen, None)
  if state in _spent_sign_in_states:
    return None
  try:
    flow = json.loads(_sign_in_fernet().decrypt(state.encode(), ttl=_SIGN_IN_FLOW_TTL))
  except (InvalidToken, ValueError):
    return None
  if not isinstance(flow, dict):
    return None
  _spent_sign_in_states[state] = now
  return flow


@router.get("/oauth2/redirect")
async def sign_in_redirect(principal: Principal = Depends(get_principal)) -> dict:
  """``{redirect_uri}``: the address to register with a provider for
  sign-ins Möbius finishes (``/oauth2/start``), or null without HTTPS."""
  _caller(principal)
  return {"redirect_uri": sign_in_redirect_uri()}


@router.post("/{name}/oauth2/start", dependencies=[Depends(reject_cross_site)])
async def start_sign_in(name: str, principal: Principal = Depends(get_principal)) -> dict:
  """Start a sign-in that Möbius finishes: answers ``{state, redirect_uri}``
  for the provider's consent address. Only a caller that may sign the key in
  starts one (the vault is asked now, and again when it finishes)."""
  import json

  _refuse_helpers_signing_in(principal)
  redirect = sign_in_redirect_uri()
  if redirect is None:
    raise HTTPException(409, "Signing in here needs this Möbius to have an HTTPS address.")
  await _sign_in_call("GET", f"/keys/{quote(name, safe='')}/oauth2", principal)
  flow = {
    "key": name, "caller": _caller(principal), "owner": principal.owner.id,
    "agent": _is_agent(principal), "chat": principal.chat_id,
    "app": principal.app_id, "nonce": principal.app_instance_id if principal.app_id is not None else None,
  }
  state = _sign_in_fernet().encrypt(json.dumps(flow, separators=(",", ":")).encode()).decode()
  return {"state": state, "redirect_uri": redirect}


def _sign_in_page(ok: bool, detail: str = ""):
  import html as html_mod

  from fastapi.responses import HTMLResponse

  message = "Signed in. You can close this tab." if ok else "Signing in didn't finish."
  extra = f"<p style='opacity:.75;max-width:32em;text-align:center'>{html_mod.escape(detail)}</p>" if detail else ""
  page = (
    "<!doctype html><html><head><meta charset='utf-8'><title>Möbius sign-in</title>"
    "<meta name='viewport' content='width=device-width,initial-scale=1'></head>"
    "<body style='font-family:system-ui;background:#12121a;color:#e8e8f0;display:flex;flex-direction:column;"
    "min-height:100vh;align-items:center;justify-content:center;margin:0;padding:0 16px'>"
    f"<p style='font-size:18px'>{message}</p>{extra}"
    "<script>try{if(window.opener)window.opener.postMessage("
    f"{{'type':'mobius-key-sign-in','ok':{str(ok).lower()}}},'*');}}catch(e){{}}"
    + ("setTimeout(function(){window.close();},1200);" if ok else "")
    + "</script></body></html>"
  )
  return HTMLResponse(content=page, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


@router.get("/oauth2/return", dependencies=[Depends(serves_platform_code)])
async def finish_sign_in(
  code: str = "", state: str = "", error: str = "", db: Session = Depends(get_db),
):
  """The provider's redirect after consent, a top-level navigation with no
  Möbius credential: the sealed ``state`` alone says which key and caller
  it is for. The vault exchanges the code as that caller."""
  flow = _spend_sign_in_state(state) if state else None
  if flow is None:
    return _sign_in_page(False, "This sign-in link has expired or was already used. Start again from the app.")
  if error or not code:
    return _sign_in_page(False, "The sign-in was cancelled." if error == "access_denied" else "")
  name = str(flow.get("key") or "")
  try:
    if flow.get("app") is not None:
      await key_vault.confirm_live_app(int(flow["app"]), flow.get("nonce"))
    await key_vault.vault_call(
      "POST", f"/keys/{quote(name, safe='')}/oauth2/exchange",
      {"code": code, "redirect_uri": sign_in_redirect_uri()},
      caller=str(flow.get("caller") or ""), timeout=key_vault.sign_in_wait_secs(),
    )
  except key_vault.AppGone:
    return _sign_in_page(False, "The app that started this sign-in is no longer installed.")
  except key_vault.VaultRefused as exc:
    return _sign_in_page(False, exc.reason)
  except (key_vault.VaultUnavailable, key_vault.VaultTimeout) as exc:
    return _sign_in_page(False, str(exc))
  await _tell_owner_a_key_was_signed_by(
    db, int(flow["owner"]), name, "signed it in",
    agent=bool(flow.get("agent")), chat_id=flow.get("chat"), app_id=flow.get("app"),
  )
  return _sign_in_page(True)


@router.post("/requests/{request_id}/approve", dependencies=[*owner_only, Depends(reject_cross_site)])
async def approve_request(
  request_id: str, body: dict = Body(default={}),
  principal: Principal = Depends(get_principal),
) -> dict:
  """Grant exactly what the owner's answer carries: the app only proposed it.

  Letting an app use a key is the owner's own decision, so agents are refused.
  """
  _refuse_unless_owners_own_input(principal)
  allowed = {k: body[k] for k in ("value", "parts", "inject", "sites", "ticket", "password", "access") if k in body}
  try:
    return await _relay("POST", f"/requests/{quote(request_id, safe='')}/approve", allowed,
                        caller=_caller(principal))
  finally:
    # Settled or refused, every open card re-reads the requests: one answered
    # here, or a stale one, never lingers in another window.
    _key_requests_changed()


@router.post("/requests/{request_id}/deny", dependencies=[*owner_only, Depends(reject_cross_site)])
async def deny_request(
  request_id: str, body: dict = Body(default={}),
  principal: Principal = Depends(get_principal),
) -> dict:
  """Refuse an ask; a ``ticket`` names the exact request the owner saw.

  A refusal is the owner's answer about the key, so agents are refused.
  """
  _refuse_unless_owners_own_input(principal)
  allowed = {k: body[k] for k in ("ticket",) if k in body}
  try:
    return await _relay("POST", f"/requests/{quote(request_id, safe='')}/deny", allowed,
                        caller=_caller(principal))
  finally:
    _key_requests_changed()


@router.delete("/requests/{request_id}", dependencies=[*owner_only, Depends(reject_cross_site)])
async def forget_request(request_id: str, principal: Principal = Depends(get_principal)) -> dict:
  """Remove a request, or let an asker the owner refused ask again: the
  owner's own choice, never an agent's."""
  _refuse_unless_owners_own_input(principal)
  answer = await _relay("DELETE", f"/requests/{quote(request_id, safe='')}", caller=_caller(principal))
  _key_requests_changed()
  return answer


_ONLY_YOU_ANSWER = "Only you can answer or remove a key request, from Settings › Keys."
_ONLY_YOU_UNLOCK = "Only you can unlock keys or set the vault password, from Settings › Keys."


def _refuse_unless_owners_own_input(principal: Principal, refusal: str = _ONLY_YOU_ANSWER) -> None:
  """Some answers are the owner's own decision. Answering or removing a key
  request: an agent could otherwise refuse another chat's request, close its
  card, or undo the owner's refusal of an app. The vault password: typed only
  in the owner's own session, never on anything an agent made."""
  if not is_owner_input_principal(principal):
    raise HTTPException(403, refusal)


# -- the app handshake --------------------------------------------------------

@router.post("/requests")
async def request_key(
  body: dict = Body(...),
  principal: Principal = Depends(get_principal),
  db: Session = Depends(get_db),
) -> dict:
  """An app asks to use a key; asking again reports the current answer.

  The answer is ``granted``, ``paused`` (an app the owner switched off on the
  key), ``pending`` or ``denied``. A granted asker wanting sites it lacks
  gets ``sites_not_allowed`` and ``sites_request`` (the state of its ask for
  those sites). Nothing notifies the owner: a new ask nudges an open shell
  (_key_requests_changed), and the owner answers it in the moment.
  """
  if principal.browser is not None:
    raise HTTPException(403, _SHARED_BROWSER_REFUSAL)
  # The app itself asks, from its own window, where the owner answers.
  refuse_app_agent(principal, "ask for keys; it uses the keys its app may use")
  if principal.app_id is None:
    # An agent's ask is saved as a card in its chat, so it never waits where
    # the owner can't answer it.
    raise HTTPException(403, "Only apps ask here. An agent asks with the request_key tool, which shows "
                        "the owner a card in its chat; you manage keys in Settings › Keys.")
  payload = {k: body[k] for k in ("key", "reason", "sites", "inject", "parts", "renew") if k in body}
  app = db.query(models.App).filter(
    models.App.id == principal.app_id, models.App.deleted_at.is_(None),
  ).first()
  if app is None:
    raise HTTPException(404, "App not found.")
  payload["app_name"] = app.name
  caller = _caller(principal)
  # Queued under the app's lock while the token's installation is still the
  # app, so a removed app leaves no request behind (the vault would never let
  # another installation use what approving it grants, but the owner would
  # still see it over the app that reused the id).
  try:
    async with key_vault.for_live_app(app.id, authorized_app_nonce(principal, app)):
      answer = await _relay("POST", "/requests", payload, caller=caller)
  except key_vault.AppGone:
    raise HTTPException(404, "App not found.") from None
  if answer.pop("created", False):
    activity.log_event("key_requested", app_id=app.id, key=answer["key"])
    _key_requests_changed()
  return answer


async def agent_asks(payload: dict, principal: Principal) -> dict:
  """A top-level agent asks the owner to send a key to sites; the owner
  answers the saved card the ``request_key`` control shows in the agent's
  chat (app/key_request_cards.py). Delegated helpers ask the agent that
  started them."""
  if principal.delegation_id is not None:
    raise HTTPException(403, "Delegated helpers cannot ask for keys; the agent that started you can.")
  refuse_app_agent(principal, "ask for keys; it uses the keys its app may use")
  # Never work a shared-browser guest started: the ask would act for the owner.
  require_installation_owner_control(principal)
  if is_owner_input_principal(principal):
    raise HTTPException(403, "Only apps and your agents ask for keys; you manage them in Settings › Keys.")
  answer = await _relay("POST", "/requests", payload, caller=_caller(principal))
  if answer.pop("created", False):
    activity.log_event("key_requested", chat_id=principal.chat_id, key=answer["key"])
    _key_requests_changed()
  return answer


def _key_requests_changed() -> None:
  """Asks are answered in the moment, never through a notification: an
  app's over its window while the owner has it open (straight away, or when
  they next open it), an agent's in the chat that asked. This content-free
  nudge on the system bus makes an open shell re-read the requests, so a
  card appears over a visible app as soon as it asks. Not in
  SYSTEM_EVENT_TYPES: only the server announces it."""
  from app.broadcast import get_system_broadcast
  get_system_broadcast().publish({"type": "key_requests_changed"})


@router.api_route(
  "/use/{name}/{host}/{path:path}",
  methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
)
async def use_key(
  name: str, host: str, path: str, request: Request,
  principal: Principal = Depends(get_principal),
) -> Response:
  """Send one HTTPS request with a key the caller may use but never sees."""
  caller = _caller(principal)
  raw = request.scope.get("raw_path") or request.url.path.encode()
  prefix = b"/api/keys/use/"
  if not raw.startswith(prefix):
    raise HTTPException(400, "Use /api/keys/use/<key>/<host>/<path>.")
  rest, query = raw[len(prefix):], request.scope.get("query_string") or b""
  # The vault reads the destination byte for byte; anything but printable
  # ASCII must arrive percent-encoded.
  if any(not 0x21 <= byte <= 0x7E for byte in rest + query):
    raise HTTPException(400, "Percent-encode spaces and non-ASCII characters in the path and query.")
  target = "/use/" + rest.decode("ascii") + ("?" + query.decode("ascii") if query else "")
  headers = _relayed_request_headers(request)
  keep = request.headers.get("x-vault-keep")
  if keep is not None:
    # An app asks the vault to keep fields of the answer in a key of its own
    # (the vault checks what it names and that the caller is an app); it never
    # travels to the site, as no X-Vault-* header does.
    if principal.app_id is None:
      raise HTTPException(400, "Only an app keeps an answer's fields in a key of its own.")
    if len(keep) > 2048 or any(not 0x20 <= ord(ch) <= 0x7E for ch in keep):
      raise HTTPException(400, "Send X-Vault-Keep as one line of plain ASCII JSON.")
    headers.append(("X-Vault-Keep", keep))
  body = await _bounded_body(request)
  # An app's borrow is checked once its body has arrived: the app its token
  # names must still be installed, and the vault matches its installation.
  try:
    if principal.app_id is not None:
      answer = await key_vault.borrow(
        principal.app_id, principal.app_instance_id, request.method, target,
        caller=caller, headers=headers, body=body or None,
      )
    else:
      answer = await key_vault.vault_use(
        request.method, target, caller=caller, headers=headers, body=body or None,
      )
  except key_vault.AppGone:
    raise HTTPException(404, "App not found.") from None
  except key_vault.VaultUnavailable as exc:
    raise HTTPException(503, str(exc)) from exc
  except key_vault.VaultTimeout as exc:
    raise HTTPException(504, str(exc)) from exc
  upstream = answer[0]
  # The vault's own refusal: a site's 423 arrives marked as sent (x-vault-key).
  if principal.app_id is not None and upstream.status_code == 423 and "x-vault-key" not in upstream.headers:
    await key_vault.tell_owner_an_app_needs_an_unlock(name)
  if "x-vault-key" in upstream.headers:
    # The vault sets this on every answer once the request had left with the
    # key: the site's own answer, or a failure after sending (the site hung
    # up, an encoding it cannot read). A refusal before sending lacks it.
    from app.agent_roles import record_agent_use

    record_agent_use(request, "use_key", key=name, site=host)
  response_headers = {
    k: v for k, v in upstream.headers.items()
    if k.lower() in _RELAYED_RESPONSE_HEADERS or k.lower().startswith(_RELAYED_RESPONSE_PREFIXES)
  }
  location = upstream.headers.get("location")
  if location is not None:
    # Never as Location: a browser would follow it, and a relative one
    # would send the app's request back into Möbius. The app reads where
    # the site points, resolved against the site, and decides itself.
    response_headers["X-Vault-Location"] = urljoin("https://" + target.split("/", 3)[3], location)
  # A third party's answer is served from this origin: it must never run here.
  response_headers["Content-Security-Policy"] = "sandbox; default-src 'none'"
  response_headers["X-Content-Type-Options"] = "nosniff"
  response_headers["Cache-Control"] = "no-store"

  async def pieces():
    # Pieces pass on as the site sends them (streamed model output, server
    # events). A break mid-answer propagates, so the server ends this
    # response without its closing chunk: the app sees an incomplete body,
    # never a truncated one that looks complete.
    try:
      async for piece in upstream.aiter_raw():
        yield piece
    finally:
      await key_vault.close_use(answer)

  return StreamingResponse(pieces(), status_code=upstream.status_code, headers=response_headers)


def _relayed_request_headers(request: Request) -> list[tuple[str, str]]:
  """The caller's headers that travel on to the site, refused (400) when
  one cannot be carried there.

  The relay to the vault encodes header text as ASCII, and the vault refuses
  a value spanning lines, so a name must be an HTTP token and a value
  printable ASCII (tabs allowed), as the destination's path and query must
  be; whitespace around a value is trimmed. Refused here, before a borrow
  starts, such a request is a caller's mistake, never a failed relay.
  Dropped headers (a browser's ``Referer``) never count.
  """
  headers = []
  for raw_name, raw_value in request.headers.raw:
    name = raw_name.decode("latin-1")
    lowered = name.lower()
    if lowered in _DROPPED_REQUEST_HEADERS or lowered.startswith(("x-vault-", "x-forwarded-", "x-mobius-", "sec-")):
      continue
    if not _HEADER_NAME.fullmatch(raw_name):
      raise HTTPException(400, "A header name has characters HTTP can't carry.")
    # Whitespace around a value is not part of it (RFC 9110 §5.5), and the
    # relay refuses to send it; inside a value it is ordinary text.
    raw_value = raw_value.strip(b" \t")
    if any(not (0x20 <= byte <= 0x7E or byte == 0x09) for byte in raw_value):
      raise HTTPException(
        400, f"The {name} header has characters HTTP can't carry; send it as plain ASCII.",
      )
    headers.append((name, raw_value.decode("ascii")))
  return headers


async def _bounded_body(request: Request) -> bytes:
  """The request body, refused (413) once it exceeds ``MAX_USE_BODY``.

  A declared Content-Length over the limit is refused before reading
  anything, and a chunked body is read only up to the limit.
  """
  declared = request.headers.get("content-length")
  if declared is not None and declared.strip().isdigit() and int(declared) > MAX_USE_BODY:
    raise HTTPException(413, "The request body is too large.")
  body = bytearray()
  async for piece in request.stream():
    body += piece
    if len(body) > MAX_USE_BODY:
      raise HTTPException(413, "The request body is too large.")
  return bytes(body)
