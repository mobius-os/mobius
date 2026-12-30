"""Reviewed contribution preparation, publication, and landing operations.

These functions own Git/repository invariants and record state transitions. The
HTTP router remains responsible for authenticating the caller and obtaining the
owner's explicit action; this module receives only an already-authorized call.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
import unicodedata
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import quote, urlparse

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app import (
  app_git,
  contribution_lifecycle as lifecycle,
  contribution_lifecycle_moves as lifecycle_moves,
  contribution_screenshots,
  contribution_staging,
  fs_locks,
  github_auth,
  git_checkout,
  github_contribution_git as _git_ops,
  models,
  settled,
)
from app.config import get_settings
from app.contribution_errors import ContributionSubmitError, push_rejected
from app.github_connection import has_full_pr_access
from app.manifest_identity import RAW_GITHUB_HOST, parse_root_manifest
from app.terminal_output import readable_output
from app.github_contribution_contract import (
  BRANCH_NAME as _BRANCH_NAME,
  GITHUB_LOGIN as _GITHUB_LOGIN,
  GITHUB_REPO as _GITHUB_REPO,
  GIT_SHA as _GIT_SHA,
  SUBMIT_TIMEOUT_SECONDS as _SUBMIT_TIMEOUT,
)
from app.contribution_records import (
  now_iso as _now_iso,
  read_record as _read_record,
  record_paths as _record_paths,
  records_dir as _records_dir,
  write_record as _write_record,
)
from app.deps import Principal


_CONTRIBUTION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_PUSH_RETRIES = 3
_PUSH_RETRY_BASE_SECONDS = 0.5
_PR_VISIBILITY_RETRIES = 3
_PR_VISIBILITY_RETRY_BASE_SECONDS = 0.5
_PUBLICATION_STAGES = frozenset({"draft", "ready"})

_PERSONAL_PUBLIC_INPUT_FIELDS = (
  "id", "type", "status", "repo", "branch", "title", "url", "number",
  "head_repository", "publication_stage", "submission_mode", "submitter",
  "plan", "quality_review",
)

log = logging.getLogger(__name__)


def stamped(
  before: dict | None, after: dict, move: lifecycle.Move, record_path: Path, *, as_dict: bool = False,
) -> dict:
  """The record a route writes: the route's own, with the engine's word and vector in engine mode.

  Every write of a contribution record's `status` goes through here. An engine refusal of a move
  that has not touched GitHub yet is the route's normal 409 with a plain reason.
  """
  try:
    return lifecycle.stamp(before, after, move, record_path)
  except lifecycle.LifecycleRefused as refused:
    detail = {"message": refused.message, "code": "lifecycle_refused"} if as_dict else refused.message
    raise HTTPException(status_code=409, detail=detail) from refused


_PREPARED_PR_ACTIONS = frozenset(("pr", "pr_update"))
# GitHub counts description characters, not UTF-8 bytes.
GITHUB_BODY_MAX_CHARS = 65_536
# The chat review card stopped being a publication surface in #1741. Claims
# and signed receipts written before that still name it; their exact action
# resumes under the Contribute control that remains.
RETIRED_CHAT_REVIEW_SUBMITTER = "chat-review-card"


def _exact_reviewed_pr_text(record: dict) -> tuple[str, str]:
  """Return GitHub text only when it can be published byte-for-byte.

  GitHub normalizes surrounding title whitespace and rejects oversized text.
  Reject those inputs during the private preflight rather than silently
  changing the review at publication time.
  """
  plan = record.get("plan") if isinstance(record.get("plan"), dict) else {}
  title = plan.get("title") if "title" in plan else record.get("title")
  body = plan.get("body_draft")
  if (
    not isinstance(title, str)
    or not title
    or title != title.strip()
    or "\n" in title
    or "\r" in title
    or "\x00" in title
    or len(title) > 256
  ):
    raise ContributionSubmitError(
      "This prepared PR has a title GitHub cannot publish exactly. Ask the "
      "agent to prepare a nonblank single-line title without surrounding "
      "whitespace.",
      code="invalid_pr_text",
    )
  if (
    not isinstance(body, str)
    or not body.strip()
    or "\x00" in body
    or len(body) > GITHUB_BODY_MAX_CHARS
  ):
    raise ContributionSubmitError(
      "This prepared PR has a body GitHub cannot publish exactly. Ask the "
      "agent to prepare a nonblank body within GitHub's size limit.",
      code="invalid_pr_text",
    )
  return title, body


def _personal_publication_input(record: dict) -> dict:
  """Canonical app-writable inputs consumed by one personal publication."""
  return {
    key: record.get(key)
    for key in _PERSONAL_PUBLIC_INPUT_FIELDS
  }


def _canonical_json_sha256(value: object) -> str:
  return hashlib.sha256(json.dumps(
    value,
    sort_keys=True,
    separators=(",", ":"),
    ensure_ascii=False,
  ).encode("utf-8")).hexdigest()


def _personal_publication_input_sha256(record: dict) -> str:
  return _canonical_json_sha256(_personal_publication_input(record))


# The exact proposal a publication confirmation approves: every personal
# publication input except the lifecycle fields a claim changes. This one list
# drives both the server digest and the capability GitHub status advertises.
PUBLICATION_APPROVAL_FIELDS = tuple(
  key for key in _PERSONAL_PUBLIC_INPUT_FIELDS
  if key not in ("status", "submitter")
)


def publication_approval_sha256(record: object) -> str:
  """Digest of the exact proposal one publication confirmation approves.

  Target, branch, reviewed base/head/diff, public text, stack links, update
  target and review. Callers send the frozen record they displayed; the server
  computes both sides, so there is one projection and one encoding.
  """
  source = record if isinstance(record, dict) else {}
  return _canonical_json_sha256({
    key: source.get(key) for key in PUBLICATION_APPROVAL_FIELDS
  })


# Settled public lifecycles a stack may carry as already-approved context.
_PUBLIC_PUBLICATION_STATUSES = frozenset({"draft", "open", "landing", "merged"})
# Journal stages that leave a push's public outcome unknown.
_UNSETTLED_PUSH_STAGES = frozenset({"push_pending", "push_ambiguous"})


def _claims_publication_phase(record: dict, phase_actions: frozenset[str]) -> bool:
  """Whether one publication operation claims this record as a new write.

  The single rule the stack claim applies and refusal certification reuses:
  a still-prepared record whose reviewed action this operation publishes.
  Other prepared actions are deferred or refused; public rows are context.
  """
  plan = record.get("plan") if isinstance(record.get("plan"), dict) else {}
  return (
    record.get("status") == "prepared"
    and str(plan.get("action") or "") in phase_actions
  )


def _plan_value(record: dict, key: str) -> str:
  plan = record.get("plan") if isinstance(record.get("plan"), dict) else {}
  return str(plan.get(key) or "").strip()


def _binds_public_pr(confirmed: dict, record: dict) -> bool:
  """Whether the confirmation already bound this row's exact public PR."""
  url, number = record.get("url"), record.get("number")
  return (
    isinstance(url, str) and bool(url)
    and isinstance(number, int) and not isinstance(number, bool)
    and number > 0
    and confirmed.get("url") == url
    and confirmed.get("number") == number
  )


def _bound_attempt_claimed(
  record: dict, confirmed: dict, submitter: str,
) -> bool:
  """Whether the ledger shows a claim of this exact bound operation.

  A claim stores the digest of every approved field plus ``submitting`` and
  its submitter. Recompute that digest from server-side values only: the bound
  fields of the confirmation and of the ledger row, with this operation's and
  the ledger's own submitter. The confirmation's lifecycle never enters it.
  """
  claimed_sha = str(record.get("personal_submit_input_sha256") or "")
  if not claimed_sha:
    return False
  submitters = {
    value for value in (submitter, record.get("submitter"))
    if isinstance(value, str) and value
  }
  for proposal in (confirmed, record):
    approval = {key: proposal.get(key) for key in PUBLICATION_APPROVAL_FIELDS}
    for claimed_by in submitters:
      if _personal_publication_input_sha256({
        **approval, "status": "submitting", "submitter": claimed_by,
      }) == claimed_sha:
        return True
  return False


def _publication_never_attempted(
  app_id: int,
  records: list[dict],
  expected: dict[str, dict],
  *,
  phase_actions: frozenset[str],
  submitter: str,
) -> bool:
  """Prove a refused confirmation's write phase was never attempted.

  This request wrote nothing. Certify the phase unsent only from server state:
  the ledger rows, server-owned attempt artifacts, and the confirmation's
  digest-bound fields. Its lifecycle fields (status, journal) are untrusted
  and may only withhold certification, never grant it.

  Every row must certify; the first that withholds makes the answer False.
  Checked in order, per row (ledger row x confirmation for that id):

  | Ledger row                        | Condition                               | Row      |
  |-----------------------------------|-----------------------------------------|----------|
  | ``submitting``                    | any                                     | withhold |
  | not ``prepared``                  | confirmation says prepared/submitting   | withhold |
  | public (draft/open/landing/merged)| this operation's claim produced it      | withhold |
  | public                            | confirmation lacks its url + number     | withhold |
  | public                            | confirmation bound that exact PR        | certify* |
  | any other non-prepared status     | any                                     | withhold |
  | prepared, in this phase (by       | pushed sha = a reviewed head, and: new  | withhold |
  | ledger or confirmed action)       | PR, or this operation's claim, or push  |          |
  |                                   | still unsettled                         |          |
  | prepared, in this phase           | otherwise (no push, or an update whose  | certify* |
  |                                   | public head predates its claim)         |          |
  | prepared, other/deferred phase    | any                                     | certify* |

  * and only if no attempt/relay artifact exists for the row (an artifact,
  or failing to check one, withholds). "This operation's claim" is
  ``_bound_attempt_claimed``: the ledger's claim digest matches the bound
  fields with ``submitting`` and this or the ledger's submitter.
  """
  return all(
    _row_never_attempted(
      app_id, record, expected.get(str(record.get("id") or "")),
      phase_actions=phase_actions, submitter=submitter,
    )
    for record in records
  )


def _row_never_attempted(
  app_id: int, record: dict, confirmed: object, *,
  phase_actions: frozenset[str], submitter: str,
) -> bool:
  """One row of ``_publication_never_attempted``'s table."""
  confirmed = confirmed if isinstance(confirmed, dict) else {}
  status = record.get("status")
  if status == "submitting" or (
    confirmed.get("status") in {"prepared", "submitting"}
    and status != "prepared"
  ):
    return False
  bound_attempt = _bound_attempt_claimed(record, confirmed, submitter)
  if status in _PUBLIC_PUBLICATION_STATUSES:
    certified = not bound_attempt and _binds_public_pr(confirmed, record)
  elif status != "prepared":
    certified = False
  else:
    certified = not _phase_push_seen(
      record, confirmed, phase_actions, bound_attempt=bound_attempt,
    )
  return certified and not _attempt_artifacts_exist(
    app_id, str(record.get("id") or ""),
  )


def _phase_push_seen(
  record: dict, confirmed: dict, phase_actions: frozenset[str], *,
  bound_attempt: bool,
) -> bool:
  """Whether a prepared row in this phase shows a push of its reviewed head
  that this operation could have made. Other-phase rows are untouched."""
  if not (
    _claims_publication_phase(record, phase_actions)
    or _plan_value(confirmed, "action") in phase_actions
  ):
    return False
  heads = {
    _plan_value(proposal, "head_sha").lower() for proposal in (confirmed, record)
  } - {""}
  pushed = str(record.get("last_submit_push_sha") or "").strip().lower()
  return bool(pushed) and pushed in heads and (
    "pr" in {_plan_value(record, "action"), _plan_value(confirmed, "action")}
    or bound_attempt
    or record.get("last_submit_stage") in _UNSETTLED_PUSH_STAGES
  )


def _attempt_artifacts_exist(app_id: int, record_id: str) -> bool:
  """Any attempt or relay artifact, or failing to check, withholds."""
  from app import contribution_runtime

  try:
    return any(path.exists() for path in (
      contribution_runtime.personal_attempt_path(app_id, record_id),
      contribution_runtime.relay_claim_path(app_id, record_id),
      contribution_runtime.relay_request_path(app_id, record_id),
    ))
  except (OSError, ValueError):
    return True


def confirmed_publication_records(
  record_ids: list[str], confirmed: list[object] | None,
) -> dict[str, dict]:
  """Index one confirmation's frozen records by exactly the requested ids.

  Every publication route binds its write to the frozen records the owner
  confirmed, so a caller that sends none is refused rather than published
  unbound.
  """
  if confirmed is None:
    raise HTTPException(
      status_code=400,
      detail={
        "code": "confirmation_required",
        "message": (
          "This send did not include the version you confirmed, so nothing "
          "was sent. Update Contribute, then confirm and send again."
        ),
      },
    )
  indexed: dict[str, dict] = {}
  for record in confirmed:
    record_id = str(record.get("id") or "") if isinstance(record, dict) else ""
    if not record_id or record_id in indexed:
      break
    indexed[record_id] = record
  else:
    if len(indexed) == len(record_ids) and set(indexed) == set(record_ids):
      return indexed
  raise HTTPException(
    status_code=400,
    detail=(
      "The confirmation must include exactly one confirmed record for each "
      "requested contribution."
    ),
  )


def _assert_publication_approval(
  *,
  app_id: int,
  records: list[dict],
  expected: dict[str, dict],
  stack: bool,
  phase_actions: frozenset[str],
  submitter: str,
) -> None:
  """Refuse publication when any confirmed record differs from the ledger.

  ``expected`` maps record id to the frozen record the owner confirmed
  (``confirmed_publication_records``). ``phase_actions`` and ``submitter``
  name the write phase the calling operation claims. This check reads only;
  callers run it before any receipt cleanup, resume, claim, ledger or public
  write.
  """
  changed = [
    str(record.get("id") or "")
    for record in records
    if publication_approval_sha256(expected.get(str(record.get("id") or "")))
       != publication_approval_sha256(record)
  ]
  if not changed:
    return
  detail = {
    "code": "approval_changed",
    "message": (
      "This contribution changed after you confirmed it, so nothing new was "
      "sent. Review the current version and confirm again."
    ),
    "not_attempted": _publication_never_attempted(
      app_id, records, expected,
      phase_actions=phase_actions, submitter=submitter,
    ),
    "changed_record_ids": changed,
  }
  if stack:
    detail["records"] = records
  else:
    detail["record"] = records[0]
  raise HTTPException(status_code=409, detail=detail)


def _publication_status(stage: str) -> str:
  """Map the explicit GitHub publication stage onto the ledger lifecycle."""
  if stage not in _PUBLICATION_STAGES:
    raise ContributionSubmitError("This pull request has an invalid publication stage.")
  return "draft" if stage == "draft" else "open"


def _require_all_clear_review(record: dict) -> None:
  """Require an agent verdict pinned to the exact immutable prepared head."""
  plan = record.get("plan") if isinstance(record.get("plan"), dict) else {}
  review = (
    record.get("quality_review")
    if isinstance(record.get("quality_review"), dict)
    else {}
  )
  try:
    _git_ops._canonical_reviewed_oid(plan.get("base_sha"), "base sha")
    head_sha = _git_ops._canonical_reviewed_oid(
      plan.get("head_sha"), "head sha",
    )
    reviewed_head_sha = _git_ops._canonical_reviewed_oid(
      review.get("reviewed_head_sha"), "quality-review head sha",
    )
    canonical = True
  except ContributionSubmitError:
    head_sha = reviewed_head_sha = ""
    canonical = False
  if (
    not canonical
    or review.get("state") != "all_clear"
    or reviewed_head_sha != head_sha
    # A verdict recorded through Contribute's review call also names the diff
    # it covered, so the same head over a different base cannot inherit it.
    or review.get("reviewed_diff_sha256") not in (None, plan.get("diff_sha256"))
  ):
    raise HTTPException(
      status_code=409,
      detail=(
        "This contribution needs a complete agent review on its exact current "
        "head before it can be sent."
      ),
    )


@dataclass(frozen=True)
class PersonalReadyTarget:
  """Exact personal-GitHub PR identity approved by one Ready action."""

  repo_path: Path
  repo: str
  number: int
  url: str
  head_repository: str
  head_branch: str
  base_branch: str
  head_sha: str

  def journal(self) -> dict:
    return {
      "version": 1,
      "repo": self.repo,
      "number": self.number,
      "url": self.url,
      "head_repository": self.head_repository,
      "head_branch": self.head_branch,
      "base_branch": self.base_branch,
      "expected_head_sha": self.head_sha,
    }


@dataclass(frozen=True)
class PublicReconciliation:
  """Authoritative exact public state for one reviewed publication retry."""

  head_repository: str
  pr_url: str | None = None
  pr_number: int | None = None
  publication_stage: str | None = None


@dataclass(frozen=True)
class PublicationHandoffIdentity:
  """Ledger-owned routing identity for one app publication handoff.

  This shape is deliberately weaker than :class:`PublicationHandoffSpec`: it
  is enough to settle an already-true connection in the private ledger, but
  never enough to install or update source.  Source and package proof stay
  mandatory for any operation that would mutate the app itself.
  """

  contribution_id: str
  target_app_id: int
  repo_slug: str
  manifest_url: str
  manifest_id: str


@dataclass(frozen=True)
class PublicationHandoffSpec(PublicationHandoffIdentity):
  """Immutable reviewed inputs for connecting one published local app."""

  source_repo: Path
  reviewed_base_sha: str
  reviewed_head_sha: str
  reviewed_source_sha: str
  diff_sha256: str
  package_digest: str
  capability_digest: str

  def pinned_manifest_url(self, merge_sha: str) -> str:
    return (
      f"https://{RAW_GITHUB_HOST}/{self.repo_slug}/{merge_sha}/mobius.json"
    )


def publication_handoff_identity(record: dict) -> PublicationHandoffIdentity:
  plan = record.get("plan") if isinstance(record.get("plan"), dict) else None
  handoff = plan.get("after_merge") if plan else None
  if (
    record.get("type") != "pr"
    or record.get("status") != "merged"
    or not isinstance(handoff, dict)
    or handoff.get("action") != "connect_app"
  ):
    raise ContributionSubmitError(
      "This contribution has no merged app publication to connect."
    )

  contribution_id = str(record.get("id") or "")
  if not _CONTRIBUTION_ID.fullmatch(contribution_id):
    raise ContributionSubmitError("This contribution record is invalid.")
  try:
    target_app_id = int(handoff.get("app_id"))
  except (TypeError, ValueError):
    raise ContributionSubmitError(
      "This publication no longer identifies an installed app."
    ) from None

  manifest_url = str(handoff.get("manifest_url") or "").strip()
  root = parse_root_manifest(manifest_url)
  if (
    root is None
    or root.owner != "mobius-os"
    or not root.repo.startswith("app-")
    or root.ref != "main"
    # Exactly the canonical spelling: no port, query, fragment or escapes.
    or manifest_url != (
      f"https://{RAW_GITHUB_HOST}/{root.owner}/{root.repo}/main/mobius.json"
    )
  ):
    raise ContributionSubmitError(
      "This publication does not use a canonical Möbius app manifest."
    )
  repo_slug = f"{root.owner}/{root.repo}"
  if str(plan.get("repo") or record.get("repo") or "") != repo_slug:
    raise ContributionSubmitError(
      "This publication manifest belongs to a different repository."
    )
  return PublicationHandoffIdentity(
    contribution_id=contribution_id,
    target_app_id=target_app_id,
    repo_slug=repo_slug,
    manifest_url=manifest_url,
    manifest_id=root.repo.removeprefix("app-"),
  )


def publication_handoff_spec(
  record: dict,
  db: Session,
) -> PublicationHandoffSpec:
  """Validate a reviewed app-publication handoff against the live app row.

  The ledger is app-writable, so it is routing data rather than authority. The
  immutable reviewed Git objects and landed equivalence witness are verified
  separately before installation; this step narrows that later proof to the
  one local app, canonical repository, and package the owner reviewed.
  """
  from app import install
  from app.app_capabilities import contract_and_digest

  identity = publication_handoff_identity(record)
  plan = record["plan"]
  target = (
    db.query(models.App)
    .filter(
      models.App.id == identity.target_app_id,
      models.App.deleted_at.is_(None),
    )
    .first()
  )
  if target is None:
    raise ContributionSubmitError(
      "The local app this publication reviewed is no longer installed."
    )

  source_repo = _safe_equivalence_source_path(plan.get("source_repo_path"))
  try:
    target_source = Path(target.source_dir).resolve()
  except (OSError, RuntimeError):
    raise ContributionSubmitError(
      "The local app source is no longer available."
    ) from None
  if source_repo != target_source:
    raise ContributionSubmitError(
      "This publication no longer points to the reviewed local app."
    )

  base_sha = str(plan.get("base_sha") or "").lower()
  head_sha = str(plan.get("head_sha") or "").lower()
  source_sha = str(plan.get("source_sha") or "").lower()
  diff_sha256 = str(plan.get("diff_sha256") or "").lower()
  if (
    not _GIT_SHA.fullmatch(base_sha)
    or not _GIT_SHA.fullmatch(head_sha)
    or not _GIT_SHA.fullmatch(source_sha)
    or not re.fullmatch(r"[0-9a-f]{64}", diff_sha256)
  ):
    raise ContributionSubmitError(
      "This older publication is missing its immutable review proof."
    )
  try:
    reviewed_tree = app_git.read_ref_tree(source_repo, head_sha)
    manifest_id, package_digest = install.package_content_digest_from_tree(
      reviewed_tree,
    )
    reviewed_manifest = json.loads(reviewed_tree["mobius.json"])
    _contract, capability_digest = contract_and_digest(reviewed_manifest)
  except (
    install.PackageContentError,
    json.JSONDecodeError,
    KeyError,
    OSError,
    RuntimeError,
    subprocess.SubprocessError,
    UnicodeDecodeError,
    ValueError,
  ) as exc:
    raise ContributionSubmitError(
      "The reviewed app package can no longer be reproduced safely."
    ) from exc

  previous_id = reviewed_manifest.get("previous_id")
  if (
    manifest_id != identity.manifest_id
    or target.slug not in {manifest_id, previous_id}
  ):
    raise ContributionSubmitError(
      "The reviewed package belongs to a different local app."
    )
  if target.manifest_url is not None:
    try:
      predecessor_source, _ = install._reviewed_predecessor_source(
        reviewed_manifest, identity.manifest_url,
      )
    except HTTPException as exc:
      raise ContributionSubmitError(str(exc.detail)) from exc
    predecessor_matches = bool(
      previous_id
      and install._catalog_identity_matches(
        target.manifest_url, predecessor_source, previous_id,
      )
    )
    if not (
      install._catalog_identity_matches(
        target.manifest_url, identity.manifest_url, manifest_id,
      )
      or predecessor_matches
    ):
      raise ContributionSubmitError(
        "This installed app is already connected to a different package."
      )

  return PublicationHandoffSpec(
    **asdict(identity),
    source_repo=source_repo,
    reviewed_base_sha=base_sha,
    reviewed_head_sha=head_sha,
    reviewed_source_sha=source_sha,
    diff_sha256=diff_sha256,
    package_digest=package_digest,
    capability_digest=capability_digest,
  )


def _require_github_access_principal(
  principal: Principal, db: Session
) -> models.Owner:
  if principal.app_id is None:
    return principal.owner
  app = (
    db.query(models.App)
    .filter(models.App.id == principal.app_id, models.App.deleted_at.is_(None))
    .first()
  )
  if not app:
    raise HTTPException(status_code=401, detail="App not found.")
  if bool(app.github_access):
    return principal.owner
  raise HTTPException(
    status_code=403,
    detail=(
      "This app needs permissions.github_access=true in its manifest "
      "to manage and read the GitHub connection on your behalf."
    ),
  )


def _validate_submit_app(
  app_id: int, principal: Principal, db: Session
) -> str | None:
  """Authorize a direct contribution submit and return the app token nonce."""
  _require_github_access_principal(principal, db)
  if principal.app_id is not None and principal.app_id != app_id:
    raise HTTPException(
      status_code=403,
      detail="An app can only submit contributions from its own storage.",
    )
  app = (
    db.query(models.App)
    .filter(models.App.id == app_id, models.App.deleted_at.is_(None))
    .first()
  )
  if not app:
    raise HTTPException(status_code=404, detail="App not found.")
  return app.token_nonce


def _recheck_submit_app(db: Session, app_id: int, expected_nonce: str | None) -> None:
  row = (
    db.query(models.App)
    .populate_existing()
    .filter(models.App.id == app_id, models.App.deleted_at.is_(None))
    .first()
  )
  if row is None or row.token_nonce != expected_nonce:
    raise HTTPException(status_code=404, detail="App not found.")


def _durable_repo_path(raw: object) -> Path:
  if not isinstance(raw, str) or not raw:
    raise ContributionSubmitError(
      "This record needs to be prepared again: it has no durable repo_path."
    )
  try:
    repo = Path(raw).resolve()
  except (OSError, RuntimeError):
    raise ContributionSubmitError("The staged repo path is invalid.")
  data_dir = Path(get_settings().data_dir).resolve()
  # A durable repo must live under one of these roots so a restart can find it.
  # "contrib" is the staging root agents use for private review worktrees.
  allowed_roots = (
    data_dir / "contrib",
    # Prepared records created before the staging-root rename still point at
    # this durable checkout. Keep it reachable for the supported upgrade
    # window; removing the path would strand reviewed owner work.
    data_dir / "contributions",
    data_dir / "apps",
    data_dir / "platform",
  )
  for root in allowed_roots:
    try:
      repo.relative_to(root)
      return repo
    except ValueError:
      continue
  raise ContributionSubmitError(
    "This prepared PR was staged outside Mobius' durable contribution folders. "
    "Ask the agent to prepare it again from /data/contrib, "
    "/data/contributions, /data/apps, or /data/platform; nothing was sent "
    "to GitHub."
  )


def _safe_repo_path(raw: object) -> Path:
  """A durable review folder whose Git state still belongs to that folder."""
  repo = _durable_repo_path(raw)
  contribution_staging.require_checkout_ownership(repo)
  return repo


def _safe_equivalence_source_path(raw: object) -> Path:
  """Durable owner source allowed to own private provenance refs.

  Installed apps and the live platform remain the ordinary sources. A direct
  primary checkout under ``/data/worktrees`` is the standalone-project
  adapter: it is durable, owner-controlled, and cannot be a disposable review
  checkout or a linked worktree masquerading as its own source.
  """
  if not isinstance(raw, str) or not raw:
    raise ContributionSubmitError(
      "This review is missing its durable source checkout."
    )
  try:
    repo = Path(raw).resolve()
  except (OSError, RuntimeError):
    raise ContributionSubmitError(
      "The contribution source path is invalid."
    ) from None
  data_dir = Path(get_settings().data_dir).resolve()
  platform = data_dir / "platform"
  apps = data_dir / "apps"
  worktrees = data_dir / "worktrees"
  standalone = repo.parent == worktrees
  if repo != platform and not repo.is_relative_to(apps) and not standalone:
    raise ContributionSubmitError(
      "The contribution source must be the live platform, an installed app, "
      "or a direct checkout under /data/worktrees."
    )
  if not app_git.is_repo(repo):
    raise ContributionSubmitError(
      "The contribution source is no longer a Git-backed project."
    )
  if standalone and app_git.primary_worktree_path(repo) is not None:
    raise ContributionSubmitError(
      "A standalone contribution source must be its primary checkout, not a "
      "linked review worktree."
    )
  return repo


def _equivalence_source_repo(record: dict) -> tuple[Path, Path] | None:
  """Return ``(durable source, review checkout)`` for one contribution.

  The review checkout is only located here, not trusted: a recorded
  ``source_repo_path`` must stay reachable after its disposable review folder
  went stale, or settling a finished PR would leave its bookkeeping behind.
  Publishing callers check the folder's ownership with ``_safe_repo_path``.
  """
  plan = record.get("plan") if isinstance(record.get("plan"), dict) else {}
  review_repo = _durable_repo_path(plan.get("repo_path"))
  raw_source_repo = plan.get("source_repo_path")
  if raw_source_repo:
    return _safe_equivalence_source_path(raw_source_repo), review_repo
  # Without a recorded source, the folder's own Git state names the source,
  # so that state must still belong to this folder.
  contribution_staging.require_checkout_ownership(review_repo)
  primary = app_git.primary_worktree_path(review_repo)
  if primary is not None:
    return _safe_equivalence_source_path(str(primary)), review_repo
  # Legacy prepared records sometimes used the live source checkout
  # directly rather than a linked worktree. It is already under the stricter
  # apps/platform allowlist, so it can safely own the witness itself.
  try:
    return _safe_equivalence_source_path(str(review_repo)), review_repo
  except ContributionSubmitError:
    return None


@dataclass(frozen=True)
class _PendingEquivalenceSpec:
  source_repo: Path
  review_repo: Path
  base_sha: str
  head_sha: str
  diff_sha256: str
  contribution_id: str
  captured_source_sha: str
  review_identity_sha256: str
  source_candidates: tuple[str, ...]
  source_projection: app_git.PublicationSourceProjection | None


