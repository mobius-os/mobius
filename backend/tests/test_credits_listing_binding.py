"""Listing-bound Pay: a payment names a listing, and a grant names a creator by id.

With ``credits_listing_binding`` a charge pays the listing it names, and the
owner's ``spend_credits`` grant names the creator by their durable account id
at one credits service (``seller:<authority>.<seller_ref>/<app>``), so renaming
or reusing a handle never changes who is paid. Without the setting, Pay works
by handle. In either mode, apps check for older bookings before Pay.
"""

import hashlib

import httpx
import pytest
from fastapi import HTTPException

from app import app_consent, credits_client, credits_confirmations, models
from app.config import get_settings
from app.manifest_contract import ManifestContractError, validate_manifest_contract
from tests.test_app_capabilities import _manifest
from tests.test_credits_client import FakeService, _as

SERVICE_URL = "https://www.mobius.you/credits"
AUTHORITY = hashlib.sha256(SERVICE_URL.encode()).hexdigest()[:32]
ANA = "11111111-2222-4333-8444-555555555555"
CY = "99999999-8888-4777-8666-555555555555"
LISTING = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
CHARGE_ID = "12345678-1234-4567-89ab-123456789abc"
CREATOR = f"seller:{AUTHORITY}.{ANA}"
GRANT = f"{CREATOR}/prompts"
CHARGE = {"listing_id": LISTING, "seller": "ana", "app": "prompts", "action": "run",
          "idempotency_key": "run-00000001", "max_price_micro": 500_000}
NO_LISTING = {k: v for k, v in CHARGE.items() if k != "listing_id"}


@pytest.fixture(autouse=True)
def fresh_questions():
  credits_confirmations.clear()
  yield
  credits_confirmations.clear()


@pytest.fixture
def service(monkeypatch, tmp_path):
  monkeypatch.setattr(get_settings(), "data_dir", str(tmp_path))
  fake = FakeService()
  monkeypatch.setattr(credits_client.httpx, "request", fake)
  return fake


@pytest.fixture
def paired(service):
  credits_client.pair(SERVICE_URL + "/", "mbc_example_key")
  return service


@pytest.fixture
def bound(monkeypatch, paired):
  """A paired service that supports listing-bound Pay, selling ana's listing."""
  monkeypatch.setattr(get_settings(), "credits_listing_binding", True)
  _listing(paired)
  _creator(paired)
  return paired


def _listing(service, **fields):
  service.answers[f"v2/listings/{LISTING}"] = (200, {
    "listing_id": LISTING, "seller": "ana", "seller_ref": ANA, "app": "prompts",
    "action": "run", "price_micro": 400_000, "price": "0.40",
    "description": "Run: Meeting notes", "enabled": True, "currency": "eur", **fields})


def _creator(service, ref=ANA, handle="ana"):
  service.answers[f"v2/creators/{ref}"] = (200, {"seller_ref": ref, "seller": handle})


def _payer(db, slug, *, grants=(GRANT,), store=True, row_id=None, **data):
  """An app whose owner reviewed and accepted its ``spend_credits`` grant."""
  row = models.App(
    id=row_id, slug=slug, source_dir=f"/tmp/mobius-tests/{slug}", name=slug, description="",
    jsx_source="export default function App(){}", compiled_path="/tmp/app.js",
    manifest_url=f"https://store.example/{slug}/mobius.json" if store else None,
    capability_contract={"data": {"spend_credits": list(grants), **data}},
  )
  if store:
    labels = credits_client.creator_review_labels(app_consent.creator_review_targets(row))
    view_digest = app_consent._review_digest(app_consent.current_rows(row), labels)
    assert app_consent.accept(row, view_digest, creator_labels=labels)
  db.add(row)
  db.commit()
  db.refresh(row)
  return row


def _calls(service, path):
  return [c for c in service.calls if c["url"].endswith(f"/api/billing/{path}")]


def _ask_and_pay(client, auth, app, headers, body=CHARGE):
  held = client.post("/api/identity/credits/charges", json=body, headers=headers)
  assert held.status_code == 409, held.text
  assert held.json()["detail"]["code"] == "confirmation_required"
  waiting = client.get(f"/api/apps/{app.id}/credits-charges", headers=auth).json()["payments"]
  assert len(waiting) == 1
  paid = client.post(f"/api/apps/{app.id}/credits-charges/{waiting[0]['id']}",
                     json={"pay": True}, headers=auth)
  assert paid.status_code == 200 and paid.json()["state"] == "confirmed"
  return waiting[0]


# --- Paying a listing ----------------------------------------------------------


def test_listing_bound_pay_quotes_and_charges_the_listing_through_v2(client, auth, db, bound):
  app = _payer(db, "payer")
  headers = _as(db, app, "private")
  bound.answers["v2/charges"] = (200, {"charge_id": CHARGE_ID, "listing_id": LISTING,
                                       "amount_micro": 400_000, "balance_micro": 9, "replayed": False})

  shown = _ask_and_pay(client, auth, app, headers)
  assert (shown["seller"], shown["listing_id"], shown["app"], shown["price"], shown["currency"]) == (
    "ana", LISTING, "prompts", "0.40", "eur")
  assert not _calls(bound, "v2/charges")

  charged = client.post("/api/identity/credits/charges", json=CHARGE, headers=headers)
  assert charged.status_code == 200, charged.text
  # A spend-only app still sees only its own charge, never the balance.
  assert charged.json() == {"charge_id": CHARGE_ID, "amount_micro": 400_000, "replayed": False}
  [sent] = _calls(bound, "v2/charges")
  assert sent["json"] == {
    "listing_id": LISTING, "price_micro": 400_000, "buyer_app": "payer",
    "idempotency_key": _booked_key(app),
  }
  # Neither the handle's prices nor the handle-named charge was ever used.
  assert not [c for c in bound.calls if "/prices/" in c["url"]]
  assert not _calls(bound, "charges")


def test_a_rename_does_not_change_who_is_paid(client, auth, db, bound):
  app = _payer(db, "payer")
  headers = _as(db, app, "private")
  # Ana renamed herself, and someone else took the name "ana": the listing,
  # read by its id, still names her account, so the grant still pays her.
  _listing(bound, seller="ana-renamed")
  bound.answers["v2/charges"] = (200, {"charge_id": CHARGE_ID, "listing_id": LISTING, "replayed": False})
  shown = _ask_and_pay(client, auth, app, headers)
  assert shown["seller"] == "ana-renamed"
  assert client.post("/api/identity/credits/charges", json=CHARGE, headers=headers).status_code == 200
  assert _calls(bound, "v2/charges")[0]["json"]["listing_id"] == LISTING


def test_a_listing_of_another_creator_is_refused_whatever_its_handle(client, auth, db, bound):
  app = _payer(db, "payer")
  # The listing now belongs to another account that took the handle "ana".
  _listing(bound, seller_ref=CY)
  refused = client.post("/api/identity/credits/charges", json=CHARGE, headers=_as(db, app, "private"))
  assert refused.status_code == 403 and refused.json()["detail"]["code"] == "seller_not_allowed"
  assert client.get(f"/api/apps/{app.id}/credits-charges", headers=auth).json()["payments"] == []
  assert not _calls(bound, "v2/charges")


def test_listing_bound_pay_needs_the_stable_grant(client, auth, db, bound):
  # A handle grant for the same seller does not cover a listing-bound payment.
  handle_only = _payer(db, "handle-only", grants=("ana/prompts",))
  refused = client.post("/api/identity/credits/charges", json=CHARGE,
                        headers=_as(db, handle_only, "private"))
  assert refused.status_code == 403 and refused.json()["detail"]["code"] == "seller_not_allowed"
  assert client.get(f"/api/apps/{handle_only.id}/credits-charges",
                    headers=auth).json()["payments"] == []
  # A marketplace's any-creator grant covers whoever listed the app.
  market = _payer(db, "market", grants=("*/prompts",))
  held = client.post("/api/identity/credits/charges", json=CHARGE, headers=_as(db, market, "private"))
  assert held.status_code == 409 and held.json()["detail"]["code"] == "confirmation_required"


@pytest.mark.parametrize("ceiling", [500_000, 499_999])
def test_a_revoked_grant_refuses_an_already_confirmed_payment(client, auth, db, bound, ceiling):
  app = _payer(db, "payer")
  headers = _as(db, app, "private")
  _ask_and_pay(client, auth, app, headers)
  # The owner then accepts an update that no longer names Ana.
  app.capability_contract = {"data": {"spend_credits": ["*/notes"]}}
  assert app_consent.accept(app, app_consent.request_digest(app_consent.current_rows(app)))
  db.commit()
  bound.calls.clear()
  refused = client.post("/api/identity/credits/charges", json={**CHARGE, "max_price_micro": ceiling},
                        headers=_as(db, app, "private"))
  assert refused.status_code == 403 and refused.json()["detail"]["code"] == "seller_not_allowed"
  assert not bound.calls


def test_listing_mode_needs_a_listing_and_legacy_mode_refuses_one(
  client, auth, db, paired, monkeypatch,
):
  handle_app = _payer(db, "legacy", grants=("ana/prompts",))
  paired.calls.clear()
  refused = client.post("/api/identity/credits/charges", json=CHARGE,
                        headers=_as(db, handle_app, "private"))
  assert refused.status_code == 409
  assert refused.json()["detail"]["code"] == "stable_listing_unavailable"

  monkeypatch.setattr(get_settings(), "credits_listing_binding", True)
  stable_app = _payer(db, "stable", grants=("*/prompts",))
  key = _booked_key(stable_app)
  paired.answers[f"v2/charges/by-key/{key}"] = (404, {"detail": {
    "code": "charge_not_found", "message": "no charge is booked under that key"}})
  refused = client.post("/api/identity/credits/charges", json=NO_LISTING,
                        headers=_as(db, stable_app, "private"))
  assert refused.status_code == 409 and refused.json()["detail"]["code"] == "listing_required"
  # Both lookups are read-only: nothing was put to the owner or charged.
  old = credits_client.app_scoped_key(f"app:{stable_app.id}", CHARGE["idempotency_key"])
  assert [(c["method"], c["url"].split("/api/billing/")[1]) for c in paired.calls] == [
    ("GET", f"v2/charges/by-key/{key}"), ("GET", f"v2/charges/by-key/{old}")]
  assert client.get(f"/api/apps/{stable_app.id}/credits-charges", headers=auth).json()["payments"] == []


# --- A handle-named charge booked before the cutover ----------------------------


def _booked_key(app):
  return credits_client.app_scoped_key(f"install:{app.install_id}", CHARGE["idempotency_key"])


def _only_read_back(service, key, wallet_key):
  """Every call was a read of the sent booking, made with ``wallet_key``."""
  return bool(service.calls) and all(
    c["method"] == "GET" and c["url"].endswith(f"/api/billing/v2/charges/by-key/{key}")
    and c["headers"]["Authorization"] == f"Bearer {wallet_key}" for c in service.calls)


def _booking(**fields):
  """The service's by-key answer: the replayed charge, the call it paid for,
  and how much of it still stands."""
  return (200, {
    "charge_id": CHARGE_ID, "amount_micro": 400_000, "amount": "0.40", "seller_micro": 360_000,
    "platform_micro": 40_000, "balance_micro": 9, "balance": "0.000009", "replayed": True,
    "listing_id": LISTING, "seller": "ana", "app": "prompts", "action": "run",
    "status": "charged", "reversed_micro": 0, **fields})


@pytest.mark.parametrize("held", ["waiting", "paid", "declined", "restart"])
def test_a_replacement_installation_starts_with_its_own_payment(client, auth, db, bound, held):
  first = _payer(db, "payer")
  app_id, install_id = first.id, first.install_id
  path = "/api/identity/credits/charges"
  questions = f"/api/apps/{app_id}/credits-charges"
  assert client.post(path, json=CHARGE, headers=_as(db, first, "private")).status_code == 409
  [question] = client.get(questions, headers=auth).json()["payments"]
  answer = f"{questions}/{question['id']}"
  if held != "waiting":
    assert client.post(answer, json={"pay": held != "declined"}, headers=auth).status_code == 200
  if held == "restart":
    bound.answers[f"v2/charges/by-key/{_booked_key(first)}"] = _booking()
    credits_confirmations.clear()

  # SQLite can reuse both the slug and the integer primary key after purge.
  db.delete(first)
  db.commit()
  replacement = _payer(db, "payer", row_id=app_id)
  assert replacement.id == app_id and replacement.install_id != install_id
  assert client.get(questions, headers=auth).json()["payments"] == []
  gone = client.post(answer, json={"pay": True}, headers=auth)
  assert gone.status_code == 409 and gone.json()["detail"]["code"] == "payment_gone"
  new = client.post(path, json=CHARGE, headers=_as(db, replacement, "private"))
  assert new.status_code == 409 and new.json()["detail"]["code"] == "confirmation_required"
  [fresh] = client.get(questions, headers=auth).json()["payments"]
  assert fresh["id"] != question["id"]
  assert not _calls(bound, "v2/charges")


@pytest.mark.parametrize("listing", [True, False])
def test_an_unattributable_legacy_booking_neither_pays_nor_prompts(
  client, auth, db, bound, monkeypatch, listing,
):
  app = _payer(db, "payer", grants=(GRANT,) if listing else ("ana/prompts",))
  monkeypatch.setattr(get_settings(), "credits_listing_binding", listing)
  bound.answers["prices/ana?app_slug=prompts"] = (200, {"prices": [
    {"action": "run", "price_micro": 400_000}]})
  old = credits_client.app_scoped_key(f"app:{app.id}", CHARGE["idempotency_key"])
  bound.answers[f"v2/charges/by-key/{old}"] = _booking()
  result = client.post("/api/identity/credits/charges", json=CHARGE if listing else NO_LISTING,
                       headers=_as(db, app, "private"))
  assert result.status_code == 409 and result.json()["detail"]["code"] == "legacy_payment_unverified"
  assert CHARGE_ID not in result.text and "amount_micro" not in result.text
  assert client.get(f"/api/apps/{app.id}/credits-charges", headers=auth).json()["payments"] == []
  assert not _calls(bound, "charges") and not _calls(bound, "v2/charges")


def test_handle_pay_cannot_carry_over_to_a_replacement_install(client, auth, db, paired):
  paired.answers["prices/ana?app_slug=prompts"] = (200, {"prices": [
    {"action": "run", "price_micro": 400_000}]})
  first = _payer(db, "payer", grants=("ana/prompts",))
  _ask_and_pay(client, auth, first, _as(db, first, "private"), NO_LISTING)
  row_id = first.id
  db.delete(first)
  db.commit()
  new = _payer(db, "payer", grants=("ana/prompts",), row_id=row_id)
  result = client.post("/api/identity/credits/charges", json=NO_LISTING,
                       headers=_as(db, new, "private"))
  assert result.status_code == 409 and result.json()["detail"]["code"] == "confirmation_required"
  assert not _calls(paired, "charges")


@pytest.mark.parametrize("answer", [httpx.ReadTimeout("no answer"), (404, {"detail": "Not Found"})])
@pytest.mark.parametrize("listing", [True, False])
def test_an_unavailable_legacy_lookup_cannot_authorize_a_second_purchase(
  client, auth, db, bound, answer, monkeypatch, listing,
):
  app = _payer(db, "payer", grants=(GRANT,) if listing else ("ana/prompts",))
  monkeypatch.setattr(get_settings(), "credits_listing_binding", listing)
  bound.answers["prices/ana?app_slug=prompts"] = (200, {"prices": [
    {"action": "run", "price_micro": 400_000}]})
  old = credits_client.app_scoped_key(f"app:{app.id}", CHARGE["idempotency_key"])
  bound.answers[f"v2/charges/by-key/{old}"] = answer
  result = client.post("/api/identity/credits/charges", json=CHARGE if listing else NO_LISTING,
                       headers=_as(db, app, "private"))
  assert result.status_code == 503 and result.json()["detail"]["code"] == "charge_outcome_unknown"
  assert not credits_confirmations.waiting(app.install_id)
  assert not _calls(bound, "charges") and not _calls(bound, "v2/charges")


def test_missing_installation_identity_never_falls_back_to_row_id(client, auth, db, bound):
  app = _payer(db, "payer")
  app.install_id = None
  db.commit()
  bound.calls.clear()
  result = client.post("/api/identity/credits/charges", json=CHARGE, headers=_as(db, app, "private"))
  assert result.status_code == 503 and result.json()["detail"]["code"] == "installation_unavailable"
  assert not bound.calls


def test_a_package_still_recovers_its_existing_key(client, auth, db, bound):
  app = _payer(db, "payer")
  app.package_id = "pkg-payer"
  db.commit()
  key = credits_client.app_scoped_key("package:pkg-payer", CHARGE["idempotency_key"])
  path = f"v2/charges/by-key/{key}"
  bound.answers[path] = _booking()
  bound.calls.clear()
  result = client.post("/api/identity/credits/charges", json=CHARGE, headers=_as(db, app, "private"))
  assert result.status_code == 200 and result.json()["charge_id"] == CHARGE_ID
  assert len(bound.calls) == 1 and _calls(bound, path)


def test_a_handle_retry_after_the_cutover_reads_back_its_booked_charge(client, auth, db, bound):
  # The charge was booked by handle before listing-bound Pay was turned on and
  # its answer was lost; the app retries the same request with the same key.
  app = _payer(db, "payer", grants=("ana/prompts",), store=False)
  bound.answers[f"v2/charges/by-key/{_booked_key(app)}"] = _booking()
  bound.calls.clear()
  recovered = client.post("/api/identity/credits/charges", json=NO_LISTING,
                          headers=_as(db, app, "private"))
  assert recovered.status_code == 200, recovered.text
  assert recovered.json() == {"charge_id": CHARGE_ID, "amount_micro": 400_000, "amount": "0.40",
                              "replayed": True}
  # Read back only: no question for the owner, and no charge of either kind sent.
  assert client.get(f"/api/apps/{app.id}/credits-charges", headers=auth).json()["payments"] == []
  assert not _calls(bound, "charges") and not _calls(bound, "v2/charges")
  assert [(c["method"], c["url"].split("/api/billing/")[1]) for c in bound.calls] == [
    ("GET", f"v2/charges/by-key/{_booked_key(app)}")]


@pytest.mark.parametrize("booked", [{"seller": "cy"}, {"app": "notes"}, {"action": "edit"}])
def test_a_handle_retry_naming_another_call_than_its_booking_is_refused(
  client, auth, db, bound, booked,
):
  app = _payer(db, "payer", grants=("ana/prompts",), store=False)
  bound.answers[f"v2/charges/by-key/{_booked_key(app)}"] = _booking(**booked)
  refused = client.post("/api/identity/credits/charges", json=NO_LISTING,
                        headers=_as(db, app, "private"))
  assert refused.status_code == 409 and refused.json()["detail"]["code"] == "idempotency_conflict"


def test_a_handle_retry_against_a_service_without_the_lookup_is_listing_required(
  client, auth, db, bound,
):
  app = _payer(db, "payer", grants=("ana/prompts",), store=False)
  bound.answers[f"v2/charges/by-key/{_booked_key(app)}"] = (404, {"detail": "Not Found"})
  refused = client.post("/api/identity/credits/charges", json=NO_LISTING,
                        headers=_as(db, app, "private"))
  assert refused.status_code == 409 and refused.json()["detail"]["code"] == "listing_required"
  assert not _calls(bound, "charges") and not _calls(bound, "v2/charges")


# --- A booking whose answer was lost ---------------------------------------------


