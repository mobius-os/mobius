"""Private app sharing through the owner's GitHub: sharer and invitee routes.

``/api/private-shares`` sends an app's accepted source to a private repository
on the owner's GitHub and manages who may read it; ``/api/private-invites``
lists, accepts, declines and leaves the app invitations other people sent.
Both need the owner's GitHub connection with private-repository access, and
both accept the owner or a Store-style app holding ``manage_apps`` and
``github_access``, exactly like Store publishing (``routes/community.py``).

Errors answer ``{"detail": <message>, "code": <code>}`` so the Store can act
on the code; an older server without these routes answers 404, and the Store
hides private sharing there.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
import functools
import logging
from typing import Any
from urllib.parse import quote
from weakref import WeakValueDictionary

import httpx
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app import (
  fs_locks, github_app_source, github_auth, models, private_shares, settled,
)
from app import store_owner_grants as grants
from app.store_owner_grants import StoreAsk
from app.community_broker import (
  COMMUNITY_PREFIX, CommunityBrokerError, community_broker,
)
from app.community_publish import (
  CommunityPublicationError,
  check_source_snapshot,
  local_app_id,
  read_accepted_commit,
  read_publication_journal,
)
from app.database import get_db
from app.deps import Principal, get_principal, reject_cross_site, require_account_owner
from app.github_connection import has_private_repo_access
from app.private_shares import (
  GITHUB_LOGIN, REPOSITORY, PrivateShareStateError, ReceivedRecord, ShareRecord,
)
from app.routes.community import store_github_owner, store_github_owner_control


log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/private-shares", tags=["private-shares"])
invites_router = APIRouter(prefix="/api/private-invites", tags=["private-shares"])

_PAGE_SIZE = 100
_MAX_PAGES = 10
_share_locks: "WeakValueDictionary[int, asyncio.Lock]" = WeakValueDictionary()


def _share_lock(app_id: int) -> asyncio.Lock:
  lock = _share_locks.get(app_id)
  if lock is None:
    lock = asyncio.Lock()
    _share_locks[app_id] = lock
  return lock


class ShareError(Exception):
  """One refused request, answered as ``{detail, code, ...}``."""

  def __init__(self, status_code: int, code: str, detail: str, **extra: Any) -> None:
    super().__init__(detail)
    self.status_code = status_code
    self.code = code
    self.detail = detail
    self.extra = extra

  def response(self) -> JSONResponse:
    return _json(
      {"detail": self.detail, "code": self.code, **self.extra}, self.status_code,
    )


def _json(payload: Any, status_code: int = 200) -> JSONResponse:
  return JSONResponse(
    payload, status_code=status_code, headers={"Cache-Control": "no-store"},
  )


def _no_content() -> Response:
  return Response(status_code=204, headers={"Cache-Control": "no-store"})


def _answers_share_errors(endpoint):
  """Answer a ``ShareError`` (or unreadable saved state) as its JSON body."""

  @functools.wraps(endpoint)
  async def answer(*args, **kwargs):
    try:
      return await endpoint(*args, **kwargs)
    except ShareError as exc:
      return exc.response()
    except PrivateShareStateError as exc:
      return ShareError(409, "private_share_state_invalid", str(exc)).response()

  return answer


# --- GitHub -------------------------------------------------------------------


def _private_access_token() -> tuple[str, dict[str, Any]]:
  """The owner's GitHub token, when it may read and write private repositories."""
  state = github_auth.read_state() or {}
  token = github_auth.get_token()
  if not token:
    raise ShareError(
      409, "github_private_access_required",
      "Connect GitHub with private repository access to share apps privately.",
    )
  if not has_private_repo_access(state.get("scopes")):
    raise ShareError(
      409, "github_private_access_required",
      "Your GitHub connection can't use private repositories. Reconnect GitHub "
      "with private repository access.",
    )
  return token, state


def _github_message(response: httpx.Response) -> str:
  try:
    payload = response.json()
  except ValueError:
    payload = None
  message = payload.get("message") if isinstance(payload, dict) else None
  return str(message or f"GitHub answered {response.status_code}.")[:400]


def _github_failure(status_code: int, message: str, headers=None) -> ShareError:
  if status_code == 401:
    return ShareError(
      409, "github_reconnect_required",
      "GitHub no longer accepts the connected account. Reconnect GitHub.",
    )
  remaining = str((headers or {}).get("x-ratelimit-remaining") or "")
  if status_code == 429 or (status_code == 403 and (
    remaining == "0" or (headers or {}).get("retry-after") is not None
  )):
    return ShareError(
      429, "github_rate_limited", "GitHub is rate-limiting requests. Try again soon.",
    )
  return ShareError(502, "github_request_failed", message, github_status=status_code)


