"""One-use owner-session handoffs that carry sign-in into an empty shell.

Two front doors share one grant table and one redemption core: the iOS Home
Screen shell copies a cookie, and the desktop app carries a one-use pass into a
locally hosted workspace's fresh window. Each redeems into an ordinary owner
session.
"""

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy import exists
from sqlalchemy.orm import Session

from app import auth, models, schemas
from app.config import get_settings
from app.database import get_db
from app.deps import (
  get_current_owner_for_lifecycle_control, reject_cross_site,
)
from app.shell_install_pass import (
  COOKIE_NAME,
  COOKIE_PATH,
  GRANT_TTL,
  SESSION_TTL,
  ShellInstallPassGrant,
  create_grant,
  hash_secret,
)
from app.timeutil import now_naive_utc


router = APIRouter(tags=["auth"])


def _cookie_secure() -> bool:
  return get_settings().frontend_origin.startswith("https://")


def _failure() -> JSONResponse:
  response = JSONResponse(
    {"detail": "This installation sign-in has expired."}, status_code=401,
  )
  response.delete_cookie(COOKIE_NAME, path=COOKIE_PATH)
  response.headers["Cache-Control"] = "no-store"
  response.headers["Referrer-Policy"] = "no-referrer"
  return response


@router.post(
  "/shell-install-pass",
  status_code=204,
  dependencies=[Depends(reject_cross_site)],
)
def prepare_shell_install_pass(
  owner: models.Owner = Depends(get_current_owner_for_lifecycle_control),
  db: Session = Depends(get_db),
):
  """Prepare the owner session iOS copies into a new Home Screen shell."""
  try:
    secret = create_grant(db, owner.id, owner.token_epoch)
  except RuntimeError:
    return JSONResponse(
      {"detail": "Could not create a sign-in handoff."}, status_code=503,
    )
  response = Response(status_code=204)
  response.set_cookie(
    COOKIE_NAME,
    secret,
    httponly=True,
    secure=_cookie_secure(),
    samesite="strict",
    max_age=int(GRANT_TTL.total_seconds()),
    path=COOKIE_PATH,
  )
  response.headers["Cache-Control"] = "no-store"
  response.headers["Referrer-Policy"] = "no-referrer"
  return response


@router.post(
  "/shell-install-pass/revoke",
  status_code=204,
  dependencies=[Depends(reject_cross_site)],
)
def revoke_shell_install_passes(
  owner: models.Owner = Depends(get_current_owner_for_lifecycle_control),
  db: Session = Depends(get_db),
):
  """Revoke copied-but-unspent install handoffs before explicit sign-out.

  Both kinds end here: the shell handoff cookie and the app install pass
  carried in an installed app's start URL. Either would otherwise still
  redeem into a fresh owner session after the owner signed out.
  """
  now = now_naive_utc()
  db.query(ShellInstallPassGrant).filter(
    ShellInstallPassGrant.owner_id == owner.id,
    ShellInstallPassGrant.consumed_at.is_(None),
  ).update(
    {ShellInstallPassGrant.consumed_at: now},
    synchronize_session=False,
  )
  # App install passes carry no owner id; the instance has one owner.
  db.query(models.InstallPassGrant).filter(
    models.InstallPassGrant.consumed_at.is_(None),
    models.InstallPassGrant.expires_at > now,
  ).update(
    {models.InstallPassGrant.consumed_at: now},
    synchronize_session=False,
  )
  db.commit()
  response = Response(status_code=204)
  response.delete_cookie(COOKIE_NAME, path=COOKIE_PATH)
  response.headers["Cache-Control"] = "no-store"
  response.headers["Referrer-Policy"] = "no-referrer"
  return response


def _spend_grant(db: Session, secret: str) -> str | None:
  """Atomically spend one opaque grant; return a fresh owner session token.

  The conditional UPDATE from NULL ``consumed_at`` is the one-use boundary:
  two workers may both read the row, but only one transitions it. A grant
  minted under a since-rotated owner epoch (the owner signed out) is refused.

  A sign-out can land between the epoch check and the spend, so the spend
  rechecks the epoch in the same conditional UPDATE, and the session is
  stamped with the grant's validated epoch rather than one re-read after
  commit (which would be the rotated, still-valid epoch).
  """
  now = now_naive_utc()
  grant = db.query(ShellInstallPassGrant).filter(
    ShellInstallPassGrant.token_hash == hash_secret(secret),
  ).first() if secret else None
  if grant is None or grant.consumed_at is not None or grant.expires_at <= now:
    return None

  owner = db.query(models.Owner).filter(models.Owner.id == grant.owner_id).first()
  if owner is None or owner.token_epoch != grant.owner_epoch:
    return None
  username, epoch = owner.username, grant.owner_epoch

  consumed = db.query(ShellInstallPassGrant).filter(
    ShellInstallPassGrant.id == grant.id,
    ShellInstallPassGrant.consumed_at.is_(None),
    ShellInstallPassGrant.expires_at > now,
    exists().where(
      models.Owner.id == grant.owner_id,
      models.Owner.token_epoch == epoch,
    ),
  ).update(
    {ShellInstallPassGrant.consumed_at: now},
    synchronize_session=False,
  )
  if consumed != 1:
    db.rollback()
    return None
  db.commit()

  return auth.create_access_token(
    {"sub": username},
    token_epoch=epoch,
    expires_delta=SESSION_TTL,
  )


@router.post(
  "/shell-install-pass/redeem",
  dependencies=[Depends(reject_cross_site)],
)
def redeem_shell_install_pass(
  request: Request,
  db: Session = Depends(get_db),
):
  """Atomically exchange the copied install cookie for an owner session."""
  access_token = _spend_grant(db, request.cookies.get(COOKIE_NAME, ""))
  if access_token is None:
    return _failure()
  response = JSONResponse(
    {"access_token": access_token, "token_type": "bearer"},
  )
  response.delete_cookie(COOKIE_NAME, path=COOKIE_PATH)
  response.headers["Cache-Control"] = "no-store"
  response.headers["Referrer-Policy"] = "no-referrer"
  return response


@router.post(
  "/desktop-sign-in/redeem",
  dependencies=[Depends(reject_cross_site)],
)
def redeem_desktop_sign_in(
  body: schemas.DesktopSignInRedeemRequest,
  db: Session = Depends(get_db),
):
  """Exchange the desktop app's one-use pass for an owner session.

  The desktop app mints the pass inside the container (``desktop_sign_in``,
  authorized by host access) and carries it into the locally hosted
  workspace's fresh window, where the shell posts it here on boot. The pass
  travels in the request body rather than a cookie because the native window
  cannot copy a cookie into the webview the way iOS copies one into an
  installed Home Screen shell.
  """
  access_token = _spend_grant(db, body.pass_)
  if access_token is None:
    return JSONResponse(
      {"detail": "This sign-in has expired."},
      status_code=401,
      headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )
  return JSONResponse(
    {"access_token": access_token, "token_type": "bearer"},
    headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
  )
