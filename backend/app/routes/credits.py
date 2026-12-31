"""The owner's credits at the paired credits service (``app.credits_client``).

Every route here is gated by exactly one dependency that both identifies the
caller and applies the whole rule for what it may do:

- ``get_credits_reader``: the balance, earnings, history and purchase terms.
  The owner, or an app holding the reviewed ``credits_manage`` grant; never
  a shared-browser guest.
- ``get_credits_controller``: pairing, buying, model funding, publishing a
  price and moving earnings. Direct owner input or an accepted Store grant;
  never an agent acting as the owner or with an agent-minted app credential.
- ``get_credits_spender``: an app's own service paying for one priced call,
  under its ``spend_credits`` grant.
- ``get_credits_price_reader``: a seller's public prices, which a paying app
  shows before it charges.
- ``get_credits_receipt_reader``: one charge's receipt, which a marketplace
  checks before it unlocks what a buyer says they paid for, under its
  read-only ``check_credits_charges`` grant.

This is money, so ``credits_manage`` is its own critical grant: the
``identity_manage`` grant the identity routes accept covers the sign-in link
only and never reaches these routes. The paths stay under ``/api/identity``,
where the app contract documents them.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app import app_consent, credits_client, credits_confirmations, models
from app.config import get_settings
from app.database import get_db
from app.deps import (
  app_manages_credits,
  credits_charge_apps,
  get_credits_controller,
  get_credits_price_reader,
  get_credits_reader,
  get_credits_receipt_reader,
  get_credits_spender,
  reject_cross_site,
  spend_credits_allows,
  spend_credits_targets,
  stable_creator_can_be_paid,
)
from app.provider_usage import provider_allowance_changed
from app.providers import mobius_account_changed

router = APIRouter(
  prefix="/api/identity/credits",
  tags=["credits"],
  dependencies=[Depends(reject_cross_site)],
)


class _PairRequest(BaseModel):
  operator_url: str = Field(max_length=2000)
  key: str = Field(max_length=500)


class _TopupRequest(BaseModel):
  amount_cents: int = Field(gt=0)
  waiver_accepted: bool = False
  # The ``pairing`` the purchase terms were read under; a re-paired service
  # refuses rather than sell on terms the owner never saw.
  pairing: str | None = Field(default=None, max_length=64)


class _PayoutRequest(BaseModel):
  pairing: str = Field(min_length=1, max_length=64)
  amount_micro: int = Field(strict=True, gt=0)


class _WithdrawalRequest(BaseModel):
  pairing: str = Field(min_length=1, max_length=64)
  # Minor units of the wallet's currency.
  amount_minor: int = Field(strict=True, gt=0)
  # The masked destination is for display, not an account identifier.
  destination_ref: str = Field(pattern=r"\S", max_length=64)


class _ConfirmWithdrawalRequest(BaseModel):
  pairing: str = Field(min_length=1, max_length=64)
  # The exact quote the owner was shown.
  quote_version: int = Field(strict=True, ge=0)


class _ReservedWithdrawalRequest(BaseModel):
  pairing: str = Field(min_length=1, max_length=64)


class _FundingRequest(BaseModel):
  amount_micro: int = Field(gt=0)
  idempotency_key: str = Field(min_length=8, max_length=200)


class _PriceRequest(BaseModel):
  price_micro: int = Field(ge=0)
  description: str | None = Field(default=None, max_length=300)
  enabled: bool = True


class _ChargeRequest(BaseModel):
  # The listing to pay, required with listing-bound Pay and refused without it.
  listing_id: str | None = Field(default=None, min_length=36, max_length=36)
  seller: str = Field(min_length=1, max_length=40)
  app: str = Field(min_length=1, max_length=80)
  action: str = Field(min_length=1, max_length=80)
  idempotency_key: str = Field(min_length=8, max_length=200)
  # The price the app showed the owner; a higher current price refuses.
  max_price_micro: int = Field(ge=0)
  # Only "credits" for now; any other method is refused rather than ignored,
  # so an app asking for a card payment is never charged credits instead.
  method: str = Field(default="credits", max_length=20)


def _credits(action, *args):
  try:
    return action(*args)
  except credits_client.CreditsUnavailable as error:
    raise credits_client.as_http(error) from error


@router.get("")
def read_credits(_owner: models.Owner = Depends(get_credits_reader)):
  """Balance and earnings from the paired credits service, never stored here."""
  return credits_client.summary()


@router.post("/pair")
def pair_credits(
  body: _PairRequest,
  _owner: models.Owner = Depends(get_credits_controller),
):
  return _credits(credits_client.pair, body.operator_url, body.key)


@router.post("/pair/account")
def pair_credits_with_account(_owner: models.Owner = Depends(get_credits_controller)):
  """Connect a Möbius launched from mobius.you to its owner's wallet in one step."""
  return _credits(credits_client.pair_with_account)