def _lose_the_answer(client, auth, app, headers, bound):
  """The owner pays and the wallet books the charge, but its answer never arrives."""
  _ask_and_pay(client, auth, app, headers)
  bound.answers["v2/charges"] = httpx.ReadTimeout("no answer")
  lost = client.post("/api/identity/credits/charges", json=CHARGE, headers=headers)
  assert lost.status_code == 503 and lost.json()["detail"]["code"] == "charge_outcome_unknown"
  bound.calls.clear()
  # A POST replay has the original charge answer, not the current refund status.
  bound.answers["v2/charges"] = (200, {"charge_id": CHARGE_ID, "listing_id": LISTING,
                                      "amount_micro": 400_000, "replayed": True})


@pytest.mark.parametrize("status, refunded", [("partially_reversed", 100_000), ("reversed", 400_000)])
@pytest.mark.parametrize("include_status", [False, True])
def test_held_retry_refuses_a_refund_just_as_after_restart(
  client, auth, db, bound, status, refunded, include_status,
):
  app = _payer(db, "payer")
  headers = _as(db, app, "private")
  _lose_the_answer(client, auth, app, headers, bound)
  lookup = f"v2/charges/by-key/{_booked_key(app)}"
  bound.answers[lookup] = _booking(status=status, reversed_micro=refunded)
  if include_status:
    bound.answers["v2/charges"][1]["status"] = status

  for restart in (False, True):
    if restart:
      credits_confirmations.clear()
    retry = client.post("/api/identity/credits/charges", json=CHARGE, headers=headers)
    assert retry.status_code == 409, retry.text
    assert retry.json()["detail"]["code"] == "charge_reversed"
  assert len(_calls(bound, "v2/charges")) == 1
  assert len(_calls(bound, lookup)) == 2


@pytest.mark.parametrize("status, refunded", [("partially_reversed", 100_000), ("reversed", 400_000)])
def test_changed_ceiling_cannot_requote_a_refunded_key(client, auth, db, bound, status, refunded):
  app = _payer(db, "payer")
  headers = _as(db, app, "private")
  _lose_the_answer(client, auth, app, headers, bound)
  lookup = f"v2/charges/by-key/{_booked_key(app)}"
  bound.answers[lookup] = _booking(status=status, reversed_micro=refunded)
  changed = {**CHARGE, "max_price_micro": 499_999}
  retry = client.post("/api/identity/credits/charges", json=changed, headers=headers)
  assert retry.status_code == 409 and retry.json()["detail"]["code"] == "charge_reversed"
  assert bound.calls == _calls(bound, lookup) and len(bound.calls) == 1
  assert not credits_confirmations.waiting(app.install_id)


def test_changed_ceiling_cannot_move_a_retry_to_another_wallet(client, auth, db, bound):
  app = _payer(db, "payer")
  headers = _as(db, app, "private")
  _lose_the_answer(client, auth, app, headers, bound)
  credits_client.pair(SERVICE_URL, "mbc_another_key")
  bound.calls.clear()
  changed = {**CHARGE, "max_price_micro": 499_999}
  retry = client.post("/api/identity/credits/charges", json=changed, headers=headers)
  assert retry.status_code == 409 and retry.json()["detail"]["code"] == "pairing_changed"
  # The wallet is only asked for the sent booking; nothing is quoted or resent.
  assert _only_read_back(bound, _booked_key(app), "mbc_another_key")
  assert not credits_confirmations.waiting(app.install_id)


def test_changed_ceiling_does_not_override_a_decline(client, auth, db, bound):
  app = _payer(db, "payer")
  headers = _as(db, app, "private")
  path = "/api/identity/credits/charges"
  assert client.post(path, json=CHARGE, headers=headers).status_code == 409
  [question] = credits_confirmations.waiting(app.install_id)
  credits_confirmations.answer(app.install_id, question["id"], False)
  bound.calls.clear()
  retry = client.post(path, json={**CHARGE, "max_price_micro": 499_999}, headers=headers)
  assert retry.status_code == 403 and retry.json()["detail"]["code"] == "payment_declined"
  assert not bound.calls and not credits_confirmations.waiting(app.install_id)


def test_changed_ceiling_requires_fresh_pay_only_after_a_booking_miss(client, auth, db, bound):
  app = _payer(db, "payer")
  headers = _as(db, app, "private")
  _lose_the_answer(client, auth, app, headers, bound)
  lookup = f"v2/charges/by-key/{_booked_key(app)}"
  changed = {**CHARGE, "max_price_micro": 499_999}
  bound.answers[lookup] = httpx.ReadTimeout("no answer")
  retry = client.post("/api/identity/credits/charges", json=changed, headers=headers)
  assert retry.status_code == 503 and retry.json()["detail"]["code"] == "charge_outcome_unknown"
  assert not credits_confirmations.waiting(app.install_id)
  bound.answers[lookup] = (404, {"detail": {"code": "charge_not_found"}})
  fresh = client.post("/api/identity/credits/charges", json=changed, headers=headers)
  assert fresh.status_code == 409 and fresh.json()["detail"]["code"] == "confirmation_required"
  [question] = credits_confirmations.waiting(app.install_id)
  assert question["max_price_micro"] == changed["max_price_micro"]
  assert not _calls(bound, "v2/charges")


@pytest.mark.parametrize("answer", [
  (404, {"detail": {"code": "charge_not_found"}}), httpx.ReadTimeout("no answer"),
  _booking(status=None), _booking(charge_id=CY), _booking(listing_id=CY),
  _booking(app="notes"), _booking(action="edit"),
])
def test_held_retry_preserves_pay_when_the_replay_cannot_be_verified(client, auth, db, bound, answer):
  app = _payer(db, "payer")
  headers = _as(db, app, "private")
  _lose_the_answer(client, auth, app, headers, bound)
  lookup = f"v2/charges/by-key/{_booked_key(app)}"
  bound.answers[lookup] = answer
  unknown = client.post("/api/identity/credits/charges", json=CHARGE, headers=headers)
  assert unknown.status_code == 503, unknown.text
  assert unknown.json()["detail"]["code"] == "charge_outcome_unknown"

  bound.answers[lookup] = _booking()
  retried = client.post("/api/identity/credits/charges", json=CHARGE, headers=headers)
  assert retried.status_code == 200, retried.text
  assert retried.json()["charge_id"] == CHARGE_ID and retried.json()["replayed"] is True
  assert "balance_micro" not in retried.json()
  first, second = _calls(bound, "v2/charges")
  assert first["json"] == second["json"]
  assert first["json"]["idempotency_key"] == _booked_key(app)
  assert len(_calls(bound, lookup)) == 2


def test_held_retry_reads_the_wallet_that_answered_the_post(client, auth, db, bound, monkeypatch):
  app = _payer(db, "payer")
  headers = _as(db, app, "private")
  _lose_the_answer(client, auth, app, headers, bound)
  lookup = f"v2/charges/by-key/{_booked_key(app)}"
  bound.answers[lookup] = _booking(status="reversed", reversed_micro=400_000)

  def change_pairing_after_post(method, url, **kwargs):
    response = bound(method, url, **kwargs)
    if method == "POST":
      credits_client._save_credentials(SERVICE_URL, "mbc_another_key")
    return response

  monkeypatch.setattr(credits_client.httpx, "request", change_pairing_after_post)
  retry = client.post("/api/identity/credits/charges", json=CHARGE, headers=headers)
  assert retry.status_code == 409 and retry.json()["detail"]["code"] == "charge_reversed"
  [posted], [read] = _calls(bound, "v2/charges"), _calls(bound, lookup)
  assert read["headers"] == posted["headers"]


@pytest.mark.parametrize("restart", [True, False], ids=["restart", "changed-ceiling"])
def test_a_listing_retry_reads_back_its_paid_charge_without_a_new_quote(
  client, auth, db, bound, restart,
):
  app = _payer(db, "payer")
  headers = _as(db, app, "private")
  _lose_the_answer(client, auth, app, headers, bound)
  if restart:
    credits_confirmations.clear()
  request = CHARGE if restart else {**CHARGE, "max_price_micro": 499_999}
  # The creator has since stopped selling: a new quote would be refused.
  _listing(bound, enabled=False)
  bound.answers[f"v2/charges/by-key/{_booked_key(app)}"] = _booking()

  recovered = client.post("/api/identity/credits/charges", json=request, headers=headers)
  assert recovered.status_code == 200, recovered.text
  assert recovered.json() == {"charge_id": CHARGE_ID, "amount_micro": 400_000, "amount": "0.40",
                              "replayed": True}
  # Read back only: no quote, no question for the owner, and no charge sent.
  assert [(c["method"], c["url"].split("/api/billing/")[1]) for c in bound.calls] == [
    ("GET", f"v2/charges/by-key/{_booked_key(app)}")]
  assert client.get(f"/api/apps/{app.id}/credits-charges", headers=auth).json()["payments"] == []


def test_a_listing_payment_with_nothing_booked_is_quoted_and_asked_once(client, auth, db, bound):
  app = _payer(db, "payer")
  headers = _as(db, app, "private")
  bound.answers["v2/charges"] = (200, {"charge_id": CHARGE_ID, "listing_id": LISTING, "replayed": False})
  _ask_and_pay(client, auth, app, headers)
  assert client.post("/api/identity/credits/charges", json=CHARGE, headers=headers).status_code == 200
  # Only the first ask looks for a booking; the held question and Pay do not.
  assert len(_calls(bound, f"v2/charges/by-key/{_booked_key(app)}")) == 1
  assert len(_calls(bound, "v2/charges")) == 1


@pytest.mark.parametrize("booked", [
  {"listing_id": "aaaaaaaa-bbbb-4ccc-8ddd-000000000000"}, {"app": "notes"}, {"action": "edit"},
])
def test_a_listing_retry_naming_another_call_than_its_booking_is_refused(
  client, auth, db, bound, booked,
):
  app = _payer(db, "payer")
  bound.answers[f"v2/charges/by-key/{_booked_key(app)}"] = _booking(**booked)
  refused = client.post("/api/identity/credits/charges", json=CHARGE, headers=_as(db, app, "private"))
  assert refused.status_code == 409 and refused.json()["detail"]["code"] == "idempotency_conflict"
  assert client.get(f"/api/apps/{app.id}/credits-charges", headers=auth).json()["payments"] == []
  assert not _calls(bound, "v2/charges") and not _calls(bound, f"v2/listings/{LISTING}")


@pytest.mark.parametrize("body", [CHARGE, NO_LISTING])
@pytest.mark.parametrize("status", ["reversed", "partially_reversed"])
def test_a_reversed_booking_is_never_recovered_as_paid(client, auth, db, bound, body, status):
  app = _payer(db, "payer", grants=(GRANT, "ana/prompts"), store=False)
  bound.answers[f"v2/charges/by-key/{_booked_key(app)}"] = _booking(
    status=status, reversed_micro=400_000 if status == "reversed" else 100_000)
  refused = client.post("/api/identity/credits/charges", json=body, headers=_as(db, app, "private"))
  assert refused.status_code == 409 and refused.json()["detail"]["code"] == "charge_reversed"
  assert client.get(f"/api/apps/{app.id}/credits-charges", headers=auth).json()["payments"] == []
  assert not _calls(bound, "charges") and not _calls(bound, "v2/charges")


@pytest.mark.parametrize("body", [CHARGE, NO_LISTING])
@pytest.mark.parametrize("answer", [
  httpx.ConnectTimeout("no answer"), (503, "Server down"), (500, {"detail": "boom"}),
  (429, {"detail": {"code": "rate_limited"}}), (403, {"detail": "Forbidden"}),
  (429, {"detail": {"code": "charge_not_found"}}), (404, "unreadable"),
  (200, "not a receipt"), (200, {"listing_id": LISTING, "status": "charged"}),
  (200, {"charge_id": CHARGE_ID, "listing_id": LISTING, "app": "prompts", "action": "run"}),
  (200, {"charge_id": CHARGE_ID, "listing_id": LISTING, "app": "prompts", "action": "run",
         "status": "refunded"}),
])
def test_a_lookup_that_cannot_tell_keeps_the_same_key_retry_signal(
  client, auth, db, bound, body, answer,
):
  # Whether the earlier payment was booked is unknown, so the app keeps its
  # checkout pending under the same key; nothing is asked or charged meanwhile.
  app = _payer(db, "payer", grants=(GRANT, "ana/prompts"), store=False)
  bound.answers[f"v2/charges/by-key/{_booked_key(app)}"] = answer
  unknown = client.post("/api/identity/credits/charges", json=body, headers=_as(db, app, "private"))
  assert unknown.status_code == 503 and unknown.json()["detail"]["code"] == "charge_outcome_unknown"
  assert client.get(f"/api/apps/{app.id}/credits-charges", headers=auth).json()["payments"] == []
  assert not _calls(bound, "charges") and not _calls(bound, "v2/charges")


@pytest.mark.parametrize("body, field", [
  (CHARGE, "listing_id"), (CHARGE, "app"), (CHARGE, "action"),
  (NO_LISTING, "seller"), (NO_LISTING, "app"), (NO_LISTING, "action"),
])
@pytest.mark.parametrize("unreadable", ["absent", None, ""])
def test_a_booking_that_does_not_name_its_whole_call_is_not_another_call(
  client, auth, db, bound, body, field, unreadable,
):
  # Missing a part of its call, the booking cannot prove the key paid for
  # another one, so the app keeps its checkout pending under the same key.
  app = _payer(db, "payer", grants=(GRANT, "ana/prompts"), store=False)
  status, booking = _booking()
  if unreadable == "absent":
    del booking[field]
  else:
    booking[field] = unreadable
  bound.answers[f"v2/charges/by-key/{_booked_key(app)}"] = (status, booking)
  unknown = client.post("/api/identity/credits/charges", json=body, headers=_as(db, app, "private"))
  assert unknown.status_code == 503 and unknown.json()["detail"]["code"] == "charge_outcome_unknown"
  assert client.get(f"/api/apps/{app.id}/credits-charges", headers=auth).json()["payments"] == []
  assert not _calls(bound, "charges") and not _calls(bound, "v2/charges")


@pytest.mark.parametrize("body, booked", [
  (CHARGE, {"listing_id": "not-a-uuid"}),
  (CHARGE, {"listing_id": LISTING.upper()}),
  (CHARGE, {"app": "not a slug"}),
  (CHARGE, {"charge_id": "not-a-uuid"}),
  (NO_LISTING, {"seller": "not.a.handle"}),
  (NO_LISTING, {"action": "not a slug", "seller": "cy"}),
])
def test_a_malformed_booking_cannot_prove_payment_or_a_key_conflict(
  client, auth, db, bound, body, booked,
):
  app = _payer(db, "payer", grants=(GRANT, "ana/prompts"), store=False)
  path = f"v2/charges/by-key/{_booked_key(app)}"
  bound.answers[path] = _booking(**booked)
  bound.calls.clear()
  unknown = client.post("/api/identity/credits/charges", json=body, headers=_as(db, app, "private"))
  assert unknown.status_code == 503 and unknown.json()["detail"]["code"] == "charge_outcome_unknown"
  assert client.get(f"/api/apps/{app.id}/credits-charges", headers=auth).json()["payments"] == []
  assert [(c["method"], c["url"].split("/api/billing/")[1]) for c in bound.calls] == [("GET", path)]


def test_a_listing_booking_whose_seller_has_no_handle_is_still_recovered(client, auth, db, bound):
  # A listing-bound call is named by its listing; the seller's handle may since
  # have been cleared without changing which call the key paid for.
  app = _payer(db, "payer")
  bound.answers[f"v2/charges/by-key/{_booked_key(app)}"] = _booking(seller=None)
  recovered = client.post("/api/identity/credits/charges", json=CHARGE, headers=_as(db, app, "private"))
  assert recovered.status_code == 200, recovered.text
  assert recovered.json()["charge_id"] == CHARGE_ID and recovered.json()["replayed"] is True
  assert not _calls(bound, "v2/charges")


def test_an_older_service_without_v2_never_falls_back_to_the_handle(client, auth, db, bound):
  app = _payer(db, "payer", grants=("*/prompts",))
  bound.answers[f"v2/listings/{LISTING}"] = (404, {"detail": "Not Found"})
  bound.answers["prices/ana?app_slug=prompts"] = (200, {"prices": [
    {"action": "run", "price_micro": 400_000}]})
  refused = client.post("/api/identity/credits/charges", json=CHARGE, headers=_as(db, app, "private"))
  assert refused.status_code == 502 and refused.json()["detail"]["code"] == "not_found"
  assert client.get(f"/api/apps/{app.id}/credits-charges", headers=auth).json()["payments"] == []
  assert not [c for c in bound.calls if "/prices/" in c["url"]]
  assert not _calls(bound, "charges") and not _calls(bound, "v2/charges")


@pytest.mark.parametrize("fields", [
  {"listing_id": "aaaaaaaa-bbbb-4ccc-8ddd-000000000000"}, {"app": "notes"}, {"action": "edit"},
  {"seller_ref": "not-a-uuid"}, {"seller": "Ana!"}, {"currency": "EURO"}, {"enabled": False},
  {"seller_ref": None},
])
def test_a_listing_that_does_not_match_the_payment_is_never_put_to_the_owner(
  client, auth, db, bound, fields,
):
  app = _payer(db, "payer", grants=("*/prompts",))
  _listing(bound, **fields)
  refused = client.post("/api/identity/credits/charges", json=CHARGE, headers=_as(db, app, "private"))
  assert refused.status_code == 502 and refused.json()["detail"]["code"] == "listing_unverified"
  assert client.get(f"/api/apps/{app.id}/credits-charges", headers=auth).json()["payments"] == []


@pytest.mark.parametrize("answer", [
  (503, "Server down"), (200, "not a receipt"),
  (200, {"charge_id": CHARGE_ID, "listing_id": CY, "replayed": False}),
  (200, {"listing_id": LISTING, "charge_id": "", "replayed": False}),
  (200, {"listing_id": LISTING, "charge_id": "not-a-uuid", "replayed": False}),
  (200, {"listing_id": LISTING, "replayed": False}),
  (200, {"listing_id": LISTING, "charge_id": CHARGE_ID}),
  (200, {"listing_id": LISTING, "charge_id": CHARGE_ID, "replayed": "false"}),
])
def test_an_unknown_bound_charge_outcome_keeps_the_confirmation_for_replay(
  client, auth, db, bound, answer,
):
  app = _payer(db, "payer")
  headers = _as(db, app, "private")
  _ask_and_pay(client, auth, app, headers)
  bound.answers["v2/charges"] = answer
  unknown = client.post("/api/identity/credits/charges", json=CHARGE, headers=headers)
  assert unknown.status_code == 503 and unknown.json()["detail"]["code"] == "charge_outcome_unknown"
  first = _calls(bound, "v2/charges")[-1]["json"]

  bound.answers["v2/charges"] = (200, {"charge_id": CHARGE_ID, "listing_id": LISTING, "replayed": True})
  bound.answers[f"v2/charges/by-key/{_booked_key(app)}"] = _booking()
  retried = client.post("/api/identity/credits/charges", json=CHARGE, headers=headers)
  assert retried.status_code == 200 and retried.json()["replayed"] is True
  assert _calls(bound, "v2/charges")[-1]["json"] == first
  assert client.get(f"/api/apps/{app.id}/credits-charges", headers=auth).json()["payments"] == []


def test_a_definite_bound_refusal_forgets_the_confirmation(client, auth, db, bound):
  app = _payer(db, "payer")
  headers = _as(db, app, "private")
  _ask_and_pay(client, auth, app, headers)
  bound.answers["v2/charges"] = (409, {"detail": {"code": "price_changed", "message": "changed"}})
  refused = client.post("/api/identity/credits/charges", json=CHARGE, headers=headers)
  assert refused.status_code == 409 and refused.json()["detail"]["code"] == "price_changed"
  again = client.post("/api/identity/credits/charges", json=CHARGE, headers=headers)
  assert again.json()["detail"]["code"] == "confirmation_required"


