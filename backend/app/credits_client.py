"""This installation's credits, kept at a paired credits service.

The credits service on mobius.you (``services/credits`` in
mobius-os/mobius.you) is where a Möbius owner's credits and earnings live:
buying credits, spending them on Möbius-hosted models or on another
creator's priced app calls, and keeping or withdrawing what their own apps
earn. This module is this installation's client for it.

The figures are fetched, never stored: the owner of this machine has root
over its database, so a balance kept here could be edited and must not look
like money. Prices live at the service too, under the creator's handle, for
the same reason.

The installation key (``mbc_…``) belongs to the installation, not to an app,
like every account credential this Möbius holds: it stays in the Möbius
backend, and an app receives only its ordinary app token. It lives in
``<data_dir>/credits-client/credentials.json`` (``credentials.staging.json``
on a developer's staging side), mode 0600, a folder the file
API (``routes/fs.py``) refuses to every caller, backups keep with the other
secrets, and the ``/data`` safety repository ignores. The service address is
sealed together with the key under the installation secret, so whoever can
rewrite the file still cannot point the key at another address: a file that
does not open under this installation's secret reads as unpaired. The
``spend_credits`` gate and an app's
``max_price_micro`` hold for honest app code; an app service runs as an
ordinary process on this machine, so they are not a boundary against a
hostile one, which is why that grant is critical at install.
"""

from __future__ import annotations

import base64
from contextlib import closing, contextmanager
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import threading
from urllib.parse import urlsplit

from cryptography.fernet import Fernet, InvalidToken
import httpx
from fastapi import HTTPException
from sqlalchemy import Column, Integer, String, event, inspect, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app import models
from app.config import get_settings
from app.database import Base
from app.launcher_side import STAGING, boot_side
from app.runtime_identity import broker_client
from app.sqlite_policy import connection_pragmas

TIMEOUT_SECONDS = 20.0
KEY_PREFIX = "mbc_"
# The credits service's account handles, priced-action slugs and UUID ids.
_HANDLE = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}")
_SLUG = re.compile(r"[a-z0-9][a-z0-9._-]{0,79}")
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
# Where a Möbius launched from mobius.you asks its launcher for a key of its
# own; the identity broker adds the installation's managed credential.
ACCOUNT_KEY_ROUTE = "/managed/api/instance/v1/credits/key"
# How a refused key reads: the service's own code, or ours when it sent none.
KEY_REFUSED_CODES = frozenset({"key_refused", "invalid_api_key"})


class CreditsUnavailable(Exception):
  """The credits service refused, or could not be reached."""

  def __init__(self, message: str, *, status: int = 502, code: str = "",
               extra: dict | None = None) -> None:
    super().__init__(message)
    self.message = message
    self.status = status
    self.code = code
    # The service's other refusal fields, e.g. ``price_micro`` on
    # ``price_changed``, passed on so the caller can act on them.
    self.extra = extra or {}


def as_http(error: CreditsUnavailable) -> HTTPException:
  return HTTPException(
    error.status, {**error.extra, "code": error.code, "message": error.message})


# A server/transport failure or unreadable receipt on ``charges`` (or its
# listing-bound ``v2/charges``) may follow a committed charge, so its retry must
# replay the same payment rather than ask again (see ``_charge_outcome_unknown``).
# Every other charge refusal is definite: nothing was charged. Reading a booking
# back by its key (``booked_charge``) fails the same way: a lookup that could not
# answer is no evidence that nothing was booked.
CHARGE_OUTCOME_UNKNOWN = "charge_outcome_unknown"
CHARGE_PAIRING_CHANGED = "pairing_changed"
_CHARGE_PATHS = ("charges", "v2/charges")
_BOOKED_CHARGE_PATH = "v2/charges/by-key/"


def _charge_outcome_at_stake(path: str) -> bool:
  return path in _CHARGE_PATHS or path.startswith(_BOOKED_CHARGE_PATH)

# A charge answer from the service carries the owner's running balance
# (``balance``/``balance_micro``), and a refusal can carry the owner's own
# figures too (``available_micro`` on ``insufficient_credits``, a key's spend
# cap and what it has spent on ``key_spend_cap``). A paying app learns only
# about its own charge, never the owner's figures, unless it also holds
# ``credits_manage``. Both views are allowlists, so a field the service adds
# later stays hidden until it is known to be safe.
_PAYER_CHARGE_FIELDS = ("charge_id", "amount_micro", "amount", "replayed")
# What a refused payer may act on: what its call would cost and what it agreed
# to pay (``price_changed``, ``insufficient_credits``).
_PAYER_REFUSAL_FIELDS = ("required_micro", "price_micro", "max_price_micro")
_PUBLIC_PRICE_FIELDS = (
  "seller", "listing_id", "app", "action", "price_micro", "price",
  "seller_receives_micro", "description", "enabled",
)


def payer_prices_view(answer: dict) -> dict:
  """Only published prices and their currency, never wallet metadata."""
  prices = answer.get("prices")
  if not isinstance(prices, list) or not all(isinstance(row, dict) for row in prices):
    raise CreditsUnavailable("The credits service sent unreadable prices.", code="price_unreadable")
  return {
    "currency": answer["currency"],
    "prices": [{k: row[k] for k in _PUBLIC_PRICE_FIELDS if k in row} for row in prices],
  }


def payer_charge_view(answer: dict) -> dict:
  """A charge answer with only the fields its paying app needs to act on it:
  the charge's id, what it paid, and whether the service replayed an earlier
  identical charge."""
  return {name: answer[name] for name in _PAYER_CHARGE_FIELDS if name in answer}


def payer_refusal_view(error: CreditsUnavailable) -> CreditsUnavailable:
  """The same refusal keeping only the fields about the app's own call, so no
  figure of the owner's (balance, spend cap, amount spent) reaches it."""
  extra = {name: error.extra[name] for name in _PAYER_REFUSAL_FIELDS if name in error.extra}
  return CreditsUnavailable(error.message, status=error.status, code=error.code, extra=extra)


# --- The stored key ----------------------------------------------------------


def _credentials_path() -> Path:
  """The pairing of the launcher side this boot runs on.

  Production keeps the historical file, so an existing pairing is found
  unchanged. A developer's staging side has its own, so one instance never
  holds the previous side's wallet after a switch.
  """
  settings = get_settings()
  name = "credentials.staging.json" if boot_side().side == STAGING else "credentials.json"
  return Path(settings.data_dir) / "credits-client" / name


def _fernet() -> Fernet:
  material = f"mobius-credits-sealed-pairing-v1:{get_settings().secret_key}".encode()
  return Fernet(base64.urlsafe_b64encode(hashlib.sha256(material).digest()))