@router.post("/unpair")
def unpair_credits(_owner: models.Owner = Depends(get_credits_controller)):
  return credits_client.unpair()


@router.post("/topup")
def start_credits_topup(
  body: _TopupRequest,
  _owner: models.Owner = Depends(get_credits_controller),
):
  return _credits(
    credits_client.start_topup,
    body.amount_cents, body.waiver_accepted, body.pairing)


@router.get("/balance")
def read_credits_balance(_owner: models.Owner = Depends(get_credits_reader)):
  """What the owner can spend now, which the Pay sheet shows beside a price."""
  return _credits(credits_client.balance)


@router.get("/purchase-terms")
def read_credits_purchase_terms(_owner: models.Owner = Depends(get_credits_reader)):
  return _credits(credits_client.purchase_terms)


def _credits_added() -> None:
  """Credits also pay for Möbius models, whose held readings are now old.
  Call on the event loop: open screens are told to read again."""
  mobius_account_changed()
  provider_allowance_changed("mobius", get_settings().data_dir)


@router.get("/topups/{topup_id}")
async def read_credits_topup(
  topup_id: str,
  _owner: models.Owner = Depends(get_credits_reader),
):
  """A purchase's state. Reading it after Stripe's page confirms payment."""
  topup = await run_in_threadpool(_credits, credits_client.read_topup, topup_id)
  if topup.get("status") == "paid":
    _credits_added()
  return topup


@router.get("/transactions")
def read_credits_transactions(
  limit: int = 50,
  before: str | None = None,
  pairing: str | None = None,
  _owner: models.Owner = Depends(get_credits_reader),
):
  """One page of wallet history; pass the previous page's ``next_cursor`` as ``before``."""
  return _credits(credits_client.transactions, limit, before, pairing)


@router.post("/model-funding")
def fund_model_balance(
  body: _FundingRequest,
  _owner: models.Owner = Depends(get_credits_controller),
):
  """Spend credits on Möbius-hosted model usage."""
  return _credits(credits_client.fund_models, body.amount_micro, body.idempotency_key)


@router.get("/prices/{seller}")
def read_credits_prices(
  seller: str,
  app_slug: str | None = None,
  reader: models.Owner | models.App = Depends(get_credits_price_reader),
  db: Session = Depends(get_db),
):
  """A seller's published prices, which a paying app shows before it charges."""
  return _payer_response(db, reader, lambda: credits_client.prices(seller, app_slug),
                         credits_client.payer_prices_view)


@router.put("/prices/{app_slug}/{action}")
def publish_credits_price(
  app_slug: str,
  action: str,
  body: _PriceRequest,
  _owner: models.Owner = Depends(get_credits_controller),
):
  """Set what one action of the owner's app costs other people."""
  return _credits(
    credits_client.publish_price,
    app_slug, action, body.price_micro, body.description, body.enabled)