def test_a_payment_confirmed_under_another_pairing_is_never_charged(client, auth, db, bound):
  app = _payer(db, "payer")
  headers = _as(db, app, "private")
  _ask_and_pay(client, auth, app, headers)
  credits_client.pair(SERVICE_URL, "mbc_another_key")
  refused = client.post("/api/identity/credits/charges", json=CHARGE, headers=headers)
  assert refused.status_code == 409 and refused.json()["detail"]["code"] == "pairing_changed"
  assert not _calls(bound, "v2/charges")
  # The confirmation stays rather than turning into a fresh question.
  again = client.post("/api/identity/credits/charges", json=CHARGE, headers=headers)
  assert again.json()["detail"]["code"] == "pairing_changed"
  assert client.get(f"/api/apps/{app.id}/credits-charges", headers=auth).json()["payments"] == []


def test_another_listing_under_the_same_key_is_a_new_question():
  def quote():
    return credits_confirmations.Quote("Run", 1, "usd", "pairing-1")

  terms = dict(app_id=1, install_id="install-a", app_name="a", key="k", wallet_key="k",
               seller="", priced_app="prompts",
               action="run", max_price_micro=5, describe=quote)
  with pytest.raises(HTTPException):
    credits_confirmations.require(**terms, expected=credits_confirmations.held("install-a", "k"), listing_id=LISTING)
  [first] = credits_confirmations.waiting("install-a")
  with pytest.raises(HTTPException):
    credits_confirmations.require(**terms, expected=credits_confirmations.held("install-a", "k"), listing_id=CY)
  [second] = credits_confirmations.waiting("install-a")
  assert second["id"] != first["id"]


# --- Reviewing a creator by id ---------------------------------------------------


def _store_app(db, slug, grants):
  row = models.App(
    name=slug.title(), description="", jsx_source="", compiled_path="", source_dir=f"/tmp/{slug}",
    slug=slug, manifest_url=f"https://example.test/{slug}/mobius.json",
    capability_contract={"data": {"spend_credits": list(grants)}},
  )
  db.add(row)
  db.commit()
  db.refresh(row)
  return row


def test_consent_names_creators_by_wallet_alias_and_an_alias_change_asks_again(client, auth, db, bound):
  app = _store_app(db, "payer", [GRANT, "*/notes", "bo/tools"])
  view = client.get(f"/api/apps/{app.id}/consent", headers=auth)
  assert view.status_code == 200, view.text
  [row] = [r for r in view.json()["rows"] if r["id"] == "spend_credits"]
  assert "the credits wallet @ana on www.mobius.you (prompts)" in row["text"]
  assert "any creator's notes" in row["text"]
  assert "bo/tools (legacy handle; not eligible for listing-bound Pay)" in row["text"]
  assert CREATOR not in row["text"]
  # The digest binds the names shown, not only the grant.
  assert view.json()["digest"] != app_consent.request_digest(app_consent.current_rows(app))

  # The wallet alias changes before the owner answers: the answer no longer matches.
  _creator(bound, handle="ana-renamed")
  stale = client.post(f"/api/apps/{app.id}/consent", json={"digest": view.json()["digest"]},
                      headers=auth)
  assert stale.status_code == 409 and stale.json()["detail"]["code"] == "consent_changed"

  fresh = client.get(f"/api/apps/{app.id}/consent", headers=auth).json()
  [row] = [r for r in fresh["rows"] if r["id"] == "spend_credits"]
  assert "the credits wallet @ana-renamed on www.mobius.you" in row["text"]
  accepted = client.post(f"/api/apps/{app.id}/consent", json={"digest": fresh["digest"]},
                         headers=auth)
  assert accepted.status_code == 200, accepted.text

  # The accepted grant names the id, so a later alias change asks nothing.
  _creator(bound, handle="ana-again")
  assert client.get(f"/api/apps/{app.id}/consent", headers=auth).json()["status"] == "accepted"


def test_accepting_needs_labels_for_exactly_the_creators_asked(db, bound):
  app = _store_app(db, "payer", [GRANT])
  rows = app_consent.current_rows(app)
  labels = credits_client.creator_review_labels(app_consent.creator_review_targets(app))
  # Without the labels, the plain request digest no longer accepts it.
  assert not app_consent.accept(app, app_consent.request_digest(rows))
  assert not app_consent.accept(app, app_consent._review_digest(rows, labels))
  other = {f"seller:{AUTHORITY}.{CY}/prompts": ("cy", "www.mobius.you", "p")}
  assert not app_consent.accept(app, app_consent._review_digest(rows, other), creator_labels=other)
  assert app_consent.accept(app, app_consent._review_digest(rows, labels), creator_labels=labels)


@pytest.mark.parametrize("target", [
  f"seller:{'0' * 32}.{ANA}/prompts",  # a creator at another credits service
  f"seller:{AUTHORITY}{ANA}/prompts",
])
def test_a_creator_from_another_service_is_never_named(client, auth, db, bound, target):
  app = _store_app(db, "payer", [target])
  view = _blocked_review(client, auth, app, "seller_authority_changed")
  assert target not in view["text"]
  assert not _calls(bound, f"v2/creators/{ANA}")
  refused = client.post(f"/api/apps/{app.id}/consent", json={"digest": view["digest"]}, headers=auth)
  assert refused.status_code == 409 and refused.json()["detail"]["code"] == "seller_authority_changed"
  assert app_consent.status(db.get(models.App, app.id)) == "required"


def _blocked_review(client, auth, app, code):
  """The review is still shown, naming why it cannot be allowed."""
  view = client.get(f"/api/apps/{app.id}/consent", headers=auth)
  assert view.status_code == 200, view.text
  body = view.json()
  assert body["status"] == "required" and body["blocked"]["code"] == code
  assert body["blocked"]["message"]
  [row] = [r for r in body["rows"] if r["id"] == "spend_credits"]
  assert "a creator not yet verified (prompts)" in row["text"]
  return {"digest": body["digest"], "text": row["text"]}


@pytest.mark.parametrize(("answer", "code"), [
  ((404, {"detail": "Not Found"}), "not_found"),
  ((200, {"seller_ref": CY, "seller": "cy"}), "seller_unverified"),
  ((200, {"seller_ref": ANA, "seller": "Not A Handle"}), "seller_unverified"),
])
def test_a_creator_whose_wallet_cannot_be_verified_is_never_shown(
  client, auth, db, bound, answer, code,
):
  app = _store_app(db, "payer", [GRANT])
  bound.answers[f"v2/creators/{ANA}"] = answer
  view = _blocked_review(client, auth, app, code)
  assert "Not A Handle" not in view["text"] and "@cy" not in view["text"]
  accepted = client.post(f"/api/apps/{app.id}/consent", json={"digest": view["digest"]},
                         headers=auth)
  assert accepted.status_code == 502
  assert app_consent.status(db.get(models.App, app.id)) == "required"


def test_a_creator_grant_cannot_be_reviewed_without_listing_bound_pay(client, auth, db, paired):
  app = _store_app(db, "payer", [GRANT])
  _blocked_review(client, auth, app, "stable_listing_unavailable")
  assert not paired.calls[1:]  # only the pairing's own check


def test_an_unpaired_wallet_keeps_the_review_open_until_credits_are_connected(
  client, auth, db, bound,
):
  app = _store_app(db, "payer", [GRANT])
  credits_client._credentials_path().unlink()
  view = _blocked_review(client, auth, app, "not_paired")
  refused = client.post(f"/api/apps/{app.id}/consent", json={"digest": view["digest"]}, headers=auth)
  assert refused.status_code == 409 and refused.json()["detail"]["code"] == "not_paired"

  # Connected again, the review names the creator and can be allowed.
  credits_client.pair(SERVICE_URL, "mbc_example_key")
  fresh = client.get(f"/api/apps/{app.id}/consent", headers=auth).json()
  assert "blocked" not in fresh
  accepted = client.post(f"/api/apps/{app.id}/consent", json={"digest": fresh["digest"]},
                         headers=auth)
  assert accepted.status_code == 200, accepted.text


# --- The credits service's namespace ---------------------------------------------


@pytest.mark.parametrize("spelling", [
  "https://WWW.Mobius.You/credits", "https://www.mobius.you:443/credits",
  "HTTPS://www.mobius.you/credits/",
])
def test_an_equivalent_service_address_keeps_the_creator_namespace(db, bound, spelling):
  app = _store_app(db, "payer", [GRANT])
  credits_client.pair(spelling, "mbc_example_key")
  labels = credits_client.creator_review_labels(app_consent.creator_review_targets(app))
  assert list(labels) == [GRANT]


@pytest.mark.parametrize("other", [
  "https://www.mobius.you:8443/credits", "https://www.mobius.you/other-credits",
  "https://credits.example/credits",
])
def test_a_different_service_address_is_another_namespace(db, bound, other):
  app = _store_app(db, "payer", [GRANT])
  credits_client.pair(other, "mbc_example_key")
  with pytest.raises(credits_client.CreditsUnavailable) as refused:
    credits_client.creator_review_labels(app_consent.creator_review_targets(app))
  assert refused.value.code == "seller_authority_changed"


# --- Seller receipts -------------------------------------------------------------


RECEIPT = {"charge_id": CHARGE_ID, "listing_id": LISTING, "seller": "someone-else", "buyer": "bo",
           "app": "prompts", "action": "run", "amount_micro": 400_000}


def test_seller_receipts_use_v2_with_no_handle_fallback(bound):
  bound.answers[f"v2/seller-receipts/{CHARGE_ID}"] = (200, RECEIPT)
  bound.calls.clear()
  # The service proves the sale was to this wallet; the handle is not compared.
  assert credits_client.own_sale_receipt(CHARGE_ID, ["prompts"]) == RECEIPT
  assert [c["url"].split("/api/billing/")[1] for c in bound.calls] == [
    f"v2/seller-receipts/{CHARGE_ID}"]

  with pytest.raises(credits_client.CreditsUnavailable) as refused:
    credits_client.own_sale_receipt(CHARGE_ID, ["notes"])
  assert refused.value.code == "charge_not_found"

  # Another seller's sale is not found at the service; nothing else is tried.
  bound.answers[f"v2/seller-receipts/{CHARGE_ID}"] = (
    404, {"detail": {"code": "charge_not_found", "message": "no such charge"}})
  bound.answers[f"charges/{CHARGE_ID}"] = (200, {**RECEIPT, "seller": "ana"})
  bound.answers["balance"] = (200, {"handle": "ana"})
  bound.calls.clear()
  with pytest.raises(credits_client.CreditsUnavailable) as refused:
    credits_client.own_sale_receipt(CHARGE_ID, ["prompts"])
  assert refused.value.code == "charge_not_found"
  assert [c["url"].split("/api/billing/")[1] for c in bound.calls] == [
    f"v2/seller-receipts/{CHARGE_ID}"]


# --- The manifest ------------------------------------------------------------------


def test_the_manifest_accepts_a_creator_named_by_id():
  validate_manifest_contract(_manifest(permissions={"spend_credits": [GRANT, "ana/notes"]}))


@pytest.mark.parametrize("target", [
  f"seller:{AUTHORITY[:31]}.{ANA}/prompts", f"seller:{AUTHORITY.upper()}.{ANA}/prompts",
  f"seller:{AUTHORITY}.{LISTING.upper()}/prompts", f"seller:{AUTHORITY}/{ANA}/prompts",
  f"seller:{AUTHORITY}.{ANA}", f"seller:{AUTHORITY}.{ANA}/../x", f"seller:.{ANA}/prompts",
])
def test_the_manifest_refuses_a_malformed_creator_id(target):
  with pytest.raises(ManifestContractError, match="spend_credits"):
    validate_manifest_contract(_manifest(permissions={"spend_credits": [target]}))


# --- With the setting off ------------------------------------------------------------


def test_handle_checkout_only_uses_v2_to_check_the_installation_and_legacy_keys(client, auth, db, paired):
  assert get_settings().credits_listing_binding is False
  paired.answers["prices/ana?app_slug=prompts"] = (200, {"prices": [
    {"action": "run", "description": "Run", "price_micro": 400_000}]})
  paired.answers["charges"] = (200, {"charge_id": CHARGE_ID, "amount_micro": 400_000, "replayed": False})
  app = _store_app(db, "payer", ["ana/prompts"])
  view = client.get(f"/api/apps/{app.id}/consent", headers=auth).json()
  # Identity-bound even without listing Pay; no creator lookup is required.
  assert view["digest"] != app_consent.request_digest(app_consent.current_rows(app))
  assert not [c for c in paired.calls if "/creators/" in c["url"]]
  [row] = [r for r in view["rows"] if r["id"] == "spend_credits"]
  assert row["text"].endswith("to: ana/prompts.")
  assert client.post(f"/api/apps/{app.id}/consent", json={"digest": view["digest"]},
                     headers=auth).status_code == 200

  legacy = {k: v for k, v in CHARGE.items() if k != "listing_id"}
  db.refresh(app)
  headers = _as(db, app, "private")
  shown = _ask_and_pay(client, auth, app, headers, legacy)
  assert shown["seller"] == "ana" and "listing_id" not in shown
  assert client.post("/api/identity/credits/charges", json=legacy, headers=headers).status_code == 200
  [sent] = _calls(paired, "charges")
  assert sent["json"]["seller"] == "ana" and "listing_id" not in sent["json"]
  old = credits_client.app_scoped_key(f"app:{app.id}", legacy["idempotency_key"])
  lookup = [("GET", f"v2/charges/by-key/{key}") for key in (_booked_key(app), old)]

  def v2_calls():
    return [(c["method"], c["url"].split("/api/billing/")[1])
            for c in paired.calls if "/v2/" in c["url"]]

  assert v2_calls() == lookup

  paired.answers[f"charges/{CHARGE_ID}"] = (200, {**RECEIPT, "seller": "ana"})
  paired.answers["balance"] = (200, {"handle": "ana"})
  assert credits_client.own_sale_receipt(CHARGE_ID, ["prompts"])["seller"] == "ana"
  assert v2_calls() == lookup


@pytest.mark.parametrize("listing", [True, False])
@pytest.mark.parametrize("restart", [True, False])
def test_first_package_assignment_recovers_paid_installation_without_a_second_pay(
  client, auth, db, bound, monkeypatch, listing, restart,
):
  app = _payer(db, "payer", grants=(GRANT,) if listing else ("ana/prompts",))
  monkeypatch.setattr(get_settings(), "credits_listing_binding", listing)
  body = CHARGE if listing else NO_LISTING
  bound.answers["prices/ana?app_slug=prompts"] = (200, {"prices": [
    {"action": "run", "price_micro": 400_000}]})
  path = "/api/identity/credits/charges"
  post = "v2/charges" if listing else "charges"
  bound.answers[post] = (200, {"charge_id": CHARGE_ID, "listing_id": LISTING,
                              "amount_micro": 400_000, "replayed": False})
  headers = _as(db, app, "private")
  _ask_and_pay(client, auth, app, headers, body)
  assert client.post(path, json=body, headers=headers).status_code == 200
  [sent] = _calls(bound, post)
  assert sent["json"]["idempotency_key"] == _booked_key(app)
  bound.answers[f"v2/charges/by-key/{_booked_key(app)}"] = _booking()
  if restart:
    credits_confirmations.clear()
  app.package_id = "pkg-payer"
  db.commit()
  retry = client.post(path, json=body, headers=_as(db, app, "private"))
  assert retry.status_code == 200, retry.text
  assert retry.json() == {"charge_id": CHARGE_ID, "replayed": True,
                          "amount_micro": 400_000, "amount": "0.40"}
  assert not credits_confirmations.waiting(app.install_id)
  assert len(_calls(bound, post)) == 1


@pytest.mark.parametrize("packaged", [False, True])
@pytest.mark.parametrize("listing", [False, True])
def test_legacy_payment_precedes_listing_required_and_price_changed(
  client, auth, db, bound, monkeypatch, listing, packaged,
):
  app = _payer(db, "payer", grants=("ana/prompts",))
  if packaged:
    app.package_id = "pkg-payer"
    db.commit()
  monkeypatch.setattr(get_settings(), "credits_listing_binding", listing)
  bound.answers["prices/ana?app_slug=prompts"] = (200, {"prices": [
    {"action": "run", "price_micro": 900_000}]})
  old = credits_client.app_scoped_key(f"app:{app.id}", CHARGE["idempotency_key"])
  bound.answers[f"v2/charges/by-key/{old}"] = _booking()
  result = client.post("/api/identity/credits/charges", json=NO_LISTING,
                       headers=_as(db, app, "private"))
  assert result.status_code == 409 and result.json()["detail"]["code"] == "legacy_payment_unverified"
  assert CHARGE_ID not in result.text
  assert not credits_confirmations.waiting(app.install_id)
  assert not _calls(bound, "charges") and not _calls(bound, "v2/charges")


@pytest.mark.parametrize("answer, code", [
  (_booking(status="partially_reversed"), "charge_reversed"),
  (_booking(action="other"), "idempotency_conflict"),
  ((404, {"detail": "Not Found"}), "charge_outcome_unknown"),
  (httpx.ReadTimeout("no answer"), "charge_outcome_unknown"),
])
def test_an_adopted_installation_cannot_replace_an_unresolved_purchase(
  client, auth, db, bound, answer, code,
):
  app = _payer(db, "payer")
  bound.answers[f"v2/charges/by-key/{_booked_key(app)}"] = answer
  app.package_id = "pkg-payer"
  db.commit()
  retry = client.post("/api/identity/credits/charges", json=CHARGE, headers=_as(db, app, "private"))
  assert retry.status_code in (409, 503) and retry.json()["detail"]["code"] == code
  assert not credits_confirmations.waiting(app.install_id)
  assert not _calls(bound, "v2/charges")


@pytest.mark.parametrize("answer", [True, False])
def test_first_package_assignment_keeps_the_owners_original_decision(
  client, auth, db, bound, answer,
):
  app = _payer(db, "payer")
  path = "/api/identity/credits/charges"
  assert client.post(path, json=CHARGE, headers=_as(db, app, "private")).status_code == 409
  [waiting] = credits_confirmations.waiting(app.install_id)
  app.package_id = "pkg-payer"
  db.commit()
  headers = _as(db, app, "private")
  assert client.post(path, json=CHARGE, headers=headers).status_code == 409
  assert credits_confirmations.waiting(app.install_id) == [waiting]
  assert credits_confirmations.answer(app.install_id, waiting["id"], answer) == "answered"
  bound.answers["v2/charges"] = (200, {"charge_id": CHARGE_ID, "listing_id": LISTING, "replayed": False})
  retry = client.post(path, json=CHARGE, headers=headers)
  if answer:
    assert retry.status_code == 200
    [sent] = _calls(bound, "v2/charges")
    assert sent["json"]["idempotency_key"] == _booked_key(app)
  else:
    assert retry.status_code == 403 and retry.json()["detail"]["code"] == "payment_declined"
    assert not _calls(bound, "v2/charges")


def test_first_package_assignment_does_not_move_a_retry_between_wallets(client, auth, db, bound):
  app = _payer(db, "payer")
  _lose_the_answer(client, auth, app, _as(db, app, "private"), bound)
  app.package_id = "pkg-payer"
  db.commit()
  credits_client.pair("https://credits.example", "mbc_other_key")
  bound.calls.clear()
  retry = client.post("/api/identity/credits/charges", json=CHARGE, headers=_as(db, app, "private"))
  assert retry.status_code == 409 and retry.json()["detail"]["code"] == "pairing_changed"
  assert not bound.calls and not credits_confirmations.waiting(app.install_id)


