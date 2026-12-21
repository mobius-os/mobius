"""Every credits charge an app makes waits for the owner's Pay.

An app's service may ask to charge the owner's credits (``routes/credits.py``),
but no charge leaves this Möbius until the owner has seen that exact payment
(who is paid, for what, and what it costs) and pressed Pay in the shell. The
first request is held with ``confirmation_required``; the app retries the same
charge, with the same idempotency key, until the owner answers. Pay lets
exactly that charge through; Cancel refuses it, and keeps refusing every retry
with that key until the answer lapses, so an app that keeps retrying never puts
the same payment to the owner again. Cancel on a retry cannot undo an
earlier dispatch: its result must still be checked with the wallet.

An app's payments wait in the order it asked, and the shell shows the oldest
first, so two charges at once never push each other out. The same charge
asked again (the same key) is still one question, so the owner is never asked
twice for it.

Questions live in memory: they are minutes long, and a restart only means
the app's next retry must check the wallet again. In either mode it first
reads back a charge already booked under its key, so a payment made before
the restart is never asked for twice (``routes/credits.py``). Only the owner's
human input answers a question (``routes/app_consent.py``), never an app or an
agent.
"""

from __future__ import annotations

import secrets
import threading
import time
import weakref
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app import app_consent, credits_client, models

# How long a question waits for the owner, and how long their answer then
# holds for the app's retries.
CONFIRM_SECONDS = 10 * 60
# How many payments one app may have waiting for the owner at once.
MAX_WAITING_PER_APP = 5

WAITING, CONFIRMED, DECLINED = "waiting", "confirmed", "declined"


@dataclass(frozen=True)
class Quote:
  """What the owner is asked to pay, and which wallet supplied that quote."""
  description: str
  price_micro: int
  currency: str
  pairing: str
  # The listing read for listing-bound Pay; None for a handle's price.
  binding: credits_client.StableListing | None = None
  # Set instead of a price: an earlier payment the owner may claim or disown.
  earlier: credits_client.EarlierPayment | None = None


@dataclass
class Payment:
  id: str
  app_id: int
  install_id: str  # private; the integer app id can be reused after purge
  app_name: str
  key: str  # installation-scoped decision, even after first package assignment
  wallet_key: str  # package or installation scope at the time of the question
  seller: str
  priced_app: str
  action: str
  max_price_micro: int
  description: str
  currency: str
  price_micro: int
  pairing: str
  listing_id: str | None = None
  binding: credits_client.StableListing | None = None
  # Only while a local question waits: derive the prior keys if a package
  # arrives before the app retries. Never printed, persisted or sent to UI.
  local_call: str | None = field(default=None, repr=False)
  # Permission expires with the grant. Wallet keys and history must not.
  consent_id: str | None = field(default=None, repr=False)
  # A question about an earlier payment, never a Pay: see answer().
  earlier: credits_client.EarlierPayment | None = field(default=None, repr=False)
  retrying: bool = False
  state: str = WAITING
  at: float = field(default_factory=time.monotonic)
  in_flight: bool = False

  def matches(self, *, seller: str, priced_app: str, action: str, max_price_micro: int,
              listing_id: str | None) -> bool:
    """Only these exact terms can reuse this question or the owner's Pay."""
    return (self.seller, self.priced_app, self.action, self.max_price_micro, self.listing_id) == (
      seller, priced_app, action, max_price_micro, listing_id)

  def view(self) -> dict:
    if self.earlier:
      return {
        "id": self.id, "app_id": self.app_id, "app_name": self.app_name,
        "seller": self.earlier.seller, "app": self.priced_app, "action": self.action,
        **({"listing_id": self.listing_id} if self.listing_id else {}),
        "description": self.description, "currency": self.currency,
        "price_micro": self.price_micro, "price": credits_text(self.price_micro),
        "earlier_payment": {"charge_id": self.earlier.charge_id, "paid_at": self.earlier.paid_at},
      }
    return {
      **({"retrying": True} if self.retrying else {}),
      "id": self.id, "app_id": self.app_id, "app_name": self.app_name,
      # A listing-bound payment shows the handle its listing had when read.
      "seller": self.binding.seller if self.binding else self.seller,
      "app": self.priced_app, "action": self.action,
      **({"listing_id": self.binding.listing_id} if self.binding else {}),
      "description": self.description, "max_price_micro": self.max_price_micro,
      "price_micro": self.price_micro,
      "currency": self.currency,
      "max_price": credits_text(self.max_price_micro),
      "price": credits_text(self.price_micro),
    }


def credits_text(micro: int) -> str:
  """Credits as people read them: two decimals, more only when they matter."""
  credits = Decimal(micro) / Decimal(1_000_000)
  shown = credits.quantize(Decimal("0.01"))
  return str(shown if shown == credits else credits.normalize())


_lock = threading.Lock()
_payments: dict[str, Payment] = {}


def _expire() -> None:
  now = time.monotonic()
  for pid, p in list(_payments.items()):
    if not p.in_flight and now - p.at > CONFIRM_SECONDS:
      del _payments[pid]