_REVIEWED_SOURCE_IDENTITY_VERSION = 1


def _reviewed_source_identity(record: dict) -> str:
  """Return the canonical identity for one continuity-review envelope.

  The agent request carries this SHA-256 after reading the locked record. The
  host recomputes it while holding the record lock, then stores it only inside
  a private immutable Git ref. App-writable JSON therefore selects what the
  agent must review but cannot create publication authority by itself.

  Version 1 hashes canonical UTF-8 JSON with sorted keys and compact
  separators. The envelope freezes the fields that define source-chat
  authority, the private review verdict, and every reviewed/public PR input;
  operational mirrors such as the prepared-to-submitting lifecycle claim,
  timestamps, checks, and Autopilot state are intentionally outside it so they
  can advance without invalidating source continuity.
  """
  material = {
    "version": _REVIEWED_SOURCE_IDENTITY_VERSION,
    "record": {
      key: record.get(key)
      for key in (
        "id", "type", "repo", "title", "branch",
        "chat_id", "chat_ids", "plan", "quality_review",
      )
    },
  }
  return hashlib.sha256(json.dumps(
    material, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
  ).encode("utf-8")).hexdigest()


def _reviewed_paths_dirty(
  source_repo: Path, review_repo: Path, base_sha: str, head_sha: str,
) -> bool:
  """Whether installed working bytes differ from HEAD on a reviewed path.

  Unlistable reviewed paths count as dirty, so the proof fails closed.
  """
  paths = app_git.endpoint_diff_paths(
    review_repo, base_sha, head_sha, read_only=True,
  )
  return paths is None or app_git.worktree_dirty(source_repo, paths)


def _pending_equivalence_spec(record: dict) -> _PendingEquivalenceSpec | None:
  """Resolve the immutable inputs shared by preview and witness creation."""
  plan = record.get("plan") if isinstance(record.get("plan"), dict) else {}
  repos = _equivalence_source_repo(record)
  if repos is None:
    return None
  source_repo, review_repo = repos
  base_sha = str(plan.get("base_sha") or "")
  head_sha = str(plan.get("head_sha") or "")
  try:
    source_projection = app_git.publication_source_projection(
      plan.get("source_projection"),
      repo_slug=str(plan.get("repo") or record.get("repo") or ""),
    )
  except ValueError:
    return None
  # Older cleanup could remove a linked review worktree before the merged-state
  # poll created its durable witness. The reviewed commits remain in the live
  # repository, but only reuse it when both immutable commits still resolve.
  # A stale folder that no longer owns its Git state is never read: only the
  # durable source can stand in for it.
  review_owned = git_checkout.checkout_ownership_error(review_repo) is None
  if (
    not review_owned
    or not app_git.ref_exists(review_repo, f"{base_sha}^{{commit}}")
    or not app_git.ref_exists(review_repo, f"{head_sha}^{{commit}}")
  ) and (
    app_git.ref_exists(source_repo, f"{base_sha}^{{commit}}")
    and app_git.ref_exists(source_repo, f"{head_sha}^{{commit}}")
  ):
    review_repo = source_repo
  elif not review_owned:
    return None

  try:
    current_source = app_git.head_sha(source_repo, "HEAD")
    dirty = _reviewed_paths_dirty(source_repo, review_repo, base_sha, head_sha)
  except (OSError, RuntimeError, subprocess.SubprocessError, ValueError):
    current_source = ""
    dirty = True
  # Send must prove the source that is installed *now*. Its committed HEAD is
  # the only source-of-truth candidate. Falling back to the captured
  # preparation SHA when HEAD is unreadable would publish against stale source.
  # Dirty working bytes on a reviewed path are equally unprovable: the app
  # serves those bytes, not merely HEAD, so force them through the normal
  # commit + review path first. Another chat's uncommitted work on unrelated
  # paths does not change what the reviewed paths serve.
  candidates = (current_source,) if current_source and not dirty else ()
  return _PendingEquivalenceSpec(
    source_repo=source_repo,
    review_repo=review_repo,
    base_sha=base_sha,
    head_sha=head_sha,
    diff_sha256=str(plan.get("diff_sha256") or ""),
    contribution_id=str(record.get("id") or ""),
    captured_source_sha=str(plan.get("source_sha") or "").lower(),
    review_identity_sha256=_reviewed_source_identity(record),
    source_candidates=candidates,
    source_projection=source_projection,
  )


def _prepublication_source_continuity(
  spec: _PendingEquivalenceSpec,
  current_source_sha: str,
) -> app_git.ReviewedSourceContinuity | None:
  return app_git.prepublication_source_continuity(
    spec.source_repo,
    base_sha=spec.base_sha,
    head_sha=spec.head_sha,
    source_sha=spec.captured_source_sha,
    current_source_sha=current_source_sha,
    diff_sha256=spec.diff_sha256,
    contribution_id=spec.contribution_id,
    review_identity_sha256=spec.review_identity_sha256,
    source_projection=spec.source_projection,
  )


def _record_prepublication_source_continuity(
  record: dict,
  *,
  reviewed_through_sha: str,
  source_resolution_sha256: str | None = None,
) -> str | None:
  """Create one private continuity witness from the locked clean source."""
  spec = _pending_equivalence_spec(record)
  if (
    spec is None
    or spec.source_candidates != (reviewed_through_sha,)
  ):
    return None
  return app_git.record_prepublication_source_continuity(
    spec.source_repo,
    base_sha=spec.base_sha,
    head_sha=spec.head_sha,
    source_sha=spec.captured_source_sha,
    reviewed_through_sha=reviewed_through_sha,
    diff_sha256=spec.diff_sha256,
    contribution_id=spec.contribution_id,
    review_identity_sha256=spec.review_identity_sha256,
    review_source_dir=spec.review_repo,
    source_projection=spec.source_projection,
    source_resolution_sha256=source_resolution_sha256,
  )


def _assert_pending_equivalence_preflight(record: dict) -> str:
  """Require one read-only proof that Send can later persist as a witness."""
  spec = _pending_equivalence_spec(record)
  if spec is None:
    raise ContributionSubmitError(
      "This review is missing its durable source provenance.",
      code="missing_source_provenance",
    )
  reviewed = app_git._canonical_diff(
    spec.review_repo, spec.base_sha, spec.head_sha, read_only=True,
  )
  if reviewed is not None and hashlib.sha256(reviewed).hexdigest() != spec.diff_sha256:
    raise _git_ops.reviewed_diff_mismatch()
  for source_sha in spec.source_candidates:
    proof_mode = app_git.preview_pending_equivalent_change(
      spec.source_repo,
      base_sha=spec.base_sha,
      head_sha=spec.head_sha,
      source_sha=source_sha,
      diff_sha256=spec.diff_sha256,
      review_source_dir=spec.review_repo,
      source_projection=spec.source_projection,
    )
    if proof_mode is not None:
      return proof_mode
    continuity = _prepublication_source_continuity(spec, source_sha)
    if continuity is not None:
      return (
        "reviewed_source_resolution" if continuity.source_resolution_sha256
        else "reviewed_source_continuity"
      )
  raise ContributionSubmitError(
    "The durable source no longer proves that it contains this reviewed change.",
    code="source_provenance_mismatch",
  )


def _assert_pending_equivalence_before_publication(record: dict) -> str:
  """Prove a first push or recognize an exact public reconciliation.

  Contribution JSON is app-writable, so its ``last_submit_*`` journal can only
  select a candidate recovery; it can never authorize one. A retry skips the
  local-source proof only after GitHub itself confirms the exact reviewed
  head on the exact open PR or remote branch. A definitely rejected push has
  no ``pushed`` stage, and a forged/stale journal has no matching public proof,
  so both take the strict live-source path.
  """
  if _authoritative_public_reconciliation(record) is not None:
    return "public_reconciliation"
  return _assert_pending_equivalence_preflight(record)


def _record_pending_equivalence(record: dict) -> str | None:
  """Persist the reviewed local-history witness after the owner sends a PR.

  Linked review worktrees derive their primary live checkout automatically.
  Standalone app review clones carry an explicit ``plan.source_repo_path``;
  :mod:`app_git` copies only the verified reviewed commits into that installed
  repo before recording the witness. The current clean installed HEAD observed
  under the source lock is the only state eligible for a new witness.
  """
  spec = _pending_equivalence_spec(record)
  if spec is None:
    return None
  kwargs = {
    "base_sha": spec.base_sha,
    "head_sha": spec.head_sha,
    "diff_sha256": spec.diff_sha256,
    "contribution_id": spec.contribution_id,
    "review_source_dir": spec.review_repo,
    "source_projection": spec.source_projection,
  }
  for source_sha in spec.source_candidates:
    recorded = app_git.record_pending_equivalent_change(
      spec.source_repo, source_sha=source_sha, **kwargs,
    )
    if recorded is not None:
      app_git.discard_prepublication_source_continuity(
        spec.source_repo, spec.contribution_id,
      )
      return recorded
    continuity = _prepublication_source_continuity(spec, source_sha)
    if continuity is None:
      continue
    if continuity.source_resolution_sha256:
      recorded = app_git.record_reviewed_source_equivalence(
        spec.source_repo, witness=continuity,
      )
    else:
      recorded = app_git.record_pending_equivalent_change(
        spec.source_repo, source_sha=continuity.source_sha, **kwargs,
      )
    if recorded is not None:
      app_git.discard_prepublication_source_continuity(
        spec.source_repo, spec.contribution_id,
      )
      return recorded
  return None


async def _record_pending_equivalence_locked(
  record: dict,
  *,
  already_locked: frozenset[str] = frozenset(),
) -> str | None:
  """Serialize witness creation with an App Store source-history replay."""
  repos = await asyncio.to_thread(_equivalence_source_repo, record)
  if repos is None:
    return None
  source_repo, _review_repo = repos
  if str(source_repo) in already_locked:
    return await settled.run_settled(_record_pending_equivalence, record)
  async with fs_locks.source_dir_lock(str(source_repo)):
    return await settled.run_settled(_record_pending_equivalence, record)


def _merged_upstream_sha(record: dict, repo: Path) -> str | None:
  """Best available immutable upstream commit for a terminal merged record."""
  for value in (
    record.get("last_land_head_sha"),
    record.get("merge_commit_sha"),
    (record.get("checks") or {}).get("merge_commit_sha")
    if isinstance(record.get("checks"), dict) else None,
  ):
    candidate = str(value or "").strip().lower()
    if _GIT_SHA.fullmatch(candidate):
      return candidate
  return github_merge_commit(record, repo)


def _reads_default_branch(repo: Path, repo_slug: str, base: object) -> bool:
  """Whether the PR's base branch is the repository's default branch.

  A merge into any other branch has not landed the work, so it neither promotes
  the "already merged" marker nor connects an app. A base GitHub did not name,
  or a default branch that cannot be read, says nothing against landing.
  """
  if not isinstance(base, str) or not base:
    return True
  try:
    proc = _git_ops._gh(
      repo, "repo", "view", repo_slug, "--json", "defaultBranchRef",
      "--jq", ".defaultBranchRef.name", check=False,
    )
  except (OSError, subprocess.SubprocessError):
    return True
  default = (proc.stdout or "").strip() if proc.returncode == 0 else ""
  return not default or default == base


def github_merge_commit(record: dict, repo: Path) -> str | None:
  """GitHub's merge commit for a pull request merged into the default branch, or None.

  Asks GitHub rather than trusting the record's own SHA fields, as settling a
  personal publication does (``routes.github._personal_merge_commit``).
  """
  plan = record.get("plan") if isinstance(record.get("plan"), dict) else {}
  repo_slug = plan.get("repo") or record.get("repo")
  number = record.get("number")
  if not isinstance(repo_slug, str) or not _GITHUB_REPO.fullmatch(repo_slug):
    return None
  if not isinstance(number, int) or number <= 0:
    return None
  try:
    proc = _git_ops._gh(
      repo,
      "pr", "view", str(number),
      "-R", repo_slug,
      "--json", "state,mergeCommit,baseRefName",
      check=False,
    )
  except (OSError, subprocess.SubprocessError):
    return None
  if proc.returncode != 0:
    return None
  try:
    payload = json.loads(proc.stdout or "{}")
  except ValueError:
    return None
  merge_commit = payload.get("mergeCommit") if isinstance(payload, dict) else None
  candidate = (
    str(merge_commit.get("oid") or "").strip().lower()
    if isinstance(merge_commit, dict) and payload.get("state") == "MERGED"
    else ""
  )
  if not _GIT_SHA.fullmatch(candidate):
    return None
  return candidate if _reads_default_branch(repo, repo_slug, payload.get("baseRefName")) else None


def _mark_superseded_draft(
  record: dict, repo: Path, upstream_sha: str | None,
) -> str | None:
  """Hand the updater the live draft a merged, revised contribution replaces.

  Staging records ``source_sync.draft`` only while the live source holds an
  earlier version than the one reviewed (``diverged``); the merge commit then
  supersedes that exact draft.
  """
  sync = record.get("source_sync") if isinstance(record.get("source_sync"), dict) else {}
  draft = sync.get("draft") if sync.get("state") == "diverged" else None
  if not isinstance(draft, dict) or not upstream_sha:
    return None
  try:
    return app_git.mark_draft_superseded(
      repo,
      contribution_id=str(record.get("id") or ""),
      base_sha=str(draft.get("base_sha") or ""),
      head_sha=str(draft.get("head_sha") or ""),
      upstream_sha=upstream_sha,
      draft_ref=draft.get("ref"),
    )
  except (OSError, subprocess.SubprocessError, RuntimeError):
    log.warning("could not record a superseded draft", exc_info=True)
    return None


def _record_merged_contribution(
  record: dict, repo: Path, upstream_sha: str | None,
) -> str | None:
  """Hand the platform updater the exact bytes a merged contribution carried.

  ``plan.head_sha`` is the reviewed head the pull request carried. The update
  that brings ``upstream_sha`` retires each reviewed file whose live bytes
  are still exactly that head's, whatever form the merged version took. Only
  the live platform's updater reads these witnesses, so app contributions
  record none.
  """
  platform = Path(get_settings().data_dir).resolve() / "platform"
  plan = record.get("plan") if isinstance(record.get("plan"), dict) else {}
  number = record.get("number")
  files = plan.get("files")
  if (
    repo.resolve() != platform or not upstream_sha
    or not isinstance(number, int) or not isinstance(files, list)
  ):
    return None
  try:
    return app_git.record_merged_contribution(
      repo, number=number,
      repo_slug=str(plan.get("repo") or record.get("repo") or ""),
      head_sha=str(plan.get("head_sha") or ""), merge_sha=upstream_sha,
      paths=files, contribution_id=str(record.get("id") or ""),
    )
  except (OSError, subprocess.SubprocessError, RuntimeError):
    log.warning("could not record a merged contribution", exc_info=True)
    return None


def _settle_equivalence(record: dict, upstream_sha: str | None = None) -> str | None:
  """Promote or discard the pending witness when GitHub settles the PR."""
  plan = record.get("plan") if isinstance(record.get("plan"), dict) else {}
  repos = _equivalence_source_repo(record)
  if repos is None:
    return None
  repo, _review_repo = repos
  digest = str(plan.get("diff_sha256") or "")
  if record.get("status") == "merged":
    _mark_superseded_draft(record, repo, upstream_sha)
    _record_merged_contribution(record, repo, upstream_sha)
    equivalent = app_git.mark_equivalent_change_landed(
      repo, digest, upstream_sha=upstream_sha,
    )
    if equivalent is None and _record_pending_equivalence(record) is not None:
      equivalent = app_git.mark_equivalent_change_landed(
        repo, digest, upstream_sha=upstream_sha,
      )
    return equivalent
  if record.get("status") == "closed":
    app_git.discard_pending_equivalent_change(repo, digest)
  if record.get("status") in ("closed", "abandoned"):
    # A draft that never merged has nothing for an update to retire.
    contribution_staging.unpin_draft(repo, str(record.get("id") or ""))
  return None


_TERMINAL_RECORD_STATUSES = frozenset({
  "merged", "closed", "superseded", "commented", "abandoned",
})


def finished_record(record: dict, record_path: Path | None = None) -> bool:
  """Whether nothing of the record is left to follow or to check out.

  The status word says so. When the owning app runs the lifecycle engine (`lifecycle_writer`, read from
  the app's storage beside `record_path`) the lifecycle says so too: a discarded update is `abandoned`
  while its pull request is still public, and that PR goes on. In shadow mode, and with no path to look
  beside, the word alone decides, as it always did: the app's half of that fix is off as well, so
  keeping a checkout for a discard the app still treats as the end of the PR would be retention
  nobody can undo.
  """
  if record.get("status") not in _TERMINAL_RECORD_STATUSES:
    return False
  return lifecycle.writer_mode(record_path) != lifecycle.ENGINE or lifecycle.pr_finished(record)


def _separate_git_dir(repo: Path, git_dir: Path) -> bool:
  """Whether ``git_dir`` is ``repo``'s sibling ``git`` folder, removed with it."""
  return git_dir.name == "git" and git_dir.parent == repo.parent


def _checkout_removal_paths(repo: Path) -> tuple[Path, ...]:
  """Everything removing ``repo`` deletes: the checkout and a separate Git dir."""
  git_dir = git_checkout.linked_git_dir(repo)
  if git_dir is not None and _separate_git_dir(repo, git_dir):
    return repo, git_dir
  return (repo,)


def _staging_roots() -> tuple[Path, Path]:
  """The folders terminal cleanup may remove checkouts from."""
  data_dir = Path(get_settings().data_dir).resolve()
  return data_dir / "contrib", data_dir / "contributions"


def _staging_checkout(raw_repo: object) -> Path | None:
  """A recorded checkout path inside a staging root (not the root itself)."""
  if not isinstance(raw_repo, str) or not raw_repo:
    return None
  try:
    repo = Path(raw_repo).resolve()
  except (OSError, RuntimeError):
    return None
  roots = _staging_roots()
  return repo if any(repo != root and repo.is_relative_to(root) for root in roots) else None


def checkout_kept_for(app_id: int, record_id: str, repo: Path) -> str | None:
  """Another unfinished contribution of this app that needs the checkout ``repo``.

  Contributions can share a checkout: a follow-up PR prepared in the clone of
  the PR before it, a folder around it, or a worktree whose Git data lives in
  it. A finished one must not delete what another still needs; Contribute
  asks again about a kept checkout, so it goes once nothing needs it. Returns
  the id of the contribution it is kept for.
  """
  removed = _checkout_removal_paths(repo)
  for path in sorted(_records_dir(app_id).glob("*.json")):
    if path.stem == record_id:
      continue
    try:
      other = _read_record(path)
    except HTTPException:
      continue
    if finished_record(other, path):
      continue
    plan = other.get("plan") if isinstance(other.get("plan"), dict) else {}
    raw = plan.get("repo_path")
    if not isinstance(raw, str) or not raw:
      continue
    try:
      other_repo = Path(raw).resolve()
    except (OSError, RuntimeError):
      continue
    other_git = git_checkout.linked_git_dir(other_repo)
    # A checkout or its Git data inside what removal deletes is always kept.
    # Only an enclosing folder must itself be a real staging checkout, so a
    # stray path such as the data folder cannot keep every checkout.
    encloses = _staging_checkout(raw) is not None and any(
      gone.is_relative_to(other_repo) for gone in removed
    )
    if encloses or any(
      other_repo.is_relative_to(gone)
      or (other_git is not None and other_git.is_relative_to(gone))
      for gone in removed
    ):
      return str(other.get("id") or path.stem)
  return None


def terminal_checkout_cleanup(
  record: dict, *, app_id: int, record_id: str | None = None,
) -> tuple[bool, str | None]:
  """Remove a terminal contribution checkout; or say which open one keeps it.

  Returns whether the checkout is gone, and the id of the unfinished
  contribution it was kept for when that is why it stays.
  """
  record_name = record_id or str(record.get("id") or "")
  if not finished_record(record, _records_dir(app_id) / f"{record_name}.json"):
    return False, None
  plan = record.get("plan") if isinstance(record.get("plan"), dict) else {}
  raw_repo = plan.get("repo_path")
  # Cleanup must still handle stale folders without touching the replacement
  # checkout's administrative state; its reciprocal check below owns that case.
  repo = _durable_repo_path(raw_repo)
  recorded_repo = Path(raw_repo)
  if not recorded_repo.is_absolute() or recorded_repo != repo:
    return False, None
  data_dir = Path(get_settings().data_dir).resolve()
  roots = _staging_roots()
  if not any(repo.is_relative_to(root) for root in roots):
    return False, None
  kept_for = checkout_kept_for(app_id, record_name, repo)
  if kept_for is not None:
    return False, kept_for
  cleaned = not repo.exists() or _remove_staging_checkout(repo, data_dir)
  if cleaned and repo.parent.parent in roots:
    # The per-record folder holds only this checkout by convention. Remove it
    # once empty; anything else left there is for a person to judge.
    try:
      repo.parent.rmdir()
    except OSError:
      pass
  return cleaned, None


def _remove_staging_checkout(repo: Path, data_dir: Path) -> bool:
  """Remove one validated staging checkout through its owning Git shape."""
  marker = repo / ".git"
  if not marker.exists() or marker.is_symlink():
    return False

  # Linked worktrees and separate-git-dir checkouts both use a .git file.
  if marker.is_file():
    marker_git_dir = git_checkout.linked_git_dir(repo)
    if marker_git_dir is None:
      return False

    if _separate_git_dir(repo, marker_git_dir):
      # Delete the Git directory first. If removing the checkout then fails,
      # the next call sees its missing sibling and can finish idempotently.
      if marker_git_dir.exists():
        shutil.rmtree(marker_git_dir)
      shutil.rmtree(repo)
      return True

    # Git can recycle a pruned worktree admin slot for a newer checkout. Every
    # linked admin directory must still point back to this exact checkout.
    if not git_checkout.linked_worktree_owns_checkout(repo, marker_git_dir):
      shutil.rmtree(repo)
      return True

    common_pointer = marker_git_dir / "commondir"
    if not common_pointer.is_file() or common_pointer.is_symlink():
      return False
    try:
      raw_common_dir = common_pointer.read_text().strip()
      if not raw_common_dir:
        return False
      common_dir = Path(raw_common_dir)
      if not common_dir.is_absolute():
        common_dir = common_pointer.parent / common_dir
      common_dir = common_dir.resolve()
    except (OSError, RuntimeError):
      return False
    # /data/worktrees holds the owner's clones of ordinary GitHub projects,
    # which the GitHub adapter uses as a review worktree's primary checkout.
    common_roots = (
      data_dir / "platform",
      data_dir / "apps",
      data_dir / "contrib",
      data_dir / "contributions",
      data_dir / "worktrees",
    )
    if not any(common_dir.is_relative_to(root) for root in common_roots):
      return False

    env = dict(os.environ)
    for name in (
      "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE",
      "GIT_OBJECT_DIRECTORY", "GIT_COMMON_DIR", "GIT_NAMESPACE",
    ):
      env.pop(name, None)
    # Prepared reviews are durable owner work, so the contribution workflow
    # locks linked worktrees against an unrelated `git worktree prune`. Once a
    # record is terminal and the reciprocal admin pointer above proves this is
    # the exact disposable checkout, release that lock before removal.
    subprocess.run(
      [
        "git", f"--git-dir={common_dir}",
        "worktree", "unlock", str(repo),
      ],
      cwd=str(data_dir),
      capture_output=True,
      text=True,
      check=False,
      env=env,
    )
    removed = subprocess.run(
      [
        "git", f"--git-dir={common_dir}",
        "worktree", "remove", "--force", str(repo),
      ],
      cwd=str(data_dir),
      capture_output=True,
      text=True,
      check=False,
      env=env,
    )
    if removed.returncode != 0:
      raise ContributionSubmitError(
        "Could not clear the old review checkout for this contribution.",
        detail=readable_output(
          removed.stderr or removed.stdout or "git worktree remove failed",
        ),
      )
    return True

  # Ordinary standalone clones keep a real .git directory inside the checkout.
  shutil.rmtree(repo)
  return True


def _claim_record(
  *, app_id: int, record_id: str, db: Session, expected_nonce: str | None,
  submitter: str = "contribute-button",
  expected_action: str = "pr",
  allow_personal_resume: bool = False,
  before_claim_write: Callable[[dict, Path, bool, dict], None] | None = None,
  confirmed: dict[str, dict],
) -> tuple[dict, Path, Path]:
  record_path, diff_path = _record_paths(app_id, record_id)
  _recheck_submit_app(db, app_id, expected_nonce)
  record = _read_record(record_path)
  plan = record.get("plan")
  if not isinstance(plan, dict):
    raise HTTPException(
      status_code=409,
      detail="This older contribution needs agent review before it can submit.",
    )
  if (
    expected_action == "pr"
    and plan.get("action") == "pr_update"
    and record.get("type") == "pr"
    and record.get("status") == "prepared"
    and not isinstance(plan.get("stack"), dict)
  ):
    raise HTTPException(
      status_code=400,
      detail=(
        "This record updates an existing pull request: use Update PR "
        "(POST /api/github/contributions/<id>/<record-id>/update-existing), "
        "not submit."
      ),
    )
  if plan.get("action") != expected_action or record.get("type") != "pr":
    raise HTTPException(
      status_code=400,
      detail=(
        "Direct approval currently supports pull requests."
        if expected_action == "pr"
        else "This approval action no longer matches the prepared PR update."
      ),
    )
  resumable_successor = (
    record.get("status") == "submitting"
    and expected_action == "pr_update"
    and isinstance(plan.get("successor"), dict)
    and record.get("submitter") == submitter
  )
  resumable_personal = (
    allow_personal_resume
    and record.get("status") == "submitting"
    and expected_action in _PREPARED_PR_ACTIONS
    and record.get("submitter") in (submitter, RETIRED_CHAT_REVIEW_SUBMITTER)
  )
  if (
    record.get("status") != "prepared"
    and not resumable_successor
    and not resumable_personal
  ):
    raise HTTPException(
      status_code=409,
      detail="This contribution is no longer waiting for approval.",
    )
  if isinstance(plan.get("stack"), dict):
    raise HTTPException(
      status_code=409,
      detail=(
        "This contribution belongs to a PR stack. Review and send the complete "
        "chain together."
      ),
    )
  # Bind the claim itself to the confirmed proposal, closing the gap between
  # the route's read-only check and this exact record read.
  _assert_publication_approval(
    app_id=app_id, records=[record], expected=confirmed, stack=False,
    phase_actions=frozenset({expected_action}), submitter=submitter,
  )
  if resumable_successor or resumable_personal:
    claimed = {
      **record,
      "personal_submit_input_sha256": _personal_publication_input_sha256(record),
    }
    if before_claim_write is not None:
      before_claim_write(claimed, record_path, True, record)
    _write_record(record_path, claimed)
    return claimed, record_path, diff_path
  _require_all_clear_review(record)
  now = _now_iso()
  claimed = stamped(record, {
    **record,
    "status": "submitting",
    "submitter": submitter,
    "submit_started_at": now,
    "updated_at": now,
  }, lifecycle_moves.claim(record), record_path)
  claimed["personal_submit_input_sha256"] = (
    _personal_publication_input_sha256(claimed)
  )
  if before_claim_write is not None:
    before_claim_write(claimed, record_path, False, record)
  _write_record(record_path, claimed)
  return claimed, record_path, diff_path


def _stack_meta(record: dict) -> dict:
  plan = record.get("plan") if isinstance(record.get("plan"), dict) else {}
  stack = plan.get("stack") if isinstance(plan.get("stack"), dict) else {}
  stack_id = str(stack.get("id") or "").strip()
  if not _CONTRIBUTION_ID.match(stack_id):
    raise ContributionSubmitError(
      "This PR stack has an invalid stack id. Leave feedback so your agent "
      "can prepare it again."
    )
  try:
    position = int(stack.get("position"))
    total = int(stack.get("total"))
  except (TypeError, ValueError):
    raise ContributionSubmitError(
      "This PR stack is missing its layer positions. Leave feedback so your "
      "agent can prepare it again."
    ) from None
  if total < 2 or total > 12 or position < 1 or position > total:
    raise ContributionSubmitError(
      "A PR stack must contain between 2 and 12 ordered layers."
    )
  base_branch = _git_ops._validate_branch(stack.get("base_branch"))
  parent_record_id = str(stack.get("parent_record_id") or "").strip()
  if parent_record_id and not _CONTRIBUTION_ID.match(parent_record_id):
    raise ContributionSubmitError("This PR stack has an invalid parent record.")
  return {
    **stack,
    "id": stack_id,
    "position": position,
    "total": total,
    "base_branch": base_branch,
    "parent_record_id": parent_record_id,
  }


