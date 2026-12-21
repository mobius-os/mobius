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
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal

from fastapi import HTTPException

from app import credits_client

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
  retrying: bool = False
  state: str = WAITING
  at: float = field(default_factory=time.monotonic)
  attempts: int = 0
  in_flight: bool = False

  def matches(self, *, seller: str, priced_app: str, action: str, max_price_micro: int,
              listing_id: str | None) -> bool:
    """Only these exact terms can reuse this question or the owner's Pay."""
    return (self.seller, self.priced_app, self.action, self.max_price_micro, self.listing_id) == (
      seller, priced_app, action, max_price_micro, listing_id)

  def view(self) -> dict:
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


def _find(install_id: str, key: str, *, for_lookup: bool = False) -> Payment | None:
  payment = next((p for p in _payments.values() if p.install_id == install_id and p.key == key), None)
  # A cancellation covers the whole key, even before a changed quote's booking lookup.
  if payment is not None and payment.state == DECLINED:
    if payment.retrying:
      # Cancel refuses another dispatch, not one that already left.
      if for_lookup:
        return payment
      raise _retry()
    raise HTTPException(403, {"code": "payment_declined", "message": "You cancelled this payment."})
  return payment


def _retry() -> HTTPException:
  return HTTPException(503, {
    "code": credits_client.CHARGE_OUTCOME_UNKNOWN,
    "message": "Another request is resolving this payment. Retry with the same idempotency key.",
  })


@dataclass(frozen=True)
class Decision:
  """Version the decision before reading dispatch history, not after it."""

  payment: Payment
  state: str
  attempts: int
  in_flight: bool

  def overtaken(self) -> bool:
    # Even a POST that finishes during the journal read can change which
    # wallet/key must be checked and whether Cancel means a decline.
    return self.in_flight or self.payment.attempts != self.attempts or self.payment.state != self.state


def require(*, app_id: int, install_id: str, app_name: str, key: str, wallet_key: str,
            expected: Decision | None, seller: str, priced_app: str,
            action: str, max_price_micro: int, describe: Callable[[], Quote | dict],
            listing_id: str | None = None, retrying: bool = False) -> Payment | dict:
  """Return a confirmed payment or an existing receipt, never both.

  A returned Payment reserves one attempt until finish(). No lock is
  held across network calls. Only quote after checking expiry under the lock. A receipt
  means the wallet already booked the charge: no new question is needed.
  Service failures propagate to the route for permission-aware filtering.
  """
  with _lock:
    _expire()
    original = _find(install_id, key)
    if expected and expected.overtaken():
      raise _retry()
    if original and (not expected or original is not expected.payment):
      raise _retry()
    needs_quote = original is None or not original.matches(
      seller=seller, priced_app=priced_app, action=action, max_price_micro=max_price_micro,
      listing_id=listing_id,
    )
    if not needs_quote and original.state == CONFIRMED:
      original.attempts += 1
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
      if payment is not original or (expected and expected.overtaken()):
        if not payment or payment.state != WAITING:
          raise _retry()
        # Another quote won. Reuse its question without notifying twice.
        raise _confirmation_required()
      if sum(p.install_id == install_id and p.state == WAITING and p is not payment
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
                        listing_id=listing_id, binding=quote.binding, retrying=retrying)
      _payments[payment.id] = payment
    from app.broadcast import get_system_broadcast
    get_system_broadcast().publish({"type": "credits_charge_requested", "appId": str(app_id)})
  raise _confirmation_required()


def _confirmation_required() -> HTTPException:
  return HTTPException(409, {
    "code": "confirmation_required",
    "message": "Confirm this payment in Möbius.",
  })


def held(install_id: str, key: str) -> Decision | None:
  """A cancelled retry may still need to read back an earlier dispatch."""
  with _lock:
    _expire()
    payment = _find(install_id, key, for_lookup=True)
    return Decision(payment, payment.state, payment.attempts, payment.in_flight) if payment else None


def resolved(payment: Payment) -> None:
  """A late booking makes the retry question obsolete, even after Cancel."""
  with _lock:
    if payment.in_flight or _payments.pop(payment.id, None) is None:
      return
  from app.broadcast import get_system_broadcast
  get_system_broadcast().publish({"type": "credits_charge_answered", "appId": str(payment.app_id)})


def finish(payment: Payment, *, refused: bool) -> None:
  """Only a definite refusal releases the owner's decision for a new quote."""
  with _lock:
    payment.in_flight = False
    if refused:
      _payments.pop(payment.id, None)


def waiting(install_id: str) -> list[dict]:
  """The payments of one app still waiting for the owner, oldest first."""
  with _lock:
    _expire()
    found = sorted((p for p in _payments.values() if p.install_id == install_id and p.state == WAITING),
                   key=lambda p: p.at)
    return [p.view() for p in found]


# What ``answer`` found: the owner's answer is recorded now, or the payment
# is unknown here (never asked, another app's, or lapsed unanswered). A payment
# already answered returns that earlier answer, ``CONFIRMED`` or ``DECLINED``.
ANSWERED, GONE = "answered", "gone"


def answer(install_id: str, payment_id: str, pay: bool) -> str:
  """Record the owner's Pay or Cancel, returning ``ANSWERED``.

  A payment answered before (a second press, or another device) keeps that
  answer and returns it, ``CONFIRMED`` or ``DECLINED``, for as long as the
  answer holds, so the owner is told it was already paid rather than that it
  failed. ``GONE`` if there is no such question, including one left
  unanswered past its window."""
  with _lock:
    _expire()
    payment = _payments.get(payment_id)
    if payment is None or payment.install_id != install_id:
      return GONE
    if payment.state != WAITING:
      return payment.state
    payment.state = CONFIRMED if pay else DECLINED
    # An answer lives ``CONFIRM_SECONDS`` from now, not from the first charge:
    # replaying the charge reads the live answer but never pushes the expiry
    # out, so a confirmation lapses and the owner is asked anew, and a Cancel
    # keeps refusing that key for the same window.
    payment.at = time.monotonic()
  from app.broadcast import get_system_broadcast
  get_system_broadcast().publish({"type": "credits_charge_answered", "appId": str(payment.app_id)})
  return ANSWERED


def clear() -> None:
  """Forget every question, as a restart does (tests)."""
  with _lock:
    _payments.clear()
