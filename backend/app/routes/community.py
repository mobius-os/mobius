"""Same-origin BFF for the GitHub-backed Möbius community catalog."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
import functools
import hashlib
from pathlib import Path
import re
from typing import Annotated, Any, Literal
from urllib.parse import quote
from weakref import WeakValueDictionary

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy.orm import Session

from app import (
  app_git, fs_locks, github_app_source, github_auth, models, settled, store_listing_source,
)
from app.community_broker import (
  COMMUNITY_PREFIX,
  CommunityBrokerError,
  community_broker,
)
from app.community_publish import (
  PAYMENTS_UNCHECKED,
  CommunityPublicationJournal,
  CommunityPublicationError,
  build_public_snapshot,
  delete_publication_journal,
  keeps_a_listed_license,
  list_publication_journals,
  local_app_id as _local_app_id,
  new_publication_journal,
  public_store_listing,
  store_listing_review,
  read_accepted_tree,
  takes_payments,
  read_public_snapshot,
  public_store_asset,
  read_public_store_asset_bytes,
  read_publication_journal,
  write_publication_journal,
)
from app.database import get_db
from app.deps import (
  Principal, get_principal,
  get_owner_or_app_with_github_access,
  get_owner_or_app_with_manage_apps,
  get_owner_or_app_with_store_review,
  reject_cross_site, require_account_owner, require_account_owner_control,
)
from app.manifest_contract import STORE_CATEGORY
from app import store_owner_grants as grants


router = APIRouter(prefix="/api/community", tags=["community"])
_PUBLIC_IDENTITY = Literal["anonymous", "github"]
_PUBLIC_ID = re.compile(r"^[A-Za-z0-9_:-]{8,200}$")
_RETRYABLE_ADMISSION_CODES = {
  "community_unavailable",
  "request_in_progress",
  "rate_limited",
  "temporarily_unavailable",
  # The owner can confirm it again with the account they approved.
  grants.ACCOUNT_CHANGED["code"],
  # The same version is listed once its creator can be paid.
  "creator_market_disabled",
  "payouts_required",
  "payouts_unavailable",
}
_publication_locks: "WeakValueDictionary[str, asyncio.Lock]" = WeakValueDictionary()


def _publication_lock(local_app_id: str) -> asyncio.Lock:
  lock = _publication_locks.get(local_app_id)
  if lock is None:
    lock = asyncio.Lock()
    _publication_locks[local_app_id] = lock
  return lock


def store_github_owner(
  owner: models.Owner = Depends(get_owner_or_app_with_manage_apps),
  _github: models.Owner = Depends(get_owner_or_app_with_github_access),
) -> models.Owner:
  """Require both Store authority and the separately revocable GitHub grant."""
  return owner


def store_github_owner_control(
  owner: models.Owner = Depends(store_github_owner),
  principal: Principal = Depends(get_principal),
) -> models.Owner:
  """Publish under the owner's GitHub and Möbius identity: the owner (or a
  Store app acting for them) confirms it, never a helper or a guest."""
  require_account_owner_control(principal)
  return owner


def _store_owner_control(
  owner: models.Owner = Depends(get_owner_or_app_with_manage_apps),
  principal: Principal = Depends(get_principal),
) -> models.Owner:
  """Protect public expression under the owner's identity (reviews,
  withdrawals, install receipts) while preserving the Store app capability."""
  require_account_owner_control(principal)
  return owner


class FindPublishedSourceIn(BaseModel):
  app_id: int = Field(gt=0)
  repository_name: str = Field(
    min_length=1, max_length=100,
    pattern=r"^[A-Za-z0-9_.-]+$",
  )


class PublishLocalGitHubAppIn(FindPublishedSourceIn):
  confirm_source_public: Literal[True]
  public_identity: Literal["github"] = "github"


class ExistingGitHubRevisionIn(BaseModel):
  repository: str = Field(
    pattern=r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$",
  )
  commit_sha: str = Field(pattern=r"^[0-9a-fA-F]{40}$")
  # Every app has one source contract: a root manifest at an exact commit.
  # That is the only shape Git-backed installs and updates can follow.
  manifest_path: Literal["mobius.json"] = "mobius.json"
  public_identity: _PUBLIC_IDENTITY = "anonymous"
  contribution_id: str = Field(default="", max_length=200)
  # Declares that this release deliberately restarts the app's published
  # history (for example after removing private data). Only consulted when
  # the commit really does not continue the previous release; see
  # `_require_release_continuity`.
  history_restart_reason: Annotated[
    str,
    StringConstraints(
      strip_whitespace=True, min_length=1,
      max_length=app_git.HISTORY_RESTART_REASON_MAX,
    ),
  ] | None = None


class ReviewIn(BaseModel):
  stars: int = Field(ge=1, le=5)
  review_text: str | None = Field(default=None, max_length=4000)


class InstallReceiptIn(BaseModel):
  local_app_id: str = Field(
    min_length=1, max_length=128,
    pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$",
  )


class SubmissionDecisionIn(BaseModel):
  commit_sha: str = Field(pattern=r"^[0-9a-f]{40}$")
  decision: Literal["approved", "rejected"]
  note: str = Field(default="", max_length=4000)


class OfficialAppIn(BaseModel):
  repository: str = Field(pattern=r"^mobius-os/[A-Za-z0-9_.-]{1,100}$")


class EditorialAssetIn(BaseModel):
  mime_type: Literal["image/png", "image/jpeg", "image/webp", "image/avif"]
  data_base64: str = Field(min_length=4, max_length=1_850_000)


class EditorialSpotlightItemIn(BaseModel):
  app_id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,63}$")
  artwork_asset: str | None = Field(
    default=None,
    pattern=r"^[0-9a-f]{64}\.(?:png|jpg|webp|avif)$",
  )


class EditorialSpotlightIn(BaseModel):
  items: list[EditorialSpotlightItemIn] = Field(min_length=1, max_length=8)


def _idempotency(value: str | None) -> str:
  key = str(value or "")
  if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{15,127}", key):
    raise HTTPException(400, "A valid Idempotency-Key is required.")
  return key


def _safe_public_id(value: str, label: str) -> str:
  if not _PUBLIC_ID.fullmatch(value):
    raise HTTPException(400, f"{label} is invalid.")
  return value


def _broker_error(exc: CommunityBrokerError) -> HTTPException:
  headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after else None
  return HTTPException(
    status_code=exc.status_code,
    detail={"code": exc.code, "message": exc.detail},
    headers=headers,
  )


async def _broker_result(*args, **kwargs) -> tuple[Any, int, dict[str, str]]:
  try:
    return await community_broker.request(*args, **kwargs)
  except CommunityBrokerError as exc:
    raise _broker_error(exc) from exc


def _response(
  payload: Any, status: int, headers: dict[str, str],
) -> JSONResponse:
  normalized_headers = {
    str(key).lower(): value for key, value in headers.items()
  }
  outgoing = {
    key.title(): value for key, value in normalized_headers.items()
    if key in {"etag", "last-modified", "retry-after"}
  }
  outgoing["Cache-Control"] = "no-store"
  return JSONResponse(payload, status_code=status, headers=outgoing)


async def _request(*args, **kwargs) -> JSONResponse:
  return _response(*(await _broker_result(*args, **kwargs)))


def _error_detail(
  exc: HTTPException, *, default_code: str,
) -> tuple[str, str]:
  detail = exc.detail
  if isinstance(detail, dict):
    code = str(detail.get("code") or default_code)[:128]
    message = str(detail.get("message") or "The Store listing request failed.")
  else:
    code = default_code
    message = str(detail or "The Store listing request failed.")
  return code, message[:400]


def _retryable_admission(status_code: int, code: str) -> bool:
  return (
    code in _RETRYABLE_ADMISSION_CODES
    or status_code in {408, 425, 429}
    or status_code >= 500
  )


def _journal_projection(
  journal: CommunityPublicationJournal,
) -> dict[str, Any]:
  return {
    "id": f"local-publication:{journal.id}",
    "local_app_id": journal.local_app_id,
    "status": journal.state,
    "repository": journal.repository,
    "repository_url": f"https://github.com/{quote(journal.repository, safe='/')}",
    "accepted_commit": journal.accepted_commit,
    "commit_sha": journal.source_commit_sha,
    "admission_commit_sha": journal.admission_commit_sha,
    "admission": {
      "code": journal.admission_code,
      "message": journal.admission_message,
      "status_code": journal.admission_status_code,
      "retryable": bool(journal.admission_retryable),
    },
    "created_at": journal.created_at,
    "updated_at": journal.updated_at,
  }


def _latest_local_publications() -> list[dict[str, Any]]:
  rows = sorted(
    list_publication_journals(), key=lambda row: row.updated_at, reverse=True,
  )
  return [_journal_projection(row) for row in rows]


def _merge_publication_state(
  payload: Any, local_items: list[dict[str, Any]],
) -> Any:
  if not local_items:
    return payload
  if isinstance(payload, list):
    remote_items = payload
    container: dict[str, Any] | None = None
  elif isinstance(payload, dict):
    remote_items = payload.get("items")
    if not isinstance(remote_items, list):
      remote_items = []
    container = dict(payload)
  else:
    remote_items = []
    container = {}

  local_by_app = {item["local_app_id"]: item for item in local_items}
  merged = []
  for item in remote_items:
    if not isinstance(item, dict):
      merged.append(item)
      continue
    local = local_by_app.pop(str(item.get("local_app_id") or ""), None)
    if local and _remote_publication_is_current(item, local):
      delete_publication_journal(local["local_app_id"])
      merged.append(item)
    else:
      merged.append({**item, **local} if local else item)
  local_only_count = len(local_by_app)
  merged.extend(local_by_app.values())
  if container is None:
    return merged
  container["items"] = merged
  if isinstance(container.get("total"), int):
    container["total"] += local_only_count
  return container


# The registry holds a version of these; an app's first one may still be waiting
# for review or have been turned down.
SENT_STATUSES = ("live", "in_review", "rejected")


async def _add_accepted_trees(payload: Any, db: Session) -> None:
  """Say which source tree each publication's local app holds now.

  The Store compares it with the tree of the version last sent (live, waiting
  for review, or turned down) to tell whether there is anything new to
  publish. A row without one could not be compared.
  """
  items = payload.get("items") if isinstance(payload, dict) else payload
  # By full identity: a freed app number is reused, so an old listing can
  # carry the same number as the app installed now.
  rows: dict[str, dict[str, Any]] = {}
  app_ids: set[int] = set()
  for item in items if isinstance(items, list) else []:
    if not isinstance(item, dict) or item.get("status") not in SENT_STATUSES:
      continue
    local_app_id = str(item.get("local_app_id") or "")
    match = re.match(r"app:(\d{1,15}):", local_app_id)
    if match:
      rows[local_app_id] = item
      app_ids.add(int(match.group(1)))
  if not rows:
    return
  apps = [
    app for app in db.query(models.App).filter(
      models.App.id.in_(app_ids), models.App.deleted_at.is_(None),
    )
    if _local_app_id(app) in rows
  ]
  db.close()  # Release the pooled connection before reading repositories.
  trees = await asyncio.gather(*(
    asyncio.to_thread(read_accepted_tree, app) for app in apps
  ))
  for app, tree in zip(apps, trees):
    if tree:
      rows[_local_app_id(app)]["accepted_tree_sha"] = tree


def _publication_timestamp(value: Any) -> float | None:
  try:
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
      parsed = parsed.replace(tzinfo=UTC)
    return parsed.timestamp()
  except (OSError, OverflowError, ValueError):
    return None


def _remote_publication_is_current(
  remote: dict[str, Any], local: dict[str, Any],
) -> bool:
  same_repository = (
    str(remote.get("repository") or "").casefold()
    == str(local.get("repository") or "").casefold()
  )
  review = remote.get("review")
  if (
    same_repository and isinstance(review, dict) and review.get("commit_sha")
    and review["commit_sha"] == local.get("admission_commit_sha")
  ):
    return True  # The Store has this version, even if its answer never arrived.
  if str(remote.get("status") or "").casefold() != "live":
    return False
  remote_commit = str(remote.get("commit_sha") or "").casefold()
  if same_repository and remote_commit in {
    str(local.get("commit_sha") or "").casefold(),
    str(local.get("admission_commit_sha") or "").casefold(),
  }:
    return bool(remote_commit)
  remote_updated = _publication_timestamp(remote.get("updated_at"))
  local_updated = _publication_timestamp(local.get("updated_at"))
  return (
    remote_updated is not None
    and local_updated is not None
    and remote_updated >= local_updated
  )


async def _listed_in_store(app: models.App, files: list[dict[str, str]]) -> bool:
  """Whether the Store lists this app, when its license makes that matter.

  An app the Store already lists may keep publishing under another free
  license it declares; the Host admits that update only when its listed
  revision declares the same one. A listing is this identity's publication
  of the app linked to a listed revision. Any other license never asks.
  """
  if not keeps_a_listed_license(files):
    return False
  local_app_id = _local_app_id(app)
  offset: object = 0
  while isinstance(offset, int) and offset <= 10_000:
    payload, _, _ = await _broker_result(
      "GET", f"{COMMUNITY_PREFIX}/publications",
      params={"limit": 100, "offset": offset},
    )
    if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
      return False
    if any(
      isinstance(item, dict)
      and item.get("local_app_id") == local_app_id
      and item.get("revision_id")
      for item in payload["items"]
    ):
      return True
    offset = payload.get("next_offset")
  return False


async def _payments_refusal(
  files: list[dict[str, str]],
) -> CommunityPublicationError | None:
  """Why the Store will not list this app with payments in it, or None.

  Asked before the source goes to GitHub, because the Host refuses such a
  listing only once the source is already public. No answer is a refusal of
  its own (``payments_unchecked``): an app with payments then waits rather
  than becoming public on a guess. A listing's preview says so too, but keeps
  publishing on offer: only that can tell whether GitHub already has the
  revision, and it asks again before it writes.
  """
  if not takes_payments(files):
    return None
  try:
    answer, _, _ = await community_broker.request("GET", f"{COMMUNITY_PREFIX}/payments")
  except CommunityBrokerError:
    answer = None
  allowed = answer.get("allowed") if isinstance(answer, dict) else None
  if allowed is True:
    return None
  if allowed is not False:
    return CommunityPublicationError(
      "Möbius couldn't check whether you can be paid, which an app with payments "
      "needs before it can be published. Try again in a few minutes.",
      PAYMENTS_UNCHECKED, 503,
    )
  return CommunityPublicationError(
    str(answer.get("message") or "Your apps can't take payments yet.")[:400],
    str(answer.get("code") or "payouts_required")[:128],
  )


async def _category_refusal(category: str) -> CommunityPublicationError | None:
  """Why the Store will not take this category, or None.

  Asked before the source goes to GitHub for the same reason as payments. The
  Store sends its categories with every list of apps; without them the Host
  still decides.
  """
  try:
    answer, _, _ = await community_broker.request(
      "GET", f"{COMMUNITY_PREFIX}/apps", params={"limit": 1},
    )
  except CommunityBrokerError:
    return None
  rows = answer.get("categories") if isinstance(answer, dict) else None
  known = [row["id"] for row in rows or []]
  if not known or category in known:
    return None
  return CommunityPublicationError(
    f"The Store has no category “{category}”. Choose one of: {', '.join(known)}.",
    "listing_incomplete",
  )


def _publication_journal(
  *,
  local_app_id: str,
  accepted_commit: str,
  repository_name: str,
) -> CommunityPublicationJournal | None:
  try:
    journal = read_publication_journal(local_app_id)
  except CommunityPublicationError as exc:  # a damaged saved publication
    raise HTTPException(exc.status_code, {"code": exc.code, "message": exc.detail}) from exc
  if journal is None or (
    journal.accepted_commit != accepted_commit
    or journal.repository_name != repository_name
  ):
    return None
  return journal


def _record_source_public(
  journal: CommunityPublicationJournal,
) -> None:
  journal.state = "listing_pending"
  journal.admission_code = "admission_pending"
  journal.admission_message = "The public source is waiting for Store admission."
  journal.admission_status_code = None
  journal.admission_retryable = True
  journal.updated_at = datetime.now(UTC).isoformat()
  write_publication_journal(journal)


def _record_admission_failure(
  journal: CommunityPublicationJournal,
  exc: HTTPException,
) -> tuple[str, str, bool]:
  code, message = _error_detail(exc, default_code="host_admission_failed")
  retryable = _retryable_admission(exc.status_code, code)
  journal.state = "listing_pending" if retryable else "failed"
  journal.admission_code = code
  journal.admission_message = message
  journal.admission_status_code = exc.status_code
  journal.admission_retryable = retryable
  journal.updated_at = datetime.now(UTC).isoformat()
  write_publication_journal(journal)
  return code, message, retryable


def _record_admission_success(
  journal: CommunityPublicationJournal,
) -> None:
  journal.state = "live"
  journal.admission_code = ""
  journal.admission_message = ""
  journal.admission_status_code = None
  journal.admission_retryable = False
  journal.updated_at = datetime.now(UTC).isoformat()
  write_publication_journal(journal)


def _release_proof_marker(
  *, issuer: str, subject: str, repository: str,
  parent_sha: str, manifest_path: str,
) -> str:
  material = "\n".join((
    issuer, subject, "publish", repository.casefold(), parent_sha, manifest_path,
  ))
  return "[mobius-store-proof:" + hashlib.sha256(
    material.encode("utf-8"),
  ).hexdigest()[:32] + "]"


def _local_admission_key(
  *,
  issuer: str,
  subject: str,
  local_app_id: str,
  accepted_commit: str,
  repository: str,
  source_commit_sha: str,
  manifest_path: str,
  public_identity: str,
) -> str:
  """Bind Host idempotency to the exact public-source admission intent."""
  material = "\n".join((
    issuer,
    subject,
    local_app_id,
    accepted_commit,
    repository.casefold(),
    source_commit_sha.casefold(),
    manifest_path,
    public_identity,
  ))
  return "store:publish-local:" + hashlib.sha256(
    material.encode("utf-8"),
  ).hexdigest()


@router.get("/identity", dependencies=[Depends(require_account_owner)])
async def community_identity(
  _: models.Owner = Depends(get_owner_or_app_with_manage_apps),
) -> JSONResponse:
  return await _request("GET", "/identity")


@router.get("/github-status", dependencies=[Depends(require_account_owner)])
async def community_github_status(
  _: models.Owner = Depends(store_github_owner),
) -> dict[str, Any]:
  """Expose only the local GitHub identity needed by Store journeys, and what Möbius confirms for the Store.

  Connection setup and credential details remain owned by Contribute. The
  Store inherits the already-reviewed local authority without receiving the
  token, OAuth controls, scopes, or resumable device-flow state. It is the
  owner's account, so never a guest's.
  """
  state = github_auth.read_state() or {}
  connected = bool(state.get("token"))
  return {
    "connected": connected,
    "login": str(state.get("login") or "") if connected else "",
    # store_confirm: publishing and private-share changes need the owner's sheet (store_owner_grants).
    "capabilities": {"store_confirm": True},
  }


@router.get("/apps")
async def list_community_apps(
  q: str = Query(default="", max_length=160),
  limit: int = Query(default=50, ge=1, le=100),
  offset: int = Query(default=0, ge=0, le=10_000),
  sort: Literal["updated", "trending", "installs"] = "updated",
  category: str = Query(default="", pattern=rf"^(?:{STORE_CATEGORY.pattern})?$"),
  _: models.Owner = Depends(get_owner_or_app_with_manage_apps),
) -> JSONResponse:
  """List community apps, newest update first or as a registry ranking.

  Install counts stay in the registry; a ranking returns only the order of
  apps that clear its public minimum. The registry echoes `sort`, so a client
  can tell a ranking from an older registry that ignored the parameter; the
  identity broker must also allow it (broker route epoch 10). `category` keeps
  one Store category and is echoed the same way (broker route epoch 15).
  """
  # `sort` mirrors the registry's LISTING_SORTS (mobius.you
  # services/mobius_launch/community_registry.py) and the identity broker's
  # COMMUNITY_LISTING_SORTS; extend all three together. Defaults are left
  # off the wire so the newest-first listing stays the request every broker
  # and registry version already accepts.
  return await _request(
    "GET", f"{COMMUNITY_PREFIX}/apps",
    params={
      "q": q, "limit": limit, "offset": offset,
      "sort": None if sort == "updated" else sort,
      "category": category or None,
    },
  )


@router.get("/publications", dependencies=[Depends(require_account_owner)])
async def list_community_publications(
  limit: int = Query(default=100, ge=1, le=100),
  offset: int = Query(default=0, ge=0, le=10_000),
  db: Session = Depends(get_db),
  _: models.Owner = Depends(get_owner_or_app_with_manage_apps),
) -> JSONResponse:
  """Return the current identity's durable publication lifecycle records."""
  try:
    local_items = _latest_local_publications()
  except CommunityPublicationError as exc:
    raise HTTPException(
      exc.status_code, {"code": exc.code, "message": exc.detail},
    ) from exc
  try:
    payload, status, headers = await _broker_result(
      "GET", f"{COMMUNITY_PREFIX}/publications",
      params={"limit": limit, "offset": offset},
    )
  except HTTPException as exc:
    if not local_items:
      raise
    code, message = _error_detail(exc, default_code="community_unavailable")
    return _response(
      {
        "items": local_items,
        "registry_unavailable": {
          "code": code,
          "message": message,
          "retryable": True,
        },
      },
      200,
      exc.headers or {},
    )
  merged = _merge_publication_state(payload, local_items)
  await _add_accepted_trees(merged, db)
  return _response(merged, status, headers)