def _validate_stack_records(
  records: list[dict],
  *,
  allowed_actions: frozenset[str] = frozenset({"pr"}),
) -> list[dict]:
  """Validate one complete, immutable parent-to-child contribution chain.

  Publishing a new stack keeps the narrow ``pr`` default. Callers that execute
  one explicit phase may additionally admit ``pr_update`` as structural
  context; only ``prepared_actions`` are claimed by the endpoint.
  """
  if not records:
    raise ContributionSubmitError("This PR stack has no reviewed records.")
  decorated = [(record, _stack_meta(record)) for record in records]
  decorated.sort(key=lambda item: item[1]["position"])
  first_stack = decorated[0][1]
  total = first_stack["total"]
  stack_id = first_stack["id"]
  if len(decorated) != total:
    raise ContributionSubmitError(
      "This PR stack is incomplete. Review every layer together before "
      "sending it."
    )
  if [meta["position"] for _, meta in decorated] != list(range(1, total + 1)):
    raise ContributionSubmitError("This PR stack has duplicate or missing layers.")

  repo = None
  branches = set()
  previous_record = None
  previous_plan = None
  # A draft PR is already public and owner-approved; it is a valid durable
  # parent for a later private layer just like an open PR. `prepared` remains
  # the only private state this request is allowed to claim.
  allowed_statuses = {"prepared", "submitting", "draft", "open", "landing", "merged"}
  for record, meta in decorated:
    plan = record.get("plan") if isinstance(record.get("plan"), dict) else {}
    record_id = str(record.get("id") or "")
    record_repo = _git_ops._validate_repo_slug(plan.get("repo") or record.get("repo"))
    branch = _git_ops._validate_branch(plan.get("branch") or record.get("branch"))
    prefix = f"stack/{stack_id}/"
    if not branch.startswith(prefix):
      raise ContributionSubmitError(
        f"Every branch in this stack must start with {prefix}."
      )
    if branch in branches:
      raise ContributionSubmitError("Every PR stack layer needs a unique branch.")
    branches.add(branch)
    if meta["id"] != stack_id or meta["total"] != total:
      raise ContributionSubmitError("These records do not describe one PR stack.")
    if record.get("type") != "pr" or plan.get("action") not in allowed_actions:
      raise ContributionSubmitError("PR stacks can contain pull requests only.")
    if record.get("status") not in allowed_statuses:
      raise ContributionSubmitError(
        "Every stack layer must be ready, draft, open, or already merged."
      )
    if repo is None:
      repo = record_repo
    elif record_repo != repo:
      raise ContributionSubmitError("Every layer in a PR stack must target one repository.")

    if previous_record is None:
      if meta["parent_record_id"]:
        raise ContributionSubmitError("The first stack layer cannot have a parent PR.")
    else:
      if meta["parent_record_id"] != str(previous_record.get("id") or ""):
        raise ContributionSubmitError("A PR stack layer points at the wrong parent record.")
      previous_branch = _git_ops._validate_branch(
        previous_plan.get("branch") or previous_record.get("branch")
      )
      if meta["base_branch"] != previous_branch:
        raise ContributionSubmitError("A PR stack layer points at the wrong base branch.")
      # GitHub may retarget/rebase an already-public child after its parent
      # merges. Preserve that settled history in the stack, but require exact
      # reviewed ancestry at every still-private edge.
      if (
        record.get("status") == "prepared" and
        str(plan.get("base_sha") or "") != str(previous_plan.get("head_sha") or "")
      ):
        raise ContributionSubmitError(
          "A PR stack layer is not based on its reviewed parent commit."
        )
    previous_record = record
    previous_plan = plan

  # Keep the validated metadata beside each record for callers without
  # changing the stored ledger shape.
  return [{"record": record, "stack": meta} for record, meta in decorated]


def _claim_stack_records(
  *,
  app_id: int,
  record_ids: list[str],
  db: Session,
  expected_nonce: str | None,
  allowed_actions: frozenset[str] = frozenset({"pr"}),
  prepared_actions: frozenset[str] | None = None,
  deferred_prepared_actions: frozenset[str] = frozenset(),
  submitter: str = "contribute-stack-button",
  already_detail: str = "Every PR in this stack has already been submitted.",
  before_claim_write: Callable[[dict, Path, bool, dict], None] | None = None,
  confirmed: dict[str, dict],
) -> list[dict]:
  """Claim only the current public phase of one complete reviewed stack.

  ``deferred_prepared_actions`` remain byte-for-byte prepared. They are still
  validated as part of the ordered chain but receive no attempt owner and no
  public authority from this call.
  """
  if not 2 <= len(record_ids) <= 12 or len(set(record_ids)) != len(record_ids):
    raise HTTPException(
      status_code=400,
      detail="Choose one complete PR stack of 2 to 12 unique records.",
    )
  _recheck_submit_app(db, app_id, expected_nonce)
  rows = []
  for record_id in record_ids:
    record_path, diff_path = _record_paths(app_id, record_id)
    record = _read_record(record_path)
    if str(record.get("id") or "") != record_id:
      raise HTTPException(status_code=409, detail="A stack record id changed.")
    rows.append({
      "record": record,
      "record_path": record_path,
      "diff_path": diff_path,
    })
  try:
    validated = _validate_stack_records(
      [row["record"] for row in rows],
      allowed_actions=allowed_actions,
    )
  except ContributionSubmitError as exc:
    raise HTTPException(status_code=409, detail=exc.message) from exc
  claimable_actions = (
    prepared_actions if prepared_actions is not None else allowed_actions
  )
  private_actions = [
    str((item["record"].get("plan") or {}).get("action") or "")
    for item in validated
    if item["record"].get("status") in {"prepared", "submitting"}
  ]
  if private_actions:
    phase_action = private_actions[0]
    saw_create = False
    for action in private_actions:
      if action == "pr":
        saw_create = True
      elif action == "pr_update" and saw_create:
        raise HTTPException(
          status_code=409,
          detail=(
            "An existing pull-request update cannot follow a new private "
            "stack layer."
          ),
        )
    if phase_action not in claimable_actions:
      raise HTTPException(
        status_code=409,
        detail="A private stack layer is prepared for a different public action.",
      )
  by_id = {row["record"]["id"]: row for row in rows}
  for item in validated:
    if item["record"].get("status") == "prepared":
      plan = item["record"].get("plan") or {}
      action = str(plan.get("action") or "")
      if action in deferred_prepared_actions:
        continue
      if action not in claimable_actions:
        raise HTTPException(
          status_code=409,
          detail="A private stack layer is prepared for a different public action.",
        )
      _require_all_clear_review(item["record"])
  # Every confirmed layer and its linked context must still be the confirmed
  # proposal before the first claim write.
  _assert_publication_approval(
    app_id=app_id,
    records=[row["record"] for row in rows],
    expected=confirmed,
    stack=True,
    phase_actions=claimable_actions,
    submitter=submitter,
  )
  now = _now_iso()
  # Every layer is judged before the first is written: a layer the engine
  # refuses leaves the whole stack exactly as it was.
  claims = {
    record_id: stamped(row["record"], {
      **row["record"],
      "status": "submitting",
      "submitter": submitter,
      "submit_started_at": now,
      "updated_at": now,
    }, lifecycle_moves.claim(row["record"], "claim_stack"), row["record_path"])
    for record_id, row in by_id.items()
    if _claims_publication_phase(row["record"], claimable_actions)
  }
  ordered = []
  for item in validated:
    row = by_id[item["record"]["id"]]
    record = row["record"]
    resumed = record.get("status") == "submitting"
    if record["id"] in claims:
      record = claims[record["id"]]
      record["personal_submit_input_sha256"] = (
        _personal_publication_input_sha256(record)
      )
      if before_claim_write is not None:
        before_claim_write(record, row["record_path"], False, row["record"])
      _write_record(row["record_path"], record)
    elif resumed and before_claim_write is not None:
      before_claim_write(record, row["record_path"], True, row["record"])
    ordered.append({
      **row, "record": record, "stack": item["stack"], "resumed": resumed,
    })
  if not any(row["record"].get("status") == "submitting" for row in ordered):
    raise HTTPException(
      status_code=409,
      detail=already_detail,
    )
  return ordered


def _claim_stack_landing(
  *,
  app_id: int,
  record_ids: list[str],
  db: Session,
  expected_nonce: str | None,
) -> tuple[list[dict], str]:
  """Claim a new landing or reopen its durable journal for reconciliation."""
  if not 2 <= len(record_ids) <= 12 or len(set(record_ids)) != len(record_ids):
    raise HTTPException(
      status_code=400,
      detail="Choose one complete PR stack of 2 to 12 unique records.",
    )
  _recheck_submit_app(db, app_id, expected_nonce)
  rows = []
  for record_id in record_ids:
    record_path, diff_path = _record_paths(app_id, record_id)
    record = _read_record(record_path)
    if str(record.get("id") or "") != record_id:
      raise HTTPException(status_code=409, detail="A stack record id changed.")
    rows.append({
      "record": record,
      "record_path": record_path,
      "diff_path": diff_path,
    })
  try:
    validated = _validate_stack_records([row["record"] for row in rows])
  except ContributionSubmitError as exc:
    raise HTTPException(status_code=409, detail=exc.message) from exc
  statuses = {item["record"].get("status") for item in validated}
  by_id = {row["record"]["id"]: row for row in rows}
  ordered = [
    {**by_id[item["record"]["id"]], "stack": item["stack"]}
    for item in validated
  ]
  if statuses == {"merged"}:
    targets = {
      (
        item["record"].get("last_land_target_branch"),
        item["record"].get("last_land_head_sha"),
      )
      for item in validated
    }
    if (
      any(
        item["record"].get("last_land_mode") != "atomic-fast-forward"
        for item in validated
      )
      or len(targets) != 1
    ):
      raise HTTPException(
        status_code=409,
        detail="This pull request stack is already settled.",
      )
    return ordered, "merged"
  if statuses.issubset({"landing", "merged"}) and "landing" in statuses:
    # Marking a successful multi-record landing is intentionally idempotent but
    # cannot be one filesystem transaction. A process exit between record
    # writes leaves a truthful merged/landing mix; keep reconciling the shared
    # pre-push journal instead of stranding the stack.
    return ordered, "recover"
  if statuses.issubset({"open", "landing"}) and "landing" in statuses:
    # The same partial-write window exists while first claiming the stack or
    # reopening it after a proven pre-push failure. Complete the saved claim,
    # then let upstream-ref reconciliation decide whether to settle or reopen.
    # The journal values must still match the reviewed chain exactly.
    target_branch = validated[0]["stack"]["base_branch"]
    expected_base = str(
      (validated[0]["record"].get("plan") or {}).get("base_sha") or ""
    )
    landed_sha = str(
      (validated[-1]["record"].get("plan") or {}).get("head_sha") or ""
    )
    expected_journal = (target_branch, expected_base, landed_sha)
    if (
      not _GIT_SHA.match(expected_base)
      or not _GIT_SHA.match(landed_sha)
      or any(
        item["record"].get("status") == "landing"
        and (
          str(item["record"].get("land_target_branch") or ""),
          str(item["record"].get("land_expected_base_sha") or ""),
          str(item["record"].get("land_head_sha") or ""),
        ) != expected_journal
        for item in validated
      )
    ):
      raise HTTPException(
        status_code=409,
        detail=(
          "This stack has a partial landing journal that no longer matches "
          "the reviewed chain. Refresh Contribute before trying again."
        ),
      )
    started_at = next(
      (
        str(item["record"].get("land_started_at"))
        for item in validated
        if item["record"].get("land_started_at")
      ),
      _now_iso(),
    )
    now = _now_iso()
    repaired = []
    for row in ordered:
      record = {
        **row["record"],
        "status": "landing",
        "land_started_at": started_at,
        "land_target_branch": target_branch,
        "land_expected_base_sha": expected_base,
        "land_head_sha": landed_sha,
        "updated_at": now,
      }
      record.pop("last_land_error", None)
      record = stamped(row["record"], record, lifecycle_moves.land_started(), row["record_path"])
      _write_record(row["record_path"], record)
      repaired.append({**row, "record": record})
    return repaired, "recover"
  if statuses != {"open"}:
    raise HTTPException(
      status_code=409,
      detail=(
        "Every pull request in this stack must be open before it can land. "
        "Refresh Contribute and try again."
      ),
    )

  claimed = []
  now = _now_iso()
  target_branch = validated[0]["stack"]["base_branch"]
  expected_base = str((validated[0]["record"].get("plan") or {}).get("base_sha") or "")
  landed_sha = str((validated[-1]["record"].get("plan") or {}).get("head_sha") or "")
  if not _GIT_SHA.match(expected_base) or not _GIT_SHA.match(landed_sha):
    raise HTTPException(
      status_code=409,
      detail="This stack has no complete reviewed landing journal. Prepare it again.",
    )
  for row in ordered:
    record = {
      **row["record"],
      "status": "landing",
      "land_started_at": now,
      "land_target_branch": target_branch,
      "land_expected_base_sha": expected_base,
      "land_head_sha": landed_sha,
      "updated_at": now,
    }
    record.pop("last_land_error", None)
    record = stamped(row["record"], record, lifecycle_moves.land_started(), row["record_path"])
    _write_record(row["record_path"], record)
    claimed.append({**row, "record": record})
  return claimed, "new"


def _landing_journal(rows: list[dict]) -> tuple[str, str, str]:
  """Return one consistent durable landing intent from claimed records."""
  journals = {
    (
      str(row["record"].get("land_target_branch") or ""),
      str(row["record"].get("land_expected_base_sha") or ""),
      str(row["record"].get("land_head_sha") or ""),
    )
    for row in rows
  }
  if len(journals) != 1:
    raise ContributionSubmitError(
      "This landing journal is incomplete. Nothing new was pushed; refresh Contribute."
    )
  target_branch, expected_base, landed_sha = journals.pop()
  if (
    not target_branch
    or not _GIT_SHA.match(expected_base)
    or not _GIT_SHA.match(landed_sha)
  ):
    raise ContributionSubmitError(
      "This landing journal is invalid. Nothing new was pushed; refresh Contribute."
    )
  return _git_ops._validate_branch(target_branch), expected_base, landed_sha


def _reconcile_stack_landing(rows: list[dict]) -> tuple[str, str]:
  """Resolve a previously claimed landing without ever issuing another push."""
  currents = [_read_record(row["record_path"]) for row in rows]
  if all(current.get("status") == "merged" for current in currents):
    target = str(currents[0].get("last_land_target_branch") or "")
    head = str(currents[0].get("last_land_head_sha") or "")
    return _git_ops._validate_branch(target), head
  if any(current.get("status") not in {"landing", "merged"} for current in currents):
    raise ContributionSubmitError(
      "This landing changed while it was being recovered. Refresh Contribute."
    )
  live_rows = [
    {**row, "record": current}
    for row, current in zip(rows, currents, strict=True)
  ]
  target_branch, expected_base, landed_sha = _landing_journal(live_rows)
  first_plan = live_rows[0]["record"].get("plan") or {}
  upstream_repo = _git_ops._validate_repo_slug(
    first_plan.get("repo") or live_rows[0]["record"].get("repo")
  )
  repo = _safe_repo_path(first_plan.get("repo_path"))
  actual = _git_ops._upstream_branch_sha(repo, upstream_repo, target_branch)
  if actual == landed_sha:
    return target_branch, landed_sha
  if actual == expected_base:
    raise ContributionSubmitError(
      "The earlier landing stopped before changing upstream. The stack is open again."
    )
  if actual is None:
    raise ContributionSubmitError(
      "GitHub has not yet confirmed whether the saved landing completed. "
      "The recovery journal is still intact; check again shortly.",
      status_code=503,
      code="landing_unconfirmed",
    )
  raise ContributionSubmitError(
    f"Upstream {target_branch} changed while the earlier landing was unresolved. "
    "Nothing was overwritten; refresh the stack before trying again."
  )


def _mark_stack_land_failure(rows: list[dict], message: str) -> list[dict]:
  snapshots = []
  now = _now_iso()
  for row in rows:
    current = _read_record(row["record_path"])
    if current.get("status") == "landing":
      current = stamped(current, {
        **current,
        "status": "open",
        "last_land_error": message,
        "updated_at": now,
      }, lifecycle_moves.land_released(), row["record_path"])
      _write_record(row["record_path"], current)
    snapshots.append(current)
  return snapshots


def _mark_stack_land_success(
  rows: list[dict], *, target_branch: str, landed_sha: str,
) -> list[dict]:
  currents = [_read_record(row["record_path"]) for row in rows]
  settled = [
    current.get("status") == "merged"
    and current.get("last_land_target_branch") == target_branch
    and current.get("last_land_head_sha") == landed_sha
    for current in currents
  ]
  if all(settled):
    return currents
  if any(
    current.get("status") != "landing" and not is_settled
    for current, is_settled in zip(currents, settled, strict=True)
  ):
    raise ContributionSubmitError(
      "This PR stack changed while it was landing. Refresh Contribute."
    )
  snapshots = []
  now = _now_iso()
  for row, current, is_settled in zip(rows, currents, settled, strict=True):
    if is_settled:
      snapshots.append(current)
      continue
    landed = {
      **current,
      "status": "merged",
      "merged_at": now,
      "landed_at": now,
      "last_land_mode": "atomic-fast-forward",
      "last_land_target_branch": target_branch,
      "last_land_head_sha": landed_sha,
      "updated_at": now,
    }
    landed.pop("last_land_error", None)
    current = stamped(current, landed, lifecycle_moves.land_settled(), row["record_path"])
    _write_record(row["record_path"], current)
    snapshots.append(current)
  return snapshots


def _mark_submit_failure(
  *,
  app_id: int,
  record_path: Path,
  message: str,
  record_patch: dict | None = None,
  code: str = "",
  detail: str = "",
) -> dict | None:
  try:
    record = _read_record(record_path)
  except HTTPException:
    return None
  if record.get("status") != "submitting":
    return record
  next_record = {
    **record,
    **(record_patch or {}),
    "status": "prepared",
    "last_submit_error": message,
    "updated_at": _now_iso(),
  }
  # The diagnostic belongs to exactly one attempt. Carrying a previous
  # transcript next to a new message would explain the wrong failure.
  if detail:
    next_record["last_submit_error_detail"] = detail
  else:
    next_record.pop("last_submit_error_detail", None)
  effective_code = code or str(
    (record_patch or {}).get("last_submit_error_code") or ""
  )
  if effective_code:
    next_record["last_submit_error_code"] = effective_code
  else:
    next_record.pop("last_submit_error_code", None)
  next_record = stamped(record, next_record, lifecycle_moves.send_failed(record, next_record), record_path)
  _write_record(record_path, next_record)
  return next_record


def _note_submit_unconfirmed(
  *, record_path: Path, message: str, record_patch: dict,
  code: str, detail: str,
) -> dict:
  """Keep one already-authorized public action resumable after ambiguity."""
  record = _read_record(record_path)
  if record.get("status") != "submitting":
    return record
  next_record = {
    **record,
    **record_patch,
    "status": "submitting",
    "last_submit_error": message,
    "last_submit_error_code": code or "update_unconfirmed",
    "updated_at": _now_iso(),
  }
  if detail:
    next_record["last_submit_error_detail"] = detail
  else:
    next_record.pop("last_submit_error_detail", None)
  next_record = stamped(record, next_record, lifecycle_moves.update_unconfirmed(record), record_path)
  _write_record(record_path, next_record)
  return next_record


def _mark_submit_success(
  *,
  record_path: Path,
  record: dict,
  pr_url: str,
  number: int | None,
  record_patch: dict | None = None,
) -> dict:
  now = _now_iso()
  publication_stage = str(
    (record_patch or {}).get("publication_stage") or "draft"
  )
  next_record = {
    **record,
    **(record_patch or {}),
    "status": _publication_status(publication_stage),
    "publication_stage": publication_stage,
    "url": pr_url,
    "updated_at": now,
    "submitted_at": now,
  }
  if number is not None:
    next_record["number"] = number
  next_record.pop("last_submit_error", None)
  next_record.pop("last_submit_error_detail", None)
  next_record.pop("last_submit_error_code", None)
  # Only the Send that opened this PR over an overlap may say it conflicts.
  if not (record_patch or {}).get("last_submit_upstream_conflict"):
    next_record.pop("last_submit_upstream_conflict", None)
  next_record = stamped(record, next_record, lifecycle_moves.pr_created(next_record), record_path)
  _write_record(record_path, next_record)
  return next_record


def _mark_existing_pr_update_success(
  *,
  record_path: Path,
  record: dict,
  pr_url: str,
  number: int,
  record_patch: dict | None = None,
) -> dict:
  """Settle an owner-approved update of an already-open PR.

  Standalone and stack-root updates remain fast-forward-only. A reviewed stack
  child may instead be restacked under exact public-head and parent leases.

  Keep the original submission timestamp: this action updates one existing
  public request rather than opening a new one. The reviewed update timestamp
  gives the ledger an exact lifecycle witness without inventing a second PR.
  """
  now = _now_iso()
  publication_stage = str(
    (record_patch or {}).get("publication_stage")
    or record.get("publication_stage")
    or "ready"
  )
  next_record = {
    **record,
    **(record_patch or {}),
    "status": _publication_status(publication_stage),
    "publication_stage": publication_stage,
    "url": pr_url,
    "number": number,
    "updated_at": now,
    "last_updated_pr_at": now,
  }
  next_record.pop("last_submit_error", None)
  next_record.pop("last_submit_error_detail", None)
  next_record.pop("last_submit_error_code", None)
  # An update publishes only after it merges cleanly with upstream.
  next_record.pop("last_submit_upstream_conflict", None)
  next_record = stamped(record, next_record, lifecycle_moves.pr_updated(), record_path)
  _write_record(record_path, next_record)
  return next_record


def _mark_stack_submit_failure(
  rows: list[dict],
  message: str,
  *,
  failed_id: str | None = None,
  record_patch: dict | None = None,
  code: str = "",
  detail: str = "",
) -> list[dict]:
  snapshots = []
  for row in rows:
    current = _read_record(row["record_path"])
    if current.get("status") == "submitting":
      is_failed = current.get("id") == failed_id
      patch = record_patch if is_failed else None
      current = _mark_submit_failure(
        app_id=0,
        record_path=row["record_path"],
        message=message,
        record_patch=patch,
        code=code if is_failed else "",
        # Only the layer that actually failed owns the transcript; the
        # siblings were stopped, not rejected.
        detail=detail if is_failed else "",
      ) or current
    snapshots.append(current)
  return snapshots


def _stack_record_snapshots(rows: list[dict]) -> list[dict]:
  return [_read_record(row["record_path"]) for row in rows]


def _parse_pr_number(url: str) -> int | None:
  m = re.search(r"/pull/(\d+)(?:$|[/?#])", url)
  return int(m.group(1)) if m else None


# What JavaScript's String.prototype.trim removes, so the backend and the
# Contribute card agree on which labels are blank (Python's strip differs).
_JS_TRIM_CHARS = (
  "\t\n\v\f\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006"
  "\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
)
PR_LABEL_MAX_UTF16 = 50


def pr_label_has_hidden_characters(label: str) -> bool:
  """A control/format character or non-ASCII whitespace renders invisibly."""
  return any(
    unicodedata.category(char) in {"Cc", "Cf"}
    or (char.isspace() and char != " ")
    for char in label
  )


def _utf16_length(text: str) -> int:
  # The card measures String.length: UTF-16 code units, not code points.
  return len(text.encode("utf-16-le")) // 2


def _reviewed_pr_labels(plan: dict) -> list[str]:
  """Return only the two labels the owner could see in Contribute review."""
  raw = plan.get("labels")
  if not isinstance(raw, list):
    return []
  # Mirror Contribute's review surface: it filters malformed/blank values,
  # trims them, and then shows at most two. Security validation and duplicate
  # folding happen only after that visibility boundary, so an unseen third
  # label can never replace a visible-but-unusable one at submit time.
  visible = []
  for value in raw:
    if not isinstance(value, str):
      continue
    label = value.strip(_JS_TRIM_CHARS)
    if not label:
      continue
    visible.append(label)
    if len(visible) == 2:
      break
  labels = []
  seen = set()
  for label in visible:
    folded = label.casefold()
    if (
      _utf16_length(label) > PR_LABEL_MAX_UTF16
      or pr_label_has_hidden_characters(label)
      or folded in seen
    ):
      continue
    seen.add(folded)
    labels.append(label)
  return labels


def _apply_reviewed_pr_labels(
  repo: Path,
  upstream_repo: str,
  number: int | None,
  labels: list[str],
) -> dict:
  """Best-effort add reviewed labels that already exist in the target repo.

  Labeling is deliberately secondary to PR creation: a missing repository
  label, permission restriction, or transient API failure must not turn an
  already-open pull request into an apparent failed submission. The outcome is
  persisted so the review never claims an unavailable label was applied.
  """
  if not labels:
    return {}
  patch = {
    "last_submit_labels_requested": labels,
    "last_submit_labels_applied": [],
  }
  if number is None:
    return {
      **patch,
      "last_submit_labels_note": "GitHub did not return a PR number for labeling.",
    }

  try:
    available = _git_ops._gh(
      repo,
      "api", "--paginate",
      f"repos/{upstream_repo}/labels?per_page=100",
      "--jq", ".[].name",
      check=False,
    )
  except subprocess.TimeoutExpired:
    return {
      **patch,
      "last_submit_labels_note": (
        "Timed out while checking repository labels; the pull request is "
        "open without confirmed labels."
      ),
    }
  except OSError:
    return {
      **patch,
      "last_submit_labels_note": (
        "Could not start the GitHub label lookup; the pull request is open "
        "without confirmed labels."
      ),
    }
  if available.returncode != 0:
    return {
      **patch,
      "last_submit_labels_note": (
        "Could not verify the repository labels; the pull request is open "
        "without confirmed labels."
      ),
    }
  by_name = {}
  for raw_name in (available.stdout or "").splitlines():
    name = raw_name.strip()
    if name:
      by_name[name.casefold()] = name
  applicable = [by_name[label.casefold()] for label in labels
                if label.casefold() in by_name]
  missing = [label for label in labels if label.casefold() not in by_name]
  if not applicable:
    return {
      **patch,
      "last_submit_labels_missing": missing,
      "last_submit_labels_note": "The reviewed labels do not exist in this repository.",
    }

  try:
    applied = _git_ops._gh(
      repo,
      "api", "--method", "POST",
      f"repos/{upstream_repo}/issues/{number}/labels",
      *(part for label in applicable for part in ("-f", f"labels[]={label}")),
      check=False,
    )
  except subprocess.TimeoutExpired:
    return {
      **patch,
      "last_submit_labels_missing": missing,
      "last_submit_labels_note": (
        "Timed out while applying reviewed labels; the pull request is open, "
        "but GitHub did not confirm the label result."
      ),
    }
  except OSError:
    return {
      **patch,
      "last_submit_labels_missing": missing,
      "last_submit_labels_note": (
        "Could not start the GitHub label update; the pull request is open "
        "without confirmed labels."
      ),
    }
  if applied.returncode != 0:
    return {
      **patch,
      "last_submit_labels_missing": missing,
      "last_submit_labels_note": (
        "GitHub did not confirm these labels were applied; the pull request "
        "is still open."
      ),
    }
  result = {
    **patch,
    "last_submit_labels_applied": applicable,
  }
  if missing:
    result["last_submit_labels_missing"] = missing
    result["last_submit_labels_note"] = "Some reviewed labels no longer exist."
  return result


def _find_existing_pr(
  repo: Path,
  upstream_repo: str,
  login: str,
  branch: str,
  *,
  expected_head_sha: str,
  base_branch: str | None = None,
  same_repo: bool = False,
) -> str | None:
  if not _GIT_SHA.match(str(expected_head_sha or "")):
    return None
  # `gh pr create --head` accepts owner:branch for a fork, but `gh pr list
  # --head` only matches the branch name. Passing owner:branch here returns an
  # empty list even when GitHub's create response says that exact PR already
  # exists. Query by branch, then prove the expected repository owner and
  # pushed commit from the returned metadata.
  expected_owner = upstream_repo.split("/", 1)[0] if same_repo else login
  args = [
    "pr", "list",
    "-R", upstream_repo,
    "--head", branch,
  ]
  if base_branch:
    args.extend(("--base", _git_ops._validate_branch(base_branch)))
  args.extend((
    "--state", "open",
    "--json", "url,headRefName,headRefOid,headRepositoryOwner",
    "--limit", "10",
  ))
  # A successful branch update can precede the matching PR metadata by a few
  # seconds. Repeat only this read-only exact-head proof; never repeat the push
  # or PR creation that led here.
  for attempt in range(_PR_VISIBILITY_RETRIES):
    try:
      proc = _git_ops._gh(
        repo,
        *args,
        check=False,
      )
    except (subprocess.TimeoutExpired, OSError):
      proc = None
    rows = None
    if proc is not None and proc.returncode == 0:
      try:
        rows = json.loads(proc.stdout or "[]")
      except ValueError:
        pass
    if isinstance(rows, list):
      for row in rows:
        if not isinstance(row, dict):
          continue
        owner = row.get("headRepositoryOwner")
        owner_login = owner.get("login") if isinstance(owner, dict) else ""
        if str(owner_login or "").casefold() != expected_owner.casefold():
          continue
        if str(row.get("headRefName") or "") != branch:
          continue
        if str(row.get("headRefOid") or "") != expected_head_sha:
          continue
        url = row.get("url")
        if isinstance(url, str) and url.startswith("https://github.com/"):
          return url
    if attempt + 1 < _PR_VISIBILITY_RETRIES:
      time.sleep(_PR_VISIBILITY_RETRY_BASE_SECONDS * (2 ** attempt))
  return None


