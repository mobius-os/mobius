"""First-open consent: what an app asks for, and the owner's one-time answer."""

import logging
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app import (
  activity, app_connections, app_consent, credits_client, credits_confirmations, models,
  owner_grants, settled,
)
from app.app_skills import deactivate_app_skills, restore_app_skills
from app.app_jobs import launch_app_job, stop_jobs_with_revoked_credentials
from app.broadcast import get_system_broadcast
from app.database import get_db
from app.deps import (
  Principal, get_current_owner, get_current_owner_for_owner_input,
  get_owner_principal, get_principal, is_installation_owner_control,
  reject_cross_site, require_installation_owner_control,
)

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/apps", tags=["app-consent"])


class ConsentAccept(BaseModel):
  digest: str


def _live_app(db: Session, app_id: int) -> models.App:
  app = (
    db.query(models.App)
    .filter(models.App.id == app_id, models.App.deleted_at.is_(None))
    .first()
  )
  if app is None:
    raise HTTPException(status_code=404, detail="App not found.")
  return app


def _locked_app(db: Session, app_id: int) -> models.App:
  """The live app inside the one write transaction its acceptance changes in."""
  app = app_consent.locked_app(db, app_id)
  if app is None:
    raise HTTPException(status_code=404, detail="App not found.")
  return app


def _start_first_run(app: models.App) -> None:
  """Run the job an install could not start while the app was dormant."""
  background = (app.capability_contract or {}).get("background") or {}
  if not (background.get("initialize_on_install") and background.get("job") and app.source_dir):
    return
  source_dir = Path(app.source_dir)
  try:
    launch_app_job(app.id, source_dir / background["job"], source_dir)
  except Exception:
    log.exception("consent: first run failed to start for app %s", app.id)


@router.get("/{app_id}/consent")
def read_consent(
  app_id: int,
  _owner: models.Owner = Depends(get_current_owner),
  db: Session = Depends(get_db),
):
  """The popup's content, or why none is needed."""
  app = _live_app(db, app_id)
  state = app_consent.status(app)
  if state != "required":
    return {"status": state, "app_id": app.id}
  targets = app_consent.creator_review_targets(app)
  try:
    labels, issue = credits_client.creator_review_labels(targets), None
  except credits_client.CreditsUnavailable as error:
    # Still a review, never an error: an app with no answer would otherwise be
    # opened as if nothing were pending. Allow stays unavailable until the
    # creators can be checked.
    labels, issue = {}, {"code": error.code, "message": error.message}
  return {"status": state,
          **app_consent.build_request(db, app, creator_labels=labels, creator_issue=issue)}


@router.post("/{app_id}/consent", dependencies=[Depends(reject_cross_site)])
async def accept_consent(
  app_id: int,
  body: ConsentAccept,
  owner: models.Owner = Depends(get_current_owner_for_owner_input),
  principal: Principal = Depends(get_principal),
  db: Session = Depends(get_db),
):
  """Accept everything the app asks for. Only a human owner can answer.

  Agent runs, delegated helpers, shared-browser guests and apps are refused by
  the owner-input dependency, so an agent can declare access but never approve.
  """
  require_installation_owner_control(principal)
  # Creator labels are read from the credits service before the write lock;
  # ``accept_review`` refuses them unless they cover exactly the creators asked now.
  shown = _live_app(db, app_id)
  targets = app_consent.creator_review_targets(shown) if app_consent.gated(shown) else []
  try:
    labels = await settled.run_settled(credits_client.creator_review_labels, targets)
  except credits_client.CreditsUnavailable as error:
    raise credits_client.as_http(error) from error

  def record() -> tuple[models.App, bool]:
    app = _locked_app(db, app_id)
    if not app_consent.gated(app):
      raise HTTPException(status_code=409, detail="This app does not use first-open consent.")
    first_time = app_consent.never_accepted(app)
    if not app_consent.accept_review(app, body.digest, creator_labels=labels):
      raise HTTPException(status_code=409, detail={
        "code": "consent_changed",
        "message": "The app's request changed after it was shown. Review it again.",
      })
    db.commit()
    return app, first_time

  app, first_time = await settled.run_settled(record)
  # Credentials issued before this answer are now refused; a job still
  # holding one would block the run that gets a valid credential.
  await stop_jobs_with_revoked_credentials(app.id)
  await restore_app_skills(app.id)
  activity.log_event(
    "app_consent", app_id=app.id, slug=app.slug, action="accepted",
    rows=[r["id"] for r in app.accepted_consent["rows"]],
  )
  if first_time:
    _start_first_run(app)
  get_system_broadcast().publish({"type": "app_updated", "appId": str(app.id)})
  return {"status": "accepted", "app_id": app.id}