def load_credentials() -> dict | None:
  """The paired service, its key, and an id for this pairing; None if unpaired.

  Only the sealed pairing is trusted. The address is read from inside it, never
  from beside it, so a file whose address was swapped, or that does not open
  under this installation's secret, never sends the key anywhere.
  """
  try:
    stored = json.loads(_credentials_path().read_text())
  except (OSError, ValueError):
    return None
  sealed = stored.get("sealed") if isinstance(stored, dict) else None
  if not isinstance(sealed, str):
    return None
  try:
    pairing = json.loads(_fernet().decrypt(sealed.encode()))
  except (InvalidToken, ValueError):
    # Tampered with, or sealed under another installation secret: connect again.
    return None
  if not isinstance(pairing, dict):
    return None
  url, key = pairing.get("operator_url"), pairing.get("key")
  if not isinstance(url, str) or not url or not isinstance(key, str) \
      or not key.startswith(KEY_PREFIX):
    return None
  return _credentials(url, key)


def _credentials(operator_url: str, key: str) -> dict:
  """A paired service, with ``pairing``: an id that changes when the service
  or its key does, so what was read under one pairing (the amounts it sells,
  its currency) is never used with another. It is a digest, not the key."""
  digest = hashlib.sha256(
    json.dumps(["mobius-credits-pairing-v1", operator_url, key]).encode()).hexdigest()
  return {"operator_url": operator_url, "key": key, "pairing": digest[:16]}


def _save_credentials(operator_url: str, key: str) -> None:
  path = _credentials_path()
  path.parent.mkdir(parents=True, exist_ok=True)
  os.chmod(path.parent, 0o700)
  # mkstemp creates a unique 0600 file, so the key is never briefly readable
  # by anyone else and two pairings at once never write into one file; the
  # replace is atomic, so a crash mid-write cannot leave half a credential.
  descriptor, temporary = tempfile.mkstemp(
    dir=path.parent, prefix=".credentials-", suffix=".tmp")
  try:
    with os.fdopen(descriptor, "w") as handle:
      sealed = _fernet().encrypt(
        json.dumps({"operator_url": operator_url, "key": key}).encode())
      handle.write(json.dumps({"sealed": sealed.decode()}))
    os.replace(temporary, path)
  except BaseException:
    Path(temporary).unlink(missing_ok=True)
    raise


def normalise_service_url(value: str) -> str:
  text = (value or "").strip().rstrip("/")
  if not text:
    raise CreditsUnavailable("Enter the address of the credits service.", status=422)
  if "://" not in text:
    text = f"https://{text}"
  try:
    parts = urlsplit(text)
    _ = parts.port  # urlsplit checks the port only when it is read
  except ValueError:  # a port that is not a number, or an unclosed bracket
    parts = None
  if parts is None or parts.scheme not in ("http", "https") or not parts.hostname:
    raise CreditsUnavailable("That does not look like a web address.", status=422)
  if parts.username is not None or parts.password is not None:
    # The key is the only credential this address is used with; a name or
    # password in it would be sent to the service with every read.
    raise CreditsUnavailable(
      "Leave the user name and password out of the credits service address.",
      status=422)
  if parts.scheme == "http" and parts.hostname not in ("127.0.0.1", "localhost", "::1"):
    # A mistyped scheme would otherwise put a live key on the wire in clear
    # text on every read.
    raise CreditsUnavailable("The credits service must be reached over https.", status=422)
  # The path is kept: mobius.you serves credits under /credits.
  return f"{parts.scheme}://{parts.netloc}{parts.path.rstrip('/')}"


def _paired() -> dict:
  credentials = load_credentials()
  if credentials is None:
    raise CreditsUnavailable(
      "This Möbius is not connected to a credits service yet.",
      status=409, code="not_paired")
  return credentials


def _charge_outcome_unknown() -> CreditsUnavailable:
  # A server/transport failure or unreadable receipt can follow a committed
  # charge. Never present it as a refusal or retry it with a different key.
  return CreditsUnavailable(
    "The charge outcome is unknown. Retry with the same idempotency key.",
    status=503, code=CHARGE_OUTCOME_UNKNOWN)


class KeyRefused(CreditsUnavailable):
  """The service refused the stored key: reconnect, never a payment outcome."""

  def __init__(self, code: str) -> None:
    super().__init__(
      "The credits service refused this installation's key. It may have been revoked.",
      status=409, code=code or "key_refused")


def _call(method: str, path: str, credentials: dict, payload: dict | None = None) -> dict:
  url = f"{credentials['operator_url']}/api/billing/{path}"
  try:
    response = httpx.request(
      method, url, json=payload, timeout=TIMEOUT_SECONDS,
      headers={"Authorization": f"Bearer {credentials['key']}"},
      follow_redirects=False,
    )
  except httpx.InvalidURL as error:
    raise CreditsUnavailable("That does not look like a web address.", status=422) from error
  except httpx.HTTPError as error:
    if _charge_outcome_at_stake(path):
      raise _charge_outcome_unknown() from error
    host = urlsplit(credentials["operator_url"]).hostname
    raise CreditsUnavailable(f"Could not reach {host}.", status=503) from error
  try:
    body = response.json()
  except ValueError:
    body = None
  if _charge_outcome_at_stake(path) and not (response.is_success or response.is_client_error):
    raise _charge_outcome_unknown()
  lookup = path.startswith(_BOOKED_CHARGE_PATH)
  if response.status_code >= 400:
    # The service refuses with {"detail": {"code", "message", ...}}.
    detail = body.get("detail") if isinstance(body, dict) else None
    fields = detail if isinstance(detail, dict) else {}
    code = str(fields.get("code") or "")
    if lookup:
      if response.status_code == 401:
        # A revoked key reads nothing; the owner reconnects their wallet.
        # Nothing is settled or released: the same key retries afterwards.
        raise KeyRefused(code)
      # An absent route is not proof that a legacy charge was never made.
      if response.status_code == 404 and code == "charge_not_found":
        raise CreditsUnavailable("No booking found.", status=404, code="charge_not_found")
      if response.status_code == 404 and (code == "not_found" or detail == "Not Found"):
        raise CreditsUnavailable("Booking lookup unavailable.", status=404, code="lookup_unavailable")
      raise _charge_outcome_unknown()
    message = str(fields.get("message") or "")
    extra = {key: value for key, value in fields.items() if key not in ("code", "message")}
    # Neither answer is about this Möbius's own request, so neither keeps its
    # status: a 401 here would read as the app's own sign-in expiring.
    if response.status_code == 401:
      raise KeyRefused(code)
    if response.status_code == 404 and not code:
      raise CreditsUnavailable(
        "That address is not running a credits service.", status=502, code="not_found")
    raise CreditsUnavailable(
      message or f"The credits service answered HTTP {response.status_code}.",
      status=response.status_code, code=code, extra=extra)
  if not isinstance(body, dict):
    if _charge_outcome_at_stake(path):
      raise _charge_outcome_unknown()
    raise CreditsUnavailable("The credits service sent something unreadable.")
  return body


# --- Pairing and the one read ---------------------------------------------------