@router.get("/editorial/spotlight")
async def get_editorial_spotlight(
  _: models.Owner = Depends(get_owner_or_app_with_manage_apps),
) -> JSONResponse:
  return await _request("GET", f"{COMMUNITY_PREFIX}/editorial/spotlight")


@router.get("/apps/{app_id}")
async def get_community_app(
  app_id: str,
  _: models.Owner = Depends(get_owner_or_app_with_manage_apps),
) -> JSONResponse:
  return await _request(
    "GET", f"{COMMUNITY_PREFIX}/apps/{_safe_public_id(app_id, 'App id')}",
  )


@router.get("/apps/{app_id}/reviews")
async def list_community_reviews(
  app_id: str,
  _: models.Owner = Depends(get_owner_or_app_with_manage_apps),
) -> JSONResponse:
  return await _request(
    "GET", f"{COMMUNITY_PREFIX}/apps/{_safe_public_id(app_id, 'App id')}/reviews",
  )


@router.get("/apps/{app_id}/revisions/{revision_id}")
async def get_community_revision(
  app_id: str,
  revision_id: str,
  _: models.Owner = Depends(get_owner_or_app_with_manage_apps),
) -> JSONResponse:
  return await _request(
    "GET",
    f"{COMMUNITY_PREFIX}/apps/{_safe_public_id(app_id, 'App id')}"
    f"/revisions/{_safe_public_id(revision_id, 'Revision id')}",
  )