@router.post("/charges")
def charge_credits_for_call(
  body: _ChargeRequest,
  app: models.App = Depends(get_credits_spender),
  db: Session = Depends(get_db),
):
  """An app's own service pays for one priced call from the owner's credits.

  The price is the seller's, read at the credits service, so the app cannot
  choose what a call costs; it can only refuse to pay more than it showed.
  It pays only the ``"<seller>/<app>"`` (or ``"*/<app>"``) entries the owner
  allowed. With listing-bound Pay the charge names a ``listing_id`` and pays
  only a ``"seller:<id>/<app>"`` (or ``"*/<app>"``) entry; the handle it sends
  is never who is paid. A handle-named retry then only reads back a charge
  booked under its key before the cutover, and pays nothing; a listing-bound
  one reads back its booked charge before any new quote, including a re-quote.
  """
  if body.method != "credits":
    raise HTTPException(422, {
      "code": "payment_method_unsupported",
      "message": "Only payments from Möbius credits are supported.",
    })
  return _payer_response(db, app, lambda: _pay_or_recover(db, app, body),
                         credits_client.payer_charge_view)


def _payer_response(db: Session, reader: models.Owner | models.App, call, public_view) -> dict:
  """Apply the same wallet privacy rule to successful and refused prices and payments."""
  owner = isinstance(reader, models.Owner)
  manager = not owner and app_manages_credits(reader)

  def disclose() -> bool:
    return owner or (manager and _current_payer(db, reader, manage=True))

  try:
    result = call()
    return result if disclose() else public_view(result)
  except credits_client.CreditsUnavailable as error:
    raise credits_client.as_http(error if disclose() else credits_client.payer_refusal_view(error)) from error


def _current_payer(db: Session, app: models.App, *, manage: bool = False) -> bool:
  """Recheck the request's authority without refreshing its original snapshot."""
  # Project the fields used by the consent rules, not the cached ORM object.
  row = db.execute(select(
    models.App.manifest_url, models.App.capability_contract, models.App.accepted_consent,
    models.App.project_templates_json,
  ).where(
    models.App.id == app.id, models.App.deleted_at.is_(None),
    models.App.install_id == app.install_id, models.App.package_id == app.package_id,
    models.App.token_nonce == app.token_nonce,
  )).one_or_none()
  # Compare the targets checked for this request, including for a local app
  # without a consent id. Re-acceptance never revives an old request.
  return (row is not None and app_consent.gated(row) == app_consent.gated(app)
          and app_consent.session_valid(row, app_consent.session_id(app))
          and spend_credits_targets(row) == spend_credits_targets(app)
          and (not manage or app_manages_credits(row)))