def summary() -> dict:
  """Credits and earnings for this owner, or why they cannot be shown."""
  credentials = load_credentials()
  # Also sent once paired: a key the service refuses can be replaced this way.
  can_pair_with_account = get_settings().mobius_sso_enabled
  if credentials is None:
    return {"mode": "unpaired", "service_host": None, "pairing": None,
            "balance": None, "earnings": None, "error": None,
            "can_pair_with_account": can_pair_with_account}
  result = {
    "mode": "customer",
    "service_host": urlsplit(credentials["operator_url"]).hostname,
    "pairing": credentials["pairing"],
    "balance": None, "earnings": None, "error": None,
    "can_pair_with_account": can_pair_with_account,
  }
  # Both reads at once, so a slow service costs one timeout, not two.
  with ThreadPoolExecutor(max_workers=2) as pool:
    reads = {name: pool.submit(_call, "GET", name, credentials)
             for name in ("balance", "payouts")}
  for name, field in (("balance", "balance"), ("payouts", "earnings")):
    try:
      result[field] = reads[name].result()
    except CreditsUnavailable as unavailable:
      # A charge-only key may read the balance but not earnings; that is the
      # key's scope, not a failure.
      if unavailable.code != "key_scope" and result["error"] is None:
        result["error"] = {"code": unavailable.code, "message": unavailable.message}
  return result


def pair(operator_url: str, key: str) -> dict:
  """Store a key, but only once the credits service has actually accepted it."""
  key = (key or "").strip()
  if not key.startswith(KEY_PREFIX):
    raise CreditsUnavailable(
      f"A credits key starts with {KEY_PREFIX}. Check you copied all of it.",
      status=422, code="bad_key")
  candidate = {"operator_url": normalise_service_url(operator_url), "key": key}
  _call("GET", "balance", candidate)
  _save_credentials(candidate["operator_url"], key)
  return {"paired": True}


# Serializes account pairing, so a second request waits and then finds the
# installation paired instead of retiring the key the first one just saved.
_ACCOUNT_PAIRING = threading.Lock()


def pair_with_account() -> dict:
  """Connect to the owner's own wallet, with no key for anyone to copy.

  A Möbius launched from mobius.you asks its launcher, through the identity
  broker that holds its managed credential, for a key of its own. The
  launcher issues one and retires any key this installation had, and
  ``pair`` then checks it at the service and seals it like any other.
  Because asking retires the current key before the new one is checked, a
  paired installation asks only once the service refuses the key it holds
  (revoked, or retired by a later connect), and one request at a time asks.
  """
  if not get_settings().mobius_sso_enabled:
    raise CreditsUnavailable(
      "This Möbius was not launched from mobius.you, so it needs a credits key "
      "from the credits operator.", status=409, code="not_managed")
  with _ACCOUNT_PAIRING:
    credentials = load_credentials()
    if credentials is not None and not _key_refused(credentials):
      raise CreditsUnavailable(
        "This Möbius is already connected to its credits.",
        status=409, code="already_paired")
    operator_url, key = _launcher_key()
    return pair(operator_url, key)


def _key_refused(credentials: dict) -> bool:
  """Whether the service refuses this key, so replacing it retires nothing.

  Anything short of a refusal, including a service that cannot be reached,
  counts as a key that may still work.
  """
  try:
    _call("GET", "balance", credentials)
  except CreditsUnavailable as error:
    return error.code in KEY_REFUSED_CODES
  return False


def _launcher_key() -> tuple[str, str]:
  """The service address and key the launcher issued for this installation.

  Every way the launcher can fail to supply them reads as the launcher being
  unavailable: the owner copied and entered nothing, so ``pair``'s
  paste-a-key guidance would not apply.
  """
  unavailable = CreditsUnavailable(
    "mobius.you could not connect your credits just now. Try again in a moment.",
    status=503, code="credits_unavailable")
  try:
    with broker_client(timeout=TIMEOUT_SECONDS) as client:
      response = client.post(ACCOUNT_KEY_ROUTE)
  except (httpx.HTTPError, OSError) as error:
    raise unavailable from error
  try:
    body = response.json()
  except ValueError:
    body = None
  if response.status_code != 200 or not isinstance(body, dict):
    raise unavailable
  service_url, key = body.get("service_url"), body.get("key")
  key = key.strip() if isinstance(key, str) else ""
  if not (key.startswith(KEY_PREFIX) and len(key) > len(KEY_PREFIX)
          and isinstance(service_url, str)):
    raise unavailable
  try:
    return normalise_service_url(service_url), key
  except CreditsUnavailable as error:
    raise unavailable from error


def unpair() -> dict:
  try:
    _credentials_path().unlink()
  except FileNotFoundError:
    pass
  return {"paired": False}


# --- Buying and spending ------------------------------------------------------


def _stripe_page(value: object, host: str) -> str:
  """A page the service sends the owner to, passed on only if it is Stripe's.

  The browser opens it in a window that starts on this Möbius's own origin, so
  a ``javascript:`` or look-alike address from a compromised service would act
  as the owner. Stripe Checkout and Connect onboarding are plain https pages on
  their own hosts; anything else is refused rather than opened. The address is
  rebuilt from what was checked, so the browser gets exactly that.
  """
  try:
    parts = urlsplit(value if isinstance(value, str) else "")
    stripes = (parts.scheme == "https" and parts.hostname == host
               and parts.username is None and parts.password is None and parts.port is None)
  except ValueError:  # an unreadable port or bracketed host
    stripes = False
  if not stripes:
    raise CreditsUnavailable(
      "The credits service sent a payment page that is not Stripe's.",
      code="unexpected_page")
  return parts.geturl()


def start_topup(amount_cents: int, waiver_accepted: bool,
                pairing: str | None = None) -> dict:
  """A Stripe Checkout page for buying credits, and the purchase's id.

  ``pairing`` is the pairing the caller read the purchase terms under. When it
  is given and this Möbius has since been paired again, nothing is bought:
  the amount and waiver the owner saw were another service's terms.
  """
  credentials = _paired()
  if pairing is not None and pairing != credentials["pairing"]:
    raise CreditsUnavailable(
      "This Möbius was connected to a different credits service after these "
      "amounts were shown. Check them and try again.",
      status=409, code=CHARGE_PAIRING_CHANGED)
  started = _call("POST", "topups", credentials, {
    "amount_cents": int(amount_cents),
    "waiver_accepted": bool(waiver_accepted),
  })
  return {"checkout_url": _stripe_page(started.get("checkout_url"), "checkout.stripe.com"),
          "topup_id": started.get("topup_id")}


def _path_piece(value: str, pattern: re.Pattern[str]) -> str:
  # Quoting alone leaves . and .. intact; httpx collapses those path segments,
  # letting a public price read reach another endpoint with the owner's key.
  if not pattern.fullmatch(value):
    raise CreditsUnavailable(
      "That credits handle, slug or id is not valid.", status=422, code="invalid_name")
  return value


def read_topup(topup_id: str) -> dict:
  """A purchase's state; reading it confirms a paid checkout with Stripe."""
  return _call("GET", f"topups/{_path_piece(topup_id, _UUID)}", _paired())


def purchase_terms() -> dict:
  """The amounts the credits service sells, its currency, and the waiver rule,
  with the ``pairing`` they were read under."""
  credentials = _paired()
  return {**_call("GET", "purchase-terms", credentials), "pairing": credentials["pairing"]}