@router.post(
  "/publications/github",
  dependencies=[Depends(reject_cross_site)],
)
async def publish_local_app_to_github(
  body: PublishLocalGitHubAppIn,
  db: Session = Depends(get_db),
  _: models.Owner = Depends(store_github_owner_control),
  idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
  principal: Principal = Depends(get_principal),
) -> JSONResponse:
  """Publish one accepted local app revision through the inherited GitHub account.

  GitHub remains the public source of truth. The partial-success journal is
  committed after that exact source becomes public and before Host admission,
  so a reload or retry can finish the listing without repeating publication.
  """
  _idempotency(idempotency_key)
  approved = await grants.spend(db, principal, grants.StoreAsk(
    operation="publish", app_id=body.app_id, repository_name=body.repository_name))
  app, token, issuer, subject = await _local_publisher(db, body.app_id)
  token = approved.token if approved else token
  try:
    async with fs_locks.source_dir_lock(str(app.source_dir)):
      accepted_commit, files = await settled.run_settled(build_public_snapshot, app)
    if approved and accepted_commit != approved.approval.version:
      raise HTTPException(409, {"code": "app_changed", "message": grants.VERSION_CHANGED})
    listed = await _listed_in_store(app, files)
    listing = await asyncio.to_thread(public_store_listing, files, listed=listed)
  except CommunityPublicationError as exc:
    raise HTTPException(
      exc.status_code, {"code": exc.code, "message": exc.detail},
    ) from exc

  before_write = functools.partial(grants.still_connected, approved)

  async def require_store_accepts() -> None:
    # Asked right before the first GitHub write: an earlier answer may no longer
    # hold, and nothing takes the source back once it is public.
    refusal = await _category_refusal(listing["category"]) or await _payments_refusal(files)
    if refusal is not None:
      raise HTTPException(
        refusal.status_code, {"code": refusal.code, "message": refusal.detail},
      )

  local_app_id = _local_app_id(app)
  async with _publication_lock(local_app_id):
    repository_name = body.repository_name.casefold()
    journal = _publication_journal(
      local_app_id=local_app_id,
      accepted_commit=accepted_commit,
      repository_name=repository_name,
    )
    if journal is not None:
      repository = journal.repository
      source_commit_sha = journal.source_commit_sha
      if (
        not re.fullmatch(r"[0-9a-f]{40}", source_commit_sha)
        or not re.fullmatch(
          r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}", repository,
        )
      ):
        raise HTTPException(
          409,
          {
            "code": "publication_journal_invalid",
            "message": "The saved publication state is incomplete. Repair it before retrying.",
          },
        )
      if journal.state == "live":
        return _response(_journal_projection(journal), 200, {})
      if journal.state == "failed" and not journal.admission_retryable:
        raise HTTPException(
          journal.admission_status_code or 409,
          {
            "code": journal.admission_code or "host_admission_failed",
            "message": journal.admission_message,
            "retryable": False,
            "publication": _journal_projection(journal),
          },
        )
    else:
      repository, source_commit_sha = await _publish_local_source(
        app=app,
        token=token,
        issuer=issuer,
        subject=subject,
        local_app_id=local_app_id,
        repository_name=body.repository_name,
        accepted_commit=accepted_commit,
        files=files,
        before_first_write=require_store_accepts,
        before_write=before_write,
      )
      journal = new_publication_journal(
        local_app_id=local_app_id,
        accepted_commit=accepted_commit,
        repository_name=repository_name,
        repository=repository,
        source_commit_sha=source_commit_sha,
      )

    host_key = _local_admission_key(
      issuer=issuer,
      subject=subject,
      local_app_id=local_app_id,
      accepted_commit=accepted_commit,
      repository=repository,
      source_commit_sha=source_commit_sha,
      manifest_path="mobius.json",
      public_identity="github",
    )
    _record_source_public(journal)
    try:
      admission_payload, admission_key = await _prepare_existing_github_revision(
        ExistingGitHubRevisionIn(
          repository=repository,
          commit_sha=source_commit_sha,
          manifest_path="mobius.json",
          public_identity="github",
        ),
        host_key,
        local_app_id=local_app_id,
        approved=approved,
      )
      journal.admission_commit_sha = str(
        (admission_payload.get("github") or {}).get("commit_sha") or "",
      ).casefold()
      _record_source_public(journal)
      before_write()
      response = await _request(
        "POST", f"{COMMUNITY_PREFIX}/apps",
        body={**admission_payload, "accepts_review": True},
        idempotency_key=admission_key,
      )
    except HTTPException as exc:
      code, message, retryable = _record_admission_failure(journal, exc)
      raise HTTPException(
        exc.status_code,
        {
          "code": code,
          "message": message,
          "retryable": retryable,
          "publication": _journal_projection(journal),
        },
        headers=exc.headers,
      ) from exc
    if response.status_code == 202:
      # It waits for the Store's review, and only mobius.you knows how that ends.
      delete_publication_journal(local_app_id)
    else:
      _record_admission_success(journal)

  response.headers["X-Mobius-Accepted-Source-Commit"] = accepted_commit
  response.headers["X-Mobius-GitHub-Repository"] = repository
  return response