def test_package_still_uses_its_package_key_for_a_new_purchase(client, auth, db, bound):
  app = _payer(db, "payer")
  app.package_id = "pkg-payer"
  db.commit()
  headers = _as(db, app, "private")
  _ask_and_pay(client, auth, app, headers)
  bound.answers["v2/charges"] = (200, {"charge_id": CHARGE_ID, "listing_id": LISTING, "replayed": False})
  assert client.post("/api/identity/credits/charges", json=CHARGE, headers=headers).status_code == 200
  [sent] = _calls(bound, "v2/charges")
  assert sent["json"]["idempotency_key"] == credits_client.app_scoped_key(
    "package:pkg-payer", CHARGE["idempotency_key"])


def test_wallet_change_during_lookup_does_not_replace_the_original_pay(client, auth, db, bound, monkeypatch):
  app = _payer(db, "payer")
  headers = _as(db, app, "private")
  _lose_the_answer(client, auth, app, headers, bound)
  key = _booked_key(app)
  original = credits_confirmations.held(app.install_id, key).payment

  def change_wallet_after_lookup(method, url, **kwargs):
    response = bound(method, url, **kwargs)
    if url.endswith(f"/by-key/{key}"):
      credits_client._save_credentials(SERVICE_URL, "mbc_another_key")
    return response

  monkeypatch.setattr(credits_client.httpx, "request", change_wallet_after_lookup)
  retry = client.post("/api/identity/credits/charges", headers=headers,
                      json={**CHARGE, "max_price_micro": 499_999})
  assert retry.status_code == 409 and retry.json()["detail"]["code"] == "pairing_changed"
  assert credits_confirmations.held(app.install_id, key).payment is original
  assert original.state == credits_confirmations.CONFIRMED
  assert not credits_confirmations.waiting(app.install_id)
  assert all("/by-key/" in c["url"] for c in bound.calls)


@pytest.mark.parametrize("listing", [True, False])
@pytest.mark.parametrize("manager", [True, False])
def test_quote_refusal_only_shows_wallet_figures_to_a_manager(
  client, auth, db, bound, monkeypatch, listing, manager,
):
  app = _payer(db, "payer", grants=(GRANT,) if listing else ("ana/prompts",),
               credits_manage=manager)
  monkeypatch.setattr(get_settings(), "credits_listing_binding", listing)
  path = f"v2/listings/{LISTING}" if listing else "prices/ana?app_slug=prompts"
  public = {"code": "insufficient_credits", "message": "Refused", "required_micro": 400_000}
  private = {"available_micro": 1, "spend_cap_micro": 2, "spent_micro": 1}
  bound.answers[path] = (409, {"detail": {**public, **private}})
  answer = client.post("/api/identity/credits/charges", json=CHARGE if listing else NO_LISTING,
                       headers=_as(db, app, "private"))
  assert answer.status_code == 409
  assert answer.json()["detail"] == ({**public, **private} if manager else public)
  assert not credits_confirmations.waiting(app.install_id)
  assert not _calls(bound, "charges") and not _calls(bound, "v2/charges")


@pytest.mark.parametrize("packaged", [True, False])
def test_confirmation_expiring_mid_retry_recovers_the_booking(
  client, auth, db, bound, monkeypatch, packaged,
):
  from types import SimpleNamespace

  app = _payer(db, "payer")
  if packaged:
    app.package_id = "pkg-payer"
    db.commit()
  headers = _as(db, app, "private")
  _lose_the_answer(client, auth, app, headers, bound)
  key = (credits_client.app_scoped_key("package:pkg-payer", CHARGE["idempotency_key"])
         if packaged else _booked_key(app))
  lookup = f"v2/charges/by-key/{key}"
  bound.answers[lookup] = _booking()
  held = credits_confirmations.held(app.install_id, _booked_key(app)).payment
  expiry = held.at + credits_confirmations.CONFIRM_SECONDS
  # Live when selecting the wallet, expired when deciding whether to quote.
  clock = iter([expiry - 0.001])
  monkeypatch.setattr(credits_confirmations, "time",
                      SimpleNamespace(monotonic=lambda: next(clock, expiry + 0.001)))
  answer = client.post("/api/identity/credits/charges", json=CHARGE, headers=headers)
  assert answer.status_code == 200, answer.text
  assert answer.json()["replayed"] is True and answer.json()["charge_id"] == CHARGE_ID
  assert bound.calls == _calls(bound, lookup) and len(bound.calls) == 1
  assert not credits_confirmations.waiting(app.install_id)


def test_a_disconnected_retry_keeps_the_wallet_after_a_lost_answer(client, auth, db, bound):
  app = _payer(db, "payer")
  headers = _as(db, app, "private")
  _lose_the_answer(client, auth, app, headers, bound)
  path = "/api/identity/credits/charges"
  credits_client.unpair()
  missing = client.post(path, json=CHARGE, headers=headers)
  assert missing.status_code == 409 and missing.json()["detail"]["code"] == "not_paired"
  assert not bound.calls
  credits_client.pair(SERVICE_URL, "mbc_another_key")
  bound.calls.clear()  # Exclude the balance check made by pair() itself.
  retry = client.post(path, json=CHARGE, headers=headers)
  assert retry.status_code == 409 and retry.json()["detail"]["code"] == "pairing_changed"
  assert _only_read_back(bound, _booked_key(app), "mbc_another_key")
  assert not credits_confirmations.waiting(app.install_id)


@pytest.mark.parametrize("packaged", [False, True])
@pytest.mark.parametrize("status, refunded", [("reversed", 400_000), ("partially_reversed", 100_000)])
def test_handle_replay_checks_for_refunds(client, auth, db, paired, packaged, status, refunded):
  app = _payer(db, "payer", grants=("ana/prompts",))
  if packaged:
    app.package_id = "pkg-payer"
    db.commit()
  headers = _as(db, app, "private")
  paired.answers["prices/ana?app_slug=prompts"] = (200, {"prices": [
    {"action": "run", "price_micro": 400_000}]})
  _ask_and_pay(client, auth, app, headers, NO_LISTING)
  path = "/api/identity/credits/charges"
  paired.answers["charges"] = httpx.ReadTimeout("answer lost")
  assert client.post(path, json=NO_LISTING, headers=headers).status_code == 503
  [sent] = _calls(paired, "charges")
  key = sent["json"]["idempotency_key"]
  paired.answers["charges"] = (200, {"charge_id": CHARGE_ID, "replayed": True, "amount_micro": 400_000})
  paired.answers[f"v2/charges/by-key/{key}"] = _booking(status=status, reversed_micro=refunded)
  retry = client.post(path, json=NO_LISTING, headers=headers)
  assert retry.status_code == 409 and retry.json()["detail"]["code"] == "charge_reversed"
  assert not credits_confirmations.waiting(app.install_id)

  credits_confirmations.clear()  # A restart loses the held Pay, not the booking.
  paired.calls.clear()
  cold = client.post(path, json=NO_LISTING, headers=headers)
  assert cold.status_code == 409 and cold.json()["detail"]["code"] == "charge_reversed"
  assert paired.calls == _calls(paired, f"v2/charges/by-key/{key}") and len(paired.calls) == 1
  assert not credits_confirmations.waiting(app.install_id)


@pytest.mark.parametrize("booking, status, code", [
  (_booking(), 200, None),
  (_booking(action="other"), 409, "idempotency_conflict"),
  # A wallet without booking lookup can't rule out this app's older key.
  ((404, {"detail": "Not Found"}), 409, "credits_service_outdated"),
  (httpx.ReadTimeout("no answer"), 503, "charge_outcome_unknown"),
])
def test_local_handle_retry_checks_its_own_booking_before_prices(
  client, auth, db, paired, booking, status, code,
):
  app = _payer(db, "payer", grants=("ana/prompts",), store=False)
  headers = _as(db, app, "private")
  lookup = f"v2/charges/by-key/{_booked_key(app)}"
  paired.answers[lookup] = booking
  paired.calls.clear()
  retry = client.post("/api/identity/credits/charges", json=NO_LISTING, headers=headers)
  assert retry.status_code == status, retry.text
  if code:
    assert retry.json()["detail"]["code"] == code
  else:
    assert retry.json() == {"charge_id": CHARGE_ID, "replayed": True,
                            "amount_micro": 400_000, "amount": "0.40"}
  assert paired.calls == _calls(paired, lookup) and len(paired.calls) == 1
  assert not credits_confirmations.waiting(app.install_id)


def test_an_overlapping_quote_cannot_replace_a_completed_payment(client, auth, db, bound, monkeypatch):
  app = _payer(db, "payer")
  headers = _as(db, app, "private")
  _ask_and_pay(client, auth, app, headers)
  path = "/api/identity/credits/charges"
  bound.answers["v2/charges"] = (200, {"charge_id": CHARGE_ID, "listing_id": LISTING, "replayed": False})
  describe = credits_client.listing_for_pay

  def pay_after_booking_miss(*args, **kwargs):
    assert client.post(path, json=CHARGE, headers=headers).status_code == 200
    bound.answers[f"v2/charges/by-key/{_booked_key(app)}"] = _booking()
    return describe(*args, **kwargs)

  monkeypatch.setattr(credits_client, "listing_for_pay", pay_after_booking_miss)
  changed = {**CHARGE, "max_price_micro": 499_999}
  stale = client.post(path, json=changed, headers=headers)
  assert stale.status_code == 503 and stale.json()["detail"]["code"] == "charge_outcome_unknown"
  assert not credits_confirmations.waiting(app.install_id)
  assert client.post(path, json=changed, headers=headers).json()["charge_id"] == CHARGE_ID
  assert len(_calls(bound, "v2/charges")) == 1


@pytest.mark.parametrize("cancel", [True, False])
def test_overlapping_quotes_share_one_decision_during_package_assignment(
  client, auth, db, bound, monkeypatch, cancel,
):
  app = _payer(db, "payer")
  headers = _as(db, app, "private")
  path = "/api/identity/credits/charges"
  describe = credits_client.listing_for_pay

  def ask_as_package(*args, **kwargs):
    monkeypatch.setattr(credits_client, "listing_for_pay", describe)
    app.package_id = "pkg-payer"
    db.commit()
    question = client.post(path, json=CHARGE, headers=_as(db, app, "private"))
    assert question.json()["detail"]["code"] == "confirmation_required"
    [first] = credits_confirmations.waiting(app.install_id)
    if cancel:
      assert credits_confirmations.answer(app.install_id, first["id"], False) == "answered"
    return describe(*args, **kwargs)

  monkeypatch.setattr(credits_client, "listing_for_pay", ask_as_package)
  local = client.post(path, json=CHARGE, headers=headers)
  retry = client.post(path, json=CHARGE, headers=_as(db, app, "private"))
  code = "payment_declined" if cancel else "confirmation_required"
  assert local.json()["detail"]["code"] == retry.json()["detail"]["code"] == code
  assert len(credits_confirmations.waiting(app.install_id)) == (0 if cancel else 1)
  assert not _calls(bound, "v2/charges")


def test_payment_crossing_expiry_and_package_assignment_cannot_charge_twice(
  client, auth, db, bound, monkeypatch,
):
  app = _payer(db, "payer")
  headers = _as(db, app, "private")
  _ask_and_pay(client, auth, app, headers)
  path = "/api/identity/credits/charges"
  bound.answers["v2/charges"] = (200, {"charge_id": CHARGE_ID, "listing_id": LISTING, "replayed": False})

  def assign_package_during_post(method, url, **kwargs):
    if method == "POST":
      held = credits_confirmations.held(app.install_id, _booked_key(app)).payment
      held.at -= credits_confirmations.CONFIRM_SECONDS + 1
      app.package_id = "pkg-payer"
      db.commit()
      retry = client.post(path, json=CHARGE, headers=_as(db, app, "private"))
      assert retry.status_code == 503 and retry.json()["detail"]["code"] == "charge_outcome_unknown"
      assert not credits_confirmations.waiting(app.install_id)
    return bound(method, url, **kwargs)

  monkeypatch.setattr(credits_client.httpx, "request", assign_package_during_post)
  assert client.post(path, json=CHARGE, headers=headers).status_code == 200
  bound.answers[f"v2/charges/by-key/{_booked_key(app)}"] = _booking()
  retry = client.post(path, json=CHARGE, headers=_as(db, app, "private"))
  assert retry.status_code == 200 and retry.json()["replayed"] is True
  assert len(_calls(bound, "v2/charges")) == 1


@pytest.mark.parametrize("lookup", [
  (404, {"detail": "Not Found"}), (404, {"detail": {"code": "charge_not_found"}}),
  _booking(seller="cy"), _booking(charge_id=CY), _booking(status=None),
])
def test_handle_replay_needs_a_matching_booking(paired, lookup):
  _, pairing = credits_client.prices_for_confirmation("ana", "prompts")
  key = credits_client.app_scoped_key("install:example", NO_LISTING["idempotency_key"])
  paired.answers["charges"] = (200, {"charge_id": CHARGE_ID, "replayed": True})
  paired.answers[f"v2/charges/by-key/{key}"] = lookup
  with pytest.raises(credits_client.CreditsUnavailable) as error:
    credits_client.charge("ana", "prompts", "run", key, 400_000, buyer_app="payer", pairing=pairing)
  assert error.value.code == "charge_outcome_unknown"
  assert len(_calls(paired, "charges")) == 1


def _unresolved_payment(client, auth, db, bound, monkeypatch, listing):
  app = _payer(db, "payer", grants=(GRANT,) if listing else ("ana/prompts",))
  monkeypatch.setattr(get_settings(), "credits_listing_binding", listing)
  bound.answers["prices/ana?app_slug=prompts"] = (200, {"prices": [
    {"action": "run", "price_micro": 400_000}]})
  body = CHARGE if listing else NO_LISTING
  post = "v2/charges" if listing else "charges"
  headers = _as(db, app, "private")
  _ask_and_pay(client, auth, app, headers, body)
  bound.answers[post] = httpx.ReadTimeout("no response")
  lost = client.post("/api/identity/credits/charges", json=body, headers=headers)
  assert lost.status_code == 503 and lost.json()["detail"]["code"] == "charge_outcome_unknown"
  [first] = _calls(bound, post)
  assert first["json"]["idempotency_key"] == _booked_key(app)
  return app, body, post


@pytest.mark.parametrize("listing", [False, True])
@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("visible", [False, True])
def test_unresolved_charge_keeps_the_sent_key_through_adoption(
  client, auth, db, bound, monkeypatch, listing, restart, visible,
):
  app, body, post = _unresolved_payment(client, auth, db, bound, monkeypatch, listing)
  if restart:
    credits_confirmations.clear()
  else:
    body = {**body, "max_price_micro": 499_999}
  app.package_id = "pkg-payer"
  db.commit()
  headers = _as(db, app, "private")
  _ask_and_pay(client, auth, app, headers, body)
  # The first charge may commit after the miss, even after the last read.
  if visible:
    bound.answers[f"v2/charges/by-key/{_booked_key(app)}"] = _booking()
  bound.calls.clear()
  retry = client.post("/api/identity/credits/charges", json=body, headers=headers)
  if visible:
    assert retry.json()["charge_id"] == CHARGE_ID and retry.json()["replayed"]
    assert not _calls(bound, post)
  else:
    assert retry.status_code == 503
    [sent] = _calls(bound, post)
    assert sent["json"]["idempotency_key"] == _booked_key(app)


@pytest.mark.parametrize("listing", [False, True])
@pytest.mark.parametrize("status, code", [(401, "invalid_api_key"), (429, "rate_limited")])
def test_refused_retry_cannot_release_an_unresolved_wallet(
  client, auth, db, bound, monkeypatch, listing, status, code,
):
  app, body, post = _unresolved_payment(client, auth, db, bound, monkeypatch, listing)
  headers = _as(db, app, "private")
  path = "/api/identity/credits/charges"
  bound.answers[post] = (status, {"detail": {"code": code}})
  assert client.post(path, json=body, headers=headers).json()["detail"]["code"] == code
  credits_confirmations.clear()
  credits_client.pair(SERVICE_URL, "mbc_another_key")
  bound.calls.clear()
  retry = client.post(path, json=body, headers=headers)
  assert retry.status_code == 409 and retry.json()["detail"]["code"] == "pairing_changed"
  assert _only_read_back(bound, _booked_key(app), "mbc_another_key")
  assert not credits_confirmations.waiting(app.install_id)


@pytest.mark.parametrize("listing", [False, True])
def test_contradictory_refund_cannot_prove_payment(client, auth, db, bound, monkeypatch, listing):
  app, body, post = _unresolved_payment(client, auth, db, bound, monkeypatch, listing)
  bound.answers[post] = (200, {"charge_id": CHARGE_ID, "listing_id": LISTING, "replayed": True})
  bound.answers[f"v2/charges/by-key/{_booked_key(app)}"] = _booking(reversed_micro=100_000)
  for _ in range(2):
    retry = client.post("/api/identity/credits/charges", json=body, headers=_as(db, app, "private"))
    assert retry.status_code == 503 and retry.json()["detail"]["code"] == "charge_outcome_unknown"
    credits_confirmations.clear()


@pytest.mark.parametrize("damage", ["missing", "empty", "corrupt"])
def test_an_unreadable_journal_never_dispatches_a_charge(client, auth, db, bound, damage):
  app = _payer(db, "payer")
  headers = _as(db, app, "private")
  _ask_and_pay(client, auth, app, headers)

  journal = credits_client._credentials_path().with_suffix(".payments") / "pending.sqlite3"
  if damage == "missing":
    journal.unlink()
  else:
    journal.write_bytes(b"" if damage == "empty" else b"not a database" * 100)
  result = client.post("/api/identity/credits/charges", json=CHARGE, headers=headers)
  assert result.status_code == 503 and result.json()["detail"]["code"] == "charge_outcome_unknown"
  assert not _calls(bound, "v2/charges")


@pytest.mark.parametrize("listing", [True, False])
@pytest.mark.parametrize("restart", [True, False])
@pytest.mark.parametrize("refunded", [True, False])
def test_package_history_cannot_settle_an_unresolved_local_charge(
  client, auth, db, bound, monkeypatch, listing, restart, refunded,
):
  app, body, post = _unresolved_payment(client, auth, db, bound, monkeypatch, listing)
  app.package_id = "pkg-payer"
  db.commit()
  if restart:
    credits_confirmations.clear()
  package = credits_client.app_scoped_key("package:pkg-payer", body["idempotency_key"])
  bound.answers[f"v2/charges/by-key/{package}"] = _booking(charge_id=CY)
  local = f"v2/charges/by-key/{_booked_key(app)}"
  if refunded:
    bound.answers[local] = _booking(status="reversed", reversed_micro=400_000)
  bound.calls.clear()
  result = client.post("/api/identity/credits/charges", json=body, headers=_as(db, app, "private"))
  assert result.status_code == (409 if refunded else 503)
  assert result.json()["detail"]["code"] == ("charge_reversed" if refunded else "charge_outcome_unknown")
  assert _calls(bound, local) and not _calls(bound, post)
  assert not credits_confirmations.waiting(app.install_id)