def transactions(limit: int = 50, before: str | None = None) -> dict:
  """One page of the wallet's history, newest first. ``before`` is the
  ``next_cursor`` of the previous page (a ledger entry id); the service
  answers ``next_cursor`` only while older entries remain."""
  path = f"transactions?limit={max(1, min(int(limit), 200))}"
  if before is not None:
    path += f"&before={_path_piece(before, _UUID)}"
  return _call("GET", path, _paired())


def fund_models(amount_micro: int, idempotency_key: str) -> dict:
  """Move credits into this owner's Möbius-hosted model balance."""
  return _call("POST", "model-funding", _paired(), {
    "amount_micro": int(amount_micro), "idempotency_key": idempotency_key})


def prices(seller: str, app: str | None = None) -> dict:
  return _prices(seller, app, _paired())


def prices_for_confirmation(seller: str, app: str, *, pairing: str | None = None) -> tuple[dict, str]:
  """Return the prices and the pairing that supplied them, from one snapshot."""
  credentials = _payment_credentials(pairing)
  return _prices(seller, app, credentials), credentials["pairing"]


def _prices(seller: str, app: str | None, credentials: dict) -> dict:
  path = f"prices/{_path_piece(seller, _HANDLE)}"
  if app is not None:
    path += f"?app_slug={_path_piece(app, _SLUG)}"
  # A displayed price is one unit of this ledger's currency. Include the
  # balance's pin so apps and the owner's confirmation sheet never guess USD.
  currency = _call("GET", "balance", credentials).get("currency")
  if not isinstance(currency, str) or re.fullmatch(r"[a-z]{3}", currency) is None:
    raise CreditsUnavailable(
      "The credits service sent a price without a readable currency.",
      code="currency_unreadable")
  return {**_call("GET", path, credentials), "currency": currency}


def publish_price(app: str, action: str, price_micro: int,
                  description: str | None, enabled: bool) -> dict:
  """Set what one action of the owner's app costs other people."""
  path = f"priced-actions/{_path_piece(app, _SLUG)}/{_path_piece(action, _SLUG)}"
  return _call("PUT", path, _paired(), {
    "price_micro": int(price_micro), "description": description, "enabled": enabled})


def charge(seller: str, app: str, action: str, scoped_key: str,
           max_price_micro: int, *, buyer_app: str, pairing: str) -> dict:
  """Pay for one call to ``seller``'s priced action from this owner's credits.

  ``max_price_micro`` is the price the owner confirmed; a higher current price
  refuses with ``price_changed`` instead of charging more. ``scoped_key`` is the
  wallet key held with the original question. ``buyer_app``
  names that app in the owner's history, so it can say which one spent.
  ``pairing`` is the pairing that quoted that price: under any other pairing
  nothing is charged (``pairing_changed``). The credentials checked are the
  ones the charge is sent with.
  """
  credentials = _payment_credentials(pairing)
  result = _call("POST", "charges", credentials, {
    "seller": seller, "app": app, "action": action,
    "idempotency_key": scoped_key,
    "max_price_micro": int(max_price_micro), "buyer_app": buyer_app})
  return _checked_charge(result, credentials, scoped_key, app, action, listing_id=None, seller=seller)


# --- Listing-bound Pay ----------------------------------------------------------
#
# A handle can be renamed or reused, so with ``credits_listing_binding`` a
# payment names the seller's listing (its priced action's id) instead, and the
# owner's grant names the creator by their durable account id at one credits
# service: ``seller:<authority>.<seller_ref>``. A rename then changes only the
# label shown, never who is paid. An older service without these routes
# answers 404, which refuses; it never falls back to paying a handle.


def listing_binding_enabled() -> bool:
  return get_settings().credits_listing_binding


@dataclass(frozen=True)
class StableListing:
  """One listing as read for Pay, under the pairing it was read with."""
  listing_id: str
  creator: str  # ``seller:<authority>.<seller_ref>``, what a grant names
  seller: str  # the seller's credits wallet alias when read, shown to the owner only
  pairing: str
  currency: str


_DEFAULT_PORTS = {"https": 443, "http": 80}


def _service_identity(operator_url: str) -> str:
  """The service address as one spelling: lowercase scheme and host, no
  default port. The path and any other port still name a different service."""
  parts = urlsplit(operator_url)
  scheme, host = parts.scheme.lower(), parts.hostname or ""
  if ":" in host:
    host = f"[{host}]"
  port = parts.port
  netloc = host if port in (None, _DEFAULT_PORTS.get(scheme)) else f"{host}:{port}"
  return f"{scheme}://{netloc}{parts.path.rstrip('/')}"


def _authority(credentials: dict) -> str:
  # Seller ids belong to one credits service, not to whichever service is
  # connected later. A new key for the same service, or the same address
  # spelled another way, keeps the same authority.
  identity = _service_identity(credentials["operator_url"])
  return hashlib.sha256(identity.encode()).hexdigest()[:32]


def listing_for_pay(listing_id: str, app: str, action: str, *,
                    pairing: str | None) -> tuple[dict, StableListing]:
  """The listing a payment names, checked to be the app and action asked for."""
  credentials = _payment_credentials(pairing)
  row = _call("GET", f"v2/listings/{_path_piece(listing_id, _UUID)}", credentials)
  seller_ref, seller, currency = row.get("seller_ref"), row.get("seller"), row.get("currency")
  if (
    (row.get("listing_id"), row.get("app"), row.get("action")) != (listing_id, app, action)
    or not isinstance(seller_ref, str) or not _UUID.fullmatch(seller_ref)
    or not isinstance(seller, str) or not _HANDLE.fullmatch(seller)
    or not isinstance(currency, str) or not re.fullmatch(r"[a-z]{3}", currency)
    or row.get("enabled") is not True
  ):
    raise CreditsUnavailable("The original listing could not be verified.", code="listing_unverified")
  binding = StableListing(listing_id, f"seller:{_authority(credentials)}.{seller_ref}", seller,
                          credentials["pairing"], currency)
  return row, binding


def creator_review_labels(targets: list[str]) -> dict[str, tuple[str, str, str]]:
  """Each ``seller:`` target's credits wallet alias, host and pairing, for review.

  The labels come from the paired service under one pairing, never from the
  app, and a creator from any other service is refused rather than named.
  The alias is the wallet's own name, which the service locks once it sells;
  it is not the creator's mobius.you directory handle, which can be renamed
  and reused without changing it.
  """
  if not targets:
    return {}
  if not listing_binding_enabled():
    raise CreditsUnavailable("Listing-bound seller permissions are not enabled.", status=409,
                             code="stable_listing_unavailable")
  credentials = _paired()
  authority = _authority(credentials)
  host = urlsplit(credentials["operator_url"]).hostname or ""
  labels: dict[str, tuple[str, str, str]] = {}
  resolved: dict[str, str] = {}
  for target in targets:
    namespace, dot, seller_ref = target.partition("/")[0].removeprefix("seller:").partition(".")
    if not dot or namespace != authority or not _UUID.fullmatch(seller_ref):
      raise CreditsUnavailable("This creator is not from the connected credits service.",
                               status=409, code="seller_authority_changed")
    if seller_ref not in resolved:
      row = _call("GET", f"v2/creators/{seller_ref}", credentials)
      handle = row.get("seller")
      if row.get("seller_ref") != seller_ref or not isinstance(handle, str) \
          or not _HANDLE.fullmatch(handle):
        raise CreditsUnavailable("The creator's credits wallet couldn't be verified.",
                                 code="seller_unverified")
      resolved[seller_ref] = handle
    labels[target] = (resolved[seller_ref], host, credentials["pairing"])
  return labels