class _SourceNotOnGitHub(Exception):
  """Looking for a revision reached the point where only a push would go on."""


@router.post(
  "/publications/github/find",
  dependencies=[Depends(reject_cross_site)],
)
async def find_published_source(
  body: FindPublishedSourceIn,
  db: Session = Depends(get_db),
  _: models.Owner = Depends(store_github_owner_control),
) -> dict[str, Any]:
  """Look for the accepted revision on GitHub under the name the owner gives.

  A push can reach GitHub while its reply is lost, so nothing here records that
  the source is public. Publishing would find it again, but publishing is not
  offered while the Store refuses the app's payments. This only reads GitHub,
  needs no payout answer and never asks the Store to list anything: a revision
  it finds is recorded as waiting for its listing, like any other publication
  whose source is public.
  """
  app, token, issuer, subject = await _local_publisher(db, body.app_id)
  try:
    async with fs_locks.source_dir_lock(str(app.source_dir)):
      accepted_commit, files = await settled.run_settled(build_public_snapshot, app)
  except CommunityPublicationError as exc:
    raise HTTPException(
      exc.status_code, {"code": exc.code, "message": exc.detail},
    ) from exc

  async def only_look() -> None:
    raise _SourceNotOnGitHub

  local_app_id = _local_app_id(app)
  async with _publication_lock(local_app_id):
    repository_name = body.repository_name.casefold()
    journal = _publication_journal(
      local_app_id=local_app_id,
      accepted_commit=accepted_commit,
      repository_name=repository_name,
    )
    if journal is None:
      try:
        repository, source_commit_sha = await _publish_local_source(
          app=app,
          token=token,
          issuer=issuer,
          subject=subject,
          local_app_id=local_app_id,
          repository_name=body.repository_name,
          accepted_commit=accepted_commit,
          files=files,
          before_first_write=only_look,
        )
      except _SourceNotOnGitHub:
        return {"found": False}
      except HTTPException as exc:
        # The name belongs to a repository that is not this app's.
        if exc.status_code == 409:
          return {"found": False}
        raise
      journal = new_publication_journal(
        local_app_id=local_app_id,
        accepted_commit=accepted_commit,
        repository_name=repository_name,
        repository=repository,
        source_commit_sha=source_commit_sha,
      )
      _record_source_public(journal)
    return {"found": True, "publication": _journal_projection(journal)}