class _GitHub:
  """The owner's GitHub API session for one request."""

  def __init__(self, client: httpx.AsyncClient) -> None:
    self.client = client

  async def call(
    self, method: str, path: str, *,
    body: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
    allow: tuple[int, ...] = (),
  ) -> httpx.Response:
    """One call; an error status not in ``allow`` raises its ``ShareError``."""
    try:
      response = await self.client.request(method, path, json=body, params=params)
    except httpx.HTTPError as exc:
      raise ShareError(
        502, "github_unavailable", "GitHub could not be reached. Try again.",
      ) from exc
    if response.is_error and response.status_code not in allow:
      raise _github_failure(
        response.status_code, _github_message(response), response.headers,
      )
    return response

  async def payload(self, method: str, path: str, **kwargs) -> Any:
    response = await self.call(method, path, **kwargs)
    try:
      return response.json()
    except ValueError as exc:
      raise ShareError(
        502, "github_request_failed", "GitHub returned an invalid response.",
      ) from exc

  async def pages(self, path: str, params: dict[str, Any] | None = None) -> list[dict]:
    """Every object of a list endpoint, up to ``_MAX_PAGES`` pages."""
    items: list[dict] = []
    for page in range(1, _MAX_PAGES + 1):
      batch = await self.payload(
        "GET", path, params={**(params or {}), "per_page": _PAGE_SIZE, "page": page},
      )
      if not isinstance(batch, list):
        raise ShareError(
          502, "github_request_failed", "GitHub returned an invalid response.",
        )
      items.extend(item for item in batch if isinstance(item, dict))
      if len(batch) < _PAGE_SIZE:
        break
    return items

  async def user(self) -> dict[str, Any]:
    user = await self.payload("GET", "/user")
    if (
      not isinstance(user, dict)
      or not GITHUB_LOGIN.fullmatch(str(user.get("login") or ""))
      or not isinstance(user.get("id"), int)
    ):
      raise ShareError(
        502, "github_request_failed", "GitHub did not return the connected account.",
      )
    return user


def _session(token: str, approved: grants.Approved | None = None) -> httpx.AsyncClient:
  """A GitHub session; with the owner's ``approved`` tap, each write first checks its account is still connected."""
  return github_app_source.github_api_client(
    token, timeout=30, before_write=functools.partial(grants.still_connected, approved))


def _repo_path(repository: str) -> str:
  return f"/repos/{quote(repository, safe='/')}"


_SHARE_REPOSITORY_GONE = (
  "The shared repository is no longer on GitHub. Share the app again."
)


async def _share_repository(github: _GitHub, record: ShareRecord) -> str:
  """The API path of the share's repository, once GitHub confirms it is that one.

  Every change a share makes on GitHub goes through this first. The record
  names its repository, but a repository deleted on GitHub can be followed by
  an unrelated one of the same name, so only GitHub's id proves it is still
  the one shared. A missing repository, or any other repository at that name,
  is refused as ``repository_unavailable``: it is never written to, opened to
  anyone or cleared of its collaborators.
  """
  path = _repo_path(record.repository)
  response = await github.call("GET", path, allow=(404,))
  if response.status_code == 404:
    raise ShareError(409, "repository_unavailable", _SHARE_REPOSITORY_GONE)
  try:
    repository = response.json()
  except ValueError:
    repository = None
  if not isinstance(repository, dict) or not isinstance(repository.get("id"), int):
    raise ShareError(
      502, "github_request_failed", "GitHub did not return the repository.",
    )
  if repository["id"] != record.repository_id:
    raise ShareError(
      409, "repository_unavailable",
      f"{record.repository} on GitHub is no longer the repository this app was "
      "shared through. Nothing was changed.",
    )
  return path


# --- Sharer -------------------------------------------------------------------


class ShareIn(BaseModel):
  repository_name: str | None = Field(
    default=None, min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_.-]+$",
  )
  # Who to invite once it is sent: a first share and its first invite are one confirmation.
  invite: str | None = Field(default=None, max_length=39, pattern=GITHUB_LOGIN.pattern)


class PersonIn(BaseModel):
  login: str = Field(min_length=1, max_length=39, pattern=GITHUB_LOGIN.pattern)


def _expires_at(invited_at: str) -> str | None:
  try:
    created = datetime.fromisoformat(invited_at.replace("Z", "+00:00"))
  except ValueError:
    return None
  if created.tzinfo is None:
    created = created.replace(tzinfo=UTC)
  return (created + timedelta(days=private_shares.INVITATION_LIFETIME_DAYS)).isoformat()


def _person(
  login: str, avatar_url: str, status: str, invited_at: str | None,
) -> dict[str, Any]:
  return {
    "login": login,
    "avatar_url": avatar_url,
    "status": status,
    "invited_at": invited_at,
    "expires_at": (
      _expires_at(invited_at) if status == "invited" and invited_at else None
    ),
  }