# What the service's receipt ``status`` says is left of a booked charge: only a
# charge still ``charged`` pays for its call; a reversal gave the buyer back
# some or all of it.
_STANDING, _REVERSED = "charged", ("partially_reversed", "reversed")


def _payment_credentials(pairing: str | None) -> dict:
  credentials = _paired()
  if pairing is not None and credentials["pairing"] != pairing:
    raise CreditsUnavailable("The credits connection changed since Pay was shown.",
                             status=409, code=CHARGE_PAIRING_CHANGED)
  return credentials


class CreditsAdoption(Base):
  """A package can be assigned and purged between two payment requests."""

  __tablename__ = "credits_adoptions"
  package_id = Column(String(128), primary_key=True)
  install_id = Column(String(32), primary_key=True)


@event.listens_for(models.App, "after_update")
def _remember_adoption(mapper, connection, app):
  # Commit the namespace link with the assignment itself. A rollback must
  # leave neither behind. No grant, receipt or Pay crosses installations.
  if inspect(app).attrs.package_id.history.has_changes() and app.package_id and app.install_id:
    connection.execute(sqlite_insert(CreditsAdoption).values(
      install_id=app.install_id, package_id=app.package_id,
    ).on_conflict_do_nothing(index_elements=["package_id", "install_id"]))


class CreditsLegacyScope(Base):
  """Row numbers once used by this package. Never proof of ownership."""

  __tablename__ = "credits_legacy_scopes"
  package_id = Column(String(128), primary_key=True)
  app_id = Column(Integer, primary_key=True)


@event.listens_for(models.App, "before_delete")
def _remember_legacy_scope(mapper, connection, app):
  # Until purge the live row provides this number. Save it in the same
  # transaction that frees it, even for packages assigned before upgrade.
  if app.package_id:
    connection.execute(sqlite_insert(CreditsLegacyScope).values(
      package_id=app.package_id, app_id=app.id,
    ).on_conflict_do_nothing(index_elements=["package_id", "app_id"]))


def legacy_keys(db: Session, app: models.App, call: str) -> tuple[str, ...]:
  rows = [app.id]
  if app.package_id:
    rows.extend(db.scalars(select(CreditsLegacyScope.app_id).where(
      CreditsLegacyScope.package_id == app.package_id, CreditsLegacyScope.app_id != app.id)))
  return tuple(app_scoped_key(f"app:{row}", call) for row in rows)


def previous_local_keys(db: Session, app: models.App, call: str) -> tuple[str, ...]:
  if not app.package_id:
    return ()
  prior = db.scalars(select(CreditsAdoption.install_id).where(
    CreditsAdoption.package_id == app.package_id, CreditsAdoption.install_id != app.install_id))
  return tuple(app_scoped_key(f"install:{old}", call) for old in prior)


def replacement_installations(db: Session, installation: str, package: str | None):
  """Follow package adoption even when the original local app is now gone."""
  if package:
    same_package = models.App.package_id == package
  else:
    same_package = models.App.package_id.in_(select(CreditsAdoption.package_id).where(
      CreditsAdoption.install_id == installation))
  return db.scalars(select(models.App.install_id).where(
    same_package, models.App.install_id != installation))


@contextmanager
def _pending_charges():
  """Short transactions only. A missing or unreadable journal cannot authorize a POST."""
  directory = _credentials_path().with_suffix(".payments")
  path = directory / "pending.sqlite3"
  try:
    # Only the creator of this side's directory may initialize the journal.
    # A missing file, empty schema or interrupted setup is not a clean slate.
    directory.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
      directory.mkdir(mode=0o700)
      create = True
    except FileExistsError:
      create = False
    mode = "rwc" if create else "rw"
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode={mode}", uri=True)) as db, db:
      for statement in connection_pragmas():
        db.execute(statement)
      db.execute("BEGIN IMMEDIATE")
      if create:
        db.execute("""CREATE TABLE pending (
          installation TEXT PRIMARY KEY, package TEXT UNIQUE,
          sent TEXT UNIQUE NOT NULL, pairing TEXT NOT NULL, retried INTEGER NOT NULL,
          settled INTEGER NOT NULL DEFAULT 0, service TEXT NOT NULL
        )""")
        # The owner's answer about the exact earlier payment shown: one
        # charge on one service under an old row number. Used makes it this
        # installation's settled payment; not this app's stops only that
        # charge from blocking a new Pay. The same old key on another wallet
        # is another payment and gets its own question.
        db.execute("""CREATE TABLE earlier (
          installation TEXT NOT NULL, legacy TEXT NOT NULL, service TEXT NOT NULL,
          charge_id TEXT NOT NULL, used INTEGER NOT NULL,
          PRIMARY KEY (installation, legacy, service, charge_id)
        )""")
      yield db
  except (OSError, sqlite3.Error) as error:
    raise _charge_outcome_unknown() from error


@dataclass(frozen=True)
class ChargeReference:
  sent: str
  pairing: str  # the connection (service and key) the charge was sent with
  settled: bool
  service: str  # that service's ``_authority``; a replacement key keeps it
  # An earlier payment the owner chose to use: only this charge is its receipt.
  claimed: str | None = None


def _reference(db: sqlite3.Connection, installation: str, package: str | None) -> ChargeReference | None:
  rows = db.execute("SELECT sent, pairing, settled, service FROM pending WHERE installation = ? OR package = ?",
                    (installation, package)).fetchall()
  if not rows:
    return None
  # The installation and package each have their own dispatch. This
  # blocks checkout, not the owner's entire list. Identify only the
  # local retry's wallet; neither row can supply a receipt here.
  if len(rows) == 2:
    for sent, pairing, *_ in rows:
      if sent == installation:
        raise ChargeHistoryConflict(pairing)
  # An unattributable reference is not evidence of a local retry. An old
  # row number's key is attributable only as a settled payment the owner
  # chose to use for this installation.
  claimed = None
  if len(rows) == 1 and rows[0][0] not in (installation, package):
    claimed = _used_earlier(db, installation, rows[0])
  if len(rows) != 1 or (rows[0][0] not in (installation, package) and claimed is None):
    raise _charge_outcome_unknown()
  sent, pairing, settled, service = rows[0]
  return ChargeReference(sent, pairing, bool(settled), service, claimed)