async def _local_publisher(
  db: Session, app_id: int,
) -> tuple[models.App, str, str, str]:
  """The app, the GitHub token and the linked identity a publication needs."""
  app = (
    db.query(models.App)
    .filter(models.App.id == app_id, models.App.deleted_at.is_(None))
    .first()
  )
  if app is None:
    raise HTTPException(404, "App not found.")
  token = github_auth.get_token()
  if not token:
    raise HTTPException(401, "Connect GitHub in Contribute before publishing.")
  try:
    identity, _, _ = await community_broker.request("GET", "/identity")
  except CommunityBrokerError as exc:
    raise _broker_error(exc) from exc
  issuer = str(identity.get("issuer") or "") if isinstance(identity, dict) else ""
  subject = str(identity.get("subject") or "") if isinstance(identity, dict) else ""
  if not issuer or not subject:
    raise HTTPException(409, "Link a Möbius identity before publishing.")
  return app, token, issuer, subject


async def _publish_local_source(
  *,
  app: models.App,
  token: str,
  issuer: str,
  subject: str,
  local_app_id: str,
  repository_name: str,
  accepted_commit: str,
  files: list[dict[str, str]],
  before_first_write: Callable[[], Awaitable[None]],
  before_write: Callable[[], None] | None = None,
) -> tuple[str, str]:
  """Publish one accepted source tree, or reuse its managed GitHub commit.

  The caller holds the app's publication lock. A revision that is already on
  GitHub is found first; otherwise ``before_first_write`` decides whether
  anything is sent (see ``push_accepted_source``), and ``before_write`` runs
  before every write.
  """
  async with github_app_source.github_api_client(token, before_write=before_write) as github:
    user, _ = await github_app_source.github_json(github, "GET", "/user")
    pushed = await github_app_source.push_accepted_source(
      github,
      user=user,
      app=app,
      destination=github_app_source.SourceDestination(
        repository_name=repository_name,
        private=False,
        description=str(app.description or f"{app.name} for Möbius")[:350],
        issuer=issuer,
        subject=subject,
      ),
      local_app_id=local_app_id,
      accepted_commit=accepted_commit,
      files=files,
      before_first_write=before_first_write,
    )
  return pushed.repository, pushed.commit_sha