def _recovered_upstream_overlap(
  repo: Path, record: dict, branch: str, head_sha: str,
) -> dict:
  """The upstream overlap a recovered new PR opened over, as Send records it.

  A retry that completes an earlier attempt's PR returns before the merge
  preflight. The flag describes what that PR opened over, so this rechecks the
  exact upstream tip the earlier attempt preflighted and recorded with its
  pushed branch, not today's upstream. The check is advisory: an unknown
  answer (that tip no longer available locally, or git refusing, timing out
  or failing to start) records no flag, and the already-public PR's recovery
  never fails on it.
  """
  upstream_branch = str(record.get("last_submit_upstream_branch") or "")
  upstream_sha = str(record.get("last_submit_upstream_sha") or "").lower()
  if (
    not _BRANCH_NAME.fullmatch(upstream_branch)
    or not _GIT_SHA.fullmatch(upstream_sha)
  ):
    return {}
  try:
    merge = _git_ops.merge_with_upstream(repo, upstream_branch, upstream_sha, branch)
  except (ContributionSubmitError, subprocess.TimeoutExpired, OSError):
    return {}
  return _git_ops.upstream_overlap_patch(merge, head_sha)


def _authoritative_public_reconciliation(
  record: dict,
  *,
  base_branch: str | None = None,
  same_repo: bool | None = None,
  expected_pr_number: int | None = None,
  expected_head_repository: str | None = None,
) -> PublicReconciliation | None:
  """Return an exact public PR/branch recovery authenticated by GitHub.

  The contribution ledger is deliberately not a trust anchor: an app or agent
  can rewrite it. Its post-push journal only makes this bounded read eligible;
  the returned PR must independently match the reviewed commit, branch, target
  base, and connected owner's head repository. No remote branch mutation occurs
  here, so a lost create/update response can reconcile after local source moves
  without turning forged journal fields into publication authority.
  """
  plan = record.get("plan") if isinstance(record.get("plan"), dict) else {}
  reviewed_head = str(plan.get("head_sha") or "").strip().lower()
  reviewed_metadata = None
  if plan.get("action") == "pr_update":
    try:
      reviewed_metadata = _reviewed_existing_pr_metadata(record)
    except ContributionSubmitError:
      return None
  journal_head = str(record.get("last_submit_push_sha") or "").strip().lower()
  if (
    record.get("last_submit_stage") not in {
      "pushed", "push_pending", "push_ambiguous",
    }
    or not _GIT_SHA.fullmatch(reviewed_head)
    or journal_head != reviewed_head
  ):
    return None

  state = github_auth.read_state() or {}
  login = str(state.get("login") or "").strip()
  if not github_auth.get_token() or not login or not has_full_pr_access(
    state.get("scopes")
  ):
    return None

  try:
    repo = _safe_repo_path(plan.get("repo_path"))
    upstream_repo = _git_ops._validate_repo_slug(
      plan.get("repo") or record.get("repo")
    )
    branch = _git_ops._validate_branch(
      plan.get("branch") or record.get("branch")
    )
    stack = plan.get("stack") if isinstance(plan.get("stack"), dict) else {}
    target_base = _git_ops._validate_branch(
      base_branch
      or record.get("last_submit_base_branch")
      or record.get("last_submit_upstream_branch")
      or stack.get("base_branch")
    )
    head_repository = _git_ops._validate_repo_slug(
      expected_head_repository or record.get("head_repository")
    )
  except (ContributionSubmitError, TypeError, ValueError):
    return None
  if not (repo / ".git").exists():
    return None

  inferred_same_repo = head_repository.casefold() == upstream_repo.casefold()
  if same_repo is not None and bool(same_repo) != inferred_same_repo:
    return None
  expected_owner = (
    upstream_repo.split("/", 1)[0] if inferred_same_repo else login
  )
  if head_repository.split("/", 1)[0].casefold() != expected_owner.casefold():
    return None

  number = expected_pr_number
  if number is None:
    try:
      number = int(record.get("number"))
    except (TypeError, ValueError):
      number = 0
  if number and number > 0:
    reviewed_title, reviewed_body = reviewed_metadata or (None, None)
    desired = (
      _desired_public_text(record, record, branch) if reviewed_metadata else (None, None)
    )
    confirmed = _confirm_existing_pr_update(
      repo,
      upstream_repo,
      number,
      expected_head_repository=head_repository,
      expected_head_sha=reviewed_head,
      branch=branch,
      base_branch=target_base,
      expected_title=reviewed_title,
      expected_body=reviewed_body,
      reviewed_text=desired if desired[1] is not None else None,
    )
    if confirmed is not None:
      url, stage = confirmed
      return PublicReconciliation(
        head_repository=head_repository,
        pr_url=url,
        pr_number=number,
        publication_stage=stage,
      )
    # The known PR endpoint can briefly lag an accepted branch update. The
    # exact remote branch is still enough to suppress a duplicate push, while
    # the ordinary known-PR confirmation below remains responsible for the
    # final success result. Never infer this from the local journal alone.
    try:
      remote_head = _git_ops._upstream_branch_sha(
        repo, head_repository, branch,
      )
    except (subprocess.TimeoutExpired, OSError):
      return None
    if remote_head == reviewed_head:
      return PublicReconciliation(head_repository=head_repository)
    return None

  url = _find_existing_pr(
    repo,
    upstream_repo,
    login,
    branch,
    expected_head_sha=reviewed_head,
    base_branch=target_base,
    same_repo=inferred_same_repo,
  )
  parsed_number = _parse_pr_number(url or "")
  if url and parsed_number is not None:
    reviewed_title, reviewed_body = reviewed_metadata or (None, None)
    confirmed = _confirm_existing_pr_update(
      repo,
      upstream_repo,
      parsed_number,
      expected_head_repository=head_repository,
      expected_head_sha=reviewed_head,
      branch=branch,
      base_branch=target_base,
      expected_title=reviewed_title,
      expected_body=reviewed_body,
    )
    if confirmed is None or confirmed[0] != url:
      return None
    return PublicReconciliation(
      head_repository=head_repository,
      pr_url=url,
      pr_number=parsed_number,
      publication_stage=confirmed[1],
    )

  # A push can succeed while PR creation loses its response before GitHub has
  # an open PR to list. The exact remote branch tip is sufficient authority to
  # skip a second push, but never to ignore an existing open/merged PR.
  try:
    conflict = _existing_branch_pr(
      repo,
      upstream_repo,
      login,
      branch,
      same_repo=inferred_same_repo,
    )
  except ContributionSubmitError:
    return None
  if conflict is not None:
    return None
  try:
    remote_head = _git_ops._upstream_branch_sha(
      repo, head_repository, branch,
    )
  except (subprocess.TimeoutExpired, OSError):
    return None
  if remote_head != reviewed_head:
    return None
  return PublicReconciliation(head_repository=head_repository)


def _confirm_existing_pr_update(
  repo: Path,
  upstream_repo: str,
  number: int,
  *,
  expected_head_repository: str,
  expected_head_sha: str,
  branch: str,
  base_branch: str,
  expected_base_sha: str | None = None,
  expected_title: str | None = None,
  expected_body: str | None = None,
  reviewed_text: tuple[str, str | None] | None = None,
) -> tuple[str, str] | None:
  """Confirm one known PR after its reviewed branch was pushed.

  ``reviewed_text`` also passes the text check: an edit whose response was lost
  may already show it, and resending that idempotent edit is safe.

  Updates already carry an immutable PR number, so a branch-list search is the
  wrong proof: that index can lag even while the PR endpoint already exposes
  the new head. Read the known PR directly and retry only this exact,
  side-effect-free confirmation. The push itself is never repeated here.
  """
  if (
    number < 1
    or not _GIT_SHA.match(str(expected_head_sha or ""))
    or ((expected_title is None) != (expected_body is None))
  ):
    return None
  args = ("api", f"repos/{upstream_repo}/pulls/{number}")
  moved_reviewed_base = False
  moved_reviewed_metadata = False
  unconfirmed_reviewed_base = False
  for attempt in range(_PR_VISIBILITY_RETRIES):
    try:
      proc = _git_ops._gh(repo, *args, check=False)
    except (subprocess.TimeoutExpired, OSError):
      proc = None
    live = None
    if proc is not None and proc.returncode == 0:
      try:
        live = json.loads(proc.stdout or "{}")
      except ValueError:
        pass
    if isinstance(live, dict):
      head = live.get("head") if isinstance(live.get("head"), dict) else {}
      base = live.get("base") if isinstance(live.get("base"), dict) else {}
      head_repo = (
        head.get("repo") if isinstance(head.get("repo"), dict) else {}
      )
      url = live.get("html_url")
      exact_identity = (
        live.get("state") == "open"
        and head_repo.get("full_name") == expected_head_repository
        and head.get("ref") == branch
        and head.get("sha") == expected_head_sha
        and base.get("ref") == base_branch
        and isinstance(live.get("draft"), bool)
        and isinstance(url, str)
        and url == f"https://github.com/{upstream_repo}/pull/{number}"
      )
      exact_metadata = expected_title is None or (
        live.get("title"), live.get("body"),
      ) in {(expected_title, expected_body), reviewed_text}
      if exact_identity and not exact_metadata:
        moved_reviewed_metadata = True
      exact_pr = exact_identity and exact_metadata
      current_base_sha = None
      if exact_pr and expected_base_sha is not None:
        try:
          current_base_sha = _git_ops._upstream_branch_sha(
            repo, upstream_repo, base_branch,
          )
        except (ContributionSubmitError, subprocess.TimeoutExpired, OSError):
          current_base_sha = None
        if current_base_sha is None:
          unconfirmed_reviewed_base = True
      if (
        exact_pr
        and expected_base_sha is not None
        and current_base_sha is not None
        and current_base_sha != expected_base_sha
      ):
        moved_reviewed_base = True
      elif exact_pr and (
        expected_base_sha is None or current_base_sha == expected_base_sha
      ):
        return url, ("draft" if bool(live.get("draft")) else "ready")
    if attempt + 1 < _PR_VISIBILITY_RETRIES:
      time.sleep(_PR_VISIBILITY_RETRY_BASE_SECONDS * (2 ** attempt))
  if moved_reviewed_metadata:
    raise ContributionSubmitError(
      "The pull request title or body changed during publication validation. "
      "Refresh and review the current public text before trying again.",
      code="review_refresh_needed",
      detail="The live pull request text differs from the exact reviewed witness.",
    )
  if moved_reviewed_base:
    raise ContributionSubmitError(
      "The reviewed child branch was pushed, but its parent branch moved before "
      "GitHub confirmed the update.",
      code="review_refresh_needed",
      detail="The pull request's base branch moved from the reviewed parent commit.",
    )
  if unconfirmed_reviewed_base:
    raise ContributionSubmitError(
      "The reviewed child branch was pushed, but GitHub did not confirm its "
      "current parent branch.",
      status_code=503,
      code="update_unconfirmed",
      detail="The current base branch tip could not be verified after the push.",
    )
  return None


def _reviewed_existing_pr_metadata(record: dict) -> tuple[str, str]:
  """Return the exact old public text witnessed by one reviewed PR update."""
  plan = record.get("plan") if isinstance(record.get("plan"), dict) else {}
  title, body = _exact_reviewed_pr_text(record)
  metadata = plan.get("pr_metadata")
  if (
    plan.get("action") != "pr_update"
    or plan.get("title") != title
    or not isinstance(metadata, dict)
    or not isinstance(metadata.get("old_title"), str)
    or not isinstance(metadata.get("old_body"), str)
  ):
    raise ContributionSubmitError(
      "This pull request update is missing its exact reviewed public title/body "
      "witness. Nothing was pushed. Ask the agent to refresh the review.",
      code="review_refresh_needed",
    )
  return metadata["old_title"], metadata["old_body"]


def observe_publication_effect(record: dict, attempt: dict) -> dict:
  """Read, but never complete, one signed personal publication's remote effect.

  The caller verifies the receipt signature, claim/action identity, and ledger
  snapshot. This layer independently binds its effect request to the signed
  claim and derived patch. A missing/partial read is never a no-effect proof.
  Only the owning route may persist ``result`` and retire that same receipt.
  """
  def answer(
    outcome: str, message: str, result: dict | None = None, effect: str | None = None,
  ) -> dict:
    value = {"outcome": outcome, "message": message}
    if result is not None:
      value["result"] = result
    if effect is not None:
      value["effect"] = effect
    return value

  pending = lambda why: answer("pending", why)
  changed = lambda why: answer("changed", why)
  unavailable = lambda why: answer("unavailable", why)
  claim = attempt.get("claim_input") if isinstance(attempt, dict) else None
  patch = attempt.get("record_patch") if isinstance(attempt, dict) else None
  request = attempt.get("effective_request") if isinstance(attempt, dict) else None
  if not all(isinstance(v, dict) for v in (record, claim, patch, request)):
    return unavailable("The signed publication effect witness is incomplete.")
  # The receipt may carry a server-derived normalized head. It may not replace
  # the reviewed routing target or be inferred from a later mutable card.
  candidate = {**claim, **patch}
  old_plan = claim.get("plan") if isinstance(claim.get("plan"), dict) else {}
  plan = candidate.get("plan") if isinstance(candidate.get("plan"), dict) else {}
  if (any(candidate.get(k) != claim.get(k) for k in ("id", "type", "repo"))
      or any(plan.get(k) != old_plan.get(k) for k in ("action", "repo", "base_branch"))
      or record.get("id") != claim.get("id")
      or record.get("type") != "pr"):
    return changed("The publication receipt no longer names this reviewed PR.")
  action = plan.get("action")
  if action not in {"pr", "pr_update"}:
    return unavailable("This publication action has no read-only PR proof.")
  phase = attempt.get("phase")
  effect = request.get("action")
  valid_effects = {
    # A new PR's push phases are read-only witnesses too: an exact branch
    # with no confirmed PR stays pending; only the sender may open the PR.
    "pr": {"push_pending": {"push"}, "push_ambiguous": {"push"},
           "branch_published": {"push", "create_pr"},
           "pr_ambiguous": {"create_pr"}, "complete": {"create_pr", "reconcile_pr"}},
    "pr_update": {
      "push_pending": {"push", "advance_successor_branch"},
      "push_ambiguous": {"push", "advance_successor_branch"},
      "branch_published": {"push", "advance_successor_branch"},
      "pr_ambiguous": {"retarget_successor_pr", "reconcile_pr", "advance_successor", "update_pr",
                       "native_attach_pr"},
      "complete": {"reconcile_pr", "retarget_successor_pr", "advance_successor", "update_pr"},
    },
  }
  if effect not in valid_effects[action].get(phase, set()):
    return unavailable("This receipt does not witness a completed PR effect phase.")
  try:
    repo_name = _git_ops._validate_repo_slug(plan.get("repo") or claim.get("repo"))
    branch = _git_ops._validate_branch(plan.get("branch") or claim.get("branch"))
    head_repo = _git_ops._validate_repo_slug(
      request.get("head_repository") or candidate.get("head_repository")
    )
    head_sha = str(patch.get("head_sha") or plan.get("head_sha") or "").lower()
    if not _GIT_SHA.fullmatch(head_sha):
      raise ValueError("missing reviewed head")
    base = _git_ops._validate_branch(
      (plan.get("successor") or {}).get("base_branch")
      if isinstance(plan.get("successor"), dict)
      else ((plan["stack"].get("base_branch")
             if isinstance(plan.get("stack"), dict)
             and plan["stack"].get("parent_record_id") else None)
            or candidate.get("last_submit_base_branch")
            or plan.get("base_branch") or request.get("base_branch"))
    )
    # `gh api` is repository-independent. A staged checkout may already have
    # been removed after an ambiguous public effect; never require or inspect
    # it to prove remote facts. Use the configured data root only as process cwd.
    repo = Path(get_settings().data_dir)
  except (ContributionSubmitError, TypeError, ValueError, AttributeError):
    return unavailable("The signed publication target is incomplete.")
  if (request.get("repo") != repo_name or request.get("branch") != branch
      or request.get("head_repository") != head_repo
      or str(request.get("head_sha") or "").lower() != head_sha):
    return changed("The signed effect does not match the reviewed publication head.")
  successor = plan.get("successor") if isinstance(plan.get("successor"), dict) else None
  if successor:
    try:
      journal = _merged_parent_successor_plan(candidate)
    except ContributionSubmitError:
      return changed("The reviewed successor witness is incomplete.")
    if (effect not in {"advance_successor_branch", "retarget_successor_pr", "advance_successor", "update_pr"}
        or request.get("target_base_branch") not in (None, journal["target_base_branch"])
        or request.get("previous_head_sha") not in (None, journal["old_head_sha"])):
      return changed("The signed successor effect differs from its reviewed target.")
    if effect == "advance_successor" and (
        request.get("number") != claim.get("number")
        or request.get("successor") != successor
        or patch.get("last_submit_push_sha") != head_sha):
      return unavailable("The successor receipt lacks its exact pushed-head witness.")
    if effect == "retarget_successor_pr" and (
        request.get("number") != claim.get("number")
        or request.get("base_branch") != journal["target_base_branch"]):
      return changed("The signed retarget differs from its reviewed successor.")
    base = journal["target_base_branch"]
  elif request.get("base_branch") != base:
    return changed("The signed effect has a different PR base.")
  raw_number = claim.get("number") if action == "pr_update" else request.get("number")
  if action == "pr_update" and (not isinstance(raw_number, int) or isinstance(raw_number, bool) or raw_number < 1):
    return unavailable("The update has no exact signed PR number.")
  if raw_number is not None and (not isinstance(raw_number, int) or isinstance(raw_number, bool) or raw_number < 1):
    return changed("The signed PR number is invalid.")
  if action == "pr_update" and request.get("number") not in (None, raw_number):
    return changed("The signed update targets a different PR number.")
  if request.get("url") is not None and raw_number is not None and request.get("url") != f"https://github.com/{repo_name}/pull/{raw_number}":
    return changed("The signed effect has a different PR URL.")
  if action == "pr" and phase == "complete" and raw_number is None:
    return unavailable("The complete receipt omitted the PR number.")
  try:
    title, body = _desired_public_text(candidate, patch, branch)
    old_text = (
      _reviewed_existing_pr_metadata(candidate) if action == "pr_update" else None
    )
  except ContributionSubmitError:
    return changed("The exact reviewed PR text witness is incomplete.")
  # A native attachment edit's witness is the live body itself (read below).
  if body is None and effect != "native_attach_pr":
    return unavailable("The signed screenshot publication witness is incomplete.")
  if action == "pr_update" and effect == "update_pr" and (
    (title, body) != old_text
  ) and (
    request.get("title") != title
    or request.get("body") != body
  ):
    return changed("The signed edit differs from the reviewed PR text.")
  if action == "pr" and effect == "create_pr" and (
      request.get("title") != title or request.get("body") != body):
    return changed("The create request differs from the reviewed PR text.")

  def branch_tip(owner_repo: str, name: str) -> object:
    """A read tip, or ``None`` when absent or unreadable: never no-effect proof."""
    try:
      reply = _git_ops._gh(
        repo, "api", f"repos/{owner_repo}/git/ref/heads/{quote(name, safe='')}",
        check=False,
      )
      data = json.loads(reply.stdout or "null") if reply.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired, ValueError):
      return None
    tip = data.get("object") if isinstance(data, dict) else None
    return tip.get("sha") if isinstance(tip, dict) else None

  # A branch read is a *positive* effect witness, not a PR witness. In
  # particular, an empty pull list or 404 cannot prove a create never ran.
  branch_sha = branch_tip(head_repo, branch)
  if branch_sha is not None and not _GIT_SHA.fullmatch(str(branch_sha)):
    return unavailable("GitHub returned an incomplete branch witness.")

  try:
    if raw_number is None:
      owner = head_repo.split("/", 1)[0]
      listing = _git_ops._gh(
        repo, "api", f"repos/{repo_name}/pulls?state=all&head={quote(owner + ':' + branch, safe='')}&per_page=100",
        check=False,
      )
      if listing.returncode != 0:
        return unavailable("GitHub did not confirm the created pull request.")
      rows = json.loads(listing.stdout or "null")
      if not isinstance(rows, list):
        return unavailable("GitHub returned an incomplete PR list.")
      exact = [row for row in rows if isinstance(row, dict)
               and isinstance(row.get("number"), int)
               and not isinstance(row.get("number"), bool)
               and row.get("html_url") == f"https://github.com/{repo_name}/pull/{row['number']}"
               and isinstance(row.get("head"), dict)
               and row["head"].get("ref") == branch
               and row["head"].get("sha") == head_sha]
      if len(exact) > 1:
        return unavailable("GitHub lists more than one PR for the reviewed head.")
      if not exact:
        # A pushed branch is not a sent PR. Only the original approved Send
        # may open it; observation never creates or retries a public effect.
        if branch_sha == head_sha:
          return answer(
            "pending",
            "The reviewed branch is published, but GitHub has not confirmed "
            "its exact pull request. Checking never opens one.",
            effect="branch_published",
          )
        if branch_sha is None:
          return unavailable(
            "GitHub confirmed neither the reviewed branch nor its pull request. "
            "This does not prove that nothing was sent."
          )
        return changed("The public branch has a different head than the signed review.")
      raw_number = exact[0]["number"]
    live_response = _git_ops._gh(repo, "api", f"repos/{repo_name}/pulls/{raw_number}", check=False)
    if live_response.returncode != 0:
      return unavailable("GitHub has not confirmed the exact pull request.")
    live = json.loads(live_response.stdout or "null")
  except (OSError, subprocess.TimeoutExpired, ValueError, TypeError):
    return unavailable("GitHub PR observation is unavailable.")
  if not isinstance(live, dict):
    return unavailable("GitHub returned an incomplete pull request.")
  head = live.get("head") if isinstance(live.get("head"), dict) else {}
  remote_repo = head.get("repo") if isinstance(head.get("repo"), dict) else {}
  remote_base = live.get("base") if isinstance(live.get("base"), dict) else {}
  base_repo = remote_base.get("repo") if isinstance(remote_base.get("repo"), dict) else {}
  url = f"https://github.com/{repo_name}/pull/{raw_number}"
  if (live.get("number") != raw_number or live.get("html_url") != url
      or remote_repo.get("full_name") != head_repo or head.get("ref") != branch
      or head.get("sha") != head_sha or base_repo.get("full_name") != repo_name):
    return changed("The public PR identity differs from the signed review.")
  native_witness = None
  if effect == "native_attach_pr" and live.get("title") == title and isinstance(live.get("body"), str):
    try:
      urls = contribution_screenshots.native_urls(
        _exact_reviewed_pr_text(candidate)[1], live["body"],
        contribution_screenshots.plan_entries(plan),
      )
    except ContributionSubmitError:
      urls = None
    if urls:
      body = live["body"]
      native_witness = {"repo": repo_name, "native": True, "urls": urls}
  terminal_merge = (
      live.get("state") == "closed"
      and isinstance(live.get("merged_at"), str) and live["merged_at"]
      and _GIT_SHA.fullmatch(str(live.get("merge_commit_sha") or ""))
  )
  terminal_closed = (
      live.get("state") == "closed"
      and not live.get("merged_at")
      and isinstance(live.get("closed_at"), str) and live["closed_at"]
  )
  # A merged or closed PR takes no more updates, so nothing can still be on its way: its text and
  # the tips of its branches are history. Its number, head and base still have to match. A create
  # is found by its head alone, so there the text still tells its PR from an earlier closed one.
  terminal = bool(terminal_merge or terminal_closed)
  if (
    not (terminal and action == "pr_update")
    and (live.get("title"), live.get("body")) != (title, body)
  ):
    # The old text means the edit has not landed; sending it again is safe.
    if (live.get("title"), live.get("body")) == old_text:
      return pending("GitHub still shows the old PR text. Send the update again.")
    return changed("The public PR text differs from the signed review.")
  if remote_base.get("ref") != base:
    # Only an open successor's signed retarget can still be on its way; any
    # other base is a positive conflict with the reviewed target.
    if successor and not terminal and remote_base.get("ref") == journal["old_base_branch"]:
      return pending("The public PR has the reviewed head but not yet the reviewed base.")
    return changed("The public PR targets a different base than the signed review.")
  if branch_sha is not None and branch_sha != head_sha and not terminal:
    return changed("The public branch does not have the signed reviewed head.")
  if branch_sha is None and not terminal:
    return unavailable("GitHub did not confirm the published branch or terminal PR.")
  if successor and not terminal:
    base_sha = branch_tip(repo_name, base)
    if base_sha is None:
      return unavailable("GitHub did not confirm the successor target-base tip.")
    if base_sha != journal["target_base_sha"]:
      return changed("The successor target base moved from its reviewed witness.")
  elif isinstance(plan.get("stack"), dict) and plan["stack"].get("parent_record_id"):
    reviewed_parent_sha = str(plan.get("base_sha") or "").lower()
    if not _GIT_SHA.fullmatch(reviewed_parent_sha):
      return unavailable("The linked child lacks its reviewed parent-base commit.")
    base_sha = branch_tip(repo_name, base)
    if base_sha is None:
      return unavailable("GitHub did not confirm the linked parent-base tip.")
    if base_sha != reviewed_parent_sha:
      return changed("The linked parent base moved from its reviewed commit.")
  labels = _observed_pr_labels(repo, repo_name, raw_number, _reviewed_pr_labels(plan))
  state = live.get("state")
  if state not in {"open", "closed"} or not isinstance(live.get("draft"), bool):
    return unavailable("GitHub returned an incomplete PR lifecycle.")
  if state == "closed" and not terminal:
    return unavailable("GitHub did not confirm an exact terminal PR identity.")
  if live.get("merged_at") and (state != "closed" or not _GIT_SHA.fullmatch(str(live.get("merge_commit_sha") or ""))):
    return changed("GitHub returned an inconsistent merge identity.")
  status = "merged" if live.get("merged_at") else ("closed" if state == "closed" else ("draft" if live["draft"] else "open"))
  default_branch = base_repo.get("default_branch")
  return answer("settled", "GitHub confirmed the exact reviewed publication.", {
    "url": url, "number": raw_number, "head_repository": head_repo,
    "publication_stage": "draft" if live["draft"] else "ready",
    "status": status, "head_sha": head_sha, "base_branch": base,
    # Whether the PR targets the repository's default branch; None when GitHub did not say.
    "base_is_default": base == default_branch if isinstance(default_branch, str) and default_branch else None,
    **labels,
    **({"last_submit_screenshots": native_witness} if native_witness else {}),
  })


def _observed_pr_labels(
  repo: Path, repo_name: str, number: int, labels: list[str],
) -> dict:
  """Report reviewed labels as Send does: nonfatal metadata, never settlement.

  The sender resolves reviewed names case-insensitively to GitHub's canonical
  spelling. Observe that same identity and never reapply a label.
  """
  if not labels:
    return {}
  outcome = {"labels_requested": labels, "labels_applied": []}
  try:
    reply = _git_ops._gh(repo, "api", f"repos/{repo_name}/issues/{number}/labels", check=False)
    live = json.loads(reply.stdout or "null") if reply.returncode == 0 else None
  except (OSError, subprocess.TimeoutExpired, ValueError):
    live = None
  if not isinstance(live, list) or any(
    not isinstance(value, dict) or not isinstance(value.get("name"), str) for value in live
  ):
    return {**outcome, "labels_note": "Could not confirm the reviewed labels on the pull request."}
  actual = {value["name"].casefold(): value["name"] for value in live}
  outcome["labels_applied"] = [actual[name.casefold()] for name in labels if name.casefold() in actual]
  missing = [name for name in labels if name.casefold() not in actual]
  if missing:
    outcome.update(labels_missing=missing, labels_note="Some reviewed labels are not on the pull request.")
  return outcome