def _pay_or_recover(db: Session, app: models.App, body: _ChargeRequest) -> dict:
  # A package survives reinstallation. A local app's slug and row number
  # can both be reused after purge. Neither identifies a payment.
  if not app.install_id:
    raise HTTPException(503, {"code": "installation_unavailable",
                              "message": "The app's installation identity is unavailable."})
  installation = f"install:{app.install_id}"
  payer = f"package:{app.package_id}" if app.package_id else installation
  key = credits_client.app_scoped_key(installation, body.idempotency_key)
  wallet_key = credits_client.app_scoped_key(payer, body.idempotency_key)
  stable = credits_client.listing_binding_enabled()
  terms = dict(seller="" if stable else body.seller, priced_app=body.app, action=body.action,
               max_price_micro=body.max_price_micro, listing_id=body.listing_id)
  if not stable and body.listing_id is not None:
    raise HTTPException(409, {
      "code": "stable_listing_unavailable",
      "message": "Listing-bound Pay is not available.",
    })
  if not stable and not spend_credits_allows(app, body.seller, body.app):
    raise HTTPException(403, {
      "code": "seller_not_allowed",
      "message": (
        f"This app may not pay {body.seller}/{body.app}: its spend_credits "
        "permission does not list it."
      ),
    })
  # The request may have loaded a local app before a package was assigned
  # and paid. Read columns, not the cached App, inside the decision window.
  # Never transplant this request's grants onto a replacement installation.
  decision = credits_confirmations.held(app.install_id, key)
  identity = (app.install_id, app.package_id)

  if not _current_payer(db, app):
    raise credits_confirmations.retry_same_key()
  previous = credits_client.previous_local_keys(db, app, body.idempotency_key)
  # The stable release paid local apps under the row number: never a receipt,
  # but a booking there blocks a second Pay for the same call. Only an
  # installation present at upgrade can have one.
  stable_key = credits_client.stable_release_key(db, app, body.idempotency_key)
  held = decision.payment
  keys = (wallet_key, key) if app.package_id else (key,)
  package = wallet_key if app.package_id else None
  try:
    reference = credits_client.charge_reference(key, package, previous)
  except credits_client.ChargeHistoryConflict as veto:
    credits_confirmations.resolved(app.install_id, key, veto.pairing)
    raise
  pairing = held.pairing if held else None
  send_key = wallet_key
  if reference:
    # Settling one wallet's package charge would leave the other wallet's
    # local Pay usable. Preserve the reference until that decision expires.
    if held and held.pairing != reference.pairing:
      raise credits_confirmations.retry_same_key()
    send_key, pairing = reference.sent, reference.pairing
  read_only = stable and body.listing_id is None

  # A local question may predate discovery of a package purchase.
  # Like a retry question, neither waiting nor Cancel settles that purchase.
  reconcile = held and (held.retrying or held.wallet_key != wallet_key) and not decision.in_flight

  def resolved(wallet: str) -> None:
    credits_confirmations.resolved(identity[0], key, wallet)
    # A local dispatch may have acquired a package and been replaced
    # while the wallet was answering. Retire only that purchase's stale
    # prompt, without transferring consent or receipts.
    for current in credits_client.replacement_installations(db, *identity):
      replacement_key = credits_client.app_scoped_key(f"install:{current}", body.idempotency_key)
      credits_confirmations.resolved(current, replacement_key, wallet)

  def lookup():
    if stable and held and decision.state == credits_confirmations.CONFIRMED:
      _check_creator_grant(app, held)
    try:
      booked, connection = credits_client.booked_charge(
        keys, body.app, body.action, listing_id=body.listing_id,
        seller=body.seller, pairing=pairing, read_only=read_only, reference=reference,
        stable_key=stable_key)
    except credits_client.BookingRefusal as error:
      resolved(error.pairing)
      raise
    if booked is not None:
      resolved(connection)
    return booked, connection

  # A settled payment in either scope is always read-only.
  # A confirmed retry of an unresolved charge checks again at dispatch.
  def listing_required() -> HTTPException:
    return HTTPException(409, {
      "code": "listing_required",
      "message": "Choose a specific creator listing before Pay.",
    })

  if read_only or (reconcile and decision.state != credits_confirmations.CONFIRMED) or (
      reference and reference.settled):
    booked, _ = lookup()
    if booked is not None:
      return booked
    if reference and held and held.wallet_key != reference.sent:
      # No receipt yet. A decision about a different key is not a refusal.
      raise credits_confirmations.retry_same_key()
  if read_only:
    raise listing_required()  # Never a fresh handle Pay.

  def quote_or_receipt() -> credits_confirmations.Quote | dict | None:
    # Decide here, not from held(): the confirmation can expire before
    # require() decides a quote is needed. Never open Pay for a booked key.
    booked, wallet = lookup()
    if booked is not None:
      return booked
    quote = _quote(body.seller, body.app, body.action, body.max_price_micro,
                   listing_id=body.listing_id, paying_app=app, pairing=wallet)
    return quote if _current_payer(db, app) else None

  payment = credits_confirmations.require(
    app_id=app.id, install_id=app.install_id, app_name=app.name, key=key, **terms,
    consent_id=app_consent.session_id(app),
    wallet_key=send_key, expected=decision, describe=quote_or_receipt, retrying=reference is not None,
    local_call=None if package else body.idempotency_key)
  if isinstance(payment, dict):
    return payment
  refused = False
  try:
    if stable:
      _check_creator_grant(app, payment)
    # After package assignment, check both scopes but send only the key
    # originally confirmed. A failed read is not a charge refusal. After a
    # reconnect the wallet is asked for the sent charge; nothing is resent.
    if payment.retrying or payment.wallet_key != wallet_key or credits_client.reconnected(reference):
      booked, _ = lookup()
      if booked is not None:
        return booked
    credits_client.reserve_charge(key, package, payment.wallet_key, payment.pairing, expected=reference)
    # Recheck after reservation: a later adoption can now see the journal.
    # No POST left yet. Release only a new reservation, never a prior attempt.
    if not _current_payer(db, app):
      credits_client.settle_charge(payment.wallet_key, payment.pairing, refused=True)
      raise credits_confirmations.retry_same_key()
    try:
      if payment.binding:
        result = credits_client.charge_bound(
          payment.binding, payment.wallet_key, payment.price_micro, app=payment.priced_app,
          action=payment.action, buyer_app=app.package_id or app.slug)
      else:
        result = credits_client.charge(
          body.seller, body.app, body.action, payment.wallet_key, payment.price_micro,
          buyer_app=app.package_id or app.slug, pairing=payment.pairing)
    except credits_client.BookingRefusal:
      credits_client.settle_charge(payment.wallet_key, payment.pairing)
      resolved(payment.pairing)
      raise
    except credits_client.CreditsUnavailable as error:
      # Neither disconnecting nor switching wallets settles an earlier attempt.
      refused = error.code not in (
        credits_client.CHARGE_OUTCOME_UNKNOWN, credits_client.CHARGE_PAIRING_CHANGED,
        "not_paired", "charge_reversed")
      if refused:
        credits_client.settle_charge(payment.wallet_key, payment.pairing, refused=True)
      raise
    credits_client.settle_charge(payment.wallet_key, payment.pairing)
    resolved(payment.pairing)
    return result
  finally:
    credits_confirmations.finish(payment, refused=refused)