@router.get(
  "/publications/github/preview", dependencies=[Depends(require_account_owner)],
)
async def preview_local_app_publication(
  app_id: int = Query(gt=0),
  db: Session = Depends(get_db),
  _: models.Owner = Depends(get_owner_or_app_with_manage_apps),
) -> dict[str, Any]:
  """Return the exact accepted listing that the next publish would use."""
  app = (
    db.query(models.App)
    .filter(models.App.id == app_id, models.App.deleted_at.is_(None))
    .first()
  )
  if app is None:
    raise HTTPException(404, "App not found.")
  try:
    async with fs_locks.source_dir_lock(str(app.source_dir)):
      # Lenient: whatever publication would refuse becomes a checklist item,
      # so the editor always gets a draft to fix it from.
      accepted_commit, files, problems = await settled.run_settled(
        read_public_snapshot, app,
      )
    try:
      listed = await _listed_in_store(app, files)
    except HTTPException:
      # Without the Store's answer, the License item says what a new
      # listing needs; publishing asks again.
      listed = False
    payments_refusal = None
    # A revision that is already public waits for no answer: publishing it again
    # only finishes its listing.
    if takes_payments(files):
      journal = read_publication_journal(_local_app_id(app))
      if journal is None or journal.accepted_commit != accepted_commit:
        payments_refusal = await _payments_refusal(files)
    # The review is pure work on the bytes already read (decoding images,
    # scanning for metadata), so it holds no lock.
    review = await asyncio.to_thread(
      store_listing_review, files, problems, listed=listed,
      payments_refusal=payments_refusal,
    )
    async with fs_locks.source_dir_lock(str(app.source_dir)):
      await settled.run_settled(
        store_listing_source.note_what_saving_fixes,
        review["checklist"], Path(str(app.source_dir)), app,
      )
  except CommunityPublicationError as exc:
    raise HTTPException(
      exc.status_code, {"code": exc.code, "message": exc.detail},
    ) from exc
  preview_base = (
    f"/api/community/publications/github/preview/assets/{app.id}/"
    f"{accepted_commit}/"
  )
  icon = (review["listing"] or review["draft"])["icon"]
  return {
    "app_id": app.id,
    "name": app.name,
    "slug": app.slug,
    "accepted_commit": accepted_commit,
    "repository_name": app.slug,
    "icon_url": preview_base + quote(str(icon), safe="/") if icon else None,
    "asset_root": preview_base,
    "ready": review["ready"],
    "checklist": review["checklist"],
    "listing": review["listing"],
    "draft": review["draft"],
    "license_options": review["license_options"],
  }


@router.get(
  "/publications/github/preview/assets/{app_id}/{accepted_commit}/{asset_path:path}",
)
async def preview_local_app_publication_asset(
  app_id: int,
  accepted_commit: str,
  asset_path: str,
  db: Session = Depends(get_db),
) -> Response:
  """Serve immutable preview artwork from the accepted Git revision.

  Listing media is already public through the installed app asset/icon routes.
  This commit-keyed form prevents an editable worktree or icon override from
  changing the listing after the owner reviewed it.
  """
  app = (
    db.query(models.App)
    .filter(models.App.id == app_id, models.App.deleted_at.is_(None))
    .first()
  )
  if app is None or not re.fullmatch(r"[0-9a-f]{40,64}", accepted_commit):
    raise HTTPException(404, "Listing asset not found.")
  try:
    async with fs_locks.source_dir_lock(str(app.source_dir)):
      raw = await settled.run_settled(
        read_public_store_asset_bytes, app, accepted_commit, asset_path,
      )
    # Decoding and stripping work on the bytes already read, off the lock.
    content, media_type = await asyncio.to_thread(public_store_asset, raw)
  except CommunityPublicationError as exc:
    raise HTTPException(
      exc.status_code, {"code": exc.code, "message": exc.detail},
    ) from exc
  return Response(
    content,
    media_type=media_type,
    headers={
      # Commit-keyed, so immutable; private because an incomplete listing's
      # draft art must not sit in shared caches. Telling drafts apart here
      # would need the whole review, and only the owner's editor reads it.
      "Cache-Control": "private, max-age=31536000, immutable",
      "X-Content-Type-Options": "nosniff",
    },
  )


async def _prepare_existing_github_revision(
  body: ExistingGitHubRevisionIn,
  idempotency_key: str,
  *,
  local_app_id: str = "",
  approved: grants.Approved | None = None,
) -> tuple[dict[str, Any], str]:
  """The Store's admission request for one release on GitHub, after writing its release proof branch there.

  ``approved``: the owner's tap an app spent (store_owner_grants); the proof is
  written with that account's token, while it is still the connected one.
  """
  key = _idempotency(idempotency_key)
  if body.contribution_id:
    return (
      {
        "github": {
          "repository": body.repository,
          "commit_sha": body.commit_sha.lower(),
          "manifest_path": body.manifest_path,
        },
        "public_identity": body.public_identity,
        "contribution_id": body.contribution_id,
      },
      key,
    )
  if body.public_identity != "github":
    raise HTTPException(
      400, "Inherited GitHub publication uses your public GitHub identity.",
    )

  token = approved.token if approved else github_auth.get_token()
  if not token:
    raise HTTPException(401, "Connect GitHub in Contribute before publishing.")
  try:
    identity, _, _ = await community_broker.request("GET", "/identity")
  except CommunityBrokerError as exc:
    raise _broker_error(exc) from exc
  issuer = str(identity.get("issuer") or "") if isinstance(identity, dict) else ""
  subject = str(identity.get("subject") or "") if isinstance(identity, dict) else ""
  if not issuer or not subject:
    raise HTTPException(409, "Link a Möbius identity before publishing.")

  requested_repo = body.repository
  parent_sha = body.commit_sha.lower()
  async with github_app_source.github_api_client(
    token, timeout=20, before_write=functools.partial(grants.still_connected, approved),
  ) as client:
    user, _ = await github_app_source.github_json(client, "GET", "/user")
    encoded_repo = quote(requested_repo, safe="/")
    repo, _ = await github_app_source.github_json(client, "GET", f"/repos/{encoded_repo}")
    canonical_repo = str(repo.get("full_name") or "")
    if repo.get("private") is True:
      raise HTTPException(400, "The App Store can list only public repositories.")
    if (
      canonical_repo.casefold() != requested_repo.casefold()
      or (repo.get("owner") or {}).get("id") != user.get("id")
    ):
      raise HTTPException(
        403, "The connected GitHub account must own this repository.",
      )
    parent, _ = await github_app_source.github_json(
      client, "GET", f"/repos/{encoded_repo}/git/commits/{parent_sha}",
    )
    tree_sha = str((parent.get("tree") or {}).get("sha") or "").lower()
    if not re.fullmatch(r"[0-9a-f]{40}", tree_sha):
      raise HTTPException(409, "GitHub could not resolve that exact commit.")
    marker = _release_proof_marker(
      issuer=issuer, subject=subject, repository=canonical_repo,
      parent_sha=parent_sha, manifest_path=body.manifest_path,
    )
    # A declared restart gets its own proof branch: proofs are immutable and a
    # plain proof of the same commit may already back an earlier revision, so
    # neither form ever replaces the other. Retrying either form reuses its
    # own branch; a retried restart keeps the reason it was first declared
    # with. The Host-checked proof marker is the same for both.
    plain_branch = "mobius-release-" + marker[-17:-1]
    restarts_history = await _require_release_continuity(
      client, canonical_repo, parent_sha,
      restart_reason=body.history_restart_reason,
    )
    if not restarts_history and body.history_restart_reason:
      # A declared restart whose first attempt went live before its answer
      # was lost now continues its own proof: retry it in the same form, so
      # the idempotent publish names the same proof commit again.
      _, restart_status = await github_app_source.github_json(
        client, "GET",
        f"/repos/{encoded_repo}/git/ref/heads/"
        + quote(plain_branch + "-restart", safe=""),
        allow_not_found=True,
      )
      restarts_history = restart_status != 404
    branch = plain_branch + ("-restart" if restarts_history else "")
    proof_message = f"Möbius App Store release proof\n\n{marker}"
    if restarts_history:
      proof_message += "\n\n" + app_git.history_restart_message(
        body.history_restart_reason or "",
      )
    ref_path = f"/repos/{encoded_repo}/git/ref/heads/{quote(branch, safe='')}"
    ref, ref_status = await github_app_source.github_json(
      client, "GET", ref_path, allow_not_found=True,
    )
    if ref_status == 404:
      proof_commit, _ = await github_app_source.github_json(
        client, "POST", f"/repos/{encoded_repo}/git/commits",
        body={
          "message": proof_message,
          "tree": tree_sha,
          "parents": [parent_sha],
        },
      )
      proof_sha = str(proof_commit.get("sha") or "").lower()
      if not re.fullmatch(r"[0-9a-f]{40}", proof_sha):
        raise HTTPException(502, "GitHub did not return the release proof commit.")
      await github_app_source.github_json(
        client, "POST", f"/repos/{encoded_repo}/git/refs",
        body={"ref": f"refs/heads/{branch}", "sha": proof_sha},
      )
    else:
      proof_sha = str((ref.get("object") or {}).get("sha") or "").lower()
      proof_commit, _ = await github_app_source.github_json(
        client, "GET", f"/repos/{encoded_repo}/commits/{proof_sha}",
      )
      existing_message = str(
        (proof_commit.get("commit") or {}).get("message") or "",
      )
      proof_parents = {
        str(item.get("sha") or "").lower()
        for item in (proof_commit.get("parents") or []) if isinstance(item, dict)
      }
      if (
        marker not in existing_message
        or parent_sha not in proof_parents
        or app_git.declared_history_restart(existing_message).declared
        != restarts_history
      ):
        raise HTTPException(
          409, "The existing Möbius release proof branch does not match this revision.",
        )

  payload = {
    "github": {
      "repository": canonical_repo,
      "commit_sha": proof_sha,
      "manifest_path": body.manifest_path,
    },
    "public_identity": "github",
    "ownership_proof": {
      "kind": "github_commit_v1",
      "parent_sha": parent_sha,
    },
  }
  if local_app_id:
    payload["local_app_id"] = local_app_id
  return payload, key