@pytest.mark.parametrize("listing", [True, False])
@pytest.mark.parametrize("status, identifier", [(302, CHARGE_ID), (200, "   "), (200, "a\nb")])
def test_invalid_charge_response_does_not_confirm_payment(
  client, auth, db, bound, monkeypatch, listing, status, identifier,
):
  app, body, post = _unresolved_payment(client, auth, db, bound, monkeypatch, listing)
  bound.answers[post] = (status, {"charge_id": identifier, "listing_id": LISTING, "replayed": False})
  result = client.post("/api/identity/credits/charges", json=body, headers=_as(db, app, "private"))
  assert result.status_code == 503 and result.json()["detail"]["code"] == "charge_outcome_unknown"


@pytest.mark.parametrize("listing", [True, False])
@pytest.mark.parametrize("other", [_booking(status="reversed"), _booking(action="other")])
def test_alternate_booking_cannot_report_a_refusal_for_a_pending_call(
  client, auth, db, bound, monkeypatch, listing, other,
):
  app, body, post = _unresolved_payment(client, auth, db, bound, monkeypatch, listing)
  app.package_id = "pkg-payer"
  db.commit()
  package = credits_client.app_scoped_key("package:pkg-payer", body["idempotency_key"])
  bound.answers[f"v2/charges/by-key/{package}"] = other
  bound.calls.clear()
  result = client.post("/api/identity/credits/charges", json=body, headers=_as(db, app, "private"))
  assert result.status_code == 503 and result.json()["detail"]["code"] == "charge_outcome_unknown"
  assert not _calls(bound, post) and not credits_confirmations.waiting(app.install_id)


@pytest.mark.parametrize("listing", [True, False])
def test_dual_bookings_cannot_switch_the_receipt_on_a_later_retry(
  client, auth, db, bound, monkeypatch, listing,
):
  app, body, post = _unresolved_payment(client, auth, db, bound, monkeypatch, listing)
  app.package_id = "pkg-payer"
  db.commit()
  package = credits_client.app_scoped_key("package:pkg-payer", body["idempotency_key"])
  bound.answers[f"v2/charges/by-key/{package}"] = _booking(charge_id=CY)
  local = f"v2/charges/by-key/{_booked_key(app)}"
  bound.answers[local] = _booking()
  headers = _as(db, app, "private")
  bound.calls.clear()
  path = "/api/identity/credits/charges"
  for _ in range(2):
    retry = client.post(path, json=body, headers=headers)
    assert retry.status_code == 503 and retry.json()["detail"]["code"] == "charge_outcome_unknown"
    credits_confirmations.clear()
  bound.answers[local] = _booking(status="reversed", reversed_micro=400_000)
  refund = client.post(path, json=body, headers=headers)
  assert refund.status_code == 409 and refund.json()["detail"]["code"] == "charge_reversed"
  assert not _calls(bound, post) and not credits_confirmations.waiting(app.install_id)


@pytest.mark.parametrize("listing", [False, True])
@pytest.mark.parametrize("stage", ["before_send", "recovered", "no_retry", "timeout", "rollback"])
def test_adopted_installation_never_sells_its_call_twice_after_purge(
  client, auth, db, bound, monkeypatch, listing, stage,
):
  grants = (GRANT,) if listing else ("ana/prompts",)
  app = _payer(db, "payer", grants=grants)
  monkeypatch.setattr(get_settings(), "credits_listing_binding", listing)
  bound.answers["prices/ana?app_slug=prompts"] = (200, {"prices": [
    {"action": "run", "price_micro": 400_000}]})
  body = CHARGE if listing else NO_LISTING
  path = "/api/identity/credits/charges"
  post = "v2/charges" if listing else "charges"
  _ask_and_pay(client, auth, app, _as(db, app, "private"), body)
  if stage == "before_send":
    app.package_id = "pkg-payer"
    db.commit()
  bound.answers[post] = httpx.ReadTimeout("no response") if stage == "timeout" else _booking(replayed=False)
  sent = client.post(path, json=body, headers=_as(db, app, "private"))
  assert sent.status_code == (503 if stage == "timeout" else 200)
  [dispatch] = _calls(bound, post)
  assert dispatch["json"]["idempotency_key"] == _booked_key(app)
  if stage != "before_send":
    app.package_id = "pkg-payer"
    db.flush()
    if stage == "rollback":
      db.rollback()
    else:
      db.commit()
  bound.answers[f"v2/charges/by-key/{_booked_key(app)}"] = _booking()
  credits_confirmations.clear()
  if stage in ("before_send", "recovered"):
    recovery = client.post(path, json=body, headers=_as(db, app, "private"))
    assert recovery.json()["charge_id"] == CHARGE_ID
    assert len(_calls(bound, post)) == 1
  row = app.id
  db.delete(app)
  db.commit()
  new = _payer(db, "payer", row_id=row, grants=grants)
  new.package_id = "pkg-payer"
  db.commit()
  # A later update can set the same ID without loading the old value.
  db.expire(new)
  new.package_id = "pkg-payer"
  db.commit()
  headers = _as(db, new, "private")
  bound.calls.clear()
  retry = client.post(path, json=body, headers=headers)
  if stage != "rollback":
    assert retry.status_code == 503 and retry.json()["detail"]["code"] == "charge_outcome_unknown"
    assert CHARGE_ID not in retry.text and not bound.calls and not credits_confirmations.waiting(new.install_id)
    retry = client.post(path, json={**body, "idempotency_key": "run-00000002"}, headers=headers)
  assert retry.json()["detail"]["code"] == "confirmation_required"
  assert not _calls(bound, post)


@pytest.mark.parametrize("listing", [False, True])
@pytest.mark.parametrize("cancel", [True, False])
@pytest.mark.parametrize("refunded", [False, True])
def test_retry_question_cannot_hide_a_late_booking(client, auth, db, bound, monkeypatch, listing, cancel, refunded):
  app, body, post = _unresolved_payment(client, auth, db, bound, monkeypatch, listing)
  credits_confirmations.clear()
  path = "/api/identity/credits/charges"
  headers = _as(db, app, "private")
  assert client.post(path, json=body, headers=headers).json()["detail"]["code"] == "confirmation_required"
  [question] = credits_confirmations.waiting(app.install_id)
  assert question["retrying"]
  bound.calls.clear()
  if cancel:
    assert credits_confirmations.answer(app.install_id, question["id"], False) == "answered"
    missing = client.post(path, json=body, headers=headers)
    assert missing.status_code == 503 and missing.json()["detail"]["code"] == "charge_outcome_unknown"
    assert not credits_confirmations.waiting(app.install_id)
  bound.answers[f"v2/charges/by-key/{_booked_key(app)}"] = (
    _booking(status="reversed", reversed_micro=400_000) if refunded else _booking())
  for limit in (499_999, 500_000):
    retry = client.post(path, json={**body, "max_price_micro": limit}, headers=headers)
    if refunded:
      assert retry.status_code == 409 and retry.json()["detail"]["code"] == "charge_reversed"
    else:
      assert retry.status_code == 200 and retry.json()["charge_id"] == CHARGE_ID
    assert not credits_confirmations.waiting(app.install_id)
    assert credits_confirmations.answer(app.install_id, question["id"], True) == "gone"
  assert not _calls(bound, post)


@pytest.mark.parametrize("listing", [False, True])
@pytest.mark.parametrize("checked_before_purge", [False, True])
def test_pre_upgrade_purchase_blocks_new_row_after_package_reinstall(
  client, auth, db, bound, monkeypatch, listing, checked_before_purge,
):
  grants = (GRANT,) if listing else ("ana/prompts",)
  app = _payer(db, "payer", grants=grants)
  monkeypatch.setattr(get_settings(), "credits_listing_binding", listing)
  bound.answers["prices/ana?app_slug=prompts"] = (200, {"prices": [
    {"action": "run", "price_micro": 400_000}]})
  body = CHARGE if listing else NO_LISTING
  path = "/api/identity/credits/charges"
  row = app.id
  old_key = credits_client.app_scoped_key(f"app:{row}", body["idempotency_key"])
  lookup = f"v2/charges/by-key/{old_key}"
  bound.answers[lookup] = _booking()
  app.package_id = "pkg-payer"
  db.commit()
  if checked_before_purge:
    blocked = client.post(path, json=body, headers=_as(db, app, "private"))
    assert blocked.json()["detail"]["code"] == "legacy_payment_unverified"
  for new_id in (row + 1, row + 2):
    db.delete(app)
    db.commit()
    credits_confirmations.clear()
    app = _payer(db, "payer", grants=grants, row_id=new_id)
    app.package_id = "pkg-payer"
    db.commit()
  headers = _as(db, app, "private")
  bound.calls.clear()
  result = client.post(path, json=body, headers=headers)
  assert result.status_code == 409 and result.json()["detail"]["code"] == "legacy_payment_unverified"
  assert CHARGE_ID not in result.text and "amount_micro" not in result.text
  assert not credits_confirmations.waiting(app.install_id)
  # Read once; a booking whose receipt can't be read is never offered to the owner.
  assert len(_calls(bound, lookup)) == 1
  assert all(c["method"] == "GET" for c in bound.calls) and not _calls(bound, "v2/charges")
  bound.answers[lookup] = httpx.ReadTimeout("no response")
  assert client.post(path, json=body, headers=headers).status_code == 503
  assert not credits_confirmations.waiting(app.install_id)
  fresh = client.post(path, json={**body, "idempotency_key": "run-00000002"}, headers=headers)
  assert fresh.json()["detail"]["code"] == "confirmation_required"


@pytest.mark.parametrize("listing", [False, True])
@pytest.mark.parametrize("packaged", [False, True])
def test_changed_limit_cannot_use_dispatch_history_from_before_a_timeout(
  client, auth, db, bound, monkeypatch, listing, packaged,
):
  app = _payer(db, "payer", grants=(GRANT,) if listing else ("ana/prompts",))
  if packaged:
    app.package_id = "pkg-payer"
    db.commit()
  monkeypatch.setattr(get_settings(), "credits_listing_binding", listing)
  bound.answers["prices/ana?app_slug=prompts"] = (200, {"prices": [
    {"action": "run", "price_micro": 400_000}]})
  body = CHARGE if listing else NO_LISTING
  post = "v2/charges" if listing else "charges"
  path = "/api/identity/credits/charges"
  headers = _as(db, app, "private")
  _ask_and_pay(client, auth, app, headers, body)
  bound.answers[post] = httpx.ReadTimeout("no response")
  read = credits_client.charge_reference

  def send_after_read(*args, **kwargs):
    reference = read(*args, **kwargs)
    assert reference is None
    monkeypatch.setattr(credits_client, "charge_reference", read)
    assert client.post(path, json=body, headers=headers).status_code == 503
    return reference

  monkeypatch.setattr(credits_client, "charge_reference", send_after_read)
  changed = {**body, "max_price_micro": 499_999}
  stale = client.post(path, json=changed, headers=headers)
  assert stale.status_code == 503 and stale.json()["detail"]["code"] == "charge_outcome_unknown"
  assert not credits_confirmations.waiting(app.install_id)
  retry = client.post(path, json=changed, headers=headers)
  assert retry.json()["detail"]["code"] == "confirmation_required"
  [question] = credits_confirmations.waiting(app.install_id)
  assert question["retrying"]
  assert credits_confirmations.answer(app.install_id, question["id"], False) == "answered"
  [sent] = _calls(bound, post)
  bound.answers[f"v2/charges/by-key/{sent['json']['idempotency_key']}"] = _booking()
  paid = client.post(path, json=changed, headers=headers)
  assert paid.status_code == 200 and paid.json()["charge_id"] == CHARGE_ID
  assert len(_calls(bound, post)) == 1


def test_legacy_scope_tracks_committed_purges_only(db, bound):
  app = _payer(db, "payer")
  app.package_id = "pkg-payer"
  db.commit()
  row = app.id
  db.delete(app)
  db.flush()
  db.rollback()
  assert not db.query(credits_client.CreditsLegacyScope).count()
  db.delete(app)
  db.commit()
  for number in (row, row + 1):
    app = _payer(db, "payer", row_id=number)
    app.package_id = "pkg-payer"
    db.commit()
    call = CHARGE["idempotency_key"]
    expected = {credits_client.app_scoped_key(f"app:{i}", call) for i in (row, number)}
    keys = credits_client.legacy_keys(db, app, call)
    assert len(keys) == len(expected) and set(keys) == expected
    db.delete(app)
    db.commit()
  other = _payer(db, "other", row_id=row + 2)
  other.package_id = "other-package"
  db.commit()
  assert credits_client.legacy_keys(db, other, call) == (
    credits_client.app_scoped_key(f"app:{other.id}", call),)


@pytest.mark.parametrize("listing", [False, True])
@pytest.mark.parametrize("packaged", [False, True])
@pytest.mark.parametrize("pause", ["journal", "quote"])
def test_first_quote_cannot_outlive_a_removed_confirmation(
  client, auth, db, bound, monkeypatch, listing, packaged, pause,
):
  app = _payer(db, "payer", grants=(GRANT,) if listing else ("ana/prompts",))
  if packaged:
    app.package_id = "pkg-payer"
    db.commit()
  monkeypatch.setattr(get_settings(), "credits_listing_binding", listing)
  bound.answers["prices/ana?app_slug=prompts"] = (200, {"prices": [
    {"action": "run", "price_micro": 400_000}]})
  body = CHARGE if listing else NO_LISTING
  post = "v2/charges" if listing else "charges"
  path = "/api/identity/credits/charges"
  headers = _as(db, app, "private")
  quote = "listing_for_pay" if listing else "prices_for_confirmation"
  operation = "charge_reference" if pause == "journal" else quote
  read = getattr(credits_client, operation)

  def intervene(*args, **kwargs):
    result = read(*args, **kwargs)
    monkeypatch.setattr(credits_client, operation, read)
    # No question before or after this sequence, but the first POST may
    # still settle. Refusing a retry cannot disprove the original charge.
    _ask_and_pay(client, auth, app, headers, body)
    bound.answers[post] = httpx.ReadTimeout("response lost")
    assert client.post(path, json=body, headers=headers).status_code == 503
    bound.answers[post] = (429, {"detail": {"code": "rate_limited"}})
    assert client.post(path, json=body, headers=headers).status_code == 429
    return result

  monkeypatch.setattr(credits_client, operation, intervene)
  stale = client.post(path, json=body, headers=headers)
  assert stale.status_code == 503 and stale.json()["detail"]["code"] == "charge_outcome_unknown"
  assert not credits_confirmations.waiting(app.install_id)
  assert client.post(path, json=body, headers=headers).json()["detail"]["code"] == "confirmation_required"
  [retry] = credits_confirmations.waiting(app.install_id)
  assert retry["retrying"]
  assert credits_confirmations.answer(app.install_id, retry["id"], False) == "answered"
  first, second = _calls(bound, post)
  assert first["json"] == second["json"]
  bound.answers[f"v2/charges/by-key/{first['json']['idempotency_key']}"] = _booking()
  paid = client.post(path, json=body, headers=headers)
  assert paid.status_code == 200 and paid.json()["charge_id"] == CHARGE_ID
  assert len(_calls(bound, post)) == 2


@pytest.mark.parametrize("other_app", [False, True])
def test_unrelated_attempt_does_not_invalidate_quote(
  client, auth, db, bound, monkeypatch, other_app,
):
  app = _payer(db, "payer")
  other = _payer(db, "second") if other_app else app
  headers = _as(db, app, "private")
  other_headers = _as(db, other, "private")
  separate = CHARGE if other_app else {**CHARGE, "idempotency_key": "run-00000002"}
  path = "/api/identity/credits/charges"
  lookup = credits_client.listing_for_pay

  def independent(*args, **kwargs):
    monkeypatch.setattr(credits_client, "listing_for_pay", lookup)
    _ask_and_pay(client, auth, other, other_headers, separate)
    bound.answers["v2/charges"] = httpx.ReadTimeout("response lost")
    assert client.post(path, json=separate, headers=other_headers).status_code == 503
    return lookup(*args, **kwargs)

  monkeypatch.setattr(credits_client, "listing_for_pay", independent)
  first = client.post(path, json=CHARGE, headers=headers)
  assert first.status_code == 409 and first.json()["detail"]["code"] == "confirmation_required"
  [new] = credits_confirmations.waiting(app.install_id)
  assert not new.get("retrying")
  assert credits_confirmations.answer(app.install_id, new["id"], False) == "answered"
  declined = client.post(path, json=CHARGE, headers=headers)
  assert declined.status_code == 403 and declined.json()["detail"]["code"] == "payment_declined"
  assert len(_calls(bound, "v2/charges")) == 1


@pytest.mark.parametrize("listing", [False, True])
@pytest.mark.parametrize("packaged", [False, True])
@pytest.mark.parametrize("refunded", [False, True])
@pytest.mark.parametrize("prompt_first", [False, True])
def test_late_wallet_result_retires_concurrent_quote(
  client, auth, db, bound, monkeypatch, listing, packaged, refunded, prompt_first,
):
  app = _payer(db, "payer", grants=(GRANT,) if listing else ("ana/prompts",))
  if packaged:
    app.package_id = "pkg-payer"
    db.commit()
  monkeypatch.setattr(get_settings(), "credits_listing_binding", listing)
  bound.answers["prices/ana?app_slug=prompts"] = (200, {"prices": [
    {"action": "run", "price_micro": 400_000}]})
  body = CHARGE if listing else NO_LISTING
  post = "v2/charges" if listing else "charges"
  path = "/api/identity/credits/charges"
  headers = _as(db, app, "private")

  def send():
    return client.post(path, json=body, headers=headers)

  _ask_and_pay(client, auth, app, headers, body)
  bound.answers[post] = httpx.ReadTimeout("response lost")
  assert send().status_code == 503
  bound.answers[post] = (429, {"detail": {"code": "rate_limited"}})
  assert send().status_code == 429
  first, second = _calls(bound, post)
  assert first["json"] == second["json"]
  lookup = f"v2/charges/by-key/{first['json']['idempotency_key']}"
  receipt = _booking(status="reversed", reversed_micro=400_000) if refunded else _booking()

  def recover():
    bound.answers[lookup] = receipt
    result = send()
    if refunded:
      assert result.status_code == 409 and result.json()["detail"]["code"] == "charge_reversed"
    else:
      assert result.status_code == 200 and result.json()["charge_id"] == CHARGE_ID

  read = credits_client.booked_charge
  if prompt_first:
    def open_prompt(*args, **kwargs):
      monkeypatch.setattr(credits_client, "booked_charge", read)
      bound.answers.pop(lookup)
      assert send().json()["detail"]["code"] == "confirmation_required"
      [question] = credits_confirmations.waiting(app.install_id)
      assert question["retrying"]
      bound.answers[lookup] = receipt
      return read(*args, **kwargs)

    monkeypatch.setattr(credits_client, "booked_charge", open_prompt)
    recover()
  else:
    def recover_after_miss(*args, **kwargs):
      result = read(*args, **kwargs)
      monkeypatch.setattr(credits_client, "booked_charge", read)
      recover()
      return result

    monkeypatch.setattr(credits_client, "booked_charge", recover_after_miss)
    stale = send()
    assert stale.status_code == 503 and stale.json()["detail"]["code"] == "charge_outcome_unknown"
  assert not credits_confirmations.waiting(app.install_id)
  recover()
  assert len(_calls(bound, post)) == 2


def test_recovery_cannot_retire_a_different_wallet_question(client, auth, db, bound):
  app = _payer(db, "payer")
  response = client.post("/api/identity/credits/charges", json=CHARGE, headers=_as(db, app, "private"))
  assert response.json()["detail"]["code"] == "confirmation_required"
  [question] = credits_confirmations.waiting(app.install_id)
  credits_confirmations.resolved(app.install_id, _booked_key(app), "other-wallet")
  assert credits_confirmations.waiting(app.install_id) == [question]