@router.delete("/{app_id}/consent", dependencies=[Depends(reject_cross_site)])
async def revoke_consent(
  app_id: int,
  owner: models.Owner = Depends(get_current_owner_for_owner_input),
  principal: Principal = Depends(get_principal),
  db: Session = Depends(get_db),
):
  """Take back an app's acceptance: it is dormant again until accepted anew."""
  require_installation_owner_control(principal)

  def record() -> models.App:
    app = _locked_app(db, app_id)
    if not app_consent.gated(app):
      raise HTTPException(status_code=409, detail="This app does not use first-open consent.")
    app_consent.revoke(app)
    db.commit()
    return app

  app = await settled.run_settled(record)
  from app.agent_roles import stop_runs_outside_grant
  agents_stopped = await stop_runs_outside_grant(db, app.id)
  await stop_jobs_with_revoked_credentials(app.id)
  await deactivate_app_skills(app.id)
  activity.log_event("app_consent", app_id=app.id, slug=app.slug, action="revoked")
  get_system_broadcast().publish({"type": "app_updated", "appId": str(app.id)})
  if not agents_stopped:
    # Revoking again retries only the Stop: the app is already dormant.
    raise HTTPException(
      status_code=503,
      detail="Access was taken back, but some of the app's agents did not stop. Try again.",
    )
  return {"status": app_consent.status(app), "app_id": app.id}


# --- Optional connections, asked for when a feature needs them ----------------


def _own_app_or_owner(principal: Principal, app_id: int) -> None:
  """The app itself (its frame or its job, never an agent acting for it), or the owner."""
  own_app = (principal.scope == "app" and principal.app_id == app_id
             and not (principal.chat_id or principal.run_id or principal.delegation_id))
  owner = (principal.scope == "owner" and principal.app_agent is None
           and is_installation_owner_control(principal))
  if not own_app and not owner:
    raise HTTPException(status_code=403, detail="Only the app itself or you can see this.")


@router.get("/{app_id}/connections")
def read_connections(
  app_id: int,
  principal: Principal = Depends(get_principal),
  db: Session = Depends(get_db),
):
  """Where each of the app's optional connections stands."""
  _own_app_or_owner(principal, app_id)
  return app_connections.status(db, app_connections.live_app(db, app_id))


@router.post("/{app_id}/connections", dependencies=[Depends(reject_cross_site)])
def allow_connection(
  app_id: int,
  body: app_connections.ConnectionChoice,
  principal: Principal = Depends(get_principal),
  db: Session = Depends(get_db),
):
  """Allow one optional connection. The app spends the owner's tap on the
  confirm sheet (owner grant ``connection``), which is good only for the state
  the owner confirmed in; the owner's own session needs none."""
  app = _locked_app(db, app_id)
  app_connections.require_optional(app, body.connection)
  bound = app_connections.bound_choice(app, body)
  # Spending commits, which ends the write transaction: the state is read
  # again under a new one and must still be the one the tap was bound to.
  owner_grants.consume_owner_grant(db, principal, app_id, "connection", bound)
  app = _locked_app(db, app_id)
  app_connections.require_optional(app, body.connection)
  if app_connections.bound_choice(app, body) != bound:
    raise HTTPException(status_code=409, detail={
      "code": "connection_changed",
      "message": "This connection changed while you were confirming. Turn it on again.",
    })
  app_consent.set_connection(app, body.connection, True)
  db.commit()
  activity.log_event("app_connection", app_id=app.id, slug=app.slug,
                     action="allowed", connection=body.connection)
  return app_connections.status(db, app)