_HISTORY_UNVERIFIED = {
  "code": "release_history_unavailable",
  "message": (
    "Möbius couldn't confirm that this release continues the app's published "
    "history, so it wasn't published. Try again in a moment."
  ),
  "retryable": True,
}


async def _previous_release_commits(repository: str) -> set[str]:
  """The commits this publisher's live listings of ``repository`` pin now.

  Read from the identity broker's publication records, every page of them.
  Anything unreadable fails closed: a release is never published unchecked
  because the previous one could not be looked up.
  """
  commits: set[str] = set()
  offset: int | None = 0
  while offset is not None:
    # A page that does not move forward, or one past the cap, would leave the
    # answer incomplete.
    if offset > 10_000:
      raise HTTPException(503, dict(_HISTORY_UNVERIFIED))
    try:
      payload, _, _ = await community_broker.request(
        "GET", f"{COMMUNITY_PREFIX}/publications",
        params={"limit": 100, "offset": offset},
      )
    except CommunityBrokerError as exc:
      raise HTTPException(503, dict(_HISTORY_UNVERIFIED)) from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
      raise HTTPException(503, dict(_HISTORY_UNVERIFIED))
    for item in payload["items"]:
      if not isinstance(item, dict):
        continue
      commit = str(item.get("commit_sha") or "").lower()
      if (
        str(item.get("status") or "").casefold() == "live"
        and str(item.get("repository") or "").casefold() == repository.casefold()
        and re.fullmatch(r"[0-9a-f]{40}", commit)
      ):
        commits.add(commit)
    next_offset = payload.get("next_offset")
    if next_offset is not None and (
      not isinstance(next_offset, int) or next_offset <= offset
    ):
      raise HTTPException(503, dict(_HISTORY_UNVERIFIED))
    offset = next_offset
  return commits


async def _github_commit(
  client: httpx.AsyncClient, encoded_repo: str, sha: str,
) -> dict[str, Any] | None:
  commit, _ = await github_app_source.github_json(
    client, "GET", f"/repos/{encoded_repo}/git/commits/{sha}",
    allow_not_found=True,
  )
  return commit


async def _release_continues_on_github(
  client: httpx.AsyncClient, encoded_repo: str, previous: str, commit: str,
) -> bool:
  """GitHub's answer to ``app_git._release_continues``, the installs' test.

  A Store release is a content-free proof commit whose single parent holds
  its tree; the next release descends from that parent, so the parent stands
  in for the proof. A previous release GitHub no longer has (its history was
  rewritten and its proof branch deleted) cannot be continued.
  """
  if previous == commit:
    return True
  released = await _github_commit(client, encoded_repo, previous)
  if released is None:
    return False
  base = previous
  parents = [
    str(item.get("sha") or "").lower()
    for item in (released.get("parents") or []) if isinstance(item, dict)
  ]
  if len(parents) == 1:
    parent = await _github_commit(client, encoded_repo, parents[0])
    released_tree = str((released.get("tree") or {}).get("sha") or "")
    if parent is not None and released_tree and released_tree == str(
      (parent.get("tree") or {}).get("sha") or "",
    ):
      base = parents[0]
  if base == commit:
    return True
  # GitHub answers 404 for histories with no common ancestor.
  compared, status = await github_app_source.github_json(
    client, "GET", f"/repos/{encoded_repo}/compare/{base}...{commit}?per_page=1",
    allow_not_found=True,
  )
  return status != 404 and str((compared or {}).get("status") or "") in {
    "ahead", "identical",
  }