def _check_creator_grant(app: models.App, payment: credits_confirmations.Payment) -> None:
  # The grant may have changed since Pay, including when a retry changes its terms.
  if not payment.binding or not stable_creator_can_be_paid(app, payment.binding.creator, payment.priced_app):
    raise _creator_not_allowed()


def _creator_not_allowed() -> HTTPException:
  return HTTPException(403, {
    "code": "seller_not_allowed",
    "message": "This app's spend_credits permission does not name this creator.",
  })


def _quote(seller: str, priced_app: str, action: str,
           max_price_micro: int, *, listing_id: str | None,
           paying_app: models.App, pairing: str) -> credits_confirmations.Quote:
  """What the owner is asked to pay: the seller's own description and price.

  Anything the credits service would refuse is refused here, before the owner
  is asked to pay for it: a service whose credits only pay for Möbius models,
  an action the seller never priced (or switched off), a price that cannot be
  read, or a price above what the app agreed to pay.
  A ``listing_id`` is read at the service, and a creator the paying app's
  grant does not name is refused before the owner is asked.
  """
  if not credits_client.creators_can_be_paid(pairing):
    raise HTTPException(403, {
      "code": "creator_market_disabled",
      "message": "Credits only pay for Möbius models for now. Apps can't charge yet.",
    })
  binding = None
  if listing_id is not None:
    match, binding = credits_client.listing_for_pay(listing_id, priced_app, action, pairing=pairing)
    if not stable_creator_can_be_paid(paying_app, binding.creator, priced_app):
      raise _creator_not_allowed()
    currency, pairing = binding.currency, binding.pairing
  else:
    prices, pairing = credits_client.prices_for_confirmation(seller, priced_app, pairing=pairing)
    listed = prices.get("prices") or []
    match = next((p for p in listed if isinstance(p, dict) and p.get("action") == action), None)
    currency = prices["currency"]
  if match is None or match.get("enabled") is False:
    raise HTTPException(404, {
      "code": "price_not_found",
      "message": "The creator hasn't set this price up at mobius.you yet.",
    })
  price_micro = match.get("price_micro")
  if not isinstance(price_micro, int) or isinstance(price_micro, bool) or price_micro < 0:
    # The owner is never asked to approve a price nobody can show them.
    raise HTTPException(502, {
      "code": "price_unreadable",
      "message": "The creator's price couldn't be read. Try again later.",
    })
  if price_micro > max_price_micro:
    raise HTTPException(409, {
      "code": "price_changed",
      "message": "The creator's price is higher than this app agreed to pay.",
      "price_micro": price_micro, "max_price_micro": max_price_micro,
    })
  return credits_confirmations.Quote(
    description=str(match.get("description") or ""), price_micro=price_micro,
    currency=currency, pairing=pairing, binding=binding)