@pytest.mark.parametrize("listing", [False, True])
@pytest.mark.parametrize("pause", ["entry", "history", "quote", "reserved"])
def test_a_delayed_local_request_cannot_miss_a_package_purchase(
  client, auth, db, bound, monkeypatch, listing, pause,
):
  from app.routes import credits

  app = _payer(db, "payer", grants=(GRANT,) if listing else ("ana/prompts",))
  monkeypatch.setattr(get_settings(), "credits_listing_binding", listing)
  bound.answers["prices/ana?app_slug=prompts"] = (200, {"prices": [
    {"action": "run", "price_micro": 400_000}]})
  body = CHARGE if listing else NO_LISTING
  changed = {**body, "max_price_micro": 499_999}
  post = "v2/charges" if listing else "charges"
  path = "/api/identity/credits/charges"
  headers = _as(db, app, "private")
  package_key = credits_client.app_scoped_key("package:pkg-payer", body["idempotency_key"])
  lookup = f"v2/charges/by-key/{package_key}"
  if pause == "reserved":
    _ask_and_pay(client, auth, app, headers, body)

  module, operation = {
    "entry": (credits, "_pay_or_recover"),
    "history": (credits_client, "legacy_keys"),
    "quote": (credits_client, "listing_for_pay" if listing else "prices_for_confirmation"),
    "reserved": (credits_client, "reserve_charge"),
  }[pause]
  original = getattr(module, operation)

  def adopt(*args, **kwargs):
    monkeypatch.setattr(module, operation, original)
    if pause != "entry":
      result = original(*args, **kwargs)
    app.package_id = "pkg-payer"
    db.commit()
    if pause in ("entry", "history"):
      _ask_and_pay(client, auth, app, headers, changed)
      bound.answers[post] = _booking(replayed=False)
      assert client.post(path, json=changed, headers=headers).status_code == 200
      [sent] = _calls(bound, post)
      assert sent["json"]["idempotency_key"] == package_key
    # In the other two cases the package wallet has an older booking.
    bound.answers[lookup] = _booking()
    return original(*args, **kwargs) if pause == "entry" else result

  monkeypatch.setattr(module, operation, adopt)
  stale = client.post(path, json=body, headers=headers)
  assert stale.status_code == 503 and stale.json()["detail"]["code"] == "charge_outcome_unknown"
  assert not credits_confirmations.waiting(app.install_id)
  # Retrying the delayed request must read the purchase under its package
  # key. Only an exact replay of the confirmed terms may repeat the POST.
  fresh = client.post(path, json=body, headers=headers)
  assert fresh.status_code == 200 and fresh.json()["charge_id"] == CHARGE_ID
  assert fresh.json()["replayed"] is True
  assert len(_calls(bound, post)) == int(pause in ("entry", "history"))
  if pause in ("entry", "history"):
    bound.answers[post] = _booking()
    replay = client.post(path, json=changed, headers=headers)
    assert replay.status_code == 200 and replay.json()["charge_id"] == CHARGE_ID
    assert replay.json()["replayed"] is True
    assert all(call["json"]["idempotency_key"] == package_key for call in _calls(bound, post))


def test_a_delayed_charge_does_not_follow_a_reused_row(client, auth, db, bound, monkeypatch):
  from app.routes import credits

  app = _payer(db, "payer")
  headers = _as(db, app, "private")
  install, row = app.install_id, app.id
  original = credits._pay_or_recover

  def replace(session, old, body):
    db.delete(app)
    db.commit()
    replacement = _payer(db, "payer", row_id=row)
    assert replacement.install_id != install
    bound.calls.clear()
    return original(session, old, body)

  monkeypatch.setattr(credits, "_pay_or_recover", replace)
  stale = client.post("/api/identity/credits/charges", json=CHARGE, headers=headers)
  assert stale.status_code == 503 and stale.json()["detail"]["code"] == "charge_outcome_unknown"
  assert not bound.calls and not credits_confirmations.waiting(install)


@pytest.mark.parametrize("listing", [False, True])
@pytest.mark.parametrize("decision", ["waiting", "cancel", "pay", "other_wallet"])
def test_local_decision_cannot_replace_a_late_package_charge(
  client, auth, db, bound, monkeypatch, listing, decision,
):
  grants = (GRANT,) if listing else ("ana/prompts",)
  monkeypatch.setattr(get_settings(), "credits_listing_binding", listing)
  bound.answers["prices/ana?app_slug=prompts"] = (200, {"prices": [
    {"action": "run", "price_micro": 400_000}]})
  body = CHARGE if listing else NO_LISTING
  post = "v2/charges" if listing else "charges"
  path = "/api/identity/credits/charges"
  first = _payer(db, "payer", grants=grants)
  first.package_id = "pkg-payer"
  db.commit()
  headers = _as(db, first, "private")
  _ask_and_pay(client, auth, first, headers, body)
  bound.answers[post] = httpx.ReadTimeout("no response")
  assert client.post(path, json=body, headers=headers).status_code == 503
  [sent] = _calls(bound, post)
  package = credits_client.app_scoped_key("package:pkg-payer", body["idempotency_key"])
  assert sent["json"]["idempotency_key"] == package

  # The replacement makes a local decision before its package is known.
  if decision == "other_wallet":
    credits_client.pair(SERVICE_URL, "mbc_other_key")
  row = first.id
  db.delete(first)
  db.commit()
  app = _payer(db, "payer", grants=grants, row_id=row)
  headers = _as(db, app, "private")
  assert client.post(path, json=body, headers=headers).json()["detail"]["code"] == "confirmation_required"
  [question] = credits_confirmations.waiting(app.install_id)
  if decision != "waiting":
    assert credits_confirmations.answer(app.install_id, question["id"], decision != "cancel") == "answered"
  app.package_id = "pkg-payer"
  db.commit()
  lookup = f"v2/charges/by-key/{package}"
  if decision == "other_wallet":
    # Returning to the original wallet cannot consume a different
    # wallet's local authorization. Recover once that decision expires.
    credits_client.pair(SERVICE_URL, "mbc_example_key")
    bound.answers[lookup] = _booking()
    stale = client.post(path, json=body, headers=headers)
    assert stale.status_code == 503 and stale.json()["detail"]["code"] == "charge_outcome_unknown"
    credits_client.pair(SERVICE_URL, "mbc_other_key")
    del bound.answers[lookup]
    bound.answers[post] = _booking(charge_id=CY, replayed=False)
    assert client.post(path, json=body, headers=headers).status_code == 503
    credits_client.pair(SERVICE_URL, "mbc_example_key")
    held = credits_confirmations.held(app.install_id, _booked_key(app)).payment
    held.at -= credits_confirmations.CONFIRM_SECONDS + 1
  elif decision == "pay":
    # A concurrent reader recovers the package payment between this
    # request's wallet miss and its attempt to reserve the local key.
    reserve = credits_client.reserve_charge

    def settle_before_reserving(*args, **kwargs):
      bound.answers[lookup] = _booking()
      credits_client.settle_charge(package, pairing)
      return reserve(*args, **kwargs)

    pairing = credits_confirmations.held(app.install_id, _booked_key(app)).payment.pairing
    monkeypatch.setattr(credits_client, "reserve_charge", settle_before_reserving)
    bound.answers[post] = _booking(charge_id=CY, replayed=False)
    stale = client.post(path, json=body, headers=headers)
    assert stale.status_code == 503 and stale.json()["detail"]["code"] == "charge_outcome_unknown"
  elif decision == "cancel":
    pending = client.post(path, json=body, headers=headers)
    assert pending.status_code == 503 and pending.json()["detail"]["code"] == "charge_outcome_unknown"

  bound.answers[lookup] = _booking()
  recovered = client.post(path, json=body, headers=headers)
  assert recovered.status_code == 200 and recovered.json()["charge_id"] == CHARGE_ID
  assert not credits_confirmations.waiting(app.install_id)
  assert _calls(bound, post) == [sent]


@pytest.mark.parametrize("listing", [False, True])
@pytest.mark.parametrize("source", [
  "post", "recovery", "older_booking", "older_refund", "older_conflict", "older_inconsistent",
])
@pytest.mark.parametrize("answer", [True, False], ids=["confirmed", "waiting"])
def test_late_package_result_preserves_the_original_wallet_across_reinstall(
  client, auth, db, bound, monkeypatch, listing, source, answer,
):
  grants = (GRANT,) if listing else ("ana/prompts",)
  monkeypatch.setattr(get_settings(), "credits_listing_binding", listing)
  bound.answers["prices/ana?app_slug=prompts"] = (200, {"prices": [
    {"action": "run", "price_micro": 400_000}]})
  body = CHARGE if listing else NO_LISTING
  post = "v2/charges" if listing else "charges"
  path = "/api/identity/credits/charges"
  first = _payer(db, "payer", grants=grants)
  first.package_id = "pkg-payer"
  db.commit()
  original = _as(db, first, "private")
  package = credits_client.app_scoped_key("package:pkg-payer", body["idempotency_key"])
  lookup = f"v2/charges/by-key/{package}"
  if source in ("post", "recovery"):
    _ask_and_pay(client, auth, first, original, body)
  if source == "recovery":
    bound.answers[post] = httpx.ReadTimeout("no response")
    assert client.post(path, json=body, headers=original).status_code == 503
  bound.answers[post] = _booking(replayed=False)
  if source != "post":
    body = {**body, "max_price_micro": 499_999}
    if source == "older_refund":
      bound.answers[lookup] = _booking(status="partially_reversed", reversed_micro=100_000)
    elif source == "older_inconsistent":
      bound.answers[lookup] = _booking(reversed_micro=100_000)
    else:
      bound.answers[lookup] = _booking()

  def replace_before_reply(method, url, **kwargs):
    nonlocal replacement, headers
    response = bound(method, url, **kwargs)
    if not url.endswith("/api/billing/" + (post if source == "post" else lookup)):
      return response
    monkeypatch.setattr(credits_client.httpx, "request", bound)
    credits_client.pair(SERVICE_URL, "mbc_other_key")
    bound.answers.pop(lookup, None)
    row = first.id
    db.delete(first)
    db.commit()
    replacement = _payer(db, "payer", grants=grants, row_id=row)
    headers = _as(db, replacement, "private")
    assert client.post(path, json=body, headers=headers).json()["detail"]["code"] == "confirmation_required"
    if answer:
      [question] = credits_confirmations.waiting(replacement.install_id)
      assert credits_confirmations.answer(replacement.install_id, question["id"], True) == "answered"
    replacement.package_id = "pkg-payer"
    db.commit()
    if answer:
      # Even an older booking has to protect this interval, before the
      # original wallet's first successful lookup reaches the journal.
      early = client.post(path, json=body, headers=headers)
      assert early.status_code == 503 and early.json()["detail"]["code"] == "charge_outcome_unknown"
    return response

  replacement = headers = None
  monkeypatch.setattr(credits_client.httpx, "request", replace_before_reply)
  request = {**body, "action": "edit"} if source == "older_conflict" else body
  paid = client.post(path, json=request, headers=original)
  expected = {
    "older_conflict": (409, "idempotency_conflict"),
    "older_inconsistent": (503, "charge_outcome_unknown"),
    "older_refund": (409, "charge_reversed"),
  }
  if source in expected:
    assert (paid.status_code, paid.json()["detail"]["code"]) == expected[source]
    assert CHARGE_ID not in paid.text
  else:
    assert paid.json()["charge_id"] == CHARGE_ID
  if not answer:
    [question] = credits_confirmations.waiting(replacement.install_id)
    assert credits_confirmations.answer(replacement.install_id, question["id"], True) == "answered"
  bound.answers[post] = _booking(charge_id=CY, replayed=False)
  blocked = client.post(path, json=body, headers=headers)
  assert blocked.status_code == 503 and blocked.json()["detail"]["code"] == "charge_outcome_unknown"
  credits_confirmations.clear()
  changed = client.post(path, json=body, headers=headers)
  assert changed.status_code == 409 and changed.json()["detail"]["code"] == "pairing_changed"
  credits_client.pair(SERVICE_URL, "mbc_example_key")
  missing = client.post(path, json=body, headers=headers)
  assert missing.status_code == 503 and missing.json()["detail"]["code"] == "charge_outcome_unknown"
  assert not credits_confirmations.waiting(replacement.install_id)
  if source != "older_refund":
    bound.answers[lookup] = _booking()
    assert client.post(path, json=body, headers=headers).json()["charge_id"] == CHARGE_ID
  bound.answers[lookup] = _booking(status="partially_reversed", reversed_micro=100_000)
  refund = client.post(path, json=body, headers=headers)
  assert refund.status_code == 409 and refund.json()["detail"]["code"] == "charge_reversed"
  assert [call["json"]["idempotency_key"] for call in _calls(bound, post)] == (
    [package] if source in ("post", "recovery") else [])


@pytest.mark.parametrize("listing", [False, True])
@pytest.mark.parametrize("source", ["post", "recovery", "refund"])
@pytest.mark.parametrize("waiting", [False, True], ids=["quoting", "waiting"])
def test_same_wallet_settlement_retires_the_reinstalled_packages_retry(
  client, auth, db, bound, monkeypatch, listing, source, waiting,
):
  from concurrent.futures import ThreadPoolExecutor
  from threading import Event

  grants = (GRANT,) if listing else ("ana/prompts",)
  monkeypatch.setattr(get_settings(), "credits_listing_binding", listing)
  bound.answers["prices/ana?app_slug=prompts"] = (200, {"prices": [
    {"action": "run", "price_micro": 400_000}]})
  body = CHARGE if listing else NO_LISTING
  post = "v2/charges" if listing else "charges"
  path = "/api/identity/credits/charges"
  app = _payer(db, "payer", grants=grants)
  app.package_id = "pkg-payer"
  db.commit()
  original = _as(db, app, "private")
  _ask_and_pay(client, auth, app, original, body)
  package = credits_client.app_scoped_key("package:pkg-payer", body["idempotency_key"])
  lookup = f"v2/charges/by-key/{package}"
  if source != "post":
    bound.answers[post] = httpx.ReadTimeout("response lost")
    assert client.post(path, json=body, headers=original).status_code == 503
    credits_confirmations.clear()
  bound.answers[post] = _booking(replayed=False)
  started, resume = Event(), Event()

  def delay_first(method, url, **kwargs):
    if not started.is_set() and url.endswith("/api/billing/" + (post if source == "post" else lookup)):
      started.set()
      assert resume.wait(20)
    return bound(method, url, **kwargs)

  monkeypatch.setattr(credits_client.httpx, "request", delay_first)
  with ThreadPoolExecutor(1) as pool:
    first = pool.submit(client.post, path, json=body, headers=original)

    def settle():
      bound.answers[lookup] = (_booking(status="reversed", reversed_micro=400_000)
                               if source == "refund" else _booking())
      resume.set()
      result = first.result(10)
      if source == "refund":
        assert result.json()["detail"]["code"] == "charge_reversed"
      else:
        assert result.json()["charge_id"] == CHARGE_ID

    try:
      assert started.wait(10)
      row = app.id
      db.delete(app)
      db.commit()
      replacement = _payer(db, "payer", grants=grants, row_id=row)
      replacement.package_id = "pkg-payer"
      db.commit()
      headers = _as(db, replacement, "private")
      if waiting:
        assert client.post(path, json=body, headers=headers).json()["detail"]["code"] == "confirmation_required"
        [pending] = credits_confirmations.waiting(replacement.install_id)
        assert pending["retrying"]
        settle()
        assert credits_confirmations.answer(replacement.install_id, pending["id"], False) == "gone"
      else:
        name = "listing_for_pay" if listing else "prices_for_confirmation"
        quote = getattr(credits_client, name)

        def during_quote(*args, **kwargs):
          result = quote(*args, **kwargs)
          settle()
          return result

        monkeypatch.setattr(credits_client, name, during_quote)
        stale = client.post(path, json=body, headers=headers)
        assert stale.json()["detail"]["code"] == "charge_outcome_unknown"
    finally:
      resume.set()
  assert not credits_confirmations.waiting(replacement.install_id)
  retry = client.post(path, json=body, headers=headers)
  if source == "refund":
    assert retry.json()["detail"]["code"] == "charge_reversed"
  else:
    assert retry.json()["charge_id"] == CHARGE_ID
  assert len(_calls(bound, post)) == 1


@pytest.mark.parametrize("listing", [False, True])
@pytest.mark.parametrize("outcome", ["paid", "refunded"])
def test_local_dispatch_follows_adoption_to_retire_only_the_matching_prompt(
  client, auth, db, bound, monkeypatch, listing, outcome,
):
  grants = (GRANT,) if listing else ("ana/prompts",)
  monkeypatch.setattr(get_settings(), "credits_listing_binding", listing)
  bound.answers["prices/ana?app_slug=prompts"] = (200, {"prices": [
    {"action": "run", "price_micro": 400_000}]})
  body = CHARGE if listing else NO_LISTING
  post = "v2/charges" if listing else "charges"
  path = "/api/identity/credits/charges"
  first = _payer(db, "payer", grants=grants)
  original = _as(db, first, "private")
  sent = _booked_key(first)
  _ask_and_pay(client, auth, first, original, body)
  bound.answers[post] = _booking(replayed=outcome == "refunded")

  def replace_before_reply(method, url, **kwargs):
    nonlocal replacement, headers, stale, unrelated
    response = bound(method, url, **kwargs)
    if not url.endswith("/api/billing/" + post):
      return response
    monkeypatch.setattr(credits_client.httpx, "request", bound)
    first.package_id = "pkg-payer"
    db.commit()
    row = first.id
    db.delete(first)
    db.commit()
    replacement = _payer(db, "payer", grants=grants, row_id=row)
    headers = _as(db, replacement, "private")
    other = {**body, "idempotency_key": "unrelated-call"}
    for request in (body, other):
      assert client.post(path, json=request, headers=headers).json()["detail"]["code"] == "confirmation_required"
    stale, unrelated = credits_confirmations.waiting(replacement.install_id)
    replacement.package_id = "pkg-payer"
    db.commit()
    if outcome == "refunded":
      bound.answers[f"v2/charges/by-key/{sent}"] = _booking(status="reversed", reversed_micro=400_000)
    return response

  replacement = headers = stale = unrelated = None
  monkeypatch.setattr(credits_client.httpx, "request", replace_before_reply)
  result = client.post(path, json=body, headers=original)
  if outcome == "paid":
    assert result.json()["charge_id"] == CHARGE_ID
  else:
    assert result.json()["detail"]["code"] == "charge_reversed"
  assert credits_confirmations.waiting(replacement.install_id) == [unrelated]
  assert credits_confirmations.answer(replacement.install_id, stale["id"], True) == "gone"
  assert credits_confirmations.answer(replacement.install_id, unrelated["id"], False) == "answered"
  blocked = client.post(path, json=body, headers=headers)
  assert blocked.status_code == 503 and CHARGE_ID not in blocked.text
  assert [call["json"]["idempotency_key"] for call in _calls(bound, post)] == [sent]