def _published_pr_body(plan: dict, body: str, patch: dict, branch: str) -> str | None:
  """The reviewed body exactly as Send published it, derived read-only.

  Send pins each reviewed screenshot reference to its uploaded commit before
  it creates the PR, and signs that asset repository and commit into the
  attempt's record patch. ``None`` means that witness is incomplete; nothing
  is uploaded or relaxed to fill it in.
  """
  entries = contribution_screenshots.plan_entries(plan)
  if not entries:
    return body
  witness = patch.get("last_submit_screenshots")
  if not isinstance(witness, dict):
    return None
  if witness.get("native") is True:
    # Native attachments exist only on an update to an already-open PR.
    urls = witness.get("urls")
    if (plan.get("action") != "pr_update" or witness.get("repo") != plan.get("repo")
        or not isinstance(urls, dict)):
      return None
    try:
      return contribution_screenshots.native_body(body, entries, urls)
    except ContributionSubmitError:
      return None
  commit = str(witness.get("commit") or "")
  if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit):
    return None
  try:
    return contribution_screenshots.resolve_body(
      body, entries,
      assets_repo=_git_ops._validate_repo_slug(witness.get("repo")),
      commit=commit, branch=branch, private=witness.get("private") is True,
    )
  except (ContributionSubmitError, KeyError, TypeError):
    return None


def _desired_public_text(
  record: dict, patch: dict, branch: str,
) -> tuple[str, str | None]:
  """The reviewed title, and the body as Send publishes it (see above)."""
  plan = record.get("plan") if isinstance(record.get("plan"), dict) else {}
  title, body = _exact_reviewed_pr_text(record)
  return title, _published_pr_body(plan, body, patch, branch)


def _assert_reviewed_existing_pr_metadata(
  record: dict, *, live_title: object, live_body: object,
) -> str:
  """Require the staged old-text witness before any existing PR mutation.

  GitHub has no conditional metadata write. A later explicit PATCH still has
  a residual read/write race; this check must never be mistaken for a lease.
  """
  old = _reviewed_existing_pr_metadata(record)
  live = (
    live_title if isinstance(live_title, str) else None,
    live_body if isinstance(live_body, str) else None,
  )
  if live == old:
    return "old"
  plan = record.get("plan") if isinstance(record.get("plan"), dict) else {}
  desired = _desired_public_text(
    record, record, str(plan.get("branch") or record.get("branch") or ""),
  )
  if desired[1] is not None and live == desired:
    return "desired"  # A lost edit landed; sending it again is a no-op.
  raise ContributionSubmitError(
    "This pull request's title or body does not match the reviewed update. "
    "Nothing was pushed. Ask the agent to refresh and review the current PR text.",
    code="review_refresh_needed",
    detail="The live pull request text differs from the exact reviewed desired text.",
  )


def _assert_native_attachments_allowed(
  repo: Path, upstream_repo: str, state: dict, token: str,
) -> None:
  """Refuse, before anything is sent, a native upload GitHub would reject.

  GitHub accepts description attachments only from a user token (OAuth or a
  classic personal-access token) with write access to the repository.
  """
  if state.get("token_source") != "device" and not (
    state.get("token_source") == "pat" and token.startswith("ghp_")
  ):
    raise ContributionSubmitError(
      "Native GitHub attachments require the connected owner's OAuth "
      "or classic personal-access token. Nothing was sent.",
      code="screenshot_upload_failed",
    )
  if not _git_ops._has_upstream_push_permission(repo, upstream_repo):
    raise ContributionSubmitError(
      f"GitHub accepts screenshots on {upstream_repo} only from accounts "
      "with write access to it. Nothing was sent; send the update "
      "without screenshots instead.",
      code="screenshot_upload_failed",
    )


def _landed_native_edit(
  repo: Path, upstream_repo: str, number: int, title: str, desired_body: str,
  screenshots: list[dict],
) -> tuple[str, dict[str, str]] | None:
  """The live body and its image URLs when the PR shows exactly the reviewed
  title and body with gh's native substitution of every ``./NAME``, else None.

  gh rewrites a reference only to the asset it uploaded for that file, so this
  body is the witness that the reviewed images are attached.
  """
  try:
    reply = _git_ops._gh(repo, "api", f"repos/{upstream_repo}/pulls/{number}", check=False)
    live = json.loads(reply.stdout or "null") if reply.returncode == 0 else None
  except (OSError, subprocess.TimeoutExpired, ValueError):
    return None
  live_body = live.get("body") if isinstance(live, dict) else None
  if not isinstance(live_body, str) or live.get("title") != title:
    return None
  urls = contribution_screenshots.native_urls(desired_body, live_body, screenshots)
  return (live_body, urls) if urls else None