def _current(install_id: str, key: str) -> Payment | None:
  # Disowning an earlier payment leaves the key free for a new Pay question.
  return next((p for p in _payments.values() if p.install_id == install_id and p.key == key
               and not (p.earlier and p.state == DECLINED)), None)


def _find(install_id: str, key: str) -> Payment | None:
  payment = _current(install_id, key)
  # A cancellation covers the whole key, even before a changed quote's booking lookup.
  if payment is not None and payment.state == DECLINED:
    if payment.retrying:
      # Cancel refuses another dispatch, not one that already left.
      raise retry_same_key()
    raise HTTPException(403, {"code": "payment_declined", "message": "You cancelled this payment."})
  return payment


def retry_same_key() -> HTTPException:
  return HTTPException(503, {
    "code": credits_client.CHARGE_OUTCOME_UNKNOWN,
    "message": "The payment context changed or is still being resolved. Retry with the same idempotency key.",
  })


class _DecisionWindow:
  """Shared by readers of one key until dispatch or a definitive wallet result."""


# Only active readers need to remember a window. A dispatch closes it even
# if a refusal removes the entire Payment before a delayed quote comes back.
_windows: weakref.WeakValueDictionary[tuple[str, str], _DecisionWindow] = weakref.WeakValueDictionary()


@dataclass(frozen=True)
class Decision:
  """Snapshot before reading the journal, including when no question exists."""

  payment: Payment | None
  state: str | None
  in_flight: bool
  window: _DecisionWindow

  def overtaken(self, install_id: str, key: str) -> bool:
    return (self.in_flight or _windows.get((install_id, key)) is not self.window
            or (self.payment is not None and self.payment.state != self.state))


def require(*, app_id: int, install_id: str, app_name: str, key: str, wallet_key: str,
            expected: Decision, seller: str, priced_app: str,
            action: str, max_price_micro: int, describe: Callable[[], Quote | dict | None],
            listing_id: str | None = None, retrying: bool = False,
            local_call: str | None = None, consent_id: str | None = None) -> Payment | dict:
  """Return a confirmed payment or an existing receipt, never both.

  A returned Payment reserves one attempt until finish(). No lock is
  held across network calls. Only quote after checking expiry under the lock. A receipt
  means the wallet already booked the charge: no new question is needed.
  None from describe means the payer changed during lookup: discard that quote.
  Service failures propagate to the route for permission-aware filtering.
  """
  with _lock:
    _expire()
    original = _find(install_id, key)
    if expected.overtaken(install_id, key):
      raise retry_same_key()
    if original and original is not expected.payment:
      raise retry_same_key()
    needs_quote = original is None or original.consent_id != consent_id or not original.matches(
      seller=seller, priced_app=priced_app, action=action, max_price_micro=max_price_micro,
      listing_id=listing_id,
    )
    if not needs_quote and original.state == CONFIRMED:
      _windows.pop((install_id, key))
      original.in_flight = True
      return original
  if needs_quote:
    quote = describe()
    if isinstance(quote, dict):
      return quote
    with _lock:
      payment = _find(install_id, key)
      # A POST can start and finish while a quote is in transit, leaving
      # state CONFIRMED both times. Never replace that Pay with a stale quote.
      if quote is None or payment is not original or expected.overtaken(install_id, key):
        if not payment or payment.state != WAITING:
          raise retry_same_key()
        # Another quote won. Reuse its question without notifying twice.
        raise _confirmation_required()
      if sum(p.install_id == install_id and p.consent_id == consent_id
             and p.state == WAITING and p is not payment
             for p in _payments.values()) \
          >= MAX_WAITING_PER_APP:
        raise HTTPException(429, {
          "code": "too_many_payments_waiting",
          "message": "This app already has payments waiting for you. Answer those first.",
        })
      if payment is not None:
        del _payments[payment.id]
      payment = Payment(id=secrets.token_hex(8), app_id=app_id, install_id=install_id,
                        app_name=app_name, key=key, wallet_key=wallet_key,
                        seller=seller, priced_app=priced_app, action=action,
                        max_price_micro=max_price_micro,
                        description=quote.description or action,
                        currency=quote.currency,
                        price_micro=quote.price_micro, pairing=quote.pairing,
                        listing_id=listing_id, binding=quote.binding, retrying=retrying,
                        earlier=quote.earlier,
                        local_call=local_call, consent_id=consent_id)
      _payments[payment.id] = payment
    from app.broadcast import get_system_broadcast
    get_system_broadcast().publish({"type": "credits_charge_requested", "appId": str(app_id)})
  raise _confirmation_required()


def _confirmation_required() -> HTTPException:
  return HTTPException(409, {
    "code": "confirmation_required",
    "message": "Confirm this payment in Möbius.",
  })