async def _require_release_continuity(
  client: httpx.AsyncClient, repository: str, commit: str,
  *, restart_reason: str | None,
) -> bool:
  """Refuse a release existing installs cannot follow, unless declared.

  Installs advance only along the app's published history
  (``app_git.promote_upstream``). A release that does not descend from the
  previous one, such as one force-pushed after rewriting history, would make
  every existing install's update fail, so it is published only when the
  publisher declares the restart and why; installs then show that reason and
  let each owner choose. Returns whether this release restarts the history:
  a first listing, or a release that continues it, never does, whatever the
  request declares.
  """
  encoded_repo = quote(repository, safe="/")
  for previous in sorted(await _previous_release_commits(repository)):
    try:
      continues = await _release_continues_on_github(
        client, encoded_repo, previous, commit,
      )
    except (HTTPException, httpx.HTTPError) as exc:
      # GitHub failing to answer is not an answer: never publish unchecked.
      raise HTTPException(503, dict(_HISTORY_UNVERIFIED)) from exc
    if continues:
      continue
    if restart_reason:
      return True
    raise HTTPException(409, {
      "code": "release_history_restarted",
      "message": (
        "This release does not continue the app's published history, so "
        "existing installs can't update to it automatically. If the history "
        "was rewritten on purpose (for example to remove private data), "
        "publish again and declare a history restart with a short reason; "
        "each owner then sees that reason and chooses whether to update."
      ),
      "retryable": False,
    })
  return False


async def _publish_existing_github_revision(
  body: ExistingGitHubRevisionIn,
  idempotency_key: str,
  *,
  local_app_id: str = "",
  approved: grants.Approved | None = None,
) -> JSONResponse:
  payload, key = await _prepare_existing_github_revision(
    body, idempotency_key, local_app_id=local_app_id, approved=approved,
  )
  grants.still_connected(approved)
  return await _request(
    "POST", f"{COMMUNITY_PREFIX}/apps",
    body={**payload, "accepts_review": True},
    idempotency_key=key,
  )


@router.post(
  "/apps",
  dependencies=[Depends(reject_cross_site)],
)
async def publish_existing_github_revision(
  body: ExistingGitHubRevisionIn,
  db: Session = Depends(get_db),
  principal: Principal = Depends(get_principal),
  _: models.Owner = Depends(store_github_owner_control),
  idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> JSONResponse:
  """List a release already on GitHub in the Store; an app spends the owner's sheet for exactly this request."""
  approved = await grants.spend(db, principal, grants.StoreAsk(operation="list", revision=body.model_dump(mode="json")))
  db.close()
  return await _publish_existing_github_revision(body, _idempotency(idempotency_key), approved=approved)


@router.post(
  "/apps/{app_id}/revisions/{revision_id}/installs",
  dependencies=[Depends(reject_cross_site)],
)
async def record_community_install(
  app_id: str,
  revision_id: str,
  body: InstallReceiptIn,
  _: models.Owner = Depends(_store_owner_control),
  idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> JSONResponse:
  """Keep one exact installed revision available in the Host release cache."""
  safe_app_id = _safe_public_id(app_id, "App id")
  safe_revision_id = _safe_public_id(revision_id, "Revision id")
  return await _request(
    "POST",
    f"{COMMUNITY_PREFIX}/apps/{safe_app_id}/revisions/"
    f"{safe_revision_id}/installs",
    body=body.model_dump(), idempotency_key=_idempotency(idempotency_key),
  )


@router.put(
  "/apps/{app_id}/review",
  dependencies=[Depends(reject_cross_site)],
)
async def set_community_review(
  app_id: str,
  body: ReviewIn,
  _: models.Owner = Depends(_store_owner_control),
  idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> JSONResponse:
  return await _request(
    "PUT", f"{COMMUNITY_PREFIX}/apps/{_safe_public_id(app_id, 'App id')}/review",
    body=body.model_dump(), idempotency_key=_idempotency(idempotency_key),
  )


@router.post(
  "/apps/{app_id}/withdraw",
  dependencies=[Depends(reject_cross_site)],
)
async def withdraw_community_app(
  app_id: str,
  db: Session = Depends(get_db),
  principal: Principal = Depends(get_principal),
  _: models.Owner = Depends(_store_owner_control),
  idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> JSONResponse:
  """Withdraw a community listing the caller's linked identity published.

  Authorization is enforced by the registry against the publisher identity;
  the Store only surfaces this for a viewer's own publications. An app
  spends the owner's sheet for exactly this listing.
  """
  listing_id = _safe_public_id(app_id, "App id")
  approved = await grants.spend(db, principal, grants.StoreAsk(operation="withdraw", listing_id=listing_id))
  db.close()
  grants.still_connected(approved)
  return await _request(
    "POST",
    f"{COMMUNITY_PREFIX}/apps/{listing_id}/withdraw",
    idempotency_key=_idempotency(idempotency_key),
  )


@router.post("/submissions/next", dependencies=[Depends(reject_cross_site)])
async def next_community_submission(
  _: models.Owner = Depends(get_owner_or_app_with_store_review),
  idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> JSONResponse:
  """The app version that has waited longest for the Store's review.

  mobius.you answers only the Möbius named as the Store's reviewer.
  """
  return await _request(
    "POST", f"{COMMUNITY_PREFIX}/submissions/next",
    idempotency_key=_idempotency(idempotency_key),
  )


@router.post(
  "/submissions/{revision_id}/decision",
  dependencies=[Depends(reject_cross_site)],
)
async def decide_community_submission(
  revision_id: str,
  body: SubmissionDecisionIn,
  _: models.Owner = Depends(get_owner_or_app_with_store_review),
  idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> JSONResponse:
  """Approve or reject the exact commit the reviewer was handed."""
  return await _request(
    "POST",
    f"{COMMUNITY_PREFIX}/submissions/{_safe_public_id(revision_id, 'Version id')}/decision",
    body=body.model_dump(), idempotency_key=_idempotency(idempotency_key),
  )


@router.post("/official-apps", dependencies=[Depends(reject_cross_site)])
async def list_official_app(
  body: OfficialAppIn,
  _: models.Owner = Depends(get_owner_or_app_with_store_review),
  idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> JSONResponse:
  """List what is on ``main`` of one official app in the Store.

  mobius.you answers only the Möbius named as the Store's reviewer.
  """
  return await _request(
    "POST", f"{COMMUNITY_PREFIX}/official-apps",
    body=body.model_dump(), idempotency_key=_idempotency(idempotency_key),
  )


@router.post(
  "/editorial/assets",
  dependencies=[Depends(reject_cross_site)],
)
async def upload_editorial_asset(
  body: EditorialAssetIn,
  _: models.Owner = Depends(store_github_owner_control),
  idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> JSONResponse:
  return await _request(
    "POST", f"{COMMUNITY_PREFIX}/editorial/assets",
    body=body.model_dump(), idempotency_key=_idempotency(idempotency_key),
  )


@router.put(
  "/editorial/spotlight",
  dependencies=[Depends(reject_cross_site)],
)
async def publish_editorial_spotlight(
  body: EditorialSpotlightIn,
  _: models.Owner = Depends(store_github_owner_control),
  idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> JSONResponse:
  return await _request(
    "PUT", f"{COMMUNITY_PREFIX}/editorial/spotlight",
    body=body.model_dump(), idempotency_key=_idempotency(idempotency_key),
  )