async def _people(
  github: _GitHub, record: ShareRecord,
) -> list[dict[str, Any]] | None:
  """Everyone invited to or holding access, as GitHub reports it now.

  None when GitHub can't say, such as a repository the owner deleted or an
  unrelated one that took its name.
  """
  try:
    path = await _share_repository(github, record)
    collaborators, invitations = await asyncio.gather(
      github.pages(f"{path}/collaborators", {"affiliation": "direct"}),
      github.pages(f"{path}/invitations"),
    )
  except ShareError as exc:
    log.info("private shares: people of %s unavailable: %s", record.repository, exc.code)
    return None
  people: dict[str, dict[str, Any]] = {}
  owner = record.owner_login.casefold()
  for item in collaborators:
    login = str(item.get("login") or "")
    if not login or login.casefold() == owner:
      continue
    remembered = record.invited.get(login.casefold()) or {}
    people[login.casefold()] = _person(
      login, str(item.get("avatar_url") or ""), "joined",
      remembered.get("invited_at"),
    )
  for item in invitations:
    invitee = item.get("invitee") if isinstance(item.get("invitee"), dict) else {}
    login = str(invitee.get("login") or "")
    if not login or login.casefold() in people:
      continue
    people[login.casefold()] = _person(
      login, str(invitee.get("avatar_url") or ""),
      "expired" if item.get("expired") is True else "invited",
      str(item.get("created_at") or "") or None,
    )
  return sorted(people.values(), key=lambda person: person["login"].casefold())