def held(install_id: str, key: str) -> Decision:
  """Snapshot even a Cancel: package assignment may reveal a prior dispatch."""
  with _lock:
    _expire()
    payment = _current(install_id, key)
    window = _windows.setdefault((install_id, key), _DecisionWindow())
    return Decision(payment, payment.state if payment else None, bool(payment and payment.in_flight), window)


def resolved(install_id: str, key: str, pairing: str, *, waiting_id: str | None = None) -> None:
  """Retire a stale quote whether it is still loading or already on screen."""
  with _lock:
    # A lookup may have started before another request opened a question.
    # Close its readers and check the current decision in one critical section.
    payment = _current(install_id, key)
    if waiting_id is not None and (
        not payment or payment.id != waiting_id or payment.state != WAITING or payment.pairing != pairing):
      return
    _windows.pop((install_id, key), None)
    if not payment or payment.pairing != pairing or payment.in_flight:
      return
    # Keep an original Pay or Cancel for double taps and matching retries.
    if payment.state != WAITING and not payment.retrying:
      return
    del _payments[payment.id]
  from app.broadcast import get_system_broadcast
  get_system_broadcast().publish({"type": "credits_charge_answered", "appId": str(payment.app_id)})


def finish(payment: Payment, *, refused: bool) -> None:
  """Only a definite refusal releases the owner's decision for a new quote."""
  with _lock:
    payment.in_flight = False
    if refused:
      _payments.pop(payment.id, None)


def reconcile_adoption(db: Session, app: models.App, payment_id: str | None = None) -> None:
  """Do not show or accept a superseded local question after package assignment.

  The app may not have retried yet. Snapshot under the decision lock, then
  read only local history outside it. An unrelated wallet cannot answer or
  retire this wallet's question.
  """
  if not app.package_id:
    return
  with _lock:
    _expire()
    local = [(p.id, p.key, p.local_call) for p in _payments.values()
             if p.install_id == app.install_id and p.state == WAITING and p.local_call
             and (payment_id is None or p.id == payment_id)]
  for question, key, call in local:
    package = credits_client.app_scoped_key(f"package:{app.package_id}", call)
    previous = credits_client.previous_local_keys(db, app, call)
    try:
      ref = credits_client.charge_reference(key, package, previous, associate=False)
    except credits_client.ChargeHistoryConflict as veto:
      resolved(app.install_id, key, veto.pairing, waiting_id=question)
    except credits_client.CreditsUnavailable as error:
      raise credits_client.as_http(error) from error
    else:
      if ref and (ref.settled or ref.sent != key):
        resolved(app.install_id, key, ref.pairing, waiting_id=question)


def waiting(install_id: str, *, app: models.App | None = None) -> list[dict]:
  """The payments of one app still waiting for the owner, oldest first."""
  with _lock:
    _expire()
    found = sorted((p for p in _payments.values() if p.install_id == install_id and p.state == WAITING
                    and (app is None or app_consent.session_valid(app, p.consent_id))),
                   key=lambda p: p.at)
    return [p.view() for p in found]


# What ``answer`` found: the owner's answer is recorded now, or the payment
# is unknown here (never asked, another app's, or lapsed unanswered). A payment
# already answered returns that earlier answer, ``CONFIRMED`` or ``DECLINED``.
ANSWERED, GONE = "answered", "gone"


def answer(install_id: str, payment_id: str, pay: bool, *, app: models.App | None = None) -> str:
  """Record the owner's Pay or Cancel, returning ``ANSWERED``.

  A payment answered before (a second press, or another device) keeps that
  answer and returns it, ``CONFIRMED`` or ``DECLINED``, for as long as the
  answer holds, so the owner is told it was already paid rather than that it
  failed. ``GONE`` if there is no such question, including one left
  unanswered past its window."""
  with _lock:
    _expire()
    payment = _payments.get(payment_id)
    if (payment is None or payment.install_id != install_id
        or (app is not None and not app_consent.session_valid(app, payment.consent_id))):
      return GONE
    if payment.state != WAITING:
      return payment.state
    if payment.earlier:
      # Durable before it counts, and only on the connection that showed it.
      # A refusal leaves the question waiting.
      package = payment.wallet_key if payment.wallet_key != payment.key else None
      credits_client.answer_earlier_payment(payment.key, package, payment.earlier, use=pay)
    payment.local_call = None
    payment.state = CONFIRMED if pay else DECLINED
    # An answer lives ``CONFIRM_SECONDS`` from now, not from the first charge:
    # replaying the charge reads the live answer but never pushes the expiry
    # out, so a confirmation lapses and the owner is asked anew, and a Cancel
    # keeps refusing that key for the same window.
    payment.at = time.monotonic()
  from app.broadcast import get_system_broadcast
  get_system_broadcast().publish({"type": "credits_charge_answered", "appId": str(payment.app_id)})
  return ANSWERED


def about_earlier_payment(payment_id: str) -> bool:
  with _lock:
    payment = _payments.get(payment_id)
    return bool(payment and payment.earlier)


def clear() -> None:
  """Forget every question, as a restart does (tests)."""
  with _lock:
    _payments.clear()
    _windows.clear()