def _publish_native_attachment_edit(
  repo: Path, *, upstream_repo: str, number: int, head_repository: str,
  head_sha: str, branch: str, base_branch: str, base_sha: str | None,
  url: str, old: tuple[str, str | None], title: str, desired_body: str,
  record_patch: dict, attempt_event: Callable[[str, dict, dict | None], None] | None,
  native_screenshots: tuple[Path, list[dict]],
) -> None:
  """One ``gh pr edit --attach`` of the reviewed text and images.

  gh uploads each image before it edits the body, so the signed ambiguous
  receipt is written first. A retry first reads the PR: an edit that already
  landed is recorded without uploading again, and the upload runs again only
  while GitHub still shows the exact old text (an earlier partial upload left
  only unreferenced assets). Any other text stops for a fresh review.
  """
  if attempt_event is None:
    raise ContributionSubmitError(
      "Native attachments need a durable publication receipt before upload.",
      code="screenshot_upload_failed", record_patch=record_patch,
    )
  record_path, screenshots = native_screenshots
  identity = dict(
    expected_head_repository=head_repository, expected_head_sha=head_sha,
    branch=branch, base_branch=base_branch, expected_base_sha=base_sha,
  )
  pending = {
    "action": "native_attach_pr", "repo": upstream_repo, "number": number,
    "url": url, "head_repository": head_repository, "branch": branch,
    "head_sha": head_sha, "base_branch": base_branch,
  }
  landed = _landed_native_edit(repo, upstream_repo, number, title, desired_body, screenshots)
  if landed is None:
    if _confirm_existing_pr_update(
      repo, upstream_repo, number, **identity,
      expected_title=old[0], expected_body=old[1],
    ) is None:
      raise ContributionSubmitError(
        "The PR changed after its branch was published. Its description was "
        "not edited; refresh and review it again.",
        code="review_refresh_needed", record_patch=record_patch,
      )
    contribution_screenshots.verify(record_path, screenshots)
    attempt_event("pr_ambiguous", pending, record_patch)
    try:
      with tempfile.TemporaryDirectory(
        prefix="native-pr-shots-", dir=_git_ops.scratch_root(),
      ) as folder:
        root = Path(folder)
        attachments = []
        for entry in screenshots:
          (root / entry["name"]).write_bytes(
            contribution_screenshots.approved_bytes(record_path, entry),
          )
          # The same ./NAME the body references, resolved in gh's folder.
          attachments.extend(("--attach", f"./{entry['name']}"))
        (root / "body.md").write_text(
          contribution_screenshots.native_body(desired_body, screenshots),
          encoding="utf-8",
        )
        edited = _git_ops._gh(
          repo, "pr", "edit", str(number), "-R", upstream_repo,
          "--title", title, "--body-file", "body.md", *attachments,
          check=False, workdir=root,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
      raise ContributionSubmitError(
        "The screenshot upload outcome is unknown. Check the outcome or "
        "send the update again; a landed edit is never uploaded twice.",
        status_code=503, code="update_unconfirmed", record_patch=record_patch,
      ) from exc
    landed = _landed_native_edit(repo, upstream_repo, number, title, desired_body, screenshots)
    if landed is None:
      raise ContributionSubmitError(
        "GitHub did not confirm the PR edit with its screenshots. Check the "
        "outcome or send the update again; a landed edit is never uploaded twice.",
        status_code=503, code="update_unconfirmed",
        detail=readable_output(edited.stderr or "")[:400] if edited.returncode else None,
        record_patch=record_patch,
      )
  live_body, urls = landed
  record_patch["last_submit_screenshots"] = {
    "repo": upstream_repo, "native": True, "urls": urls,
  }
  attempt_event("pr_ambiguous", {
    **pending, "action": "update_pr", "title": title, "body": live_body,
  }, record_patch)
  if _confirm_existing_pr_update(
    repo, upstream_repo, number, **identity,
    expected_title=title, expected_body=live_body,
  ) is None:
    raise ContributionSubmitError(
      "The screenshot edit landed, but the exact PR is not confirmed. "
      "Check the outcome before sending again.", status_code=503,
      code="update_unconfirmed", record_patch=record_patch,
    )


def _publish_reviewed_existing_pr_text(
  record: dict, repo: Path, *, upstream_repo: str, number: int,
  head_repository: str, head_sha: str, branch: str, base_branch: str,
  base_sha: str | None, url: str, desired_body: str, record_patch: dict,
  attempt_event: Callable[[str, dict, dict | None], None] | None,
  native_screenshots: tuple[Path, list[dict]] | None = None,
) -> None:
  """Send the reviewed title/body edit while GitHub shows the old or new text.

  The caller owns branch/base settlement. The PATCH is idempotent, so a retry
  after a lost response is as safe as the first attempt, and a no-op once the
  reviewed text already shows. Any other text is refused. Screenshots attached
  natively take their own path (``_publish_native_attachment_edit``).
  """
  old = _reviewed_existing_pr_metadata(record)
  title, _draft = _exact_reviewed_pr_text(record)
  if native_screenshots is not None:
    _publish_native_attachment_edit(
      repo, upstream_repo=upstream_repo, number=number,
      head_repository=head_repository, head_sha=head_sha, branch=branch,
      base_branch=base_branch, base_sha=base_sha, url=url, old=old, title=title,
      desired_body=desired_body, record_patch=record_patch,
      attempt_event=attempt_event, native_screenshots=native_screenshots,
    )
    return
  if (title, desired_body) == old:
    return
  confirmed_old = _confirm_existing_pr_update(
    repo, upstream_repo, number,
    expected_head_repository=head_repository, expected_head_sha=head_sha,
    branch=branch, base_branch=base_branch, expected_base_sha=base_sha,
    expected_title=old[0], expected_body=old[1],
    reviewed_text=(title, desired_body),
  )
  if confirmed_old is None:
    raise ContributionSubmitError(
      "The PR changed after its branch was published. Its description was "
      "not edited; refresh and review it again.",
      code="review_refresh_needed", record_patch=record_patch,
    )
  request = {
    "action": "update_pr", "repo": upstream_repo, "number": number,
    "url": url, "head_repository": head_repository, "branch": branch,
    "head_sha": head_sha, "base_branch": base_branch,
    "title": title, "body": desired_body,
  }
  if attempt_event is not None:
    attempt_event("pr_ambiguous", request, record_patch)
  try:
    edited = _git_ops._gh(
      repo, "api", "--method", "PATCH",
      f"repos/{upstream_repo}/pulls/{number}",
      "-f", f"title={title}", "-f", f"body={desired_body}", check=False,
    )
  except (subprocess.TimeoutExpired, OSError):
    edited = None
  if edited is None or edited.returncode != 0:
    raise ContributionSubmitError(
      "The branch was published, but GitHub did not confirm the PR "
      "description edit. Check the update, or send it again.",
      status_code=503, code="update_unconfirmed", record_patch=record_patch,
    )
  try:
    confirmed = _confirm_existing_pr_update(
      repo, upstream_repo, number,
      expected_head_repository=head_repository, expected_head_sha=head_sha,
      branch=branch, base_branch=base_branch, expected_base_sha=base_sha,
      expected_title=title, expected_body=desired_body,
    )
  except (ContributionSubmitError, subprocess.TimeoutExpired, OSError) as exc:
    raise ContributionSubmitError(
      "The PR text edit may have reached GitHub, but its exact result is not "
      "confirmed. Check the update, or send it again.",
      status_code=503, code="update_unconfirmed", record_patch=record_patch,
    ) from exc
  if confirmed is None:
    raise ContributionSubmitError(
      "GitHub accepted the PR text edit, but its exact result is not "
      "confirmed. Check the update, or send it again.",
      status_code=503, code="update_unconfirmed", record_patch=record_patch,
    )


def _personal_ready_target(record: dict) -> PersonalReadyTarget:
  """Derive the one exact personal PR that a record may mark ready."""
  if (
    record.get("submission_mode") == "mobius-bot"
    or record.get("relay_contribution_id")
  ):
    raise HTTPException(
      status_code=409,
      detail=(
        "Möbius-published drafts stay draft-only until the relay supports its "
        "own owner-approved Ready action."
      ),
    )
  if record.get("type") != "pr":
    raise HTTPException(status_code=400, detail="Ready applies to pull requests only.")
  plan = record.get("plan") if isinstance(record.get("plan"), dict) else {}
  try:
    repo = _git_ops._validate_repo_slug(plan.get("repo") or record.get("repo"))
    head_repository = _git_ops._validate_repo_slug(
      record.get("head_repository") or plan.get("head_repository")
    )
    head_branch = _git_ops._validate_branch(
      plan.get("branch") or record.get("branch")
    )
    base_branch = _git_ops._validate_branch(
      record.get("last_submit_base_branch")
      or record.get("last_submit_upstream_branch")
    )
    repo_path = _safe_repo_path(plan.get("repo_path"))
  except ContributionSubmitError as exc:
    raise HTTPException(status_code=409, detail=exc.message) from exc
  try:
    number = int(record.get("number"))
  except (TypeError, ValueError):
    number = 0
  url = str(record.get("url") or "").rstrip("/")
  expected_url = f"https://github.com/{repo}/pull/{number}"
  try:
    head_sha = _git_ops._canonical_reviewed_oid(
      record.get("last_submit_push_sha"), "published head sha",
    )
  except ContributionSubmitError:
    head_sha = ""
  if number <= 0 or url != expected_url or not head_sha:
    raise HTTPException(
      status_code=409,
      detail=(
        "This contribution has no exact server-confirmed personal pull request "
        "head to mark ready. Refresh it before trying again."
      ),
    )
  # Ready needs no local checkout: GitHub's live PR is checked against the
  # pinned reviewed head, and ``_gh`` runs in an empty scratch folder. A
  # published PR's checkout may be released (``contribution_checkout``), so
  # requiring its folder here would strand every sent draft.

  # Standalone submission may amend only commit attribution before pushing. In
  # that case the reviewed diff remains exact while the public commit is the
  # plan head and `attribution_normalized_from` names the reviewed predecessor.
  review = (
    record.get("quality_review")
    if isinstance(record.get("quality_review"), dict)
    else {}
  )
  try:
    _git_ops._canonical_reviewed_oid(plan.get("base_sha"), "base sha")
    plan_head = _git_ops._canonical_reviewed_oid(
      plan.get("head_sha"), "head sha",
    )
    reviewed_head = _git_ops._canonical_reviewed_oid(
      review.get("reviewed_head_sha"), "quality-review head sha",
    )
    normalized_from_raw = plan.get("attribution_normalized_from")
    normalized_from = (
      _git_ops._canonical_reviewed_oid(
        normalized_from_raw, "pre-normalization head sha",
      )
      if normalized_from_raw else ""
    )
  except ContributionSubmitError as exc:
    raise HTTPException(status_code=409, detail=exc.message) from exc
  if (
    review.get("state") != "all_clear"
    or plan_head != head_sha
    or reviewed_head not in {plan_head, normalized_from}
  ):
    raise HTTPException(
      status_code=409,
      detail=(
        "This pull request no longer has an all-clear review pinned to its "
        "exact public head. Review it again before marking it ready."
      ),
    )
  return PersonalReadyTarget(
    repo_path=repo_path,
    repo=repo,
    number=number,
    url=url,
    head_repository=head_repository,
    head_branch=head_branch,
    base_branch=base_branch,
    head_sha=head_sha,
  )


def _ready_claim_matches(record: dict, target: PersonalReadyTarget) -> bool:
  claim = record.get("readying")
  if not isinstance(claim, dict):
    return False
  expected = target.journal()
  return all(claim.get(key) == value for key, value in expected.items())


def _claim_personal_pr_ready(
  *,
  app_id: int,
  record_id: str,
  expected_head_sha: str,
  db: Session,
  expected_nonce: str | None,
) -> tuple[dict, Path, PersonalReadyTarget, str]:
  """Persist one exact Ready approval before any GitHub read or mutation."""
  _recheck_submit_app(db, app_id, expected_nonce)
  record_path, _diff_path = _record_paths(app_id, record_id)
  record = _read_record(record_path)
  if str(record.get("id") or "") != record_id:
    raise HTTPException(status_code=409, detail="This contribution record changed.")
  if record.get("status") not in {"draft", "open"}:
    raise HTTPException(
      status_code=409,
      detail="This contribution is not an open personal draft.",
    )
  target = _personal_ready_target(record)
  approved_head = str(expected_head_sha or "").lower()
  if not _GIT_SHA.fullmatch(approved_head) or approved_head != target.head_sha:
    raise HTTPException(
      status_code=409,
      detail=(
        "This pull request changed after the Ready action was shown. Refresh "
        "Contribute and approve its current head."
      ),
    )
  if isinstance(record.get("readying"), dict):
    if not _ready_claim_matches(record, target):
      raise HTTPException(
        status_code=409,
        detail="The saved Ready action no longer matches this pull request.",
      )
    return record, record_path, target, "recover"

  now = _now_iso()
  claimed = {
    **record,
    "readying": {**target.journal(), "started_at": now},
    "updated_at": now,
  }
  claimed.pop("last_ready_error", None)
  claimed.pop("last_ready_error_code", None)
  _write_record(record_path, claimed)
  return claimed, record_path, target, "new"


def _inspect_personal_pr_ready_target(target: PersonalReadyTarget) -> dict:
  """Read GitHub and prove the saved PR identity and immutable public head."""
  if not shutil.which("gh"):
    raise ContributionSubmitError(
      "This platform needs gh installed before it can mark a pull request ready."
    )
  token = github_auth.get_token()
  state = github_auth.read_state() or {}
  if not token:
    raise ContributionSubmitError(
      "Connect GitHub before marking this pull request ready.", 401,
    )
  if not has_full_pr_access(state.get("scopes")):
    raise ContributionSubmitError(
      "Reconnect GitHub with full PR access before marking this pull request ready."
    )

  last_detail = ""
  for attempt in range(_PR_VISIBILITY_RETRIES):
    try:
      proc = _git_ops._gh(
        target.repo_path,
        "api", f"repos/{target.repo}/pulls/{target.number}",
        check=False,
      )
    except (subprocess.TimeoutExpired, OSError) as exc:
      proc = None
      last_detail = readable_output(str(exc))
    live = None
    if proc is not None and proc.returncode == 0:
      try:
        live = json.loads(proc.stdout or "{}")
      except ValueError:
        last_detail = "GitHub returned invalid pull request metadata."
    elif proc is not None:
      last_detail = readable_output(proc.stderr or proc.stdout or "GitHub lookup failed.")
    if not isinstance(live, dict):
      if attempt + 1 < _PR_VISIBILITY_RETRIES:
        time.sleep(_PR_VISIBILITY_RETRY_BASE_SECONDS * (2 ** attempt))
        continue
      raise ContributionSubmitError(
        "Contribute could not verify this pull request on GitHub. Nothing was changed.",
        status_code=503,
        code="ready_lookup_failed",
        detail=last_detail,
      )

    head = live.get("head") if isinstance(live.get("head"), dict) else {}
    base = live.get("base") if isinstance(live.get("base"), dict) else {}
    head_repo = head.get("repo") if isinstance(head.get("repo"), dict) else {}
    base_repo = base.get("repo") if isinstance(base.get("repo"), dict) else {}
    node_id = str(live.get("node_id") or "")
    if (
      live.get("state") != "open"
      or live.get("html_url") != target.url
      or head_repo.get("full_name") != target.head_repository
      or head.get("ref") != target.head_branch
      or base_repo.get("full_name") != target.repo
      or base.get("ref") != target.base_branch
      or not node_id
      or not isinstance(live.get("draft"), bool)
    ):
      raise ContributionSubmitError(
        "The live pull request no longer matches the exact reviewed Ready action. Nothing was changed.",
        code="ready_target_changed",
      )
    if str(head.get("sha") or "").lower() != target.head_sha:
      raise ContributionSubmitError(
        "This pull request changed on GitHub after it was reviewed. Its latest "
        "commit is no longer the one you approved, for example because Update "
        "branch added a merge commit. Nothing was changed. Ask your agent to "
        "prepare it again so the new commit is reviewed.",
        code="ready_target_changed",
      )
    return {
      "node_id": node_id,
      "is_draft": live["draft"],
      # Marking a draft ready can satisfy the last condition of an already
      # armed auto-merge. Keep that separate public action outside this narrow
      # endpoint rather than letting Ready trigger it indirectly.
      "auto_merge_enabled": live.get("auto_merge") is not None,
    }
  raise AssertionError("unreachable")


_MARK_READY_MUTATION = """
mutation MarkContributionReady($pullRequestId: ID!) {
  markPullRequestReadyForReview(input: {pullRequestId: $pullRequestId}) {
    pullRequest { id isDraft headRefOid url }
  }
}
""".strip()


def _mark_personal_pr_ready(
  target: PersonalReadyTarget, *, node_id: str,
) -> None:
  """Issue the one narrow GitHub mutation authorized by a saved Ready claim."""
  try:
    proc = _git_ops._gh(
      target.repo_path,
      "api", "graphql",
      "-f", f"query={_MARK_READY_MUTATION}",
      "-f", f"pullRequestId={node_id}",
      check=False,
    )
  except (subprocess.TimeoutExpired, OSError) as exc:
    raise ContributionSubmitError(
      "GitHub did not confirm whether this pull request became ready. Contribute saved the action and will only re-read its state.",
      status_code=503,
      code="ready_unconfirmed",
      detail=readable_output(str(exc)),
    ) from exc
  detail = readable_output(proc.stderr or proc.stdout or "")
  if proc.returncode != 0:
    raise ContributionSubmitError(
      "GitHub did not confirm whether this pull request became ready. Contribute saved the action and will only re-read its state.",
      status_code=503,
      code="ready_unconfirmed",
      detail=detail,
    )
  try:
    payload = json.loads(proc.stdout or "{}")
  except ValueError as exc:
    raise ContributionSubmitError(
      "GitHub did not confirm whether this pull request became ready. Contribute saved the action and will only re-read its state.",
      status_code=503,
      code="ready_unconfirmed",
      detail="GitHub returned an invalid mutation result.",
    ) from exc
  if not isinstance(payload, dict) or payload.get("errors"):
    raise ContributionSubmitError(
      "GitHub did not confirm whether this pull request became ready. Contribute saved the action and will only re-read its state.",
      status_code=503,
      code="ready_unconfirmed",
      detail=detail or "GitHub returned a Ready mutation error.",
    )


def _assert_ready_claim(
  record: dict, target: PersonalReadyTarget,
) -> None:
  current_target = _personal_ready_target(record)
  if current_target != target or not _ready_claim_matches(record, target):
    raise ContributionSubmitError(
      "This contribution changed while its Ready action was being reconciled."
    )


def _settle_personal_pr_ready(
  record_path: Path, target: PersonalReadyTarget,
) -> dict:
  current = _read_record(record_path)
  _assert_ready_claim(current, target)
  now = _now_iso()
  # Never regress a terminal state if another reconciler observed a merge or
  # close while this owner-approved Ready action was in flight.
  status = current.get("status")
  settled_status = status if status in {"merged", "closed"} else "open"
  updated = {
    **current,
    "status": settled_status,
    "publication_stage": "ready",
    "ready_at": now,
    "last_ready_head_sha": target.head_sha,
    "updated_at": now,
  }
  updated.pop("readying", None)
  updated.pop("last_ready_error", None)
  updated.pop("last_ready_error_code", None)
  updated = stamped(current, updated, lifecycle_moves.ready_settled(current, updated), record_path)
  _write_record(record_path, updated)
  return updated


def _release_personal_pr_ready(
  record_path: Path,
  target: PersonalReadyTarget,
  error: ContributionSubmitError,
  *,
  confirmed_draft: bool = False,
) -> dict:
  current = _read_record(record_path)
  _assert_ready_claim(current, target)
  updated = {
    **current,
    "last_ready_error": error.message,
    "last_ready_error_code": error.code or "ready_failed",
    "updated_at": _now_iso(),
  }
  if confirmed_draft:
    updated["status"] = "draft"
    updated["publication_stage"] = "draft"
    updated = stamped(current, updated, lifecycle_moves.ready_released(current, updated), record_path)
  updated.pop("readying", None)
  _write_record(record_path, updated)
  return updated


def _note_personal_pr_ready_unconfirmed(
  record_path: Path,
  target: PersonalReadyTarget,
  error: ContributionSubmitError,
) -> dict:
  current = _read_record(record_path)
  _assert_ready_claim(current, target)
  updated = {
    **current,
    "last_ready_error": error.message,
    "last_ready_error_code": "ready_unconfirmed",
    "updated_at": _now_iso(),
  }
  _write_record(record_path, updated)
  return updated


def _existing_branch_pr(
  repo: Path,
  upstream_repo: str,
  login: str,
  branch: str,
  *,
  same_repo: bool = False,
) -> tuple[str, str] | None:
  """Truth check before first publication: this branch's existing OPEN or
  MERGED pull request in the upstream repo, as ``(url, state)``, else None.

  The submit preflights above prove WHAT would be sent (the exact reviewed
  diff); only the agent-writable ledger row claims the record was never sent
  before — and that row can lie (field incident 2026-07-29: a freshly-merged
  PR's record was rewritten back to ``prepared`` by a stale re-stage, so one
  more Send would have force-pushed the merged branch and opened a duplicate
  PR). GitHub is the one store that cannot drift from the public truth, so
  ask it directly. Fail CLOSED: a lookup that cannot complete raises instead
  of letting the send proceed blind — the send needs GitHub reachable anyway.
  A PR closed WITHOUT merging is not returned: rework-and-resend of a
  rejected branch stays legitimate. An open PR outranks a merged one in the
  report so the message names the row that would collide first.
  """
  could_not_verify = (
    "Could not verify whether this branch already has a pull request. "
    "Nothing was pushed; try again once GitHub is reachable."
  )
  expected_owner = upstream_repo.split("/", 1)[0] if same_repo else login
  try:
    proc = _git_ops._gh(
      repo,
      "pr", "list",
      "-R", upstream_repo,
      "--head", branch,
      "--state", "all",
      "--json", "url,state,headRefName,headRepositoryOwner",
      "--limit", "20",
      check=False,
    )
  except (subprocess.TimeoutExpired, OSError) as exc:
    raise ContributionSubmitError(could_not_verify) from exc
  if proc.returncode != 0:
    raise ContributionSubmitError(
      could_not_verify,
      detail=readable_output(proc.stderr or proc.stdout or ""),
    )
  try:
    rows = json.loads(proc.stdout or "[]")
  except ValueError:
    raise ContributionSubmitError(could_not_verify) from None
  merged: tuple[str, str] | None = None
  if isinstance(rows, list):
    for row in rows:
      if not isinstance(row, dict):
        continue
      owner = row.get("headRepositoryOwner")
      owner_login = owner.get("login") if isinstance(owner, dict) else ""
      if str(owner_login or "").casefold() != expected_owner.casefold():
        continue
      if str(row.get("headRefName") or "") != branch:
        continue
      url = row.get("url")
      if not (isinstance(url, str) and url.startswith("https://github.com/")):
        continue
      state_label = str(row.get("state") or "").upper()
      if state_label == "OPEN":
        return (url, "open")
      if state_label == "MERGED" and merged is None:
        merged = (url, "merged")
  return merged


def _is_transient_push_error(message: str) -> bool:
  """Retry transport/server failures, never deterministic push rejections."""
  return _git_ops._is_transient_transport_error(message)


def _push_branch(
  repo: Path,
  remote: str,
  branch: str,
  commit: str,
  expected_remote_sha: str | None = None,
  *,
  before_send: Callable[[], None] | None = None,
) -> str | None:
  """Push the exact reviewed commit behind the remote tip observed before the intent.

  A transport failure is ambiguous: retrying before an authoritative read can
  turn an accepted first request into a misleading lease rejection. The
  caller probes GitHub and resumes from its signed intent instead. A refusing
  pre-push gate or ``before_send`` raises ``PushWithheld``: nothing left the instance.
  """
  if expected_remote_sha is not None:
    _git_ops._canonical_reviewed_oid(expected_remote_sha, "remote branch head")
  proc = _git_ops.push(
    repo, remote, commit, f"refs/heads/{branch}", lease=expected_remote_sha or "",
    before_send=before_send,
  )
  if proc.returncode == 0:
    return None
  return (proc.stderr or proc.stdout or "").strip() or "Git push failed."


def _push_refusal(
  detail: str, refused_locally: ContributionSubmitError | None, record_patch: dict,
) -> ContributionSubmitError:
  """The rejection for a push that did not land: the gate's own, or GitHub's."""
  if refused_locally is not None:
    return ContributionSubmitError(
      refused_locally.message, refused_locally.status_code, code=refused_locally.code,
      detail=refused_locally.detail, record_patch=record_patch,
    )
  return push_rejected(detail, record_patch=record_patch)


def _push_topic_branch(
  repo: Path,
  branch: str,
  commit: str,
  expected_remote_sha: str | None = None,
  *,
  fork_slug: str,
  before_send: Callable[[], None] | None = None,
) -> str | None:
  """Push a reviewed topic to the owner's verified fork.

  The URL comes from the verified fork, never from the checkout's ``fork``
  remote, which code in the checkout (the gate, say) could rewrite.
  """
  return _push_branch(
    repo, f"https://github.com/{fork_slug}.git", branch, commit, expected_remote_sha,
    before_send=before_send,
  )


def _github_remote_slug(remote_url: str) -> str | None:
  """Return owner/repo for GitHub remotes we can verify."""
  raw = str(remote_url or "").strip()
  if raw.startswith("git@github.com:"):
    path = raw.removeprefix("git@github.com:")
  else:
    parsed = urlparse(raw)
    if (parsed.hostname or "").lower() != "github.com":
      return None
    path = parsed.path.lstrip("/")
  path = path.removesuffix(".git").strip("/")
  parts = path.split("/")
  if len(parts) != 2 or not parts[0] or not parts[1]:
    return None
  return f"{parts[0]}/{parts[1]}"


def _ensure_owner_fork_remote(repo: Path, upstream_repo: str, login: str) -> str:
  """Resolve and verify the approving owner's fork of ``upstream_repo``."""
  # The fork is re-resolved through `gh repo fork` every time, which is
  # idempotent: it reuses the owner's fork or creates one, so a deleted fork
  # heals too. The checkout's own remotes are neither read nor written; the
  # push goes to the URL verified here.
  # gh 2.96 rejects --remote with a repository argument, so the in-repo fork
  # command runs in a server scratch repository whose origin is upstream:
  # gh, holding the token, never runs Git in the agent-writable checkout.
  with _git_ops._server_scratch(bare=False) as scratch:
    _git_ops._git(scratch, "remote", "add", "origin", f"https://github.com/{upstream_repo}.git")
    _git_ops._gh(scratch, "repo", "fork", "--remote", "--remote-name", "fork")
    final = _git_ops._git(scratch, "remote", "get-url", "fork", check=False)
  final_slug = _github_remote_slug(final.stdout) if final.returncode == 0 else None
  if not final_slug or final_slug.split("/", 1)[0].lower() != login.lower():
    raise ContributionSubmitError(
      "Could not verify the fork remote for this GitHub account. "
      "Reconnect GitHub or ask the agent to prepare the contribution again."
    )
  return final_slug


def _inspect_owner_fork_default_branch(
  repo: Path,
  fork_slug: str,
  *,
  upstream_branch: str,
  upstream_sha: str,
) -> dict:
  """Classify a reusable PR fork's default branch without mutating it."""
  upstream_branch = _git_ops._validate_branch(upstream_branch)
  if not _GIT_SHA.match(str(upstream_sha or "")):
    raise ContributionSubmitError(
      "Could not resolve the upstream tip before inspecting the PR fork."
    )
  fork_branch = _git_ops._upstream_default_branch(repo, fork_slug)
  fork_url = f"https://github.com/{fork_slug}.git"
  ref_key = hashlib.sha256(
    f"{fork_slug}\0{fork_branch}\0{time.time_ns()}".encode("utf-8")
  ).hexdigest()[:24]
  fork_ref = f"refs/mobius-submit/fork-{ref_key}"
  patch = {
    "last_submit_fork_branch": fork_branch,
    "last_submit_upstream_branch": upstream_branch,
  }

  def fetch_fork_tip() -> str:
    fetched = _git_ops._git(
      repo,
      "fetch", "--no-tags", "--force",
      fork_url,
      f"+refs/heads/{fork_branch}:{fork_ref}",
      check=False,
    )
    if fetched.returncode != 0:
      raise ContributionSubmitError(
        "Could not inspect the GitHub fork before pushing this PR. Try Send "
        "again, or leave feedback if it keeps failing.",
        record_patch=patch,
      ) from None
    fork_sha = _git_ops._git(
      repo, "rev-parse", "--verify", f"{fork_ref}^{{commit}}",
    ).stdout.strip()
    if not _GIT_SHA.match(fork_sha):
      raise ContributionSubmitError(
        "Could not resolve the GitHub fork's default branch before pushing.",
        record_patch=patch,
      )
    return fork_sha

  def is_ancestor(older: str, newer: str) -> bool:
    result = _git_ops._git(
      repo, "merge-base", "--is-ancestor", older, newer, check=False,
    )
    if result.returncode not in (0, 1):
      raise ContributionSubmitError(
        "Could not compare the GitHub fork with current upstream.",
        record_patch=patch,
      )
    return result.returncode == 0

  try:
    fork_sha = fetch_fork_tip()
    patch["last_submit_fork_sha"] = fork_sha
    if fork_sha == upstream_sha:
      return {**patch, "last_submit_fork_sync": "current"}
    if is_ancestor(upstream_sha, fork_sha):
      return {**patch, "last_submit_fork_sync": "contains-upstream"}
    if not is_ancestor(fork_sha, upstream_sha):
      raise ContributionSubmitError(
        f"Your PR fork's {fork_branch} branch has diverged from upstream, so "
        "Contribute left it untouched. Review that fork on GitHub or leave "
        "feedback for your agent before trying again.",
        record_patch={**patch, "last_submit_fork_sync": "diverged"},
      )

    return {**patch, "last_submit_fork_sync": "strictly-behind"}
  finally:
    _git_ops._git(repo, "update-ref", "-d", fork_ref, check=False)


def _sync_owner_fork(
  repo: Path,
  fork_slug: str,
  *,
  upstream_branch: str,
  upstream_sha: str,
) -> dict:
  """Fast-forward a proven-behind fork and verify the resulting default."""
  synced = _git_ops._gh(
    repo,
    "api", "--method", "POST",
    f"repos/{fork_slug}/merge-upstream",
    "-f", f"branch={_git_ops._validate_branch(upstream_branch)}",
    check=False,
  )
  if synced.returncode != 0:
    detail = (synced.stderr or synced.stdout or "").strip()
    raise ContributionSubmitError(
      detail[:400] or "GitHub could not bring the PR fork up to date."
    )

  verified = _inspect_owner_fork_default_branch(
    repo,
    fork_slug,
    upstream_branch=upstream_branch,
    upstream_sha=upstream_sha,
  )
  if verified.get("last_submit_fork_sync") not in {
    "current", "contains-upstream",
  }:
    raise ContributionSubmitError(
      "GitHub did not finish refreshing the PR fork, so Contribute stopped "
      "before pushing the reviewed branch.",
      record_patch=verified,
    )
  return {**verified, "last_submit_fork_sync": "fast-forwarded"}


def _recover_normalized_attribution(
  record: dict,
  repo: Path,
  branch: str,
  request: dict,
) -> dict:
  """Accept only the exact deterministic commit named before ref mutation."""
  old_head = str(request.get("previous_head_sha") or "").lower()
  expected_head = str(
    request.get("expected_normalized_head_sha") or ""
  ).lower()
  if (
    not _GIT_SHA.fullmatch(old_head)
    or not _GIT_SHA.fullmatch(expected_head)
  ):
    raise ContributionSubmitError("The attribution recovery receipt is incomplete.")
  current_head = _git_ops._head_commit_metadata(repo, branch)["sha"].lower()
  if current_head == old_head:
    return {}
  if current_head != expected_head:
    raise ContributionSubmitError(
      "The branch changed during attribution recovery; nothing was sent."
    )
  return _git_ops._head_sha_patch(record, old_head, current_head)


def _check_screenshot_body(
  body: str,
  screenshots: list[dict],
  *,
  upstream_repo: str,
  login: str,
  branch: str,
  record_patch: dict,
) -> None:
  """Refuse, before any upload, a description its pinned links make too big.

  Bounded with public raw links, which are longer than a private
  repository's blob links, so the bound holds for either."""
  owner, name = upstream_repo.split("/", 1)
  # A fork normally shares the target's name, and the placeholder is the
  # longest commit id.
  likely_repo = (
    upstream_repo if owner.casefold() == login.casefold() else f"{login}/{name}"
  )
  longest = contribution_screenshots.resolve_body(
    body, screenshots, assets_repo=likely_repo, commit="0" * 64, branch=branch,
  )
  if len(longest) > GITHUB_BODY_MAX_CHARS:
    raise ContributionSubmitError(
      "With its screenshot links, this description exceeds GitHub's size "
      "limit. Ask the agent to shorten it. Nothing was sent.",
      code="screenshot_body_too_large", record_patch=record_patch,
    )


def assert_publishable_review_text(
  record: dict, diff_path: Path, *, login: str | None,
) -> None:
  """Local review-time proof that Send can publish this record's text exactly.

  Read-only and offline: the same validators Send runs on the title, body,
  existing-PR witness and attached screenshots, so a review that passes them
  is not refused for its text at Send. ``login`` is the connected account, if
  any; without one the screenshot links' length cannot be bounded yet.
  """
  plan = record.get("plan") if isinstance(record.get("plan"), dict) else {}
  _title, body = _exact_reviewed_pr_text(record)
  is_update = plan.get("action") == "pr_update"
  if is_update:
    _reviewed_existing_pr_metadata(record)
  screenshots = contribution_screenshots.plan_entries(plan)
  if not screenshots:
    return
  contribution_screenshots.check_references(screenshots, body)
  contribution_screenshots.verify(diff_path.with_suffix(".json"), screenshots)
  if login:
    _check_screenshot_body(
      body, screenshots,
      upstream_repo=_git_ops._validate_repo_slug(
        plan.get("repo") or record.get("repo")
      ),
      login=login,
      branch=_git_ops._validate_branch(plan.get("branch") or record.get("branch")),
      record_patch={},
    )


def _publish_reviewed_screenshots(
  record: dict,
  diff_path: Path,
  repo: Path,
  screenshots: list[dict],
  body: str,
  *,
  upstream_repo: str,
  login: str,
  branch: str,
  author: tuple[str, str],
  record_patch: dict,
  attempt_event: Callable[[str, dict, dict | None], None] | None = None,
) -> tuple[str, dict, str]:
  """Upload a PR's approved screenshots and pin its description to them.

  Runs before the branch push, so a failed upload leaves nothing public but
  the images. The images go to the owner's own repository: the target when
  the owner owns it, otherwise the owner's fork, never a shared repository
  the owner can merely push to. Returns the pinned body, the record patch and
  the repository that hosts the images.

  GitHub shows a private repository's images only to viewers who can read
  it. Everyone who can see a PR can read its base repository, so the owner's
  own private target hosts them, linked for its readers. A fork of a private
  target is private and inherits only team access, so the PR's other readers
  could not see its images: that is refused here, before any fork or upload.
  """
  try:
    # The entries come from the app-writable record: check their shape and
    # bytes before anything reads them.
    contribution_screenshots.verify(diff_path.with_suffix(".json"), screenshots)
  except ContributionSubmitError as exc:
    raise _git_ops._merge_error_patch(exc, record_patch) from exc
  _check_screenshot_body(
    body, screenshots, upstream_repo=upstream_repo, login=login,
    branch=branch, record_patch=record_patch,
  )
  owns_target = upstream_repo.split("/", 1)[0].casefold() == login.casefold()
  try:
    private = _git_ops.repository_private(repo, upstream_repo)
    if private is None:
      raise ContributionSubmitError(
        f"Could not read whether {upstream_repo} is private, which decides "
        "how its screenshots are linked. Nothing was sent; try Send again.",
        code="screenshot_upload_failed",
      )
    if private and not owns_target:
      # This is the last read-only boundary before fork/upload. Only a fresh
      # signed armed execution may retain this zero-write fact; an earlier
      # normalization, replay, or partial upload cannot manufacture it.
      if attempt_event is not None:
        attempt_event("preupload_refused", {
          "action": "screenshot_private_fork",
          "repo": upstream_repo,
          "branch": branch,
        }, {})
      raise ContributionSubmitError(
        f"{upstream_repo} is private, so its screenshots would be hosted in "
        "your private fork, and GitHub shows a private fork's images only to "
        "people who can read that fork, not to everyone who can see the PR. "
        "Ask the agent to prepare this PR without screenshots and to say why "
        "in the description. Nothing was sent.",
        code="screenshot_private_fork",
      )
    try:
      assets_repo = (
        upstream_repo if owns_target
        else _ensure_owner_fork_remote(repo, upstream_repo, login)
      )
    except ContributionSubmitError as exc:
      raise ContributionSubmitError(
        "Screenshots are hosted in your own fork, and it could not be "
        "prepared (the repository may not allow forks). Ask the agent to "
        "prepare this PR without screenshots. Nothing was sent.",
        code="screenshot_upload_failed", detail=exc.message[:400],
      ) from exc
    prior = record.get("last_submit_screenshots")
    prior = prior if isinstance(prior, dict) else {}
    commit = contribution_screenshots.publish(
      diff_path.with_suffix(".json"), screenshots,
      assets_repo=assets_repo, branch=branch, author=author,
      reuse_commit=(
        str(prior.get("commit") or "") or None
        if prior.get("repo") == assets_repo else None
      ),
      private=private,
    )
    resolved = contribution_screenshots.resolve_body(
      body, screenshots, assets_repo=assets_repo, commit=commit, branch=branch,
      private=private,
    )
    # The early check guessed the fork's name; a renamed fork links longer.
    if len(resolved) > GITHUB_BODY_MAX_CHARS:
      raise ContributionSubmitError(
        f"The screenshots were uploaded to {assets_repo}, but with their "
        "links this description exceeds GitHub's size limit. Ask the agent "
        "to shorten it. The code was not sent.",
        code="screenshot_body_too_large",
      )
  except ContributionSubmitError as exc:
    raise _git_ops._merge_error_patch(exc, record_patch) from exc
  witness = {"repo": assets_repo, "commit": commit}
  if private:
    witness["private"] = True
  record_patch = _git_ops._record_patch_with(record_patch, {
    "last_submit_screenshots": witness,
  })
  return resolved, record_patch, assets_repo


def _submit_prepared_pr(
  record: dict,
  diff_path: Path,
  *,
  direct_base_branch: str | None = None,
  expected_existing_pr_number: int | None = None,
  expected_existing_head_repository: str | None = None,
  expected_existing_head_sha: str | None = None,
  expected_existing_base_sha: str | None = None,
  existing_branch_lease_sha: str | None = None,
  publication_stage: str = "draft",
  attempt_event: Callable[[str, dict, dict | None], None] | None = None,
  prior_attempt_phase: str | None = None,
  prior_attempt_receipt: dict | None = None,
  source_preflight: Callable[[dict], str] | None = None,
  new_branch_only: bool = False,
  before_write: Callable[[], None] | None = None,
) -> tuple[str, int | None, dict]:
  """Publish one reviewed record: its screenshots, its branch, then its pull request.

  ``before_write`` is for an approval the owner can end while this runs. It
  raises ContributionSubmitError when the approval no longer stands, and is
  called right before each of those writes; a write already on GitHub still
  settles.
  """
  if not shutil.which("git") or not shutil.which("gh"):
    raise ContributionSubmitError(
      "This platform needs git and gh installed before it can submit PRs.",
      status_code=409,
    )
  token = github_auth.get_token()
  state = github_auth.read_state() or {}
  login = str(state.get("login") or "")
  if not token or not login:
    raise ContributionSubmitError("Connect GitHub before approving this PR.", 401)
  if not has_full_pr_access(state.get("scopes")):
    raise ContributionSubmitError(
      "Reconnect GitHub with full PR access before approving this PR.",
      status_code=409,
    )
  author_name, author_email = _git_ops._connected_git_identity(state, login)
  _publication_status(publication_stage)

  plan = record.get("plan") or {}
  upstream_repo = _git_ops._validate_repo_slug(plan.get("repo") or record.get("repo"))
  branch = _git_ops._validate_branch(plan.get("branch") or record.get("branch"))
  existing_head_repository = None
  existing_base_sha = None
  branch_lease_sha = None
  reviewed_existing_metadata = None
  if expected_existing_pr_number is not None:
    if expected_existing_head_repository is None:
      raise ContributionSubmitError(
        "This existing pull request update is missing its verified head repository."
      )
    existing_head_repository = _git_ops._validate_repo_slug(
      expected_existing_head_repository
    )
    expected_existing_head_sha = _git_ops._canonical_reviewed_oid(
      expected_existing_head_sha, "existing pull request head sha",
    )
    reviewed_existing_metadata = _reviewed_existing_pr_metadata(record)
    if (
      existing_head_repository.casefold() != upstream_repo.casefold()
      and existing_head_repository.split("/", 1)[0].casefold()
      != login.casefold()
    ):
      raise ContributionSubmitError(
        "This pull request branch is not owned by the connected GitHub account. "
        "Nothing was pushed."
      )
    if existing_branch_lease_sha is not None:
      branch_lease_sha = str(existing_branch_lease_sha).strip()
      if not _GIT_SHA.fullmatch(branch_lease_sha):
        raise ContributionSubmitError(
          "This reviewed stack update is missing its exact public branch lease. "
          "Nothing was pushed."
        )
    if expected_existing_base_sha is not None:
      existing_base_sha = str(expected_existing_base_sha).strip()
      if not _GIT_SHA.fullmatch(existing_base_sha):
        raise ContributionSubmitError(
          "This reviewed stack update is missing its exact public base commit. "
          "Nothing was pushed."
        )
  elif (
    existing_branch_lease_sha is not None
    or expected_existing_base_sha is not None
  ):
    raise ContributionSubmitError(
      "A stack base or branch lease is valid only for a verified existing "
      "pull request update."
    )
  direct_base = (
    _git_ops._validate_branch(direct_base_branch) if direct_base_branch else None
  )
  if (
    branch_lease_sha is not None or existing_base_sha is not None
  ) and direct_base is None:
    raise ContributionSubmitError(
      "A stack base or branch lease is valid only for a reviewed pull request "
      "stack update."
    )
  if branch_lease_sha is not None and existing_base_sha is None:
    raise ContributionSubmitError(
      "A reviewed child restack must include its exact parent commit."
    )
  repo = _safe_repo_path(plan.get("repo_path"))
  if not (repo / ".git").exists():
    raise ContributionSubmitError("The staged repo is not a git checkout.")

  title, body = _exact_reviewed_pr_text(record)

  checkout_back = None
  recovered_attribution_patch: dict = {}
  try:
    current_branch = _git_ops._git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    checkout_back = (
      _git_ops._git(repo, "rev-parse", "HEAD").stdout.strip()
      if current_branch == "HEAD"
      else current_branch
    )
    _git_ops._git(repo, "check-ref-format", "--branch", branch)
    _git_ops._assert_clean_worktree(repo)
    _git_ops._git(repo, "checkout", "-q", branch)
    _git_ops._assert_clean_worktree(repo)
    if prior_attempt_phase == "normalizing":
      request = (
        prior_attempt_receipt.get("effective_request")
        if isinstance(prior_attempt_receipt, dict) else None
      )
      if not isinstance(request, dict):
        raise ContributionSubmitError("The attribution recovery receipt is incomplete.")
      recovered_patch = _recover_normalized_attribution(
        record, repo, branch, request,
      )
      if recovered_patch:
        current_head = str(recovered_patch.get("head_sha") or "")
        recovered_attribution_patch = recovered_patch
        if attempt_event is not None:
          attempt_event("armed", {
            **request, "action": "attribution_normalized",
            "head_sha": current_head,
          }, recovered_patch)
        record = {**record, **recovered_patch}
        plan = record.get("plan") or {}
    expected_base, expected_head, expected_diff = _git_ops._assert_fresh(
      record, diff_path, repo, branch,
    )
    _git_ops._assert_coauthor_trailer(repo, branch, record)
    same_repo_submission = bool(_git_ops.publishes_to_target_repository(
      upstream_repo,
      login,
      direct_base=bool(direct_base),
      existing_head_repository=existing_head_repository,
      push_permission=lambda: _git_ops._has_upstream_push_permission(
        repo, upstream_repo,
      ),
    ))
    if same_repo_submission:
      _git_ops._assert_head_attribution(
        repo,
        branch,
        author_name=author_name,
        author_email=author_email,
      )
      record_patch = {}
    else:
      record_patch = _git_ops._record_patch_with(
        recovered_attribution_patch,
        _git_ops._normalize_head_attribution(
        repo,
        branch,
        author_name=author_name,
        author_email=author_email,
        base_sha=expected_base,
        expected_diff=expected_diff,
        record=record,
        before_amend=(
          (lambda before: attempt_event("normalizing", {
            "action": "normalize_attribution",
            "previous_head_sha": before["sha"], "tree": before["tree"],
            "parents": before["parents"],
            "expected_normalized_head_sha": before[
              "expected_normalized_head_sha"
            ],
            "author_date": before["author_date"], "base_sha": expected_base,
            "diff_sha256": expected_diff, "author_name": author_name,
            "author_email": author_email,
          }, {})) if attempt_event is not None else None
        ),
        ),
      )
      if record_patch and attempt_event is not None:
        attempt_event("armed", {
          "action": "attribution_normalized",
          "repo": upstream_repo,
          "branch": branch,
          "base_sha": expected_base,
          "previous_head_sha": expected_head,
          "head_sha": str(record_patch.get("head_sha") or ""),
          "author_name": author_name,
          "author_email": author_email,
        }, record_patch)
    _git_ops._assert_clean_worktree(repo)

    # An exact already-public PR is a terminal reconciliation, not a new
    # publication. Confirm it after every immutable local freshness and
    # attribution check but before fetching today's upstream: later upstream
    # movement must not make an already-completed owner action unrecoverable.
    # A branch-only recovery is different: it suppresses a duplicate push but
    # still passes through the current merge preflight before PR creation.
    recorded_base = (
      direct_base
      or record.get("last_submit_base_branch")
      or record.get("last_submit_upstream_branch")
      or (
        (plan.get("stack") or {}).get("base_branch")
        if isinstance(plan.get("stack"), dict)
        else None
      )
    )
    new_standalone_pr = _git_ops.opens_new_standalone_pr(
      plan, existing_pr_number=expected_existing_pr_number,
      direct_base=direct_base,
    )
    recovery = _authoritative_public_reconciliation(
      record,
      base_branch=str(recorded_base or "") or None,
      # Existing-PR updates carry an authoritative head repository; their
      # explicit base branch does not imply that the head lives upstream.
      same_repo=(
        None if expected_existing_pr_number is not None else bool(direct_base)
      ),
      expected_pr_number=expected_existing_pr_number,
      expected_head_repository=existing_head_repository,
    )
    changes_public_text = (
      expected_existing_pr_number is not None
      and reviewed_existing_metadata != (title, body)
    )
    if recovery is not None and recovery.pr_url is not None and not changes_public_text:
      pushed_head = str(plan.get("head_sha") or "").lower()
      pushed_patch = _git_ops._record_patch_with(record_patch, {
        "head_repository": recovery.head_repository,
        "last_submit_stage": "pushed",
        "last_submit_push_sha": pushed_head,
        "last_submit_base_branch": str(recorded_base or ""),
        "last_pushed_branch": (
          branch if same_repo_submission else f"{login}:{branch}"
        ),
        "last_pushed_branch_url": (
          f"https://github.com/{recovery.head_repository}/tree/"
          f"{quote(branch, safe='/')}"
        ),
        "publication_stage": recovery.publication_stage,
      })
      reconcile_request = {
        "action": "reconcile_pr",
        "repo": upstream_repo,
        "number": recovery.pr_number,
        "url": recovery.pr_url,
        "head_repository": recovery.head_repository,
        "branch": branch,
        "head_sha": pushed_head,
        "base_branch": str(recorded_base or ""),
        "labels": _reviewed_pr_labels(plan),
      }
      label_patch = _apply_reviewed_pr_labels(
        repo,
        upstream_repo,
        recovery.pr_number,
        _reviewed_pr_labels(plan),
      )
      overlap_patch = (
        _recovered_upstream_overlap(repo, record, branch, pushed_head)
        if new_standalone_pr else {}
      )
      completed_patch = _git_ops._record_patch_with(
        _git_ops._record_patch_with(pushed_patch, overlap_patch), label_patch,
      )
      if attempt_event is not None:
        attempt_event(
          "complete", reconcile_request, completed_patch,
        )
      return (
        recovery.pr_url,
        recovery.pr_number,
        completed_patch,
      )
    public_branch_recovery = recovery is not None
    if prior_attempt_phase in {"branch_published", "pr_ambiguous", "complete"} and (
      recovery is None
    ):
      # The caller's authoritative read is not a lease: the branch can be
      # reset between that read and this owning publication primitive. Before
      # this function can repush after a post-mutation receipt, prove the
      # currently installed source again while the caller still holds its
      # source lock. A receipt alone never authorizes recreating public state.
      (
        source_preflight(record)
        if source_preflight is not None
        else _assert_pending_equivalence_preflight(record)
      )

    try:
      merge_patch = (
        _git_ops.upstream_merge_for_new_pr(
          repo, upstream_repo, branch, expected_base,
          str(record_patch.get("head_sha") or expected_head),
        )
        if new_standalone_pr else
        _git_ops._assert_merges_with_upstream(repo, upstream_repo, branch)
      )
      # A conflict is true of the PR only once it opens, so a failed later step
      # never leaves it on the still-prepared record.
      upstream_conflict = merge_patch.pop("last_submit_upstream_conflict", None)
      record_patch = _git_ops._record_patch_with(record_patch, merge_patch)
    except ContributionSubmitError as exc:
      raise _git_ops._merge_error_patch(exc, record_patch) from exc
    # The merge preflight proves one exact upstream base. Pin that same branch
    # into both create and ambiguous-response recovery. Without an explicit
    # standalone --base, gh may honor stale branch.<name>.gh-merge-base config
    # from the durable staging checkout and publish the reviewed diff against a
    # different target.
    submit_base = direct_base or _git_ops._validate_branch(
      str(merge_patch.get("last_submit_upstream_branch") or "")
    )
    record_patch = _git_ops._record_patch_with(
      record_patch, {"last_submit_base_branch": submit_base},
    )

    # The route's earlier PR read is not a lease. Re-read the exact old public
    # head, base, and reviewed old text immediately before the branch mutation.
    if (
      expected_existing_pr_number is not None
      and not public_branch_recovery
    ):
      reviewed_title, reviewed_body = reviewed_existing_metadata or (None, None)
      exact_old_state = _confirm_existing_pr_update(
        repo,
        upstream_repo,
        expected_existing_pr_number,
        expected_head_repository=existing_head_repository,
        expected_head_sha=expected_existing_head_sha,
        branch=branch,
        base_branch=submit_base,
        expected_base_sha=existing_base_sha,
        expected_title=reviewed_title,
        expected_body=reviewed_body,
      )
      if exact_old_state is None:
        raise ContributionSubmitError(
          "GitHub could not confirm the exact reviewed pull request state "
          "immediately before its branch update. Nothing was pushed.",
          status_code=503,
          code="update_unconfirmed",
        )

    # Pre-publication truth check: everything above proves WHAT would be sent;
    # only the ledger row says WHETHER it was already sent, and that row is
    # agent-writable state that can regress (see _existing_branch_pr). Ask
    # GitHub before touching anything public — an OPEN or MERGED pull request
    # from this exact branch means this send can only be a duplicate, and
    # today's flow would push FIRST (silently rewriting that PR's public
    # branch) before GitHub refused the create. The resume path
    # (expected_existing_pr_number) legitimately expects its open PR and
    # keeps its own stricter exact-commit verification below.
    if expected_existing_pr_number is None and not public_branch_recovery:
      conflict = _existing_branch_pr(
        repo,
        upstream_repo,
        login,
        branch,
        same_repo=same_repo_submission,
      )
      if conflict is not None:
        conflict_url, conflict_state = conflict
        raise ContributionSubmitError(
          f"This branch already has a {conflict_state} pull request: "
          f"{conflict_url}. Nothing was pushed. Reconcile this card with "
          "that pull request — or re-stage the work on a fresh branch — "
          "instead of sending it again.",
          record_patch=record_patch,
        )

    push_source_sha = str(
      record_patch.get("head_sha") or expected_head
    ).strip().lower()
    if not _GIT_SHA.fullmatch(push_source_sha):
      raise ContributionSubmitError(
        "Could not resolve the exact reviewed commit before pushing."
      )

    prior_push_request = None
    if prior_attempt_phase in {"push_pending", "push_ambiguous"}:
      prior_push_request = (
        prior_attempt_receipt.get("effective_request")
        if isinstance(prior_attempt_receipt, dict) else None
      )
      if (
        not isinstance(prior_push_request, dict)
        or prior_push_request.get("action") != "push"
        or prior_push_request.get("repo") != upstream_repo
        or prior_push_request.get("branch") != branch
        or prior_push_request.get("head_sha") != push_source_sha
        or "expected_remote_sha" not in prior_push_request
      ):
        raise ContributionSubmitError(
          "The prior branch push receipt is incomplete. Nothing was pushed; "
          "refresh and review this contribution again.",
          code="review_refresh_needed",
          record_patch=record_patch,
        )

    def expected_remote_tip(head_repository: str) -> str | None:
      """Bind first push or no-effect replay to one authoritative old tip."""
      actual = _git_ops._authoritative_upstream_branch_sha(
        repo, head_repository, branch,
      )
      if new_branch_only and actual not in (None, push_source_sha):
        # Absent, the push leases on absence, so one created meanwhile stands too.
        # Already at this exact commit (an earlier try got that far), nothing moves.
        raise ContributionSubmitError(
          f"{head_repository} already has a branch named {branch}, and this approval may only create one. "
          "Nothing was pushed.", record_patch=record_patch, code="branch_exists",
        )
      if prior_push_request is not None:
        if prior_push_request.get("head_repository") != head_repository:
          raise ContributionSubmitError(
            "The prior branch push targeted a different repository. Nothing "
            "was pushed.", code="review_refresh_needed",
          )
        expected = prior_push_request.get("expected_remote_sha")
        if expected is not None:
          expected = _git_ops._canonical_reviewed_oid(
            expected, "previous remote branch head",
          )
        if actual != expected:
          raise ContributionSubmitError(
            "The GitHub branch changed after the prior push attempt. Nothing "
            "was pushed again; refresh and review the public branch.",
            code="review_refresh_needed",
            record_patch=record_patch,
          )
        return expected
      if expected_existing_head_sha is not None and actual != expected_existing_head_sha:
        raise ContributionSubmitError(
          "The pull request branch changed during publication validation. "
          "Nothing was pushed; refresh and review the update again.",
          code="review_refresh_needed",
          record_patch=record_patch,
        )
      return expected_existing_head_sha if expected_existing_head_sha is not None else actual

    def push_was_authoritatively_accepted(
      head_repository: str,
    ) -> bool | None:
      """Resolve one exhausted ambiguous push without trusting its journal."""
      try:
        return _git_ops._authoritative_upstream_branch_sha(
          repo, head_repository, branch,
        ) == push_source_sha
      except (ContributionSubmitError, subprocess.TimeoutExpired, OSError):
        return None

    if same_repo_submission:
      # Before anything is uploaded, including screenshots.
      try:
        _git_ops._assert_upstream_push_permission(repo, upstream_repo)
      except ContributionSubmitError as exc:
        raise _git_ops._merge_error_patch(exc, record_patch) from exc

    if before_write is not None:
      # Before a fork or a screenshot upload; the push and the create ask again.
      try:
        before_write()
      except ContributionSubmitError as exc:
        raise _git_ops._merge_error_patch(exc, record_patch) from exc

    screenshot_repo = None
    native_screenshots = None
    screenshots = contribution_screenshots.plan_entries(plan)
    if screenshots:
      private = _git_ops.repository_private(repo, upstream_repo)
      owns_target = upstream_repo.split("/", 1)[0].casefold() == login.casefold()
      if private is True and not owns_target and expected_existing_pr_number is not None:
        # A private fork's branch assets are not visible to every PR reader,
        # so an open PR's images are attached natively to its base repository.
        _assert_native_attachments_allowed(repo, upstream_repo, state, token)
        contribution_screenshots.verify(diff_path.with_suffix(".json"), screenshots)
        _check_screenshot_body(
          body, screenshots, upstream_repo=upstream_repo, login=login,
          branch=branch, record_patch=record_patch,
        )
        native_screenshots = (diff_path.with_suffix(".json"), screenshots)
      else:
        body, record_patch, screenshot_repo = _publish_reviewed_screenshots(
          record, diff_path, repo, screenshots, body,
          upstream_repo=upstream_repo, login=login, branch=branch,
          author=(author_name, author_email),
          record_patch=record_patch,
          attempt_event=attempt_event,
        )

    if same_repo_submission:
      push_remote = f"https://github.com/{upstream_repo}.git"
      published_repo = upstream_repo
      record_patch = _git_ops._record_patch_with(record_patch, {
        "head_repository": upstream_repo,
        "last_submit_base_branch": submit_base,
        "last_submit_mode": "stack" if direct_base else "upstream-repo",
      })
      if not public_branch_recovery:
        remote_before_push = expected_remote_tip(upstream_repo)
        pending_patch = _git_ops._record_patch_with(record_patch, {
          "last_submit_stage": "push_pending",
          "last_submit_push_sha": push_source_sha,
          "head_repository": upstream_repo,
        })
        if attempt_event is not None:
          attempt_event("push_pending", {
            "action": "push",
            "repo": upstream_repo,
            "head_repository": upstream_repo,
            "branch": branch,
            "head_sha": push_source_sha,
            "base_branch": submit_base,
            "expected_remote_sha": remote_before_push,
          }, pending_patch)
        refused_locally = None
        try:
          if branch_lease_sha is not None:
            if remote_before_push != branch_lease_sha:
              raise ContributionSubmitError(
                "The reviewed stack branch lease changed before its push. "
                "Nothing was pushed.",
                code="review_refresh_needed",
                record_patch=pending_patch,
              )
            _push_stack_tip_with_lease(
              repo,
              upstream_repo=upstream_repo,
              target_branch=branch,
              expected_base=branch_lease_sha,
              landed_sha=push_source_sha,
            )
            last_push_error = None
          else:
            last_push_error = _push_branch(
              repo, push_remote, branch, push_source_sha, remote_before_push,
              before_send=before_write,
            )
        except _git_ops.PushWithheld as exc:
          last_push_error, refused_locally = exc.detail or exc.message, exc
        except (subprocess.TimeoutExpired, OSError) as exc:
          ambiguous_patch = _git_ops._record_patch_with(record_patch, {
            "last_submit_stage": "push_ambiguous",
            "last_submit_push_sha": push_source_sha,
            "head_repository": upstream_repo,
          })
          if attempt_event is not None:
            attempt_event("push_ambiguous", {
              "action": "push", "repo": upstream_repo,
              "head_repository": upstream_repo, "branch": branch,
              "head_sha": push_source_sha, "base_branch": submit_base,
              "expected_remote_sha": remote_before_push,
            }, ambiguous_patch)
          raise ContributionSubmitError(
            "The branch push outcome is ambiguous; GitHub must confirm the "
            "exact reviewed head before retrying.", status_code=503,
            code="push_ambiguous", record_patch=ambiguous_patch,
          ) from exc
        if last_push_error:
          accepted = push_was_authoritatively_accepted(upstream_repo)
          if accepted is True:
            last_push_error = None
          elif (
            (accepted is None and prior_push_request is not None)
            or (refused_locally is None and _is_transient_push_error(last_push_error))
          ):
            ambiguous_patch = _git_ops._record_patch_with(record_patch, {
              "last_submit_stage": "push_ambiguous",
              "last_submit_push_sha": push_source_sha,
              "head_repository": upstream_repo,
            })
            if attempt_event is not None:
              attempt_event("push_ambiguous", {
                "action": "push", "repo": upstream_repo,
                "head_repository": upstream_repo, "branch": branch,
                "head_sha": push_source_sha, "base_branch": submit_base,
                "expected_remote_sha": remote_before_push,
              }, ambiguous_patch)
            raise ContributionSubmitError(
              "The branch push outcome is ambiguous; GitHub must confirm "
              "the exact reviewed head before retrying.", status_code=503,
              code="push_ambiguous", record_patch=ambiguous_patch,
            )
          else:
            if attempt_event is not None:
              attempt_event("armed", {
                "action": "push_gate_refused" if refused_locally else "push_rejected",
                "repo": upstream_repo,
                "head_repository": upstream_repo, "branch": branch,
                "head_sha": push_source_sha, "base_branch": submit_base,
              }, record_patch)
            raise _push_refusal(last_push_error, refused_locally, record_patch)

    else:
      if public_branch_recovery:
        fork_slug = recovery.head_repository
      elif screenshot_repo is not None:
        # This is not the owner's repository, so the screenshot upload just
        # resolved the same fork remote.
        fork_slug = screenshot_repo
      else:
        try:
          fork_slug = _ensure_owner_fork_remote(repo, upstream_repo, login)
        except ContributionSubmitError as exc:
          raise _git_ops._merge_error_patch(exc, record_patch) from exc
      if (
        existing_head_repository is not None
        and fork_slug.casefold() != existing_head_repository.casefold()
      ):
        raise ContributionSubmitError(
          "The connected GitHub fork no longer matches this pull request's "
          "verified head repository. Nothing was pushed.",
          record_patch=record_patch,
        )
      record_patch = _git_ops._record_patch_with(record_patch, {"head_repository": fork_slug})
      if not public_branch_recovery:
        remote_before_push = expected_remote_tip(fork_slug)
        pending_patch = _git_ops._record_patch_with(record_patch, {
          "last_submit_stage": "push_pending",
          "last_submit_push_sha": push_source_sha,
          "head_repository": fork_slug,
        })
        if attempt_event is not None:
          attempt_event("push_pending", {
            "action": "push",
            "repo": upstream_repo,
            "head_repository": fork_slug,
            "branch": branch,
            "head_sha": push_source_sha,
            "base_branch": submit_base,
            "expected_remote_sha": remote_before_push,
          }, pending_patch)
        refused_locally = None
        try:
          if branch_lease_sha is not None:
            if remote_before_push != branch_lease_sha:
              raise ContributionSubmitError(
                "The reviewed stack branch lease changed before its push. "
                "Nothing was pushed.",
                code="review_refresh_needed",
                record_patch=pending_patch,
              )
            _push_stack_tip_with_lease(
              repo,
              upstream_repo=fork_slug,
              target_branch=branch,
              expected_base=branch_lease_sha,
              landed_sha=push_source_sha,
            )
            last_push_error = None
          else:
            last_push_error = _push_topic_branch(
              repo, branch, push_source_sha, remote_before_push, fork_slug=fork_slug,
              before_send=before_write,
            )
        except _git_ops.PushWithheld as exc:
          last_push_error, refused_locally = exc.detail or exc.message, exc
        except (subprocess.TimeoutExpired, OSError) as exc:
          ambiguous_patch = _git_ops._record_patch_with(record_patch, {
            "last_submit_stage": "push_ambiguous",
            "last_submit_push_sha": push_source_sha,
            "head_repository": fork_slug,
          })
          if attempt_event is not None:
            attempt_event("push_ambiguous", {
              "action": "push", "repo": upstream_repo,
              "head_repository": fork_slug, "branch": branch,
              "head_sha": push_source_sha, "base_branch": submit_base,
              "expected_remote_sha": remote_before_push,
            }, ambiguous_patch)
          raise ContributionSubmitError(
            "The branch push outcome is ambiguous; GitHub must confirm the "
            "exact reviewed head before retrying.", status_code=503,
            code="push_ambiguous", record_patch=ambiguous_patch,
          ) from exc
        if last_push_error:
          accepted = push_was_authoritatively_accepted(fork_slug)
          if accepted is True:
            last_push_error = None
          elif (
            (accepted is None and prior_push_request is not None)
            or (refused_locally is None and _is_transient_push_error(last_push_error))
          ):
            ambiguous_patch = _git_ops._record_patch_with(record_patch, {
              "last_submit_stage": "push_ambiguous",
              "last_submit_push_sha": push_source_sha,
              "head_repository": fork_slug,
            })
            if attempt_event is not None:
              attempt_event("push_ambiguous", {
                "action": "push", "repo": upstream_repo,
                "head_repository": fork_slug, "branch": branch,
                "head_sha": push_source_sha, "base_branch": submit_base,
                "expected_remote_sha": remote_before_push,
              }, ambiguous_patch)
            raise ContributionSubmitError(
              "The branch push outcome is ambiguous; GitHub must confirm "
              "the exact reviewed head before retrying.", status_code=503,
              code="push_ambiguous", record_patch=ambiguous_patch,
            )
          else:
            if attempt_event is not None:
              attempt_event("armed", {
                "action": "push_gate_refused" if refused_locally else "push_rejected",
                "repo": upstream_repo,
                "head_repository": fork_slug, "branch": branch,
                "head_sha": push_source_sha, "base_branch": submit_base,
              }, record_patch)
            raise _push_refusal(last_push_error, refused_locally, record_patch)

      published_repo = fork_slug
    pushed_branch_url = (
      f"https://github.com/{published_repo}/tree/{quote(branch, safe='/')}"
    )
    pushed_patch = {
      **record_patch,
      "last_submit_stage": "pushed",
      "last_pushed_branch": (
        branch if same_repo_submission else f"{login}:{branch}"

      ),
      "last_pushed_branch_url": pushed_branch_url,
    }
    pushed_sha = str(
      pushed_patch.get("last_submit_push_sha")
      or pushed_patch.get("head_sha")
      or plan.get("head_sha")
      or push_source_sha
      or ""
    ).strip()
    if not _GIT_SHA.match(pushed_sha):
      raise ContributionSubmitError(
        "Could not verify the exact reviewed commit after pushing this branch.",
        record_patch=pushed_patch,
      )
    pushed_patch["last_submit_push_sha"] = pushed_sha
    if attempt_event is not None:
      attempt_event("branch_published", {
        "action": "push",
        "repo": upstream_repo,
        "head_repository": published_repo,
        "branch": branch,
        "head_sha": pushed_sha,
        "base_branch": submit_base,
      }, pushed_patch)

    if expected_existing_pr_number is not None:
      reviewed_title, reviewed_body = reviewed_existing_metadata or (None, None)
      try:
        existing = _confirm_existing_pr_update(
          repo,
          upstream_repo,
          expected_existing_pr_number,
          expected_head_repository=existing_head_repository,
          expected_head_sha=pushed_sha,
          branch=branch,
          base_branch=submit_base,
          expected_base_sha=existing_base_sha,
          expected_title=reviewed_title,
          expected_body=reviewed_body,
          reviewed_text=(title, body),
        )
      except ContributionSubmitError as exc:
        raise ContributionSubmitError(
          exc.message,
          exc.status_code,
          record_patch=pushed_patch,
          code=exc.code,
          detail=exc.detail,
        ) from exc
      if not existing:
        raise ContributionSubmitError(
          "The approved pull request is no longer open on this exact branch. "
          f"The reviewed branch was pushed to {pushed_branch_url}, but no new "
          "pull request was created.",
          record_patch=pushed_patch,
        )
      existing_url, existing_stage = existing
      _publish_reviewed_existing_pr_text(
        record, repo, upstream_repo=upstream_repo,
        number=expected_existing_pr_number,
        head_repository=published_repo, head_sha=pushed_sha,
        branch=branch, base_branch=submit_base, base_sha=existing_base_sha,
        url=existing_url, desired_body=body, record_patch=pushed_patch,
        attempt_event=attempt_event,
        native_screenshots=native_screenshots,
      )
      if native_screenshots is not None:
        body = _published_pr_body(plan, body, pushed_patch, branch) or body
      completed_patch = _git_ops._record_patch_with(
        pushed_patch, {"publication_stage": existing_stage},
      )
      if attempt_event is not None:
        attempt_event("complete", {
          "action": "update_pr",
          "repo": upstream_repo,
          "number": expected_existing_pr_number,
          "url": existing_url,
          "head_repository": published_repo,
          "branch": branch,
          "head_sha": pushed_sha,
          "base_branch": submit_base,
          "title": title,
          "body": body,
        }, completed_patch)
      return (
        existing_url,
        expected_existing_pr_number,
        completed_patch,
      )

    if prior_attempt_phase == "pr_ambiguous":
      raise ContributionSubmitError(
        "GitHub has not yet confirmed whether the earlier pull request "
        "creation completed. The exact branch is preserved; retry after "
        "GitHub exposes the pull request.",
        status_code=503,
        code="create_unconfirmed",
        record_patch=pushed_patch,
      )

    with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as f:
      f.write(body)
      body_file = f.name
    try:
      try:
        create_args = [
          "pr", "create",
          "-R", upstream_repo,
          "-H", branch if same_repo_submission else f"{login}:{branch}",

          "--title", title,
          "--body-file", body_file,
        ]
        if publication_stage == "draft":
          create_args.append("--draft")
        create_args.extend(("--base", submit_base))
        create_transport_error = None
        try:
          create_request = {
            "action": "create_pr",
            "repo": upstream_repo,
            "head_repository": published_repo,
            "branch": branch,
            "head_sha": pushed_sha,
            "base_branch": submit_base,
            "title": title,
            "body": body,
            "publication_stage": publication_stage,
            "labels": _reviewed_pr_labels(plan),
          }
          if before_write is not None:
            before_write()
          if attempt_event is not None:
            attempt_event("branch_published", create_request, pushed_patch)
          pr = _git_ops._gh(repo, *create_args, check=False)
        except subprocess.TimeoutExpired:
          pr = None
          create_transport_error = (
            "Timed out while waiting for GitHub to confirm pull request creation."
          )
        except OSError:
          pr = None
          create_transport_error = (
            "Could not start the GitHub pull request creation command."
          )
        create_detail = (
          create_transport_error
          or ((pr.stderr or pr.stdout or "").strip() if pr is not None else "")
        )
        create_outcome_uncertain = (
          pr is None
          or pr.returncode == 0
          or _is_transient_push_error(create_detail)
        )
        if attempt_event is not None and create_outcome_uncertain:
          attempt_event("pr_ambiguous", create_request, pushed_patch)
        if pr is None or pr.returncode != 0:
          # Retried sends commonly arrive after GitHub already created the PR.
          # A create transport failure is also ambiguous: GitHub may have
          # accepted the request before the local process lost its response.
          # Probe the reviewed branch and require its exact pushed commit before
          # treating the PR as open. Never issue a second create in this call.
          existing = _find_existing_pr(
            repo,
            upstream_repo,
            login,
            branch,
            expected_head_sha=pushed_sha,
            base_branch=submit_base,
            same_repo=same_repo_submission,

          )
          if existing:
            existing_number = _parse_pr_number(existing)
            confirmed_existing = (
              _confirm_existing_pr_update(
                repo,
                upstream_repo,
                existing_number,
                expected_head_repository=published_repo,
                expected_head_sha=pushed_sha,
                branch=branch,
                base_branch=submit_base,
              )
              if existing_number is not None else None
            )
            if confirmed_existing is None or confirmed_existing[0] != existing:
              existing = None
          if existing:
            existing_number = _parse_pr_number(existing)
            if attempt_event is not None:
              attempt_event("pr_ambiguous", {
                **create_request,
                "number": existing_number,
                "url": existing,
              }, pushed_patch)
            label_patch = _apply_reviewed_pr_labels(
              repo,
              upstream_repo,
              existing_number,
              _reviewed_pr_labels(plan),
            )
            completed_patch = _git_ops._record_patch_with(
              _git_ops._record_patch_with(pushed_patch, {
                "publication_stage": confirmed_existing[1],
                "last_submit_upstream_conflict": upstream_conflict,
              }),
              label_patch,
            )
            if attempt_event is not None:
              attempt_event("complete", {
                **create_request,
                "number": existing_number,
                "url": existing,
              }, completed_patch)
            return (
              existing,
              existing_number,
              completed_patch,
            )
          detail = create_detail or "GitHub command failed."
          raise ContributionSubmitError(detail[:600] or "GitHub command failed.")
      except ContributionSubmitError as exc:
        raise ContributionSubmitError(
          f"{exc.message} The branch was pushed to {pushed_branch_url}.",
          exc.status_code,
          record_patch=pushed_patch,
          code=exc.code,
          detail=exc.detail,
        )
    finally:
      try:
        os.unlink(body_file)
      except OSError:
        pass
    url = (pr.stdout or "").strip().splitlines()[-1].strip()
    number = _parse_pr_number(url)
    if (
      number is None
      or url != f"https://github.com/{upstream_repo}/pull/{number}"
    ):
      raise ContributionSubmitError(
        f"GitHub did not return the exact expected pull request URL. The "
        f"branch was pushed to {pushed_branch_url}.",
        record_patch=pushed_patch,
      )
    confirmed = _confirm_existing_pr_update(
      repo,
      upstream_repo,
      number,
      expected_head_repository=published_repo,
      expected_head_sha=pushed_sha,
      branch=branch,
      base_branch=submit_base,
    )
    if confirmed is None or confirmed[0] != url:
      raise ContributionSubmitError(
        "GitHub returned a pull request URL, but did not confirm that it "
        f"points to the exact reviewed branch. The branch was pushed to "
        f"{pushed_branch_url}.",
        status_code=503,
        code="create_unconfirmed",
        record_patch=pushed_patch,
      )
    _confirmed_url, confirmed_stage = confirmed
    if attempt_event is not None:
      attempt_event("pr_ambiguous", {
        **create_request,
        "number": number,
        "url": url,
      }, pushed_patch)
    label_patch = _apply_reviewed_pr_labels(
      repo,
      upstream_repo,
      number,
      _reviewed_pr_labels(plan),
    )
    completed_patch = _git_ops._record_patch_with(
      _git_ops._record_patch_with(pushed_patch, {
        "publication_stage": confirmed_stage,
        "last_submit_upstream_conflict": upstream_conflict,
      }),
      label_patch,
    )
    if attempt_event is not None:
      attempt_event("complete", {
        **create_request,
        "number": number,
        "url": url,
      }, completed_patch)
    return (
      url,
      number,
      completed_patch,
    )
  finally:
    if checkout_back:
      _git_ops._git(repo, "checkout", "-q", checkout_back, check=False)


def _preflight_prepared_stack(
  rows: list[dict],
  *,
  source_preflight: Callable[[dict], str] | None = None,
) -> None:
  """Prove every private layer before the first upstream branch is pushed."""
  if not shutil.which("git") or not shutil.which("gh"):
    raise ContributionSubmitError(
      "This platform needs git and gh installed before it can submit PRs."
    )
  token = github_auth.get_token()
  state = github_auth.read_state() or {}
  login = str(state.get("login") or "")
  if not token or not login:
    raise ContributionSubmitError("Connect GitHub before approving this PR stack.", 401)
  if not has_full_pr_access(state.get("scopes")):
    raise ContributionSubmitError(
      "Reconnect GitHub with full PR access before approving this PR stack.",
      status_code=409,
    )
  author_name, author_email = _git_ops._connected_git_identity(state, login)
  sendable = [row for row in rows if row["record"].get("status") == "submitting"]
  if not sendable:
    raise ContributionSubmitError("Every PR in this stack has already been submitted.")

  first_plan = rows[0]["record"].get("plan") or {}
  upstream_repo = _git_ops._validate_repo_slug(
    first_plan.get("repo") or rows[0]["record"].get("repo")
  )
  permission_repo = _safe_repo_path(
    (sendable[0]["record"].get("plan") or {}).get("repo_path")
  )
  default_branch = _git_ops._upstream_default_branch(permission_repo, upstream_repo)
  if rows[0]["stack"]["base_branch"] != default_branch:
    raise ContributionSubmitError(
      f"The first PR in this stack must target upstream {default_branch}."
    )
  _git_ops._assert_upstream_push_permission(permission_repo, upstream_repo)

  # A retry can legitimately contain a public parent plus a private child.
  # Verify an open/draft parent's branch before any new branch is pushed. A
  # merged parent needs a fresh child review on the default branch: squash and
  # rebase merges do not preserve the reviewed parent commit, so silently
  # retargeting the old child could repeat parent changes in its PR diff.
  for index, row in enumerate(rows):
    if row["record"].get("status") != "submitting" or index == 0:
      continue
    previous = rows[index - 1]
    previous_record = previous["record"]
    if previous_record.get("status") == "merged":
      raise ContributionSubmitError(
        "A parent PR in this stack has already merged. Nothing was sent; "
        "leave feedback so your agent can rebase and review the remaining "
        f"layers on {default_branch}."
      )
    if previous_record.get("status") in {"draft", "open"}:
      previous_plan = previous_record.get("plan") or {}
      _git_ops._assert_upstream_branch_at(
        permission_repo,
        upstream_repo,
        previous_plan.get("branch") or previous_record.get("branch"),
        str(previous_plan.get("head_sha") or ""),
      )

  for row in sendable:
    record = row["record"]
    plan = record.get("plan") or {}
    repo = _safe_repo_path(plan.get("repo_path"))
    branch = _git_ops._validate_branch(plan.get("branch") or record.get("branch"))
    if not (repo / ".git").exists():
      raise ContributionSubmitError("A staged stack repo is not a git checkout.")
    checkout_back = None
    try:
      current_branch = _git_ops._git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
      checkout_back = (
        _git_ops._git(repo, "rev-parse", "HEAD").stdout.strip()
        if current_branch == "HEAD"
        else current_branch
      )
      _git_ops._git(repo, "check-ref-format", "--branch", branch)
      _git_ops._assert_clean_worktree(repo)
      _git_ops._git(repo, "checkout", "-q", branch)
      _git_ops._assert_clean_worktree(repo)
      _git_ops._assert_fresh(record, row["diff_path"], repo, branch)
      screenshots = contribution_screenshots.plan_entries(plan)
      contribution_screenshots.verify(
        Path(row["diff_path"]).with_suffix(".json"), screenshots,
      )
      if screenshots:
        _check_screenshot_body(
          _exact_reviewed_pr_text(record)[1], screenshots,
          upstream_repo=upstream_repo, login=login, branch=branch,
          record_patch={},
        )
      _git_ops._assert_coauthor_trailer(repo, branch, record)
      # This runs under the complete review/source lock set acquired by the
      # route. It is the last local-source boundary before any stack layer can
      # push, not merely a review-card hint that can go stale before Send.
      (
        source_preflight(record)
        if source_preflight is not None
        else _assert_pending_equivalence_before_publication(record)
      )
      _git_ops._assert_head_attribution(
        repo,
        branch,
        author_name=author_name,
        author_email=author_email,
      )
      _git_ops._assert_merges_with_upstream(repo, upstream_repo, branch)
    finally:
      if checkout_back:
        _git_ops._git(repo, "checkout", "-q", checkout_back, check=False)

  # Every layer passed its local proof. Host every layer's screenshots now, so
  # an unforkable or private repository stops the stack before any branch is
  # public; each layer's own Send then finds its images already there.
  for row in sendable:
    record = row["record"]
    plan = record.get("plan") or {}
    screenshots = contribution_screenshots.plan_entries(plan)
    if screenshots:
      _publish_reviewed_screenshots(
        record, Path(row["diff_path"]), _safe_repo_path(plan.get("repo_path")),
        screenshots, _exact_reviewed_pr_text(record)[1],
        upstream_repo=upstream_repo, login=login,
        branch=_git_ops._validate_branch(plan.get("branch") or record.get("branch")),
        author=(author_name, author_email),
        record_patch={},
      )


def _push_stack_tip_with_lease(
  repo: Path,
  *,
  upstream_repo: str,
  target_branch: str,
  expected_base: str,
  landed_sha: str,
) -> None:
  """Atomically advance one unchanged upstream ref to a proven stack tip."""
  remote = f"https://github.com/{upstream_repo}.git"
  ref = f"refs/heads/{target_branch}"
  # The gate runs once, before any attempt: a retry only re-sends the push,
  # so a refusal can never follow an attempt whose outcome is unknown.
  _git_ops._pre_push_gate(repo, remote, landed_sha, ref, expected_base)
  last_error = ""
  last_actual = expected_base
  saw_ambiguous_attempt = False
  for attempt in range(_PUSH_RETRIES):
    try:
      proc = _git_ops._send_push(repo, remote, landed_sha, ref, expected_base)
    except (subprocess.TimeoutExpired, OSError) as exc:
      proc = None
      last_error = str(exc)
      saw_ambiguous_attempt = True
    else:
      if proc.returncode == 0:
        return
      last_error = (proc.stderr or proc.stdout or "").strip()
    # A transport can fail after GitHub has accepted the ref update. Re-read the
    # target before reporting failure or retrying: the exact landed tip is proof
    # that this compare-and-swap succeeded, while every other value remains a
    # safe failure. This mirrors submission's lost-response reconciliation and
    # prevents the ledger from reopening a stack that is already live.
    try:
      last_actual = _git_ops._upstream_branch_sha(
        repo, upstream_repo, target_branch,
      )
    except (subprocess.TimeoutExpired, OSError):
      last_actual = None
    if last_actual == landed_sha:
      return
    if proc is not None and not _is_transient_push_error(last_error):
      break
    if attempt + 1 < _PUSH_RETRIES:
      time.sleep(_PUSH_RETRY_BASE_SECONDS * (2 ** attempt))
  if last_actual is None or saw_ambiguous_attempt:
    raise ContributionSubmitError(
      "GitHub did not confirm whether the atomic landing completed. The "
      "recovery journal is still intact; check again shortly.",
      status_code=503,
      code="landing_unconfirmed",
    )
  if (
    last_actual != expected_base
    or "stale info" in last_error.lower()
    or "fetch first" in last_error.lower()
  ):
    raise ContributionSubmitError(
      f"Upstream {target_branch} moved while this stack was landing. Nothing "
      "was overwritten; refresh the stack and run CI again."
    )
  raise ContributionSubmitError(
    (last_error[:600] if last_error else "GitHub rejected the atomic landing.")
  )


def _merged_parent_successor_plan(record: dict) -> dict:
  """Validate the durable merged-parent successor claim carried by one card.

  A squash/queue-merged parent leaves its reviewed child pointed at a base
  branch that no longer carries that commit. The agent re-reviews the child
  rebased onto the surviving target base; this claim records BOTH public
  mutations that reviewed successor authorizes — the exact branch rewrite and
  the base retarget — so neither can be inferred from an agent-writable ledger.
  """
  plan = record.get("plan") if isinstance(record.get("plan"), dict) else {}
  if plan.get("action") != "pr_update":
    raise ContributionSubmitError(
      "This reviewed update is not a merged-parent successor. Nothing was pushed."
    )
  if isinstance(plan.get("stack"), dict):
    raise ContributionSubmitError(
      "A merged-parent successor must be detached from its settled stack "
      "before review. Nothing was pushed."
    )
  successor = (
    plan.get("successor") if isinstance(plan.get("successor"), dict) else {}
  )
  branch = _git_ops._validate_branch(plan.get("branch") or record.get("branch"))
  old_head_sha = str(successor.get("old_head_sha") or "").strip()
  old_base_sha = str(successor.get("old_base_sha") or "").strip()
  merged_base_sha = str(successor.get("merged_base_sha") or "").strip()
  successor_head_sha = str(plan.get("head_sha") or "").strip()
  target_base_sha = str(plan.get("base_sha") or "").strip()
  try:
    for label, value in (
      ("old successor head sha", old_head_sha),
      ("old successor base sha", old_base_sha),
      ("successor head sha", successor_head_sha),
      ("successor target base sha", target_base_sha),
    ):
      _git_ops._canonical_reviewed_oid(value, label)
  except ContributionSubmitError:
    raise ContributionSubmitError(
      "This merged-parent successor is missing its exact reviewed commits. "
      "Nothing was pushed."
    ) from None
  if merged_base_sha:
    try:
      _git_ops._canonical_reviewed_oid(
        merged_base_sha, "merged-parent commit sha",
      )
    except ContributionSubmitError:
      raise ContributionSubmitError(
        "This merged-parent successor has an invalid merged-parent commit. "
        "Nothing was pushed."
      ) from None

  old_base_branch = _git_ops._validate_branch(successor.get("old_base_branch"))
  target_base_branch = _git_ops._validate_branch(
    successor.get("base_branch") or plan.get("base_branch")
  )
  if old_base_branch == target_base_branch:
    raise ContributionSubmitError(
      "A merged-parent successor must retarget its base to a new branch. "
      "Nothing was pushed."
    )
  if old_head_sha == successor_head_sha:
    raise ContributionSubmitError(
      "A merged-parent successor must rewrite its branch to a new commit. "
      "Nothing was pushed."
    )
  return {
    "branch": branch,
    "old_head_sha": old_head_sha,
    "old_base_branch": old_base_branch,
    "old_base_sha": old_base_sha,
    "merged_base_sha": merged_base_sha or None,
    "successor_head_sha": successor_head_sha,
    "target_base_branch": target_base_branch,
    "target_base_sha": target_base_sha,
  }


def _classify_merged_parent_successor(
  journal: dict, *, live_head_sha: str, live_base_branch: str,
) -> str:
  """Decide the one safe next step purely from the live public PR facts.

  Never authorize from the ledger: the branch rewrite and base retarget are
  keyed only on what GitHub currently exposes, so a crashed run resumes exactly
  where it stopped and any drifted pull request fails closed with no mutation.

  * old head + old base -> ``push`` (rewrite the branch, then retarget)
  * new head + old base -> ``retarget`` (branch already rewritten; retarget only)
  * new head + new base -> ``settle`` (both mutations landed; ledger only)
  * anything else -> fail closed without touching anything public
  """
  live_head = str(live_head_sha or "").strip()
  live_base = str(live_base_branch or "").strip()
  old_head = journal["old_head_sha"]
  new_head = journal["successor_head_sha"]
  old_base = journal["old_base_branch"]
  new_base = journal["target_base_branch"]
  if live_head == old_head and live_base == old_base:
    return "push"
  if live_head == new_head and live_base == old_base:
    return "retarget"
  if live_head == new_head and live_base == new_base:
    return "settle"
  raise ContributionSubmitError(
    "This pull request changed after the merged-parent successor was reviewed. "
    "Nothing was pushed. Ask the agent to refresh and review it against the "
    "current pull request.",
    code="review_refresh_needed",
    detail=(
      "The live pull request head or base no longer matches the reviewed "
      "successor."
    ),
  )


def _assert_merged_parent_tree_equivalence(
  repo: Path, *, old_base_sha: str, target_base_sha: str,
  merged_base_sha: str | None = None,
) -> None:
  """Prove the merged parent reached the reviewed target base unchanged.

  Immediately after the parent lands, the target tip itself has the parent's
  exact tree. Later contributions may advance that target before the reviewed
  child is ready. In that case the durable claim identifies the exact merged
  parent commit: its tree must equal the old public parent branch, and it must
  be an ancestor of the exact target tip the successor was reviewed on. The
  successor's canonical diff is still owned by that target tip. A read that
  cannot complete fails closed rather than guessing.
  """
  merged_sha = str(merged_base_sha or target_base_sha)
  trees = []
  for sha in (old_base_sha, merged_sha):
    proc = _git_ops._git(
      repo, "rev-parse", "--verify", "--quiet", f"{sha}^{{tree}}", check=False,
    )
    tree = (proc.stdout or "").strip()
    if proc.returncode != 0 or not _GIT_SHA.fullmatch(tree):
      raise ContributionSubmitError(
        "Could not verify that the merged parent reached the target base. "
        "Nothing was pushed.",
        status_code=503,
        code="update_unconfirmed",
        detail="The merged-parent or target-base tree could not be resolved.",
      )
    trees.append(tree)
  if trees[0] != trees[1]:
    raise ContributionSubmitError(
      "The merged parent no longer matches the parent branch that was reviewed. "
      "Nothing was pushed. Ask the agent to refresh the successor.",
      code="review_refresh_needed",
      detail="The merged commit's tree differs from the reviewed parent branch.",
    )
  if merged_base_sha:
    ancestry = _git_ops._git(
      repo,
      "merge-base",
      "--is-ancestor",
      merged_sha,
      target_base_sha,
      check=False,
    )
    if ancestry.returncode == 1:
      raise ContributionSubmitError(
        "The reviewed target base does not contain the merged parent. Nothing "
        "was pushed. Ask the agent to refresh the successor.",
        code="review_refresh_needed",
        detail="The merged parent is not an ancestor of the reviewed target base.",
      )
    if ancestry.returncode != 0:
      raise ContributionSubmitError(
        "Could not verify that the merged parent reached the target base. "
        "Nothing was pushed.",
        status_code=503,
        code="update_unconfirmed",
        detail="The merged-parent ancestry check could not complete.",
      )


def _retarget_pr_base(
  repo: Path, upstream_repo: str, number: int, *, base_branch: str,
) -> tuple[str, str]:
  """Retarget one known PR base and classify the single public attempt.

  The caller re-reads the pull request to confirm the new base, so a lost or
  ambiguous edit response never issues a second mutation: the read is the
  authority. This function deliberately attempts the mutation once.
  """
  base_branch = _git_ops._validate_branch(base_branch)
  # `gh pr edit` queries unrelated organization/project metadata and can require
  # read:org. This base-only REST update needs only the existing repo permission.
  try:
    proc = _git_ops._gh(
      repo, "api", "--method", "PATCH",
      f"repos/{upstream_repo}/pulls/{number}",
      "-f", f"base={base_branch}", check=False,
    )
  except (subprocess.TimeoutExpired, OSError) as exc:
    return "ambiguous", str(exc)
  if proc.returncode == 0:
    return "accepted", ""
  error = (proc.stderr or proc.stdout or "").strip()
  if _git_ops._is_transient_transport_error(error):
    return "ambiguous", error
  return "rejected", error


def _successor_record_patch(
  journal: dict, witness: dict, *, target_base_sha: str, stage: str,
) -> dict:
  """Assemble the settled ledger patch for one detached successor."""
  return {
    **witness,
    "last_successor_base_sha": target_base_sha,
    "last_submit_base_branch": journal["target_base_branch"],
    "publication_stage": stage,
  }


def _advance_merged_parent_successor(
  record: dict,
  diff_path: Path,
  *,
  expected_number: int,
  expected_head_repository: str,
  live_head_sha: str,
  live_base_branch: str,
  attempt_event: Callable[[str, dict, dict | None], None] | None = None,
) -> tuple[str, int, dict]:
  """Apply one reviewed merged-parent successor to an already-open PR.

  This is the single owning primitive for a squash/queue-merged parent's child.
  It rewrites the child branch to the reviewed successor with an exact
  force-with-lease from the old public head, confirms that rewrite while the
  merged-parent base still stands, then retargets the pull request base to the
  surviving target branch and confirms the exact new head and base. Both
  mutations are recorded on the durable claim and keyed only on the live pull
  request, so every crash resumes state-by-state and any drift fails closed
  with nothing pushed. Never authorize from the ledger alone. Reviewed
  screenshots upload before either mutation; the reviewed title and body are
  published last, once the head and base are settled.
  """
  if not shutil.which("git") or not shutil.which("gh"):
    raise ContributionSubmitError(
      "This platform needs git and gh installed before it can update PRs.",
      status_code=409,
    )
  token = github_auth.get_token()
  state = github_auth.read_state() or {}
  login = str(state.get("login") or "")
  if not token or not login:
    raise ContributionSubmitError("Connect GitHub before approving this update.", 401)
  if not has_full_pr_access(state.get("scopes")):
    raise ContributionSubmitError(
      "Reconnect GitHub with full PR access before approving this update.",
      status_code=409,
    )
  author_name, author_email = _git_ops._connected_git_identity(state, login)

  journal = _merged_parent_successor_plan(record)
  plan = record.get("plan") or {}
  upstream_repo = _git_ops._validate_repo_slug(plan.get("repo") or record.get("repo"))
  branch = journal["branch"]
  head_repository = _git_ops._validate_repo_slug(expected_head_repository)
  if (
    head_repository.casefold() != upstream_repo.casefold()
    and head_repository.split("/", 1)[0].casefold() != login.casefold()
  ):
    raise ContributionSubmitError(
      "This pull request branch is not owned by the connected GitHub account. "
      "Nothing was pushed."
    )
  repo = _safe_repo_path(plan.get("repo_path"))
  if not (repo / ".git").exists():
    raise ContributionSubmitError("The staged repo is not a git checkout.")

  old_head = journal["old_head_sha"]
  new_head = journal["successor_head_sha"]
  old_base_branch = journal["old_base_branch"]
  target_base_branch = journal["target_base_branch"]
  reviewed_title, reviewed_body = _reviewed_existing_pr_metadata(record)

  step = _classify_merged_parent_successor(
    journal, live_head_sha=live_head_sha, live_base_branch=live_base_branch,
  )

  same_repo = head_repository.casefold() == upstream_repo.casefold()
  witness = {
    "last_successor_old_head": old_head,
    "last_successor_base_branch": target_base_branch,
    "last_submit_push_sha": new_head,
    "last_submit_stage": "pushed",
    "head_repository": head_repository,
    "last_pushed_branch": branch if same_repo else f"{login}:{branch}",
    "last_pushed_branch_url": (
      f"https://github.com/{head_repository}/tree/{quote(branch, safe='/')}"
    ),
  }

  def confirm_state(
    expected_head_sha: str, base_branch: str, expected_base_sha: str | None,
  ):
    return _confirm_existing_pr_update(
      repo,
      upstream_repo,
      expected_number,
      expected_head_repository=head_repository,
      expected_head_sha=expected_head_sha,
      branch=branch,
      base_branch=base_branch,
      expected_base_sha=expected_base_sha,
      expected_title=reviewed_title,
      expected_body=reviewed_body,
      reviewed_text=(_exact_reviewed_pr_text(record)[0], body),
    )

  def confirm(base_branch: str, expected_base_sha: str | None):
    return confirm_state(new_head, base_branch, expected_base_sha)

  def complete_successor(
    confirmed: tuple[str, str], target_base_sha: str,
  ) -> tuple[str, int, dict]:
    """Publish the reviewed text once both public mutations settle."""
    url, stage = confirmed
    successor_patch = _successor_record_patch(
      journal, witness, target_base_sha=target_base_sha, stage=stage,
    )
    _publish_reviewed_existing_pr_text(
      record, repo, upstream_repo=upstream_repo, number=expected_number,
      head_repository=head_repository, head_sha=new_head, branch=branch,
      base_branch=target_base_branch, base_sha=target_base_sha, url=url,
      desired_body=body, record_patch=successor_patch,
      attempt_event=attempt_event,
    )
    return url, expected_number, successor_patch

  def require_target_base(*, record_patch: dict | None = None) -> str:
    try:
      current = _git_ops._upstream_branch_sha(
        repo, upstream_repo, target_base_branch,
      )
    except (subprocess.TimeoutExpired, OSError):
      current = None
    if current is None:
      raise ContributionSubmitError(
        "GitHub could not verify the merged-parent successor's target base. "
        "Nothing further was changed.",
        status_code=503,
        code="update_unconfirmed",
        detail="The current target base branch tip could not be verified.",
        record_patch=record_patch,
      )
    if current != journal["target_base_sha"]:
      raise ContributionSubmitError(
        "The successor's target base branch moved after review. Nothing "
        "further was changed. Ask the agent to refresh the successor.",
        code="review_refresh_needed",
        detail="The target base branch tip changed from the reviewed commit.",
        record_patch=record_patch,
      )
    return current

  # Every entry and recovery state must still prove the exact reviewed local
  # branch, stored diff, base, attribution, and merge result. Public state alone
  # never substitutes for the private all-clear snapshot.
  checkout_back = None
  try:
    current_branch = _git_ops._git(
      repo, "rev-parse", "--abbrev-ref", "HEAD",
    ).stdout.strip()
    checkout_back = (
      _git_ops._git(repo, "rev-parse", "HEAD").stdout.strip()
      if current_branch == "HEAD"
      else current_branch
    )
    _git_ops._git(repo, "check-ref-format", "--branch", branch)
    _git_ops._assert_clean_worktree(repo)
    _git_ops._git(repo, "checkout", "-q", branch)
    _git_ops._assert_clean_worktree(repo)
    expected_base, expected_head, _diff = _git_ops._assert_fresh(
      record, diff_path, repo, branch,
    )
    if (
      expected_base != journal["target_base_sha"]
      or expected_head != new_head
    ):
      raise ContributionSubmitError(
        "The reviewed successor branch changed after review. Nothing was "
        "changed.",
        code="review_refresh_needed",
      )
    _git_ops._assert_coauthor_trailer(repo, branch, record)
    _git_ops._assert_head_attribution(
      repo, branch, author_name=author_name, author_email=author_email,
    )
    _git_ops._assert_clean_worktree(repo)
    _git_ops._assert_merges_with_upstream(repo, upstream_repo, branch)
    landed_sha = _git_ops._git(repo, "rev-parse", "HEAD").stdout.strip()
    if landed_sha != new_head:
      raise ContributionSubmitError(
        "Could not verify the exact reviewed successor commit."
      )
  finally:
    if checkout_back:
      _git_ops._git(repo, "checkout", "-q", checkout_back, check=False)

  # Before either mutation, so a failed upload leaves the branch and base as
  # they were and only images public.
  body = _exact_reviewed_pr_text(record)[1]
  screenshots = contribution_screenshots.plan_entries(plan)
  if screenshots:
    body, shots_patch, _assets_repo = _publish_reviewed_screenshots(
      record, diff_path, repo, screenshots, body,
      upstream_repo=upstream_repo, login=login, branch=branch,
      author=(author_name, author_email),
      record_patch=witness if step != "push" else {},
    )
    witness["last_submit_screenshots"] = shots_patch["last_submit_screenshots"]

  # Settle-only recovery: both public mutations already landed. Never re-push or
  # re-edit them; only prove the exact new head and base, then settle the ledger.
  if step == "settle":
    target_base_sha = require_target_base(record_patch=witness)
    try:
      confirmed = confirm(target_base_branch, target_base_sha)
    except ContributionSubmitError as exc:
      raise ContributionSubmitError(
        exc.message,
        status_code=exc.status_code,
        code=exc.code or "update_unconfirmed",
        detail=exc.detail,
        record_patch=_git_ops._record_patch_with(witness, exc.record_patch),
      ) from exc
    if not confirmed:
      raise ContributionSubmitError(
        "The merged-parent successor could not be confirmed on GitHub.",
        status_code=503,
        code="update_unconfirmed",
        detail=(
          "The live pull request did not expose the reviewed successor head "
          "and base."
        ),
        record_patch=witness,
      )
    return complete_successor(confirmed, target_base_sha)

  # GitHub's pull-request ``base.sha`` is a comparison snapshot, not a lease on
  # the current base ref. Resolve the named old base directly before either
  # mutation; this also supports a parent branch that advanced after the child
  # PR was opened but whose reviewed final tree is what reached main.
  try:
    current_old_base_sha = _git_ops._upstream_branch_sha(
      repo, upstream_repo, old_base_branch,
    )
  except (subprocess.TimeoutExpired, OSError):
    current_old_base_sha = None
  if current_old_base_sha is None:
    raise ContributionSubmitError(
      "GitHub could not verify the merged-parent successor's current base. "
      "Nothing further was changed.",
      status_code=503,
      code="update_unconfirmed",
      detail="The current merged-parent branch tip could not be verified.",
      record_patch=(witness if step == "retarget" else None),
    )
  if current_old_base_sha != journal["old_base_sha"]:
    raise ContributionSubmitError(
      "The successor's current base branch moved after review. Nothing was "
      "pushed. Ask the agent to refresh the successor.",
      code="review_refresh_needed",
      detail="The pull request base no longer points at the reviewed parent commit.",
      record_patch=(witness if step == "retarget" else None),
    )

  # Both push and retarget need a verified, tree-equivalent target base.
  target_base_sha = require_target_base(
    record_patch=(witness if step == "retarget" else None),
  )
  try:
    _assert_merged_parent_tree_equivalence(
      repo,
      old_base_sha=journal["old_base_sha"],
      merged_base_sha=journal["merged_base_sha"],
      target_base_sha=target_base_sha,
    )
  except ContributionSubmitError as exc:
    if step == "retarget" and exc.code == "update_unconfirmed":
      raise ContributionSubmitError(
        exc.message,
        status_code=exc.status_code,
        code=exc.code,
        detail=exc.detail,
        record_patch=_git_ops._record_patch_with(witness, exc.record_patch),
      ) from exc
    raise

  if step == "push":
    # Re-read both public bases and the exact old PR state immediately before
    # mutation. The earlier route snapshot and local checks are not leases.
    target_base_sha = require_target_base()
    confirmed_old = confirm_state(
      old_head, old_base_branch, journal["old_base_sha"],
    )
    if not confirmed_old:
      raise ContributionSubmitError(
        "The pull request changed while its reviewed successor was being "
        "checked. Nothing was pushed.",
        status_code=503,
        code="update_unconfirmed",
        detail="The exact old head and base could not be confirmed before push.",
      )
    push_request = {
      "action": "advance_successor_branch",
      "repo": upstream_repo,
      "number": expected_number,
      "head_repository": head_repository,
      "branch": branch,
      "previous_head_sha": old_head,
      "head_sha": new_head,
      "base_branch": old_base_branch,
      "target_base_branch": target_base_branch,
    }
    if attempt_event is not None:
      attempt_event("push_pending", push_request, witness)
    # Public mutation #1: exact force-with-lease from the old public head to
    # the reviewed successor. A moved lease fails closed inside this call.
    try:
      _push_stack_tip_with_lease(
        repo,
        upstream_repo=head_repository,
        target_branch=branch,
        expected_base=old_head,
        landed_sha=new_head,
      )
    except ContributionSubmitError as exc:
      if exc.code == "landing_unconfirmed":
        raise ContributionSubmitError(
          exc.message,
          status_code=exc.status_code,
          code=exc.code,
          detail=exc.detail,
          record_patch=witness,
        ) from exc
      raise
    if attempt_event is not None:
      attempt_event("branch_published", push_request, witness)
    # Confirm the rewrite while the merged-parent base still stands, before
    # any retarget. A base that already moved here is drift, not this action.
    try:
      confirmed_pre = confirm(old_base_branch, journal["old_base_sha"])
    except ContributionSubmitError as exc:
      raise ContributionSubmitError(
        exc.message,
        status_code=exc.status_code,
        code=exc.code or "update_unconfirmed",
        detail=exc.detail,
        record_patch=_git_ops._record_patch_with(witness, exc.record_patch),
      ) from exc
    if not confirmed_pre:
      raise ContributionSubmitError(
        "The reviewed successor branch was pushed, but GitHub did not confirm "
        "the rewrite before the base retarget.",
        status_code=503,
        code="update_unconfirmed",
        detail=(
          "The live pull request did not expose the successor head on the "
          "merged-parent base."
        ),
        record_patch=witness,
      )
  # Re-read the target and both possible exact PR states immediately before the
  # second mutation. If an earlier ambiguous edit actually landed, settle it;
  # if the PR is still conclusively on the reviewed old base, one new attempt is
  # safe. Any other state fails closed without another edit.
  target_base_sha = require_target_base(record_patch=witness)
  try:
    confirmed = confirm(target_base_branch, target_base_sha)
  except ContributionSubmitError as exc:
    raise ContributionSubmitError(
      exc.message,
      status_code=exc.status_code,
      code=exc.code or "update_unconfirmed",
      detail=exc.detail,
      record_patch=_git_ops._record_patch_with(witness, exc.record_patch),
    ) from exc
  if confirmed:
    return complete_successor(confirmed, target_base_sha)
  try:
    confirmed_old = confirm(old_base_branch, journal["old_base_sha"])
  except ContributionSubmitError as exc:
    raise ContributionSubmitError(
      exc.message,
      status_code=exc.status_code,
      code=exc.code or "update_unconfirmed",
      detail=exc.detail,
      record_patch=_git_ops._record_patch_with(witness, exc.record_patch),
    ) from exc
  if not confirmed_old:
    raise ContributionSubmitError(
      "The reviewed successor branch is live, but its current base could not "
      "be confirmed. Nothing further was changed.",
      status_code=503,
      code="update_unconfirmed",
      detail="Neither the reviewed old nor target base state was authoritative.",
      record_patch=witness,
    )

  # Public mutation #2: retarget the base to the surviving branch, then confirm
  # the exact new head and base. Each request attempts the edit once, and only
  # after the authoritative read above proves it still has not landed.
  retarget_request = {
    "action": "retarget_successor_pr",
    "repo": upstream_repo,
    "number": expected_number,
    "head_repository": head_repository,
    "branch": branch,
    "head_sha": new_head,
    "previous_base_branch": old_base_branch,
    "base_branch": target_base_branch,
  }
  if attempt_event is not None:
    attempt_event("pr_ambiguous", retarget_request, witness)
  edit_result, edit_error = _retarget_pr_base(
    repo, upstream_repo, expected_number, base_branch=target_base_branch,
  )
  try:
    confirmed = confirm(target_base_branch, target_base_sha)
  except ContributionSubmitError as exc:
    raise ContributionSubmitError(
      exc.message,
      status_code=exc.status_code,
      code=exc.code or "update_unconfirmed",
      detail=exc.detail,
      record_patch=_git_ops._record_patch_with(witness, exc.record_patch),
    ) from exc
  if not confirmed:
    if edit_result in {"accepted", "ambiguous"}:
      raise ContributionSubmitError(
        "The reviewed successor branch is live, but GitHub did not confirm the "
        "base retarget.",
        status_code=503,
        code="update_unconfirmed",
        detail=(
          "The pull request did not expose the retargeted base after the edit."
          if edit_result == "accepted"
          else "GitHub's response to the base retarget was ambiguous."
        ),
        record_patch=witness,
      )
    raise ContributionSubmitError(
      "The reviewed successor branch is live, but its base could not be "
      "retargeted. Nothing else was changed.",
      code="review_refresh_needed",
      detail=(edit_error[:300] if edit_error else "The base retarget was rejected."),
      record_patch=witness,
    )
  return complete_successor(confirmed, target_base_sha)


def _land_reviewed_stack(rows: list[dict]) -> tuple[str, str]:
  """Prove and atomically fast-forward an open, green PR stack."""
  if not shutil.which("git") or not shutil.which("gh"):
    raise ContributionSubmitError(
      "This platform needs git and gh installed before it can land PR stacks."
    )
  token = github_auth.get_token()
  state = github_auth.read_state() or {}
  login = str(state.get("login") or "")
  if not token or not login:
    raise ContributionSubmitError("Connect GitHub before landing this PR stack.", 401)
  if not has_full_pr_access(state.get("scopes")):
    raise ContributionSubmitError(
      "Reconnect GitHub with full PR access before landing this PR stack.",
      status_code=409,
    )

  first_record = rows[0]["record"]
  first_plan = first_record.get("plan") or {}
  upstream_repo = _git_ops._validate_repo_slug(
    first_plan.get("repo") or first_record.get("repo")
  )
  anchor_repo = _safe_repo_path(first_plan.get("repo_path"))
  target_branch = _git_ops._upstream_default_branch(anchor_repo, upstream_repo)
  if rows[0]["stack"]["base_branch"] != target_branch:
    raise ContributionSubmitError(
      f"The first PR in this stack no longer targets {target_branch}."
    )
  expected_base = _git_ops._resolve_reviewed_commit(
    anchor_repo, first_plan.get("base_sha"), "base sha",
  )

  _git_ops._assert_upstream_push_permission(anchor_repo, upstream_repo)
  _git_ops._assert_unprotected_landing_target(anchor_repo, upstream_repo, target_branch)
  _git_ops._assert_upstream_branch_at(
    anchor_repo, upstream_repo, target_branch, expected_base,
  )

  previous_head = ""
  top_repo = anchor_repo
  landed_sha = ""
  reviewed_refs = []
  for index, row in enumerate(rows):
    record = row["record"]
    if record.get("status") != "landing":
      raise ContributionSubmitError(
        "This PR stack changed while it was being verified. Refresh Contribute."
      )
    plan = record.get("plan") or {}
    repo = _safe_repo_path(plan.get("repo_path"))
    if not (repo / ".git").exists():
      raise ContributionSubmitError("A staged stack checkout is no longer available.")
    branch = _git_ops._validate_branch(plan.get("branch") or record.get("branch"))
    base_sha = str(plan.get("base_sha") or "")
    head_sha = str(plan.get("head_sha") or record.get("head_sha") or "")
    if index > 0 and base_sha != previous_head:
      raise ContributionSubmitError(
        "This public stack no longer has the exact reviewed parent chain. "
        "Nothing was changed; refresh it before landing."
      )

    checkout_back = None
    try:
      current_branch = _git_ops._git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
      checkout_back = (
        _git_ops._git(repo, "rev-parse", "HEAD").stdout.strip()
        if current_branch == "HEAD"
        else current_branch
      )
      _git_ops._assert_clean_worktree(repo)
      _git_ops._git(repo, "checkout", "-q", branch)
      _git_ops._assert_clean_worktree(repo)
      _, resolved_head, _ = _git_ops._assert_fresh(
        record, row["diff_path"], repo, branch,
      )
      _git_ops._assert_coauthor_trailer(repo, branch, record)
      _git_ops._assert_upstream_branch_at(
        repo, upstream_repo, branch, resolved_head,
      )
      _git_ops._assert_pr_checks_green(
        repo,
        upstream_repo=upstream_repo,
        record=record,
        base_branch=row["stack"]["base_branch"],
        head_branch=branch,
      )
      previous_head = resolved_head
      top_repo = repo
      landed_sha = resolved_head
      reviewed_refs.append((branch, resolved_head))
    finally:
      if checkout_back:
        _git_ops._git(repo, "checkout", "-q", checkout_back, check=False)

  ancestry = _git_ops._git(
    top_repo,
    "merge-base", "--is-ancestor", expected_base, landed_sha,
    check=False,
  )
  if ancestry.returncode != 0:
    raise ContributionSubmitError(
      "The top of this stack is no longer a fast-forward from upstream. "
      "Nothing was changed."
    )

  # Recheck every public ref after reading CI so a concurrent branch update
  # cannot make the checks describe a different commit. The target ref is
  # also guarded by the push lease, making the final update compare-and-swap.
  _git_ops._assert_upstream_branch_at(
    anchor_repo, upstream_repo, target_branch, expected_base,
  )
  for branch, head_sha in reviewed_refs:
    _git_ops._assert_upstream_branch_at(
      anchor_repo,
      upstream_repo,
      branch,
      head_sha,
    )
  _push_stack_tip_with_lease(
    top_repo,
    upstream_repo=upstream_repo,
    target_branch=target_branch,
    expected_base=expected_base,
    landed_sha=landed_sha,
  )
  return target_branch, landed_sha