@router.delete("/{app_id}/connections", dependencies=[Depends(reject_cross_site)])
async def withdraw_connection(
  app_id: int,
  body: app_connections.ConnectionChoice,
  principal: Principal = Depends(get_principal),
  db: Session = Depends(get_db),
):
  """Withdraw one optional connection. It narrows, so it needs no confirmation.

  It takes effect when it is saved: the connection broker checks the app's
  current grant on every exchange. The app's agent turns that started with it
  are then stopped as cleanup, so a Stop that fails is logged, not refused."""
  _own_app_or_owner(principal, app_id)

  def record() -> models.App:
    app = _locked_app(db, app_id)
    if not app_consent.set_connection(app, body.connection, False):
      raise HTTPException(status_code=422, detail={
        "code": "connection_not_declared",
        "message": f"{app.name} does not list {body.connection} in agent.optional_connections.",
      })
    db.commit()
    return app

  app = await settled.run_settled(record)
  from app.agent_roles import stop_runs_outside_grant
  if not await stop_runs_outside_grant(db, app.id):
    log.warning("app %s: a turn that used %s did not stop", app.id, body.connection)
  activity.log_event("app_connection", app_id=app.id, slug=app.slug,
                     action="withdrawn", connection=body.connection)
  return await settled.run_settled(app_connections.status, db, app)


# --- Every credits charge waits for the owner's Pay ---------------------------


class PaymentAnswer(BaseModel):
  pay: bool


@router.get("/{app_id}/credits-charges")
def read_waiting_payments(
  app_id: int,
  principal: Principal = Depends(get_owner_principal),
  db: Session = Depends(get_db),
):
  """The app's charges waiting for the owner's Pay or Cancel.

  These are the owner's private pending payments: the owner and the owner's own
  top-level agent see the list. A shared-browser guest or a delegated helper
  (the callers ``require_installation_owner_control`` refuses) authenticates but
  sees an empty list, never the payments and never an error, since the shell
  reads this for every app it opens and such a caller has nothing to answer.
  """
  app = _live_app(db, app_id)
  if not is_installation_owner_control(principal):
    return {"payments": []}
  credits_confirmations.reconcile_adoption(db, app)
  return {"payments": credits_confirmations.waiting(app.install_id, app=app)}


@router.post("/{app_id}/credits-charges/{payment_id}", dependencies=[Depends(reject_cross_site)])
def answer_payment(
  app_id: int,
  payment_id: str,
  body: PaymentAnswer,
  owner: models.Owner = Depends(get_current_owner_for_owner_input),
  principal: Principal = Depends(get_principal),
  db: Session = Depends(get_db),
):
  """Pay or Cancel one waiting charge. Only a human owner can answer."""
  require_installation_owner_control(principal)
  app = _live_app(db, app_id)
  credits_confirmations.reconcile_adoption(db, app, payment_id)
  # For an earlier payment, Pay means "Use this payment" and Cancel "Not this app's".
  earlier = credits_confirmations.about_earlier_payment(payment_id)
  try:
    outcome = credits_confirmations.answer(app.install_id, payment_id, body.pay, app=app)
  except credits_client.CreditsUnavailable as error:
    raise credits_client.as_http(error) from error
  if outcome in (credits_confirmations.CONFIRMED, credits_confirmations.DECLINED):
    # Answered already (a second press, or another device): that answer stands,
    # so a paid payment is never reported as failed and bought again.
    paid = outcome == credits_confirmations.CONFIRMED
    if earlier:
      message = ("You already chose to use the earlier payment." if paid
                 else "You already said the earlier payment wasn't this app's.")
    else:
      message = ("You already paid for this. There is nothing more to do."
                 if paid else "You already cancelled this payment.")
    raise HTTPException(status_code=409, detail={
      "code": "payment_already_answered", "state": outcome, "message": message,
    })
  if outcome != credits_confirmations.ANSWERED:
    raise HTTPException(status_code=409, detail={
      "code": "payment_gone",
      "message": "This request is no longer open. Check your wallet for the payment status.",
    })
  activity.log_event("app_credits_payment", app_id=app.id, slug=app.slug,
                     action=(("used_earlier" if body.pay else "not_this_app") if earlier
                             else ("paid" if body.pay else "cancelled")))
  return {"app_id": app.id, "id": payment_id, "state": "confirmed" if body.pay else "declined"}