@router.get("/charges/{charge_id}")
def read_credits_charge_receipt(
  charge_id: str,
  app: models.App = Depends(get_credits_receipt_reader),
):
  """Who paid this owner, for which call, and how much: a claimed sale, checked.

  A marketplace unlocks an item for a buyer on another Möbius only after its
  service confirms the charge id that buyer's Möbius reports. Either lane
  may ask; reading a receipt moves no money. Only a charge that paid this
  owner for one of the apps the grant names is shown; any other is not found.
  """
  return _credits(credits_client.own_sale_receipt, charge_id, credits_charge_apps(app))


# Settings uses distinct paths too: a newer shell can run before the local
# backend restarts, and an older one would call the unchecked service routes.
# App callers on the original paths must supply the same complete terms.
@router.post("/v2/payouts/convert")
@router.post("/convert")
async def convert_credits_earnings(
  body: _PayoutRequest,
  _owner: models.Owner = Depends(get_credits_controller),
):
  """Keep cleared earnings as credits."""
  try:
    return await run_in_threadpool(
      _credits, credits_client.convert_earnings, body.pairing, body.amount_micro)
  finally:
    # Earnings may have become credits even when the answer is lost.
    _credits_added()


@router.post("/payouts/quote")
def quote_credits_withdrawal(
  body: _WithdrawalRequest,
  _owner: models.Owner = Depends(get_credits_controller),
):
  """Reserve cleared earnings for a withdrawal and say what Stripe's fee
  leaves of them. Nothing is sent until that quote is confirmed."""
  return _credits(
    credits_client.quote_withdrawal, body.pairing, body.amount_minor, body.destination_ref)


@router.post("/payouts/{payout_id}/quote")
def finish_credits_quote(
  payout_id: str,
  body: _ReservedWithdrawalRequest,
  _owner: models.Owner = Depends(get_credits_controller),
):
  """Ask again for the fee of a withdrawal already reserved, when it could
  not be read before. Answers that withdrawal as it is now, never another."""
  return _credits(credits_client.finish_quote, body.pairing, payout_id)


@router.post("/payouts/{payout_id}/confirm")
def confirm_credits_withdrawal(
  payout_id: str,
  body: _ConfirmWithdrawalRequest,
  _owner: models.Owner = Depends(get_credits_controller),
):
  """Send a quoted withdrawal, only on the exact quote the owner was shown."""
  return _credits(
    credits_client.confirm_withdrawal, body.pairing, payout_id, body.quote_version)


@router.post("/payouts/{payout_id}/cancel")
def cancel_credits_withdrawal(
  payout_id: str,
  body: _ReservedWithdrawalRequest,
  _owner: models.Owner = Depends(get_credits_controller),
):
  """Cancel a quoted withdrawal; its earnings come back."""
  return _credits(credits_client.cancel_withdrawal, body.pairing, payout_id)