def _sent_invites(
  record: ShareRecord, people: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
  """Latest known invitation per person, separate from access management."""
  invites = {
    login: _person(entry["login"], "", "unknown" if people is None else "closed", entry["invited_at"])
    for login, entry in record.invited.items()
  }
  # GitHub only lists open invitations and current collaborators. Absence
  # from both lists does not confirm a decline (or how access ended).
  for person in people or []:
    if person["invited_at"] or person["status"] != "joined":
      invites[person["login"].casefold()] = person
  return list(invites.values())


def _share_projection(
  record: ShareRecord, app: models.App, accepted: str | None,
  people: list[dict[str, Any]] | None,
) -> dict[str, Any]:
  return {
    "app_id": record.app_id,
    "app_name": app.name,
    "repository": record.repository,
    "repository_url": f"https://github.com/{quote(record.repository, safe='/')}",
    "sent_commit": record.sent_commit,
    "source_commit": record.source_commit,
    "accepted_commit": accepted,
    "has_unsent_changes": bool(accepted) and accepted != record.sent_commit,
    "sent_at": record.sent_at,
    "people": people or [],
    "people_available": people is not None,
  }


def _live_app(db: Session, app_id: int) -> models.App:
  """Read one live app, then release the request's database session.

  Every caller goes on to GitHub network work; a slow GitHub must not keep a
  pooled database connection checked out. The loaded row stays readable.
  """
  app = (
    db.query(models.App)
    .filter(models.App.id == app_id, models.App.deleted_at.is_(None))
    .first()
  )
  db.close()
  if app is None:
    raise ShareError(404, "app_not_found", "App not found.")
  return app


def _require_share(app: models.App) -> ShareRecord:
  record = private_shares.read_share(app.id, app.slug)
  if record is None:
    raise ShareError(409, "not_shared_yet", "Share this app before inviting people.")
  return record


async def _published_publicly(app: models.App) -> bool:
  """Whether this app's source was ever published to the public Store.

  A local publication record means its source went public on GitHub; the
  registry lists what this identity published. A registry that can't be
  asked (no linked Möbius identity, or unreachable) is not a publication.
  """
  publication_id = local_app_id(app)
  try:
    if read_publication_journal(publication_id) is not None:
      return True
  except CommunityPublicationError:
    return True
  offset: object = 0
  for _ in range(_MAX_PAGES):
    if not isinstance(offset, int):
      break
    try:
      payload, _, _ = await community_broker.request(
        "GET", f"{COMMUNITY_PREFIX}/publications",
        params={"limit": 100, "offset": offset},
      )
    except (CommunityBrokerError, httpx.HTTPError, OSError):
      return False
    items = payload.get("items") if isinstance(payload, dict) else None
    if not isinstance(items, list):
      return False
    if any(
      isinstance(item, dict) and item.get("local_app_id") == publication_id
      for item in items
    ):
      return True
    offset = payload.get("next_offset")
  return False


@router.get("", dependencies=[Depends(require_account_owner)])
@_answers_share_errors
async def list_private_shares(
  db: Session = Depends(get_db),
  _: models.Owner = Depends(store_github_owner),
):
  """The GitHub connection and every app this owner shares privately."""
  state = github_auth.read_state() or {}
  token = github_auth.get_token()
  private_access = bool(token) and has_private_repo_access(state.get("scopes"))
  records = await asyncio.to_thread(private_shares.list_shares)
  apps = {
    app.id: app
    for app in (
      db.query(models.App)
      .filter(
        models.App.id.in_([record.app_id for record in records] or [0]),
        models.App.deleted_at.is_(None),
      )
      .all()
    )
  }
  db.close()  # Release the pooled connection before any GitHub network work.
  live = [
    (record, apps[record.app_id]) for record in records
    if record.app_id in apps and apps[record.app_id].slug == record.app_slug
  ]
  accepted = await asyncio.gather(*(
    asyncio.to_thread(read_accepted_commit, app) for _, app in live
  ))
  people: list[list[dict[str, Any]] | None] = [None] * len(live)
  if private_access and live:
    async with _session(token) as client:
      github = _GitHub(client)
      people = list(await asyncio.gather(*(
        _people(github, record) for record, _ in live
      )))
  shares = [
    {**_share_projection(record, app, commit, found), "sent_invites": _sent_invites(record, found)}
    for (record, app), commit, found in zip(live, accepted, people)
  ]
  shares.sort(key=lambda share: share["sent_at"], reverse=True)
  return _json({
    "github": {
      "connected": bool(token),
      "login": str(state.get("login") or "") if token else "",
      "private_access": private_access,
    },
    "shares": shares,
  })


@router.post("/{app_id}", dependencies=[Depends(reject_cross_site)])
@_answers_share_errors
async def share_app_privately(
  app_id: int,
  body: ShareIn | None = None,
  db: Session = Depends(get_db),
  principal: Principal = Depends(get_principal),
  _: models.Owner = Depends(store_github_owner_control),
):
  """Send the app's accepted revision to its private repository, then invite ``invite`` when named.

  The first call creates ``<login>/<repository_name>`` (default
  ``mobius-<slug>``) as a private repository; later calls send the current
  accepted revision there ("Send update"), reusing the commit when nothing
  changed. The repository's description names the app, which is how an
  invitee recognises the invitation before they can read the repository.
  """
  body = body or ShareIn()
  approved = await grants.spend(db, principal, StoreAsk(
    operation="share", app_id=app_id, repository_name=body.repository_name, login=body.invite))
  token, _state = _private_access_token()
  token = approved.token if approved else token
  app = _live_app(db, app_id)
  if not app.source_dir:
    raise ShareError(
      409, "no_accepted_commit", "This app has no accepted version to share yet.",
    )
  if await _published_publicly(app):
    raise ShareError(
      409, "app_published_publicly",
      "This app is already published publicly in the Store.",
    )
  try:
    async with fs_locks.source_dir_lock(str(app.source_dir)):
      accepted, files, problems = await settled.run_settled(check_source_snapshot, app)
  except CommunityPublicationError as exc:
    raise ShareError(
      409, "no_accepted_commit",
      "This app has no accepted version to share yet.",
    ) from exc
  if problems:
    raise ShareError(
      422, "publication_check_failed",
      "Fix these problems before sharing this app.",
      problems=[{"code": item.code, "message": item.detail} for item in problems],
    )
  if approved and accepted != approved.approval.version:
    raise ShareError(409, "app_changed", grants.VERSION_CHANGED)

  async with _share_lock(app.id):
    record = await settled.run_settled(private_shares.read_share, app.id, app.slug)
    grants.same_share(approved, record)
    repository_name = (
      record.repository_name if record is not None
      else (body.repository_name or private_shares.default_repository_name(app.slug))
    )
    description = private_shares.share_description(app.name, app.description or "")
    async with _session(token, approved) as client:
      github = _GitHub(client)
      user = await github.user()
      if record is not None and record.owner_login.casefold() != str(user["login"]).casefold():
        raise ShareError(
          409, "github_account_changed",
          f"This app is shared from @{record.owner_login}. Connect that GitHub "
          "account to send updates.",
        )
      invitee = await _invitee(github, user, body.invite) if body.invite else None
      try:
        pushed = await github_app_source.push_accepted_source(
          client,
          user=user,
          app=app,
          destination=github_app_source.SourceDestination(
            repository_name=repository_name,
            private=True,
            description=description,
            issuer="https://github.com",
            subject=f"user:{user['id']}",
            commit_verb="Share",
            owned_head=record.source_commit if record is not None else "",
            owned_repository_id=record.repository_id if record is not None else None,
          ),
          local_app_id=local_app_id(app),
          accepted_commit=accepted,
          files=files,
        )
      except HTTPException as exc:
        if exc.detail == grants.ACCOUNT_CHANGED:
          raise
        if exc.status_code == 409:
          raise ShareError(409, "repository_unavailable", str(exc.detail)) from exc
        raise _github_failure(exc.status_code, str(exc.detail)) from exc
      except httpx.HTTPError as exc:
        raise ShareError(
          502, "github_unavailable", "GitHub could not be reached. Try again.",
        ) from exc
      repository_id = pushed.repository_payload.get("id")
      if not isinstance(repository_id, int):
        raise ShareError(
          502, "github_request_failed", "GitHub did not return the repository.",
        )
      if pushed.repository_payload.get("description") != description:
        await github.call(
          "PATCH", _repo_path(pushed.repository), body={"description": description},
        )
      if record is None:
        record = private_shares.new_share(
          app_id=app.id,
          app_slug=app.slug,
          repository_name=repository_name,
          repository=pushed.repository,
          repository_id=repository_id,
          sent_commit=accepted,
          source_commit=pushed.commit_sha,
        )
      else:
        # The push refuses any other repository of this name, so a new id
        # here is one it just created for a repository deleted on GitHub.
        record.repository = pushed.repository
        record.repository_id = repository_id
        record.sent_commit = accepted
        record.source_commit = pushed.commit_sha
        record.sent_at = datetime.now(UTC).isoformat()
      await settled.run_settled(private_shares.write_share, record)
      if invitee:
        await _invite(github, record, *invitee)
      people = await _people(github, record)
  return _json(_share_projection(record, app, accepted, people))


async def _invitee(github: _GitHub, user: dict, login: str) -> tuple[str, str]:
  """(login as GitHub spells it, avatar) of someone who may be invited: an existing account, not the owner's own.

  Read before anything is created or sent, so a refusal here changes nothing.
  """
  if login.casefold() == str(user["login"]).casefold():
    raise ShareError(409, "cannot_invite_self", "You can't invite yourself.")
  invitee = await github.call(
    "GET", f"/users/{quote(login, safe='')}", allow=(404,),
  )
  if invitee.status_code == 404:
    raise ShareError(
      404, "github_user_not_found", f"There is no GitHub account @{login}.",
    )
  profile = invitee.json() if invitee.content else {}
  return str(profile.get("login") or login), str(profile.get("avatar_url") or "")


async def _invite(github: _GitHub, record: ShareRecord, login: str, avatar_url: str) -> dict[str, Any]:
  """Invite one checked GitHub account (``_invitee``) to the share's repository; the caller holds the share's lock.

  An expired invitation is replaced by a fresh one; an open one is kept.
  """
  path = await _share_repository(github, record)
  for invitation in await github.pages(f"{path}/invitations"):
    invited = invitation.get("invitee") if isinstance(invitation.get("invitee"), dict) else {}
    if str(invited.get("login") or "").casefold() != login.casefold():
      continue
    if invitation.get("expired") is not True:
      return _person(
        login, avatar_url, "invited", str(invitation.get("created_at") or "") or None,
      )
    await github.call(
      "DELETE", f"{path}/invitations/{int(invitation['id'])}", allow=(404,),
    )
  added = await github.call(
    # Shares live on the sharer's personal account, where GitHub gives
    # every collaborator write access and refuses any narrower permission
    # (422 "Cannot assign ... permission of read"). An invitee's push never
    # reaches anyone: installs and updates take only a head the sharer
    # pushed (``private_shares.confirm_sharer_pushed``), and the next Send
    # update replaces it.
    "PUT", f"{path}/collaborators/{quote(login, safe='')}",
    allow=(404, 422),
  )
  if added.status_code == 404:
    raise ShareError(409, "repository_unavailable", _SHARE_REPOSITORY_GONE)
  if added.status_code == 422:
    raise ShareError(422, "github_invite_refused", _github_message(added))
  if added.status_code == 204:
    status, invited_at = "joined", (record.invited.get(login.casefold()) or {}).get("invited_at")
  else:
    invitation = added.json() if added.content else {}
    status = "invited"
    invited_at = str(invitation.get("created_at") or "") or datetime.now(UTC).isoformat()
  if invited_at:
    private_shares.remember_invited(record, login, invited_at)
    await settled.run_settled(private_shares.write_share, record)
  return _person(login, avatar_url, status, invited_at)


@router.post("/{app_id}/people", dependencies=[Depends(reject_cross_site)])
@_answers_share_errors
async def invite_person(
  app_id: int,
  body: PersonIn,
  db: Session = Depends(get_db),
  principal: Principal = Depends(get_principal),
  _: models.Owner = Depends(store_github_owner_control),
):
  """Invite one GitHub account to the shared app's repository."""
  approved = await grants.spend(db, principal, StoreAsk(operation="invite", app_id=app_id, login=body.login))
  token, _state = _private_access_token()
  token = approved.token if approved else token
  app = _live_app(db, app_id)
  async with _share_lock(app.id):
    record = await settled.run_settled(_require_share, app)
    grants.same_share(approved, record)
    async with _session(token, approved) as client:
      github = _GitHub(client)
      invitee = await _invitee(github, await github.user(), body.login)
      return _json(await _invite(github, record, *invitee))


@router.delete("/{app_id}/people/{login}", dependencies=[Depends(reject_cross_site)])
@_answers_share_errors
async def remove_person(
  app_id: int,
  login: str,
  db: Session = Depends(get_db),
  principal: Principal = Depends(get_principal),
  _: models.Owner = Depends(store_github_owner_control),
):
  """Cancel someone's open invitation, or remove their access."""
  if not GITHUB_LOGIN.fullmatch(login):
    raise ShareError(404, "github_user_not_found", f"There is no GitHub account @{login}.")
  approved = await grants.spend(db, principal, StoreAsk(operation="remove", app_id=app_id, login=login))
  token, _state = _private_access_token()
  token = approved.token if approved else token
  app = _live_app(db, app_id)
  async with _share_lock(app.id):
    record = await settled.run_settled(_require_share, app)
    grants.same_share(approved, record)
    async with _session(token, approved) as client:
      github = _GitHub(client)
      path = await _share_repository(github, record)
      for invitation in await github.pages(f"{path}/invitations"):
        invited = invitation.get("invitee") if isinstance(invitation.get("invitee"), dict) else {}
        if str(invited.get("login") or "").casefold() == login.casefold():
          await github.call(
            "DELETE", f"{path}/invitations/{int(invitation['id'])}", allow=(404,),
          )
      await github.call(
        "DELETE", f"{path}/collaborators/{quote(login, safe='')}", allow=(404,),
      )
    private_shares.forget_invited(record, login)
    await settled.run_settled(private_shares.write_share, record)
  return _no_content()


@router.delete("/{app_id}", dependencies=[Depends(reject_cross_site)])
@_answers_share_errors
async def stop_sharing(
  app_id: int,
  db: Session = Depends(get_db),
  principal: Principal = Depends(get_principal),
  _: models.Owner = Depends(store_github_owner_control),
):
  """Remove everyone and forget the share; the repository stays private on GitHub."""
  approved = await grants.spend(db, principal, StoreAsk(operation="stop", app_id=app_id))
  token, _state = _private_access_token()
  token = approved.token if approved else token
  app = _live_app(db, app_id)
  async with _share_lock(app.id):
    record = await settled.run_settled(private_shares.read_share, app.id, app.slug)
    grants.same_share(approved, record)
    if record is None:
      return _no_content()
    async with _session(token, approved) as client:
      github = _GitHub(client)
      try:
        path = await _share_repository(github, record)
      except ShareError as exc:
        if exc.code != "repository_unavailable":
          raise
        # Deleted on GitHub, perhaps with another repository now holding its
        # name: forget the share, and leave any such repository alone.
        path = None
      if path is not None:
        for invitation in await github.pages(f"{path}/invitations"):
          await github.call(
            "DELETE", f"{path}/invitations/{int(invitation['id'])}", allow=(404,),
          )
        owner = record.owner_login.casefold()
        for collaborator in await github.pages(
          f"{path}/collaborators", {"affiliation": "direct"},
        ):
          login = str(collaborator.get("login") or "")
          if login and login.casefold() != owner:
            await github.call(
              "DELETE", f"{path}/collaborators/{quote(login, safe='')}", allow=(404,),
            )
    await settled.run_settled(private_shares.delete_share, app.id)
  return _no_content()


# --- Invitee ------------------------------------------------------------------


class LeaveIn(BaseModel):
  repository: str = Field(min_length=3, max_length=201, pattern=REPOSITORY.pattern)


def _manifest_url(repository: str, branch: str = "main") -> str:
  """The root manifest of a shared app, which install reads signed in."""
  owner, name = repository.split("/", 1)
  return (
    "https://raw.githubusercontent.com/"
    f"{quote(owner, safe='')}/{quote(name, safe='')}/"
    f"{quote(branch or 'main', safe='')}/mobius.json"
  )


def _invite_projection(invitation: dict[str, Any]) -> dict[str, Any] | None:
  """A Möbius app invitation, or None for any other repository invitation."""
  repository = invitation.get("repository")
  if not isinstance(repository, dict) or repository.get("private") is not True:
    return None
  described = private_shares.parse_share_description(repository.get("description"))
  full_name = str(repository.get("full_name") or "")
  if described is None or not REPOSITORY.fullmatch(full_name):
    return None
  if not isinstance(invitation.get("id"), int):
    return None
  inviter = invitation.get("inviter") if isinstance(invitation.get("inviter"), dict) else {}
  app_name, summary = described
  return {
    "id": invitation["id"],
    "repository": full_name,
    "from": {
      "login": str(inviter.get("login") or ""),
      "avatar_url": str(inviter.get("avatar_url") or ""),
    },
    "app_name": app_name,
    "summary": summary,
    "invited_at": str(invitation.get("created_at") or "") or None,
    "expired": invitation.get("expired") is True,
  }


async def _app_invitations(github: _GitHub) -> list[tuple[dict, dict]]:
  """Each pending Möbius app invitation, raw and projected."""
  found = []
  for invitation in await github.pages("/user/repository_invitations"):
    projected = _invite_projection(invitation)
    if projected is not None:
      found.append((invitation, projected))
  return found


async def _app_invitation(github: _GitHub, invite_id: int) -> tuple[dict, dict]:
  for invitation, projected in await _app_invitations(github):
    if projected["id"] == invite_id:
      return invitation, projected
  raise ShareError(404, "invite_not_found", "That invitation is no longer open.")


@invites_router.get("", dependencies=[Depends(require_account_owner)])
@_answers_share_errors
async def list_private_invites(_: models.Owner = Depends(store_github_owner)):
  """Pending invitations to private Möbius apps, newest first."""
  token, _state = _private_access_token()
  async with _session(token) as client:
    invites = [projected for _, projected in await _app_invitations(_GitHub(client))]
  invites.sort(key=lambda invite: invite["invited_at"] or "", reverse=True)
  return _json({"invites": invites})


@invites_router.post("/{invite_id}/accept", dependencies=[Depends(reject_cross_site)])
@_answers_share_errors
async def accept_private_invite(
  invite_id: int, db: Session = Depends(get_db), principal: Principal = Depends(get_principal),
  _: models.Owner = Depends(store_github_owner_control),
):
  """Accept one app invitation; the Store then previews and installs it.

  ``manifest_url`` is the root manifest on the repository's default branch,
  which install and update checks read signed in as the owner, taking only a
  head the sharer pushed.
  """
  approved = await grants.spend(db, principal, StoreAsk(operation="accept", invite_id=invite_id))
  db.close()
  token, _state = _private_access_token()
  token = approved.token if approved else token
  async with _session(token, approved) as client:
    github = _GitHub(client)
    invitation, projected = await _app_invitation(github, invite_id)
    if projected["expired"]:
      raise ShareError(
        409, "invite_expired",
        "This invitation expired. Ask the sender to invite you again.",
      )
    accepted = await github.call(
      "PATCH", f"/user/repository_invitations/{invite_id}", allow=(404,),
    )
    if accepted.status_code == 404:
      raise ShareError(404, "invite_not_found", "That invitation is no longer open.")
    repository = projected["repository"]
    repository_id = (invitation.get("repository") or {}).get("id")
    default_branch = "main"
    # Access can take a moment to apply after acceptance; the invitation
    # already named the repository, and shares always publish to main.
    found = await github.call("GET", _repo_path(repository), allow=(403, 404))
    if found.status_code == 200:
      details = found.json() if found.content else {}
      repository = str(details.get("full_name") or repository)
      default_branch = str(details.get("default_branch") or "main")
      repository_id = details.get("id", repository_id)
  if isinstance(repository_id, int) and repository_id > 0:
    await asyncio.to_thread(private_shares.write_received, private_shares.new_received(
      repository=repository,
      repository_id=repository_id,
      from_login=projected["from"]["login"] or repository.split("/", 1)[0],
      from_avatar_url=projected["from"]["avatar_url"],
      app_name=projected["app_name"],
    ))
  return _json({
    "repository": repository, "manifest_url": _manifest_url(repository, default_branch),
  })


@invites_router.post("/{invite_id}/decline", dependencies=[Depends(reject_cross_site)])
@_answers_share_errors
async def decline_private_invite(
  invite_id: int, db: Session = Depends(get_db), principal: Principal = Depends(get_principal),
  _: models.Owner = Depends(store_github_owner_control),
):
  approved = await grants.spend(db, principal, StoreAsk(operation="decline", invite_id=invite_id))
  db.close()
  token, _state = _private_access_token()
  token = approved.token if approved else token
  async with _session(token, approved) as client:
    github = _GitHub(client)
    await _app_invitation(github, invite_id)
    await github.call(
      "DELETE", f"/user/repository_invitations/{invite_id}", allow=(404,),
    )
  return _no_content()


@invites_router.post("/leave", dependencies=[Depends(reject_cross_site)])
@_answers_share_errors
async def leave_private_share(
  body: LeaveIn, db: Session = Depends(get_db), principal: Principal = Depends(get_principal),
  _: models.Owner = Depends(store_github_owner_control),
):
  """Give up access to an app someone shared with this owner.

  Only a repository this owner accepted as a shared app, or one that still
  describes itself as one, can be left here.
  """
  approved = await grants.spend(db, principal, StoreAsk(operation="leave", repository=body.repository))
  db.close()
  token, _state = _private_access_token()
  token = approved.token if approved else token
  record = await asyncio.to_thread(private_shares.find_received, body.repository)
  async with _session(token, approved) as client:
    github = _GitHub(client)
    user = await github.user()
    path = _repo_path(body.repository)
    if record is None:
      found = await github.call("GET", path, allow=(403, 404))
      details = found.json() if found.status_code == 200 and found.content else {}
      if private_shares.parse_share_description(details.get("description")) is None:
        raise ShareError(404, "share_not_found", "That is not an app shared with you.")
    await github.call(
      "DELETE", f"{path}/collaborators/{quote(str(user['login']), safe='')}",
      allow=(403, 404),
    )
  if record is not None and not record.left_at:
    record.left_at = datetime.now(UTC).isoformat()
    await asyncio.to_thread(private_shares.write_received, record)
  return _no_content()


async def _source_access(github: _GitHub, repository: str) -> str:
  try:
    found = await github.call("GET", _repo_path(repository), allow=(403, 404))
  except ShareError:
    return "unknown"
  return "ok" if found.status_code == 200 else "removed"


def _collaborator_share(repository: Any) -> dict[str, Any] | None:
  """A private Möbius app repository the owner collaborates on, else None."""
  return private_shares.shared_with_owner(repository)


async def _shared_with_owner(github: _GitHub) -> dict[int, dict[str, Any]]:
  """Private Möbius apps the owner can read as a collaborator, by repository id.

  This includes invitations accepted on github.com (GitHub emails every
  invitee an Accept link), which never pass through the accept route.
  """
  found: dict[int, dict[str, Any]] = {}
  for repository in await github.pages(
    "/user/repos", {"affiliation": "collaborator", "visibility": "private"},
  ):
    if (share := _collaborator_share(repository)) is not None:
      found[share["repository_id"]] = share
  return found


def _adopt_shares(shared: dict[int, dict[str, Any]]) -> list[ReceivedRecord]:
  """Keep a received record for every app shared with the owner, then list them.

  An app accepted on github.com needs one as much as one accepted here: it
  says who shared the app, and installs and updates of it take only a head
  that person pushed. A record the owner left stays left, and an existing
  record keeps its repository name, which installed apps are matched by. A
  record for an earlier repository of a share's name, deleted and shared
  again, is replaced (``private_shares.write_received``).
  """
  records = private_shares.list_received()
  by_id = {record.repository_id: record for record in records}
  for share in shared.values():
    record = by_id.get(share["repository_id"])
    if record is None:
      record = private_shares.new_received(
        repository=share["repository"],
        repository_id=share["repository_id"],
        from_login=share["from_login"],
        from_avatar_url=share["from_avatar_url"],
        app_name=share["app_name"],
      )
    elif record.left_at or record.app_name:
      continue
    else:
      record.app_name = share["app_name"][:private_shares.DESCRIPTION_MAX_CHARS]
    private_shares.write_received(record)
  return private_shares.list_received()


@invites_router.get("/received", dependencies=[Depends(require_account_owner)])
@_answers_share_errors
async def list_received_apps(
  db: Session = Depends(get_db),
  _: models.Owner = Depends(store_github_owner),
):
  """Apps someone privately shared with the owner, from the owner's own records.

  ``apps`` are the installed ones, and ``pending`` the ones accepted (here or
  on github.com) but not installed yet, with the manifest to install. Each
  says whether the owner can still read its source (``ok``), lost it
  (``removed``, never listed as pending), or GitHub could not say
  (``unknown``). When GitHub can't be asked at all (not connected, no private
  access, or not answering), the records still answer with ``unknown`` so the
  Store keeps telling shared apps apart from public ones.
  """
  rows = (
    db.query(models.App.id, models.App.manifest_url, models.App.source_identity)
    .filter(models.App.deleted_at.is_(None), models.App.manifest_url.isnot(None))
    .all()
  )
  db.close()  # Release the pooled connection before any GitHub network work.
  records: list[ReceivedRecord] = await asyncio.to_thread(private_shares.list_received)
  try:
    token, _state = _private_access_token()
  except ShareError:
    token = None
  shared: dict[int, dict[str, Any]] = {}
  access: dict[str, str] = {}
  if token:
    async with _session(token) as client:
      github = _GitHub(client)
      try:
        shared = await _shared_with_owner(github)
      except ShareError as exc:
        log.info("private shares: GitHub did not list shared apps (%s)", exc.code)
      else:
        records = await asyncio.to_thread(_adopt_shares, shared)
      installed, pending = _received_split(rows, records)
      # A repository GitHub lists is readable; ask only about the others.
      access = {record.repository: "ok" for record in records if record.repository_id in shared}
      unlisted = sorted({
        record.repository
        for record in [*(record for _, record in installed), *pending]
        if record.repository not in access
      })
      access.update(zip(unlisted, await asyncio.gather(*(
        _source_access(github, repository) for repository in unlisted
      ))))
  else:
    installed, pending = _received_split(rows, records)
  return _json({
    "apps": [
      {
        "app_id": app_id,
        "repository": record.repository,
        "from_login": record.from_login,
        "access": access.get(record.repository, "unknown"),
      }
      for app_id, record in sorted(installed, key=lambda item: item[0])
    ],
    "pending": [
      {
        "repository": record.repository,
        "repository_id": record.repository_id,
        "from_login": record.from_login,
        "from_avatar_url": record.from_avatar_url,
        "app_name": record.app_name or record.repository.split("/", 1)[1],
        "accepted_at": record.accepted_at,
        "manifest_url": _manifest_url(
          record.repository,
          shared.get(record.repository_id, {}).get("default_branch", "main"),
        ),
        "access": access.get(record.repository, "unknown"),
      }
      for record in sorted(pending, key=lambda item: item.accepted_at, reverse=True)
      if access.get(record.repository, "unknown") != "removed"
    ],
  })


def _received_split(
  rows: list[Any], records: list[ReceivedRecord],
) -> tuple[list[tuple[int, ReceivedRecord]], list[ReceivedRecord]]:
  """Installed shared apps by app id, and accepted shares not installed or left."""
  installed = [
    (row.id, record) for row in rows
    if (record := private_shares.received_for_source(
      row.manifest_url, row.source_identity, records,
    )) is not None
  ]
  installed_ids = {record.repository_id for _, record in installed}
  pending = [
    record for record in records
    if not record.left_at and record.repository_id not in installed_ids
  ]
  return installed, pending
