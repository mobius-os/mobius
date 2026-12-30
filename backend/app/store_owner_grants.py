"""The owner's confirmation of a Store change an app makes: publishing, taking a listing down, and every private-share change.

The App Store (any app holding ``manage_apps`` and ``github_access``) asks
the shell's confirm sheet for action ``store`` with a ``StoreAsk``. The routes
in routes/community.py and routes/private_shares.py rebuild the same
``StoreAsk`` from their own request and spend the grant through ``spend``
before anything is read from or sent to GitHub. Each grant is bound to the
asking app's install, the operation, the app published or shared, its
accepted version, the share's repository id, the person and the connected
GitHub account (``StoreApproval``); one tap covers one request.

The owner's own session needs no grant. An agent is refused: these changes
stay the owner's action in the App Store. An App Store too old to ask is
refused ``owner_grant_required`` and says so; it sends nothing.
"""

import asyncio
from typing import Literal, NamedTuple

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.orm import Session

from app import github_auth, models, owner_grants, private_shares
from app.community_publish import read_accepted_commit
from app.deps import Principal

NO_ACCOUNT = "-"  # taking a listing down needs no GitHub account
ACTION = "store"  # the one owner-grant action of these routes (routes/contribution_owner_grants.GUARDED)
GRANT_REQUIRED = {
  "code": owner_grants.OWNER_GRANT_REQUIRED["code"],
  # Also what an App Store updated but not yet reopened sees: it still runs the old code.
  "message": "This needs your confirmation in Möbius, so nothing was sent. Update or reopen App Store to confirm it there.",
}
APPS_ONLY = ("Publishing in the App Store, withdrawing an app and private sharing are done in App Store, which "
             "asks you to confirm them in Möbius. An agent cannot do this. Nothing was changed.")
ACCOUNT_CHANGED = {
  "code": "github_account_changed",
  # A write earlier in the same request may already be on GitHub.
  "message": "The connected GitHub account changed after you confirmed this, so Möbius stopped. Nothing more was sent.",
}
SHARE_CHANGED = "This private share changed after you confirmed it. Confirm it again. Nothing was sent."
VERSION_CHANGED = "This app changed after you confirmed it. Confirm it again. Nothing was sent."

# What each operation's request names; anything else stays unset, so the binding matches the route's exactly.
_NAMES = {"publish": ("app_id", "repository_name"), "list": ("revision",), "withdraw": ("listing_id",), "share": ("app_id",),
          "invite": ("app_id", "login"), "remove": ("app_id", "login"), "stop": ("app_id",),
          "accept": ("invite_id",), "decline": ("invite_id",), "leave": ("repository",)}
_OPTIONAL = {"share": ("repository_name", "login")}


class StoreAsk(BaseModel):
  """One Store change, by the identifiers its route takes. ``login`` is the person (on a share, the one it invites)."""
  model_config = ConfigDict(extra="forbid")
  operation: Literal["publish", "list", "withdraw", "share", "invite", "remove", "stop", "accept", "decline", "leave"]
  app_id: int | None = None  # any id a route takes: one that names no app is refused as not found
  repository_name: str | None = Field(default=None, max_length=100, pattern=private_shares.REPOSITORY_NAME.pattern)
  login: str | None = Field(default=None, max_length=39, pattern=private_shares.GITHUB_LOGIN.pattern)
  invite_id: int | None = None
  repository: str | None = Field(default=None, max_length=201, pattern=private_shares.REPOSITORY.pattern)
  listing_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_:-]{8,200}$")  # the Store's public id of a listing
  revision: dict | None = None  # a listing: routes/community.ExistingGitHubRevisionIn, as sent

  @model_validator(mode="after")
  def _names_its_request(self):
    named = {name for name in StoreAsk.model_fields if name != "operation" and getattr(self, name) is not None}
    needed = set(_NAMES[self.operation])
    if not needed <= named or named - needed - set(_OPTIONAL.get(self.operation, ())):
      raise ValueError(f"{self.operation} names exactly: {', '.join(sorted(needed))}")
    if self.revision is not None:
      from app.routes.community import ExistingGitHubRevisionIn
      self.revision = ExistingGitHubRevisionIn.model_validate(self.revision).model_dump(mode="json")
    return self


class StoreApproval(StoreAsk):
  """What one grant covers: the request, plus what Möbius itself reads it acts on."""
  version: str | None = None  # the accepted commit a publish or share sends
  repository_id: int | None = None  # the share's repository on GitHub, as recorded
  account_id: str


class Approved(NamedTuple):
  approval: StoreApproval
  token: str  # the approved account's own token, which every write of the request uses


async def target(db: Session, ask: StoreAsk, account_id: str):
  """(approval, app, share record) for one request, from local state only: preview, mint and route agree."""
  app = record = None
  values = ask.model_dump()
  if ask.app_id is not None:
    app = db.query(models.App).filter(models.App.id == ask.app_id, models.App.deleted_at.is_(None)).first()
    if app is None:
      raise HTTPException(404, "App not found.")
  if ask.operation in ("publish", "share"):
    values["version"] = await asyncio.to_thread(read_accepted_commit, app)  # unsettled: read-only (the app's Git history)
  if ask.operation in ("share", "invite", "remove", "stop"):
    record = private_shares.read_share(app.id, app.slug)
    values["repository_id"] = record.repository_id if record else None
    if ask.operation == "share":
      values["repository_name"] = (record.repository_name if record
                                   else ask.repository_name or private_shares.default_repository_name(app.slug))
  return StoreApproval(**values, account_id=account_id), app, record


async def spend(db: Session, principal: Principal, ask: StoreAsk) -> Approved | None:
  """Spend the owner's grant for exactly this request at the start of the route; None for the owner's own session.

  Refuses an agent (APPS_ONLY) and an app with no matching grant (GRANT_REQUIRED).
  """
  if owner_grants.is_owner_hands(principal):
    return None
  # An agent, a helper, or an app token one of them minted: never the App Store acting for the owner.
  if owner_grants._spender(principal, principal.app_id, ACTION) is None:
    raise HTTPException(403, APPS_ONLY)
  account = github_auth.connected_account()
  approval, _app, _record = await target(db, ask, account[0] if account else NO_ACCOUNT)
  try:
    owner_grants.consume_owner_grant(db, principal, principal.app_id, ACTION, approval)
  except HTTPException as exc:
    raise HTTPException(403, GRANT_REQUIRED) from exc
  return Approved(approval, account[1] if account else "")


def same_share(approved: Approved | None, record) -> None:
  """Inside the share's lock: the share is still the one the owner confirmed (its repository on GitHub)."""
  if approved is not None and (record.repository_id if record else None) != approved.approval.repository_id:
    raise HTTPException(409, SHARE_CHANGED)


def still_connected(approved: Approved | None) -> None:
  """Right before each write to GitHub or the Store: the account the owner approved is still the connected one."""
  if approved is not None and (github_auth.connected_user_id() or NO_ACCOUNT) != approved.approval.account_id:
    raise HTTPException(409, ACCOUNT_CHANGED)