class ChargeHistoryConflict(CreditsUnavailable):
  """Known histories veto this key. Only the matching wallet question can be retired."""

  def __init__(self, pairing: str) -> None:
    reason = _charge_outcome_unknown()
    super().__init__(reason.message, status=reason.status, code=reason.code)
    self.pairing = pairing


def charge_reference(installation: str, package: str | None,
                     previous: tuple[str, ...] = (), *, associate: bool = True) -> ChargeReference | None:
  """Remember scoped hashes, the wallet fingerprint and service, not consent or receipts."""
  with _pending_charges() as db:
    for old in previous:
      # An earlier installation may never have retried after adoption.
      # Its local key can veto a second charge, never supply a receipt.
      prior = db.execute("SELECT pairing FROM pending WHERE sent = ?", (old,)).fetchone()
      if prior:
        local = db.execute("SELECT pairing FROM pending WHERE sent = ?", (installation,)).fetchone()
        raise ChargeHistoryConflict((local or prior)[0])
    reference = _reference(db, installation, package)
    if associate and reference and package:
      db.execute("UPDATE pending SET package = ? WHERE installation = ? AND package IS NULL",
                 (package, installation))
    return reference


# Before a package's first journal entry, a lookup may still discover an
# older purchase. Pin that discovery to one wallet until the read (and any
# settlement) finishes. Reads are not dispatches: a miss, exception or
# restart must not leave a permanent purchase record. Never lock over HTTP.
_discovery_lock = threading.Lock()
_discoveries: dict[str, tuple[str, int]] = {}


@contextmanager
def _booking_wallet(package: str | None, pairing: str | None):
  if not package:
    yield _payment_credentials(pairing)
    return
  with _discovery_lock:
    credentials = _payment_credentials(pairing)
    wallet = credentials["pairing"]
    active, readers = _discoveries.get(package, (wallet, 0))
    if active != wallet:
      raise _charge_outcome_unknown()
    _discoveries[package] = (wallet, readers + 1)
  try:
    yield credentials
  finally:
    with _discovery_lock:
      _, readers = _discoveries[package]
      if readers == 1:
        del _discoveries[package]
      else:
        _discoveries[package] = (wallet, readers - 1)


def reserve_charge(installation: str, package: str | None, sent: str, pairing: str, *,
                   expected: ChargeReference | None) -> None:
  """Commit the exact destination before dispatch, rechecking after any quote."""
  service = _authority(_payment_credentials(pairing))
  with _pending_charges() as db:
    # A Pay may predate another wallet's lookup. Check inside the same
    # transaction as the journal read so a completed discovery is visible.
    if package:
      with _discovery_lock:
        active = _discoveries.get(package)
        if active and active[0] != pairing:
          raise _charge_outcome_unknown()
    reference = _reference(db, installation, package)
    # The result of a wallet read is valid only for the dispatch history
    # it started with. Another reader may have settled the purchase.
    if reference != expected:
      raise _charge_outcome_unknown()
    if reference is None:
      db.execute("INSERT INTO pending VALUES (?, ?, ?, ?, 0, 0, ?)",
                 (installation, package, sent, pairing, service))
    elif (reference.sent, reference.pairing) == (sent, pairing) and not reference.settled:
      db.execute("UPDATE pending SET retried = 1 WHERE sent = ?", (sent,))
    else:
      raise _charge_outcome_unknown()


def settle_charge(sent: str, pairing: str, *, refused: bool = False,
                  package_keys: tuple[str, str] | None = None, service: str = "") -> None:
  with _pending_charges() as db:
    if refused:
      # Refusing a retry cannot disprove an earlier charge.
      db.execute("DELETE FROM pending WHERE sent = ? AND pairing = ? AND retried = 0 AND settled = 0",
                 (sent, pairing))
      return
    if package_keys:
      # An older booking may first become known through a successful
      # lookup, without a dispatch record from this version of Möbius.
      package, installation = package_keys
      existing = _reference(db, installation, package)
      if not existing:
        db.execute("INSERT INTO pending VALUES (?, ?, ?, ?, 0, 1, ?)",
                   (installation, package, sent, pairing, service))
        return
      if existing.sent != sent or existing.pairing != pairing:
        raise _charge_outcome_unknown()
    # A reply can arrive after a replacement installation has already
    # opened Pay on another wallet. Never free that purchase for reuse.
    db.execute("UPDATE pending SET settled = 1 WHERE sent = ? AND pairing = ?", (sent, pairing))


def _has_booking(credentials: dict, key: str) -> bool:
  """Only an explicit miss rules out a competing or unattributable charge."""
  return _any_booking(credentials, key) is not None


def _any_booking(credentials: dict, key: str) -> dict | None:
  """The raw booking under ``key``, whatever it paid; None only on an explicit miss."""
  try:
    return _call("GET", f"{_BOOKED_CHARGE_PATH}{key}", credentials)
  except CreditsUnavailable as error:
    if error.code == "charge_not_found":
      return None
    if isinstance(error, KeyRefused):
      raise
    raise _charge_outcome_unknown() from error


def booked_charge(keys: tuple[str, ...], legacy_keys: tuple[str, ...], app: str, action: str, *,
                  listing_id: str | None, seller: str, pairing: str | None,
                  read_only: bool, reference: ChargeReference | None) -> tuple[dict | None, str]:
  """Recover an attributable booking or clear a new quote on this same wallet.

  A pending dispatch identifies the one reference that can settle it.
  Otherwise prefer the package, then this installation, never another's.
  A legacy row number can only block a purchase, not establish ownership.

  A recorded dispatch belongs to the wallet it was sent to, not to the key
  that reached it: after the owner reconnects with a replacement key, the
  wallet is asked for the recorded booking. The service searches only the
  caller's own account, so a booking it holds under the exact key sent is its
  proof that this connection reaches that payment. Nothing is ever sent to
  charge on another connection; without that proof it stays ``pairing_changed``.

  Every checkout needs the wallet's booking lookup: without it a receipt
  could never be read back, so an older service refuses before any question.
  """
  journal = reference.pairing if reference else None

  def remember(key: str) -> None:
    if reference and reference.settled:
      return
    if len(keys) > 1:
      settle_charge(key, journal or credentials["pairing"], package_keys=(keys[0], keys[1]),
                    service=_authority(credentials))
    elif reference:
      settle_charge(key, journal)

  package = keys[0] if len(keys) > 1 and not reference else None
  with _booking_wallet(package, None if reference else pairing) as credentials:
    replaced = reference is not None and credentials["pairing"] != reference.pairing
    if replaced and _authority(credentials) != reference.service:
      # Another service never holds this dispatch; it is not asked.
      raise _sent_elsewhere()
    for index, key in enumerate((reference.sent,) if reference else keys):
      try:
        booked = _read_booking(credentials, key, app, action, listing_id=listing_id, seller=seller,
                               read_only=read_only or replaced,
                               claimed=reference.claimed if reference else None)
      except BookingRefusal as refusal:
        # A verified booking can rule out reuse without paying this call.
        remember(key)
        refusal.pairing = journal or refusal.pairing
        raise
      except LookupUnavailable:
        if index:
          raise  # One key was answered: the route exists, this answer is unknown.
        if reference is None:
          raise CreditsUnavailable(
            "This credits service can't check for an earlier payment yet, so this app can't pay "
            "until the service is updated. Nothing was charged.",
            status=409, code="credits_service_outdated") from None
        raise
      if replaced and booked is None:
        # No proof this connection reaches the recorded payment's wallet.
        raise _sent_elsewhere()
      if reference:
        if reference.settled and booked is None:
          raise _charge_outcome_unknown()
        # A confirmed booking under the first-choice key will still win on
        # the next read. On a miss or recovery under a lower-priority key,
        # another booking could instead mask a late charge or swap receipts.
        if booked is None or key != keys[0]:
          if any(_has_booking(credentials, other) for other in keys if other != key):
            raise _charge_outcome_unknown()
      if booked is not None:
        remember(key)
        return booked, journal or credentials["pairing"]
  # A decline covers only the very charge the owner saw: the same old key on
  # another wallet of this service is another payment and still blocks.
  declined = _declined_earlier(keys[-1]) if legacy_keys else frozenset()
  service = _authority(credentials)
  found = [(old, booked) for old in legacy_keys for booked in [_any_booking(credentials, old)]
           if booked is not None and (old, service, booked.get("charge_id")) not in declined]
  if found:
    # Only the owner can say whose it is. Offer exactly one standing payment
    # for this very call, and only when nothing was sent from this version.
    earlier = None
    if reference is None and len(found) == 1:
      earlier = _earlier_payment(credentials, *found[0], app, action,
                                 listing_id=listing_id, seller=seller)
    raise LegacyPayment(earlier)
  return None, credentials["pairing"]