@pytest.mark.parametrize("listing", [False, True])
@pytest.mark.parametrize("first_local", [False, True])
@pytest.mark.parametrize("entry", ["list", "pay", "cancel", "retry"])
def test_assignment_after_settlement_retires_only_the_obsolete_local_question(
  client, auth, db, bound, monkeypatch, listing, first_local, entry,
):
  grants = (GRANT,) if listing else ("ana/prompts",)
  monkeypatch.setattr(get_settings(), "credits_listing_binding", listing)
  bound.answers["prices/ana?app_slug=prompts"] = (200, {"prices": [
    {"action": "run", "price_micro": 400_000}]})
  body = CHARGE if listing else NO_LISTING
  post = "v2/charges" if listing else "charges"
  path = "/api/identity/credits/charges"
  first = _payer(db, "payer", grants=grants)
  if not first_local:
    first.package_id = "pkg-payer"
    db.commit()
  original = _as(db, first, "private")
  _ask_and_pay(client, auth, first, original, body)
  bound.answers[post] = _booking(replayed=False)
  assert client.post(path, json=body, headers=original).json()["charge_id"] == CHARGE_ID
  if first_local:
    first.package_id = "pkg-payer"
    db.commit()
  row = first.id
  db.delete(first)
  db.commit()
  app = _payer(db, "payer", grants=grants, row_id=row)
  headers = _as(db, app, "private")
  for request in (body, {**body, "idempotency_key": "unrelated-call"}):
    assert client.post(path, json=request, headers=headers).json()["detail"]["code"] == "confirmation_required"
  stale, other = credits_confirmations.waiting(app.install_id)
  assert body["idempotency_key"] not in str(stale)
  app.package_id = "pkg-payer"
  db.commit()
  questions = f"/api/apps/{app.id}/credits-charges"
  [sent] = _calls(bound, post)
  bound.answers["v2/charges/by-key/" + sent["json"]["idempotency_key"]] = _booking()
  if entry == "retry":
    retry = client.post(path, json=body, headers=headers)
    if first_local:
      assert retry.status_code == 503 and CHARGE_ID not in retry.text
    else:
      assert retry.json()["charge_id"] == CHARGE_ID
    assert credits_confirmations.waiting(app.install_id) == [other]
  before = len(bound.calls)
  if entry == "list":
    assert client.get(questions, headers=auth).json()["payments"] == [other]
  reply = client.post(f"{questions}/{stale['id']}", headers=auth, json={"pay": entry != "cancel"})
  assert reply.status_code == 409 and reply.json()["detail"]["code"] == "payment_gone"
  assert client.get(questions, headers=auth).json()["payments"] == [other]
  assert client.post(f"{questions}/{other['id']}", headers=auth, json={"pay": False}).status_code == 200
  assert len(bound.calls) == before and len(_calls(bound, post)) == 1


@pytest.mark.parametrize("listing", [False, True])
@pytest.mark.parametrize("switch", [False, True])
@pytest.mark.parametrize("first_local", [False, True])
@pytest.mark.parametrize("entry", ["list", "pay", "cancel", "retry"])
def test_conflicting_histories_retire_only_the_local_retry(
  client, auth, db, bound, monkeypatch, listing, switch, first_local, entry,
):
  # A known package booking and a later, independently dispatched local
  # purchase must not be joined or charged again when the package arrives.
  monkeypatch.setattr(get_settings(), "credits_listing_binding", listing)
  first = _payer(db, "payer", grants=(GRANT,) if listing else ("ana/prompts",))
  body = CHARGE if listing else NO_LISTING
  path = "/api/identity/credits/charges"
  if first_local:
    bound.answers["prices/ana?app_slug=prompts"] = (200, {"prices": [
      {"action": "run", "price_micro": 400_000}]})
    headers = _as(db, first, "private")
    _ask_and_pay(client, auth, first, headers, body)
    bound.answers["v2/charges" if listing else "charges"] = _booking(replayed=False)
    assert client.post(path, json=body, headers=headers).json()["charge_id"] == CHARGE_ID
    first.package_id = "pkg-payer"
    db.commit()
    bound.calls.clear()
  else:
    first.package_id = "pkg-payer"
    db.commit()
    package = credits_client.app_scoped_key("package:pkg-payer", body["idempotency_key"])
    bound.answers[f"v2/charges/by-key/{package}"] = _booking()
    recovered = client.post(path, json=body, headers=_as(db, first, "private"))
    assert recovered.json()["charge_id"] == CHARGE_ID
  db.delete(first)
  db.commit()
  if switch:
    credits_client.pair(SERVICE_URL, "mbc_other_key")
  app, body, post = _unresolved_payment(client, auth, db, bound, monkeypatch, listing)
  headers = _as(db, app, "private")
  retry = {**body, "max_price_micro": 450_000}
  assert client.post(path, json=retry, headers=headers).json()["detail"]["code"] == "confirmation_required"
  [stale] = credits_confirmations.waiting(app.install_id)
  assert stale["retrying"]
  app.package_id = "pkg-payer"
  db.commit()
  other = {**body, "idempotency_key": "unrelated-call"}
  assert client.post(path, json=other, headers=headers).json()["detail"]["code"] == "confirmation_required"
  [alive] = [q for q in credits_confirmations.waiting(app.install_id) if q != stale]
  questions = f"/api/apps/{app.id}/credits-charges"
  before = len(bound.calls)
  if entry == "retry":
    assert client.post(path, json=retry, headers=headers).status_code == 503
    assert credits_confirmations.waiting(app.install_id) == [alive]
  if entry == "list":
    assert client.get(questions, headers=auth).json() == {"payments": [alive]}
  answer = client.post(f"{questions}/{stale['id']}", headers=auth, json={"pay": entry != "cancel"})
  assert answer.status_code == 409 and answer.json()["detail"]["code"] == "payment_gone"
  assert client.get(questions, headers=auth).json() == {"payments": [alive]}
  assert client.post(f"{questions}/{alive['id']}", headers=auth, json={"pay": False}).status_code == 200
  for _ in range(2):
    blocked = client.post(path, json=retry, headers=headers)
    assert blocked.status_code == 503 and blocked.json()["detail"]["code"] == "charge_outcome_unknown"
    assert CHARGE_ID not in blocked.text
    credits_confirmations.clear()
  assert len(bound.calls) == before and len(_calls(bound, post)) == 1


def test_unreadable_history_is_not_a_local_question_conflict(client, auth, db, bound, tmp_path):
  app = _payer(db, "payer")
  headers = _as(db, app, "private")
  assert client.post("/api/identity/credits/charges", json=CHARGE, headers=headers).status_code == 409
  [waiting] = credits_confirmations.waiting(app.install_id)
  app.package_id = "pkg-payer"
  db.commit()
  journal = credits_client._credentials_path().with_suffix(".payments") / "pending.sqlite3"
  assert journal.resolve().is_relative_to(tmp_path.resolve())
  journal.write_bytes(b"not a database" * 100)
  questions = f"/api/apps/{app.id}/credits-charges"
  for response in (client.get(questions, headers=auth),
                   client.post(f"{questions}/{waiting['id']}", headers=auth, json={"pay": True})):
    assert response.status_code == 503 and response.json()["detail"]["code"] == "charge_outcome_unknown"
  assert credits_confirmations.waiting(app.install_id) == [waiting]
  assert not _calls(bound, "v2/charges")


@pytest.mark.parametrize("listing", [False, True])
@pytest.mark.parametrize("stage", [
  "lookup", "reaccept", "reserve", "retry", "success", "refusal", "targets", "manager",
])
def test_charges_use_current_consent_at_dispatch_and_disclosure(
  client, auth, db, bound, monkeypatch, listing, stage,
):
  app = _payer(db, "payer", grants=(GRANT,) if listing else ("ana/prompts",), credits_manage=True)
  monkeypatch.setattr(get_settings(), "credits_listing_binding", listing)
  bound.answers["prices/ana?app_slug=prompts"] = (200, {"prices": [
    {"action": "run", "price_micro": 400_000}]})
  body = CHARGE if listing else NO_LISTING
  post = "v2/charges" if listing else "charges"
  path = "/api/identity/credits/charges"
  headers = _as(db, app, "private")
  _ask_and_pay(client, auth, app, headers, body)
  if stage == "retry":
    bound.answers[post] = httpx.ReadTimeout("no response")
    assert client.post(path, json=body, headers=headers).status_code == 503
    credits_confirmations.clear()
    _ask_and_pay(client, auth, app, headers, body)
    bound.calls.clear()
  elif stage in ("lookup", "reaccept"):
    app.package_id = "pkg-payer"
    db.commit()

  bound.answers[post] = _booking(replayed=False)
  if stage == "refusal":
    bound.answers[post] = (409, {"detail": {
      "code": "insufficient_credits", "message": "Insufficient credits.", "balance_micro": 9}})
  operation = {
    "reserve": "reserve_charge", "targets": "reserve_charge",
    "success": "_checked_charge", "manager": "_checked_charge", "refusal": "_call",
  }.get(stage, "booked_charge")
  original = getattr(credits_client, operation)

  def change_consent(*args, **kwargs):
    monkeypatch.setattr(credits_client, operation, original)
    try:
      return original(*args, **kwargs)
    finally:
      if stage in ("targets", "manager"):
        data = dict(app.capability_contract["data"])
        data.pop("spend_credits" if stage == "targets" else "credits_manage")
        app.capability_contract = {"data": data}
        db.commit()
      else:
        revoked = client.delete(f"/api/apps/{app.id}/consent", headers=auth)
        assert revoked.status_code == 200 and revoked.json()["status"] == "required"
      if stage == "reaccept":
        db.refresh(app)
        labels = credits_client.creator_review_labels(app_consent.creator_review_targets(app))
        digest = app_consent._review_digest(app_consent.current_rows(app), labels)
        assert app_consent.accept(app, digest, creator_labels=labels)
        db.commit()

  monkeypatch.setattr(credits_client, operation, change_consent)
  reply = client.post(path, json=body, headers=headers)
  assert "balance" not in reply.text
  if stage in ("success", "manager", "refusal"):
    assert reply.status_code == (409 if stage == "refusal" else 200)
    assert len(_calls(bound, post)) == 1
  else:
    assert not _calls(bound, post)
    assert reply.status_code in (403, 503)
    reference = credits_client.charge_reference(_booked_key(app), None)
    if stage == "retry":
      assert reference and not reference.settled and reference.sent == _booked_key(app)
    else:
      assert reference is None


@pytest.mark.parametrize("listing", [False, True])
def test_local_settlement_is_read_only_even_if_the_wallet_denies_the_booking(
  client, auth, db, bound, monkeypatch, listing,
):
  app = _payer(db, "payer", grants=(GRANT,) if listing else ("ana/prompts",))
  monkeypatch.setattr(get_settings(), "credits_listing_binding", listing)
  bound.answers["prices/ana?app_slug=prompts"] = (200, {"prices": [
    {"action": "run", "price_micro": 400_000}]})
  post = "v2/charges" if listing else "charges"
  bound.answers[post] = _booking(replayed=False)
  body = CHARGE if listing else NO_LISTING
  headers = _as(db, app, "private")
  path = "/api/identity/credits/charges"
  _ask_and_pay(client, auth, app, headers, body)
  assert client.post(path, json=body, headers=headers).status_code == 200
  for restart in (False, True):
    if restart:
      credits_confirmations.clear()
    missing = client.post(path, json=body, headers=headers)
    assert missing.status_code == 503 and missing.json()["detail"]["code"] == "charge_outcome_unknown"
    assert not credits_confirmations.waiting(app.install_id)
  bound.answers[f"v2/charges/by-key/{_booked_key(app)}"] = _booking()
  assert client.post(path, json=body, headers=headers).json()["replayed"] is True
  assert len(_calls(bound, post)) == 1


@pytest.mark.parametrize("change", ["revoke", "replace", "renew"])
def test_review_pins_installation_and_previous_consent(client, auth, db, bound, monkeypatch, change):
  app = _payer(db, "payer", grants=(), credits_manage=True)
  prior = app.accepted_consent
  app.capability_contract = {"data": {"spend_credits": [GRANT], "credits_manage": True}}
  db.commit()
  path = f"/api/apps/{app.id}/consent"
  shown = client.get(path, headers=auth).json()
  assert [r["id"] for r in shown["rows"]] == ["spend_credits"]

  lookup = credits_client.creator_review_labels

  def change_during_lookup(targets):
    labels = lookup(targets)
    if change == "replace":
      app.install_id = "a" * 32
    elif change == "revoke":
      app_consent.revoke(app)
    else:
      app.accepted_consent = {**prior, "id": "new-acceptance"}
    db.commit()
    return labels

  with monkeypatch.context() as patch:
    patch.setattr(credits_client, "creator_review_labels", change_during_lookup)
    stale = client.post(path, headers=auth, json={"digest": shown["digest"]})
  assert stale.status_code == 409 and stale.json()["detail"]["code"] == "consent_changed"
  fresh = client.get(path, headers=auth).json()
  if change == "revoke":
    assert {r["id"] for r in fresh["rows"]} == {"spend_credits", "credits_manage"}
  assert fresh["digest"] != shown["digest"]
  assert client.post(path, headers=auth, json={"digest": fresh["digest"]}).status_code == 200


@pytest.mark.parametrize("listing", [False, True])
@pytest.mark.parametrize("stage", ["waiting", "confirmed", "settled"])
def test_renewed_consent_keeps_history_not_permission_to_pay(
  client, auth, db, bound, monkeypatch, listing, stage,
):
  app = _payer(db, "payer", grants=(GRANT,) if listing else ("ana/prompts",))
  monkeypatch.setattr(get_settings(), "credits_listing_binding", listing)
  bound.answers["prices/ana?app_slug=prompts"] = (200, {"prices": [
    {"action": "run", "price_micro": 400_000}]})
  post = "v2/charges" if listing else "charges"
  bound.answers[post] = _booking(replayed=False)
  body = CHARGE if listing else NO_LISTING
  path = "/api/identity/credits/charges"
  consent = f"/api/apps/{app.id}/consent"
  questions = f"/api/apps/{app.id}/credits-charges"
  headers = _as(db, app, "private")
  assert client.post(path, headers=headers, json=body).status_code == 409
  [old] = client.get(questions, headers=auth).json()["payments"]
  answer = f"{questions}/{old['id']}"
  if stage != "waiting":
    assert client.post(answer, headers=auth, json={"pay": True}).status_code == 200
  if stage == "settled":
    assert client.post(path, headers=headers, json=body).status_code == 200
    bound.answers[f"v2/charges/by-key/{_booked_key(app)}"] = _booking()
  assert client.delete(consent, headers=auth).status_code == 200
  assert client.get(questions, headers=auth).json()["payments"] == []
  assert client.post(answer, headers=auth, json={"pay": True}).json()["detail"]["code"] == "payment_gone"
  digest = client.get(consent, headers=auth).json()["digest"]
  assert client.post(consent, headers=auth, json={"digest": digest}).status_code == 200
  db.refresh(app)
  headers = _as(db, app, "private")
  retry = client.post(path, headers=headers, json=body)
  if stage == "settled":
    assert retry.status_code == 200 and retry.json()["replayed"]
    assert client.get(questions, headers=auth).json()["payments"] == []
  else:
    assert not _calls(bound, post)
    assert retry.status_code == 409 and retry.json()["detail"]["code"] == "confirmation_required"
    [new] = client.get(questions, headers=auth).json()["payments"]
    assert old["id"] != new["id"]
    assert client.post(answer, headers=auth, json={"pay": True}).json()["detail"]["code"] == "payment_gone"
    assert client.post(f"{questions}/{new['id']}", headers=auth, json={"pay": True}).status_code == 200
    assert client.post(path, headers=headers, json=body).status_code == 200
  assert len(_calls(bound, post)) == 1


@pytest.mark.parametrize("refusal", [True, False])
def test_public_prices_protect_wallet_figures(client, auth, db, bound, monkeypatch, refusal):
  payer = _payer(db, "payer")
  manager = _payer(db, "manager", credits_manage=True)
  path = "/api/identity/credits/prices/ana"
  private = {"available_micro": 123, "spend_cap_micro": 456}
  price = {"action": "run", "price_micro": 5, "listing_id": LISTING}
  if refusal:
    bound.answers["prices/ana"] = (409, {"detail": {
      "code": "price_changed", "message": "changed", "price_micro": 5, **private}})
  else:
    bound.answers["prices/ana"] = (200, {"prices": [{**price, **private}], **private})
  for app in (payer, manager, None):
    result = client.get(path, headers=_as(db, app, "private") if app else auth)
    assert result.status_code == (409 if refusal else 200)
    data = result.json()["detail"] if refusal else result.json()
    assert (data["price_micro"] if refusal else data["prices"][0]["price_micro"]) == 5
    if app is payer:
      assert all(key not in result.text for key in private)
      if not refusal:
        assert data["prices"] == [price]
    else:
      assert data["available_micro"] == 123

  original = credits_client.prices

  def lose_management(*args):
    try:
      return original(*args)
    finally:
      manager.capability_contract = {"data": {"spend_credits": [GRANT]}}
      db.commit()

  monkeypatch.setattr(credits_client, "prices", lose_management)
  result = client.get(path, headers=_as(db, manager, "private"))
  assert result.status_code == (409 if refusal else 200)
  assert all(key not in result.text for key in private)


# --- Reconnecting the same wallet, and a wallet without booking lookup -----------


REVOKED = {"detail": {"code": "invalid_api_key", "message": "Invalid API key."}}


def _checkout(db, bound, monkeypatch, kind):
  """A local app paying a listing, or a packaged app paying a handle."""
  listing = kind == "local listing"
  app = _payer(db, "payer", grants=(GRANT,) if listing else ("ana/prompts",))
  if not listing:
    app.package_id = "pkg-payer"
    db.commit()
  monkeypatch.setattr(get_settings(), "credits_listing_binding", listing)
  bound.answers["prices/ana?app_slug=prompts"] = (200, {"prices": [
    {"action": "run", "price_micro": 400_000}]})
  return app, CHARGE if listing else NO_LISTING, "v2/charges" if listing else "charges"


def _sent(client, auth, db, bound, app, body, post, *, settled):
  """The owner pays and the charge leaves; its answer never reaches the app."""
  headers = _as(db, app, "private")
  _ask_and_pay(client, auth, app, headers, body)
  bound.answers[post] = (200, {"charge_id": CHARGE_ID, "listing_id": LISTING, "amount_micro": 400_000,
                               "replayed": False}) if settled else httpx.ReadTimeout("no answer")
  first = client.post("/api/identity/credits/charges", json=body, headers=headers)
  assert first.status_code == (200 if settled else 503), first.text
  [sent] = _calls(bound, post)
  return sent["json"]["idempotency_key"]


@pytest.mark.parametrize("kind", ["local listing", "packaged handle"])
@pytest.mark.parametrize("settled", [False, True])
@pytest.mark.parametrize("restart", [False, True])
def test_a_replacement_key_on_the_same_wallet_recovers_the_recorded_payment(
  client, auth, db, bound, monkeypatch, kind, settled, restart,
):
  app, body, post = _checkout(db, bound, monkeypatch, kind)
  key = _sent(client, auth, db, bound, app, body, post, settled=settled)
  if restart:
    credits_confirmations.clear()
  # The old key is revoked and the owner reconnects the same wallet.
  bound.refused_keys["mbc_example_key"] = REVOKED
  credits_client.pair(SERVICE_URL, "mbc_replacement_key")
  bound.answers[f"v2/charges/by-key/{key}"] = _booking()
  for _ in range(2):  # Recovered once, and still on a later retry.
    bound.calls.clear()
    retry = client.post("/api/identity/credits/charges", json=body, headers=_as(db, app, "private"))
    assert retry.status_code == 200, retry.text
    assert retry.json()["charge_id"] == CHARGE_ID and retry.json()["replayed"] is True
    assert _only_read_back(bound, key, "mbc_replacement_key")
    assert not credits_confirmations.waiting(app.install_id)
  # The recorded payment is settled on that wallet; the same key never pays again.
  reference = credits_client.charge_reference(
    credits_client.app_scoped_key(f"install:{app.install_id}", body["idempotency_key"]),
    key if app.package_id else None)
  assert reference.sent == key and reference.settled