@dataclass(frozen=True)
class EarlierPayment:
  """A standing payment for this exact call under an old row-number key,
  read from the wallet, for the owner to claim or disown. Never proof alone."""
  legacy_key: str
  charge_id: str
  amount_micro: int
  seller: str  # the seller's credits wallet alias, as the service reports it
  paid_at: str
  currency: str
  pairing: str
  service: str


class LegacyPayment(CreditsUnavailable):
  """An old row number's booking blocks this payment until the owner decides.

  ``earlier`` is set only when that booking can be put to the owner."""

  def __init__(self, earlier: EarlierPayment | None) -> None:
    super().__init__(
      "This payment cannot be attributed to this installation. Check the wallet before continuing.",
      status=409, code="legacy_payment_unverified")
    self.earlier = earlier


def _earlier_payment(credentials: dict, key: str, booked: dict, app: str, action: str, *,
                     listing_id: str | None, seller: str) -> EarlierPayment | None:
  """The booking under ``key`` if it paid exactly this call and still stands."""
  try:
    booked = _verified_booking(credentials, booked, app, action, listing_id=listing_id, seller=seller)
  except CreditsUnavailable:
    return None  # Another call, refunded or unreadable: never offered.
  charge_id, amount, alias = booked["charge_id"], booked.get("amount_micro"), booked.get("seller")
  try:
    receipt = _call("GET", f"charges/{charge_id}", credentials)
    currency = _call("GET", "balance", credentials).get("currency")
  except CreditsUnavailable:
    return None
  paid_at = receipt.get("created_at")
  if (receipt.get("charge_id") != charge_id or not isinstance(paid_at, str) or not paid_at
      or type(amount) is not int or amount < 0
      or not isinstance(alias, str) or not _HANDLE.fullmatch(alias)
      or not isinstance(currency, str) or not re.fullmatch(r"[a-z]{3}", currency)):
    return None
  return EarlierPayment(key, charge_id, amount, alias, paid_at[:40], currency,
                        credentials["pairing"], _authority(credentials))


def _used_earlier(db: sqlite3.Connection, installation: str, row: tuple) -> str | None:
  """The charge the owner chose to use under this settled old key, if any."""
  sent, _pairing, settled, service = row
  if not settled:
    return None
  claims = db.execute(
    "SELECT charge_id FROM earlier WHERE installation = ? AND legacy = ? AND service = ? AND used = 1",
    (installation, sent, service)).fetchall()
  return claims[0][0] if len(claims) == 1 else None


def _declined_earlier(installation: str) -> frozenset[tuple[str, str, str]]:
  """(old key, service, charge id) of each earlier payment the owner disowned."""
  with _pending_charges() as db:
    return frozenset(db.execute(
      "SELECT legacy, service, charge_id FROM earlier WHERE installation = ? AND used = 0",
      (installation,)).fetchall())


def answer_earlier_payment(installation: str, package: str | None, earlier: EarlierPayment, *,
                           use: bool) -> None:
  """Record the owner's answer about an earlier payment; nothing is charged.

  Use journals it as this installation's settled payment, so its receipt is
  read back under that key from then on. Not this app's lets a new Pay ask.
  Either answer holds only on the connection that showed the payment.
  """
  _payment_credentials(earlier.pairing)
  with _pending_charges() as db:
    answer = (installation, earlier.legacy_key, earlier.service, earlier.charge_id)
    if not use:
      db.execute("INSERT OR IGNORE INTO earlier VALUES (?, ?, ?, ?, 0)", answer)
      return
    db.execute("INSERT OR IGNORE INTO earlier VALUES (?, ?, ?, ?, 1)", answer)
    existing = _reference(db, installation, package)
    if existing is None:
      # ``sent`` is unique: one earlier payment is claimed by one installation.
      db.execute("INSERT INTO pending VALUES (?, ?, ?, ?, 0, 1, ?)",
                 (installation, package, earlier.legacy_key, earlier.pairing, earlier.service))
    elif (existing.sent, existing.pairing, existing.settled) != (earlier.legacy_key, earlier.pairing, True):
      raise _charge_outcome_unknown()


def _sent_elsewhere() -> CreditsUnavailable:
  return CreditsUnavailable("The credits connection changed since this payment was sent.",
                            status=409, code=CHARGE_PAIRING_CHANGED)


def reconnected(reference: ChargeReference | None) -> bool:
  """Whether a recorded dispatch's connection has since been replaced."""
  credentials = load_credentials()
  return bool(reference and credentials and credentials["pairing"] != reference.pairing)


class LookupUnavailable(CreditsUnavailable):
  """The wallet has no booking lookup: whether a payment was booked is unknown."""

  def __init__(self) -> None:
    reason = _charge_outcome_unknown()
    super().__init__(reason.message, status=reason.status, code=reason.code)


class BookingRefusal(CreditsUnavailable):
  """The wallet identified a booking, but it cannot pay the requested call."""

  def __init__(self, pairing: str, reason: CreditsUnavailable) -> None:
    super().__init__(reason.message, status=reason.status, code=reason.code)
    self.pairing = pairing


def _read_booking(credentials: dict, scoped_key: str, app: str, action: str, *,
                  listing_id: str | None, seller: str, replay_id: str | None = None,
                  read_only: bool = False, claimed: str | None = None) -> dict | None:
  """Validate the booking, including the exact charge when reconciling a POST replay.

  ``claimed`` is the charge the owner chose to use under an old key. Whose
  payment the evidence is comes first: a booking for any other charge is
  neither its receipt nor its refund, so it is not interpreted at all.
  """
  try:
    booked = _call("GET", f"{_BOOKED_CHARGE_PATH}{scoped_key}", credentials)
  except CreditsUnavailable as error:
    if error.code == "charge_not_found":
      return None
    if error.code == "lookup_unavailable":
      # A pre-cutover handle retry can never initiate a new payment.
      if read_only:
        return None
      raise LookupUnavailable() from error
    raise
  if claimed is not None and booked.get("charge_id") != claimed:
    raise _sent_elsewhere()
  return _verified_booking(credentials, booked, app, action, listing_id=listing_id, seller=seller,
                           replay_id=replay_id)


def _verified_booking(credentials: dict, booked: dict, app: str, action: str, *,
                      listing_id: str | None, seller: str, replay_id: str | None = None) -> dict:
  def field(name: str, pattern: re.Pattern[str]) -> str:
    value = booked.get(name)
    if not isinstance(value, str) or not pattern.fullmatch(value):
      raise _charge_outcome_unknown()
    return value

  status = booked.get("status")
  if status not in (_STANDING, *_REVERSED):
    raise _charge_outcome_unknown()
  charge_id = field("charge_id", _UUID)
  # Only a valid, complete identity can prove the key paid for another call.
  booked_call = (
    field("listing_id", _UUID) if listing_id is not None else field("seller", _HANDLE),
    field("app", _SLUG), field("action", _SLUG),
  )
  expected_call = (listing_id if listing_id is not None else seller, app, action)
  if replay_id is not None:
    # Contradictory answers cannot prove either payment or a key conflict.
    if charge_id != replay_id or booked_call != expected_call:
      raise _charge_outcome_unknown()
  # Only after verifying the booking identity do we know this key is
  # occupied. Never promote a transport error or a malformed identity to
  # that evidence, and never return a receipt for a conflicting call.
  try:
    if booked_call != expected_call:
      raise CreditsUnavailable("That key was used for a different call.", status=409,
                               code="idempotency_conflict")
    if status != _STANDING:
      raise CreditsUnavailable(
        "The payment made under this key was refunded, so it no longer pays for this call.",
        status=409, code="charge_reversed")
    _check_no_refund(booked)
  except CreditsUnavailable as reason:
    raise BookingRefusal(credentials["pairing"], reason) from reason
  return {**booked, "replayed": True}


def _check_no_refund(receipt: dict) -> None:
  reversed_micro = receipt.get("reversed_micro", 0)
  if (receipt.get("status", _STANDING) != _STANDING
      or type(reversed_micro) is not int or reversed_micro != 0):
    raise _charge_outcome_unknown()


def charge_bound(binding: StableListing, scoped_key: str, price_micro: int, *,
                 app: str, action: str, buyer_app: str) -> dict:
  """Pay the listing the owner confirmed, at its confirmed price.

  ``scoped_key`` is already ``app_scoped_key``'s. A service re-paired since the
  owner saw the payment refuses with ``pairing_changed`` and charges nothing.
  """
  credentials = _payment_credentials(binding.pairing)
  result = _call("POST", "v2/charges", credentials, {
    "listing_id": binding.listing_id, "idempotency_key": scoped_key,
    "price_micro": int(price_micro), "buyer_app": buyer_app})
  return _checked_charge(result, credentials, scoped_key, app, action,
                         listing_id=binding.listing_id, seller=binding.seller)


def _checked_charge(result: dict, credentials: dict, scoped_key: str, app: str, action: str, *,
                    listing_id: str | None, seller: str) -> dict:
  charge_id = result.get("charge_id")
  if ((listing_id is not None and result.get("listing_id") != listing_id)
      or not isinstance(result.get("replayed"), bool)
      or not isinstance(charge_id, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", charge_id)
      or (listing_id is not None and not _UUID.fullmatch(charge_id))):
    raise _charge_outcome_unknown()
  if result["replayed"]:
    # POST repeats the original receipt even after a refund. Read its current
    # status under the same wallet and key, never a newly paired wallet.
    booked = _read_booking(credentials, scoped_key, app, action, listing_id=listing_id,
                           seller=seller, replay_id=charge_id)
    if booked is None:
      raise _charge_outcome_unknown()
    # A verified reversal above is definitive. Otherwise the replay and
    # current booking must both be consistent with a standing payment.
    _check_no_refund(result)
    return booked
  _check_no_refund(result)
  return result


def own_sale_receipt(charge_id: str, apps: list[str]) -> dict:
  """A charge that paid this owner for one of ``apps``: a claimed sale, checked.

  A marketplace app unlocks an item for a buyer on another Möbius only after
  this confirms the charge id that buyer handed over. The credits service shows
  any charge to any key holder who has its id, so the scope is applied here: an
  app sees only payments to this installation's own account for the priced
  apps it declared, never the owner's own purchases or a sale of another app.
  With listing-bound Pay the service proves the sale was to this wallet from
  its key and the handle is never compared. Otherwise the account's handle is
  read fresh each time, so a renamed account never matches its old name.
  Reading a receipt moves no money, so its failures keep the service's own
  refusal.
  """
  credentials = _paired()
  receipt_id = _path_piece(charge_id, _UUID)
  if listing_binding_enabled():
    receipt = _call("GET", f"v2/seller-receipts/{receipt_id}", credentials)
    if receipt.get("charge_id") == charge_id and receipt.get("app") in apps:
      return receipt
  else:
    receipt = _call("GET", f"charges/{receipt_id}", credentials)
    seller = receipt.get("seller")
    if receipt.get("app") in apps and isinstance(seller, str) \
        and seller == _call("GET", "balance", credentials).get("handle"):
      return receipt
  raise CreditsUnavailable(
    "No charge to you for this app has that id.", status=404, code="charge_not_found")


def app_scoped_key(payer: str, idempotency_key: str) -> str:
  """The idempotency key the credits service sees for one app's charge.

  The service replays a charge by buyer account and key, and every app here
  pays from the same account. So an app's own key is scoped to that app before
  it leaves: two apps that pick the same key make two charges (or a conflict)
  of their own, never a replay of each other's, while one app's retry still
  replays its own. A digest keeps any key an app may send within the service's
  8 to 200 characters.
  """
  digest = hashlib.sha256(json.dumps([payer, idempotency_key]).encode()).hexdigest()
  return f"app-{digest}"


# --- Earnings -----------------------------------------------------------------


def start_connect() -> dict:
  """Stripe's page for connecting the account that receives withdrawals."""
  started = _call("POST", "payouts/connect", _paired(), {})
  return {"connect_url": _stripe_page(started.get("connect_url"), "connect.stripe.com")}


def payout_action(action: str) -> dict:
  """``convert`` cleared earnings to credits, ``withdraw`` them, or ``disconnect``."""
  return _call("POST", f"payouts/{action}", _paired(), {})