@pytest.mark.parametrize("kind", ["local listing", "packaged handle"])
@pytest.mark.parametrize("settled", [False, True])
@pytest.mark.parametrize("restart", [False, True])
def test_a_replacement_key_never_resends_a_payment_its_wallet_does_not_hold(
  client, auth, db, bound, monkeypatch, kind, settled, restart,
):
  app, body, post = _checkout(db, bound, monkeypatch, kind)
  key = _sent(client, auth, db, bound, app, body, post, settled=settled)
  if restart:
    credits_confirmations.clear()
  # Another wallet of this service: the booking isn't there.
  credits_client.pair(SERVICE_URL, "mbc_other_wallet_key")
  for _ in range(2):
    bound.calls.clear()
    retry = client.post("/api/identity/credits/charges", json=body, headers=_as(db, app, "private"))
    assert retry.status_code == 409 and retry.json()["detail"]["code"] == "pairing_changed"
    assert _only_read_back(bound, key, "mbc_other_wallet_key")
    assert not credits_confirmations.waiting(app.install_id)


@pytest.mark.parametrize("kind", ["local listing", "packaged handle"])
def test_another_service_is_never_asked_for_a_recorded_payment(
  client, auth, db, bound, monkeypatch, kind,
):
  app, body, post = _checkout(db, bound, monkeypatch, kind)
  key = _sent(client, auth, db, bound, app, body, post, settled=False)
  credits_confirmations.clear()
  credits_client.pair("https://credits.example", "mbc_other_key")
  bound.answers[f"v2/charges/by-key/{key}"] = _booking()
  bound.calls.clear()
  retry = client.post("/api/identity/credits/charges", json=body, headers=_as(db, app, "private"))
  assert retry.status_code == 409 and retry.json()["detail"]["code"] == "pairing_changed"
  assert not bound.calls


@pytest.mark.parametrize("kind", ["local listing", "packaged handle"])
def test_an_unused_pay_stays_with_the_connection_it_was_shown_under(
  client, auth, db, bound, monkeypatch, kind,
):
  app, body, post = _checkout(db, bound, monkeypatch, kind)
  _ask_and_pay(client, auth, app, _as(db, app, "private"), body)
  credits_client.pair(SERVICE_URL, "mbc_replacement_key")
  retry = client.post("/api/identity/credits/charges", json=body, headers=_as(db, app, "private"))
  assert retry.status_code == 409 and retry.json()["detail"]["code"] == "pairing_changed"
  assert not _calls(bound, post)


@pytest.mark.parametrize("kind", ["local listing", "packaged handle"])
@pytest.mark.parametrize("pending", [False, True])
def test_a_revoked_key_asks_to_reconnect_and_keeps_the_payment_pending(
  client, auth, db, bound, monkeypatch, kind, pending,
):
  app, body, post = _checkout(db, bound, monkeypatch, kind)
  key = _sent(client, auth, db, bound, app, body, post, settled=False) if pending else None
  credits_confirmations.clear()
  bound.refused_keys["mbc_example_key"] = REVOKED
  bound.calls.clear()
  refused = client.post("/api/identity/credits/charges", json=body, headers=_as(db, app, "private"))
  assert refused.status_code == 409 and refused.json()["detail"]["code"] == "invalid_api_key"
  assert not _calls(bound, post) and not credits_confirmations.waiting(app.install_id)
  if pending:
    # Reconnecting recovers the same payment under the same key.
    credits_client.pair(SERVICE_URL, "mbc_replacement_key")
    bound.answers[f"v2/charges/by-key/{key}"] = _booking()
    retry = client.post("/api/identity/credits/charges", json=body, headers=_as(db, app, "private"))
    assert retry.status_code == 200 and retry.json()["charge_id"] == CHARGE_ID


def _without_booking_lookup(monkeypatch, service):
  """A credits service released before ``v2/charges/by-key`` existed."""
  def older(method, url, **kwargs):
    if "/api/billing/v2/" in url:
      service.calls.append({"method": method, "url": url, "json": kwargs.get("json"),
                            "headers": kwargs.get("headers")})
      return httpx.Response(404, json={"detail": "Not Found"}, request=httpx.Request(method, url))
    return service(method, url, **kwargs)
  monkeypatch.setattr(credits_client.httpx, "request", older)


@pytest.mark.parametrize("listing, packaged", [(False, False), (False, True), (True, False), (True, True)])
def test_a_wallet_without_booking_lookup_refuses_a_key_it_cannot_check(
  client, auth, db, bound, monkeypatch, listing, packaged,
):
  # Without booking lookup no receipt can be read back, not even a package's
  # replayed handle charge: every checkout refuses before any question or charge.
  app = _payer(db, "payer", grants=(GRANT,) if listing else ("ana/prompts",))
  if packaged:
    app.package_id = "pkg-payer"
    db.commit()
  monkeypatch.setattr(get_settings(), "credits_listing_binding", listing)
  bound.answers["prices/ana?app_slug=prompts"] = (200, {"prices": [
    {"action": "run", "price_micro": 400_000}]})
  _without_booking_lookup(monkeypatch, bound)
  bound.calls.clear()
  refused = client.post("/api/identity/credits/charges", json=CHARGE if listing else NO_LISTING,
                        headers=_as(db, app, "private"))
  assert refused.status_code == 409, refused.text
  assert refused.json()["detail"]["code"] == "credits_service_outdated"
  assert not credits_confirmations.waiting(app.install_id)
  assert not _calls(bound, "charges") and not _calls(bound, "v2/charges")


# --- An earlier payment the owner may claim ------------------------------------


PAID_AT = "2026-12-01T10:00:00+00:00"


def _earlier(service, app, **booking):
  """A standing pre-upgrade booking for this exact call, with its receipt."""
  old = credits_client.app_scoped_key(f"app:{app.id}", CHARGE["idempotency_key"])
  service.answers[f"v2/charges/by-key/{old}"] = _booking(**booking)
  service.answers[f"charges/{CHARGE_ID}"] = (200, {"charge_id": CHARGE_ID, "created_at": PAID_AT})
  service.answers["balance"] = (200, {"balance_micro": 9, "currency": "gbp"})
  service.answers["prices/ana?app_slug=prompts"] = (200, {"prices": [
    {"action": "run", "price_micro": 400_000}]})
  return old


def _offered(client, auth, app, headers, body):
  held = client.post("/api/identity/credits/charges", json=body, headers=headers)
  assert held.status_code == 409 and held.json()["detail"]["code"] == "confirmation_required", held.text
  [question] = client.get(f"/api/apps/{app.id}/credits-charges", headers=auth).json()["payments"]
  return question


def _charge_until_settled(client, headers, body):
  # A claimed earlier payment answers the next retry (or the one after) with its receipt.
  for _ in range(3):
    result = client.post("/api/identity/credits/charges", json=body, headers=headers)
    if result.status_code == 200:
      return result
  return result


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("listing", [True, False])
def test_the_owner_can_use_an_earlier_payment_without_paying_again(
  client, auth, db, bound, monkeypatch, listing, restart,
):
  app = _payer(db, "payer", grants=(GRANT,) if listing else ("ana/prompts",))
  monkeypatch.setattr(get_settings(), "credits_listing_binding", listing)
  _earlier(bound, app)
  headers, body = _as(db, app, "private"), CHARGE if listing else NO_LISTING
  question = _offered(client, auth, app, headers, body)
  assert question["earlier_payment"] == {"charge_id": CHARGE_ID, "paid_at": PAID_AT}
  assert question["price_micro"] == 400_000 and question["seller"] == "ana"
  used = client.post(f"/api/apps/{app.id}/credits-charges/{question['id']}", json={"pay": True}, headers=auth)
  assert used.status_code == 200 and used.json()["state"] == "confirmed"
  if restart:
    credits_confirmations.clear()
  result = _charge_until_settled(client, headers, body)
  assert result.status_code == 200, result.text
  assert result.json()["charge_id"] == CHARGE_ID
  # Read back again, never charged: no charge was ever sent.
  again = client.post("/api/identity/credits/charges", json=body, headers=headers)
  assert again.status_code == 200 and again.json()["charge_id"] == CHARGE_ID
  assert not _calls(bound, "charges") and not _calls(bound, "v2/charges")
  assert client.get(f"/api/apps/{app.id}/credits-charges", headers=auth).json()["payments"] == []


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("listing", [True, False])
def test_not_this_apps_lets_the_owner_pay_normally(
  client, auth, db, bound, monkeypatch, listing, restart,
):
  app = _payer(db, "payer", grants=(GRANT,) if listing else ("ana/prompts",))
  monkeypatch.setattr(get_settings(), "credits_listing_binding", listing)
  _earlier(bound, app)
  headers, body = _as(db, app, "private"), CHARGE if listing else NO_LISTING
  question = _offered(client, auth, app, headers, body)
  no = client.post(f"/api/apps/{app.id}/credits-charges/{question['id']}", json={"pay": False}, headers=auth)
  assert no.status_code == 200 and no.json()["state"] == "declined"
  if restart:
    credits_confirmations.clear()
  # The decline is durable: the next attempt is an ordinary Pay question.
  fresh = _offered(client, auth, app, headers, body)
  assert fresh["id"] != question["id"] and "earlier_payment" not in fresh
  assert fresh["price_micro"] == 400_000
  assert not _calls(bound, "charges") and not _calls(bound, "v2/charges")


@pytest.mark.parametrize("booking", [
  {"action": "other"},
  {"status": "reversed", "reversed_micro": 400_000},
  {"status": "partially_reversed", "reversed_micro": 1},
])
def test_an_earlier_payment_for_another_call_or_refunded_is_never_offered(
  client, auth, db, bound, booking,
):
  app = _payer(db, "payer")
  _earlier(bound, app, **booking)
  result = client.post("/api/identity/credits/charges", json=CHARGE, headers=_as(db, app, "private"))
  assert result.status_code == 409 and result.json()["detail"]["code"] == "legacy_payment_unverified"
  assert client.get(f"/api/apps/{app.id}/credits-charges", headers=auth).json()["payments"] == []
  assert not _calls(bound, "charges") and not _calls(bound, "v2/charges")


def test_an_earlier_payment_with_an_unreadable_receipt_is_never_offered(client, auth, db, bound):
  app = _payer(db, "payer")
  _earlier(bound, app)
  bound.answers[f"charges/{CHARGE_ID}"] = httpx.ReadTimeout("no answer")
  result = client.post("/api/identity/credits/charges", json=CHARGE, headers=_as(db, app, "private"))
  assert result.status_code == 409 and result.json()["detail"]["code"] == "legacy_payment_unverified"
  assert client.get(f"/api/apps/{app.id}/credits-charges", headers=auth).json()["payments"] == []


def test_the_app_cannot_answer_for_the_owner_about_an_earlier_payment(client, auth, db, bound):
  app = _payer(db, "payer")
  _earlier(bound, app)
  headers = _as(db, app, "private")
  question = _offered(client, auth, app, headers, CHARGE)
  for pay in (True, False):
    refused = client.post(f"/api/apps/{app.id}/credits-charges/{question['id']}",
                          json={"pay": pay}, headers=headers)
    assert refused.status_code in (401, 403), refused.text
  [still] = client.get(f"/api/apps/{app.id}/credits-charges", headers=auth).json()["payments"]
  assert still["id"] == question["id"]
  held = client.post("/api/identity/credits/charges", json=CHARGE, headers=headers)
  assert held.status_code == 409 and held.json()["detail"]["code"] == "confirmation_required"
  assert not _calls(bound, "charges") and not _calls(bound, "v2/charges")


@pytest.mark.parametrize("pay", [True, False])
def test_an_earlier_payment_answer_holds_only_on_the_connection_that_showed_it(
  client, auth, db, bound, pay,
):
  app = _payer(db, "payer")
  _earlier(bound, app)
  headers = _as(db, app, "private")
  question = _offered(client, auth, app, headers, CHARGE)
  credits_client.pair(SERVICE_URL + "/", "mbc_replacement_key")
  answered = client.post(f"/api/apps/{app.id}/credits-charges/{question['id']}",
                         json={"pay": pay}, headers=auth)
  assert answered.status_code >= 400, answered.text
  # Nothing was recorded: the old booking still blocks or asks again.
  assert not _calls(bound, "charges") and not _calls(bound, "v2/charges")
  # Back on the original connection, the same earlier payment is asked again:
  # neither a use nor a decline was recorded.
  credits_client.pair(SERVICE_URL + "/", "mbc_example_key")
  credits_confirmations.clear()
  again = _offered(client, auth, app, headers, CHARGE)
  assert again["earlier_payment"]["charge_id"] == CHARGE_ID


OTHER_CHARGE_ID = "87654321-4321-4765-8a9b-cba987654321"


def _another_wallet_with_its_own_earlier_payment(service, app, key="mbc_other_wallet_key"):
  """Reconnect the same service with another key whose account holds a
  different standing booking under the same old row-number key."""
  credits_client.pair(SERVICE_URL + "/", key)
  old = credits_client.app_scoped_key(f"app:{app.id}", CHARGE["idempotency_key"])
  service.answers[f"v2/charges/by-key/{old}"] = _booking(charge_id=OTHER_CHARGE_ID)
  service.answers[f"charges/{OTHER_CHARGE_ID}"] = (200, {"charge_id": OTHER_CHARGE_ID, "created_at": PAID_AT})


def test_disowning_one_earlier_payment_never_hides_another_wallets(client, auth, db, bound):
  app = _payer(db, "payer")
  _earlier(bound, app)
  headers = _as(db, app, "private")
  question = _offered(client, auth, app, headers, CHARGE)
  no = client.post(f"/api/apps/{app.id}/credits-charges/{question['id']}", json={"pay": False}, headers=auth)
  assert no.status_code == 200
  _another_wallet_with_its_own_earlier_payment(bound, app)
  credits_confirmations.clear()
  # Wallet B's payment is its own question, never cleared for an ordinary Pay.
  again = _offered(client, auth, app, headers, CHARGE)
  assert again["earlier_payment"]["charge_id"] == OTHER_CHARGE_ID
  assert not _calls(bound, "charges") and not _calls(bound, "v2/charges")


@pytest.mark.parametrize("listing", [True, False])
def test_a_used_earlier_payment_is_never_swapped_for_another(
  client, auth, db, bound, monkeypatch, listing,
):
  app = _payer(db, "payer", grants=(GRANT,) if listing else ("ana/prompts",))
  monkeypatch.setattr(get_settings(), "credits_listing_binding", listing)
  _earlier(bound, app)
  headers, body = _as(db, app, "private"), CHARGE if listing else NO_LISTING
  question = _offered(client, auth, app, headers, body)
  used = client.post(f"/api/apps/{app.id}/credits-charges/{question['id']}", json={"pay": True}, headers=auth)
  assert used.status_code == 200
  assert _charge_until_settled(client, headers, body).json()["charge_id"] == CHARGE_ID
  _another_wallet_with_its_own_earlier_payment(bound, app)
  credits_confirmations.clear()
  swapped = client.post("/api/identity/credits/charges", json=body, headers=headers)
  assert swapped.status_code == 409, swapped.text
  assert swapped.json()["detail"]["code"] == "pairing_changed"
  assert OTHER_CHARGE_ID not in swapped.text
  assert not _calls(bound, "charges") and not _calls(bound, "v2/charges")


def test_a_used_earlier_payment_survives_a_replacement_key_on_the_same_wallet(client, auth, db, bound):
  app = _payer(db, "payer")
  _earlier(bound, app)
  headers = _as(db, app, "private")
  question = _offered(client, auth, app, headers, CHARGE)
  assert client.post(f"/api/apps/{app.id}/credits-charges/{question['id']}",
                     json={"pay": True}, headers=auth).status_code == 200
  assert _charge_until_settled(client, headers, CHARGE).json()["charge_id"] == CHARGE_ID
  # Same wallet, new key: the same booking is still under the old key.
  credits_client.pair(SERVICE_URL + "/", "mbc_replacement_key")
  credits_confirmations.clear()
  again = client.post("/api/identity/credits/charges", json=CHARGE, headers=headers)
  assert again.status_code == 200 and again.json()["charge_id"] == CHARGE_ID
  assert not _calls(bound, "charges") and not _calls(bound, "v2/charges")


def _claim_earlier(client, auth, db, bound, app, body):
  _earlier(bound, app)
  headers = _as(db, app, "private")
  question = _offered(client, auth, app, headers, body)
  assert client.post(f"/api/apps/{app.id}/credits-charges/{question['id']}",
                     json={"pay": True}, headers=auth).status_code == 200
  assert _charge_until_settled(client, headers, body).json()["charge_id"] == CHARGE_ID
  return headers


@pytest.mark.parametrize("other", [
  {"status": "reversed", "reversed_micro": 400_000},
  {"action": "other"},
])
@pytest.mark.parametrize("listing", [True, False])
def test_another_charges_refund_or_conflict_is_never_reported_as_the_claimed_payment(
  client, auth, db, bound, monkeypatch, listing, other,
):
  app = _payer(db, "payer", grants=(GRANT,) if listing else ("ana/prompts",))
  monkeypatch.setattr(get_settings(), "credits_listing_binding", listing)
  body = CHARGE if listing else NO_LISTING
  headers = _claim_earlier(client, auth, db, bound, app, body)
  credits_client.pair(SERVICE_URL + "/", "mbc_other_wallet_key")
  old = credits_client.app_scoped_key(f"app:{app.id}", CHARGE["idempotency_key"])
  bound.answers[f"v2/charges/by-key/{old}"] = _booking(charge_id=OTHER_CHARGE_ID, **other)
  credits_confirmations.clear()
  result = client.post("/api/identity/credits/charges", json=body, headers=headers)
  assert result.status_code == 409 and result.json()["detail"]["code"] == "pairing_changed", result.text
  assert not _calls(bound, "charges") and not _calls(bound, "v2/charges")


def test_a_refund_of_the_claimed_payment_itself_is_reported(client, auth, db, bound):
  app = _payer(db, "payer")
  headers = _claim_earlier(client, auth, db, bound, app, CHARGE)
  old = credits_client.app_scoped_key(f"app:{app.id}", CHARGE["idempotency_key"])
  bound.answers[f"v2/charges/by-key/{old}"] = _booking(status="reversed", reversed_micro=400_000)
  credits_confirmations.clear()
  result = client.post("/api/identity/credits/charges", json=CHARGE, headers=headers)
  assert result.status_code == 409 and result.json()["detail"]["code"] == "charge_reversed", result.text


@pytest.mark.parametrize("use", [True, False])
def test_a_handle_retry_after_the_listing_switch_can_still_claim_an_earlier_payment(
  client, auth, db, bound, use,
):
  # Listing mode is on (bound); the local app retries its pre-upgrade handle call.
  app = _payer(db, "payer")
  _earlier(bound, app)
  headers = _as(db, app, "private")
  question = _offered(client, auth, app, headers, NO_LISTING)
  assert question["earlier_payment"]["charge_id"] == CHARGE_ID
  answered = client.post(f"/api/apps/{app.id}/credits-charges/{question['id']}",
                         json={"pay": use}, headers=auth)
  assert answered.status_code == 200
  result = _charge_until_settled(client, headers, NO_LISTING)
  if use:
    assert result.status_code == 200 and result.json()["charge_id"] == CHARGE_ID
  else:
    # Disowned: still never a fresh handle Pay in listing mode.
    assert result.status_code == 409 and result.json()["detail"]["code"] == "listing_required"
    assert client.get(f"/api/apps/{app.id}/credits-charges", headers=auth).json()["payments"] == []
  assert not _calls(bound, "charges") and not _calls(bound, "v2/charges")
